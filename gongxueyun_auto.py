import os
import sys
import time
import argparse
import json
import smtplib
from email.mime.text import MIMEText
from email.header import Header
from urllib.parse import urlsplit

import requests
import compat_adapter
from modules.load_config import load_config
from modules.send_sign_in_threading import send_sign_in_threading

_PROXY_RETRY_INSTALLED = False
PROXY_FALLBACK_NOTICE = ""


def _probe_proxy_health(proxy_url: str, attempts: int = 3, timeout: int = 12) -> bool:
    """
    轻量探测代理是否可稳定连通工学云 9000 端口，避免代理不可用时导致整次任务失败。
    可通过环境变量 SKIP_PROXY_PROBE=true 跳过（如单元测试场景）。
    """
    skip_val = (os.environ.get("SKIP_PROXY_PROBE") or "").strip().lower()
    if skip_val in ("1", "true", "yes"):
        return True

    probe_url = "https://api.moguding.net:9000/session/captcha/v1/get"
    proxies = {"http": proxy_url, "https": proxy_url}
    for i in range(1, attempts + 1):
        sess = requests.Session()
        sess.trust_env = False
        try:
            resp = sess.post(probe_url, json={}, proxies=proxies, timeout=timeout, verify=False)
            if resp.status_code:
                return True
        except Exception as e:
            print(f"[PROXY_PROBE {i}/{attempts}] 代理健康检查失败 ({type(e).__name__}: {e})", flush=True)
            if i < attempts:
                time.sleep(1.5)
        finally:
            try:
                sess.close()
            except Exception:
                pass
    return False

def _install_proxy_retry_patch(max_retries: int = 4, backoff_base: float = 2.0):
    """
    为代理模式安装全局瞬时网络异常自动重试补丁：
    针对短效动态代理 IP 满期切换导致的 ProxyError / SSLError / ConnectionError / Timeout，
    自动释放失效的 Keep-Alive 连接池并退避重试，触发上游代理重新建立隧道。
    """
    global _PROXY_RETRY_INSTALLED
    if _PROXY_RETRY_INSTALLED:
        return

    orig_request = requests.Session.request
    retryable_errors = (
        requests.exceptions.ProxyError,
        requests.exceptions.SSLError,
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
    )
    non_idempotent_urls = (
        "/attendence/clock/v6/save",
        "/practice/paper/v6/save",
        "/practice/paper/v5/save",
        "/practice/paper/v2/save",
    )

    def patched_request(self, method, url, *args, **kwargs):
        kwargs.setdefault("timeout", 25)
        is_non_idempotent_post = (
            str(method).upper() == "POST"
            and any(ep in str(url) for ep in non_idempotent_urls)
        )
        for attempt in range(1, max_retries + 1):
            try:
                return orig_request(self, method, url, *args, **kwargs)
            except retryable_errors as e:
                if is_non_idempotent_post:
                    raise
                if attempt >= max_retries:
                    raise
                print(
                    f"[PROXY_RETRY {attempt}/{max_retries - 1}] 请求 {url} 遇到瞬时代理/网络异常 ({type(e).__name__}: {e})，重置连接池后重试...",
                    flush=True,
                )
                try:
                    self.close()
                except Exception:
                    pass
                time.sleep(min(backoff_base * attempt, 6.0))

    requests.Session.request = patched_request
    _PROXY_RETRY_INSTALLED = True

def _mask_proxy_url(proxy_url: str) -> str:
    """
    脱敏代理 URL 中的认证凭据，防止账号密码以明文形式输出到日志
    """
    if not proxy_url:
        return ""
    try:
        parsed = urlsplit(proxy_url)
        if parsed.username is not None or parsed.password is not None:
            host_port = parsed.hostname or ""
            if parsed.port:
                host_port = f"{host_port}:{parsed.port}"
            scheme = f"{parsed.scheme}://" if parsed.scheme else ""
            path = parsed.path or ""
            return f"{scheme}***@{host_port}{path}"
    except Exception:
        pass
    if "@" in proxy_url:
        scheme_sep = proxy_url.find("://")
        at_idx = proxy_url.rfind("@")
        if scheme_sep != -1 and at_idx > scheme_sep:
            return f"{proxy_url[:scheme_sep + 3]}***@{proxy_url[at_idx + 1:]}"
        return f"***@{proxy_url[at_idx + 1:]}"
    return proxy_url

def setup_proxy():
    global PROXY_FALLBACK_NOTICE
    PROXY_FALLBACK_NOTICE = ""
    proxy_url = os.environ.get("PROXY_URL", "").strip()
    proxy_api_url = os.environ.get("PROXY_API_URL", "").strip()
    selected_proxy = None

    if proxy_api_url:
        try:
            print(f"[PROXY] Fetching dynamic proxy from API: {_mask_proxy_url(proxy_api_url)}")
            resp = requests.get(proxy_api_url, timeout=10)
            text = resp.text.strip()
            if text:
                if text.startswith("{"):
                    try:
                        data = json.loads(text)
                        ip = data.get("ip") or (data.get("data") and data["data"][0].get("ip"))
                        port = data.get("port") or (data.get("data") and data["data"][0].get("port"))
                        if ip and port:
                            selected_proxy = f"http://{ip}:{port}"
                    except Exception:
                        pass
                else:
                    selected_proxy = text if text.startswith("http") else f"http://{text}"
                if selected_proxy:
                    print(f"[PROXY] Obtained proxy from API: {_mask_proxy_url(selected_proxy)}")
        except Exception as e:
            print(f"[PROXY] Failed to fetch proxy from API: {e}")

    if not selected_proxy and proxy_url:
        selected_proxy = proxy_url if (proxy_url.startswith("http") or proxy_url.startswith("socks")) else f"http://{proxy_url}"
        print(f"[PROXY] Using static PROXY_URL: {_mask_proxy_url(selected_proxy)}")

    if selected_proxy:
        if not _probe_proxy_health(selected_proxy):
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                os.environ.pop(key, None)
            PROXY_FALLBACK_NOTICE = (
                "\n\n【代理告警：已自动降级直连】\n"
                f"检测到当前代理（{_mask_proxy_url(selected_proxy)}）无法连通工学云 9000 端口，"
                "系统已自动切换为直连兜底模式以确保任务不中断，请检查代理服务或中转服务器状态。"
            )
            print(f"[PROXY_FALLBACK] 代理连通性探测失败，已自动降级为直连模式！", flush=True)
            selected_proxy = None

    if selected_proxy:
        os.environ["HTTP_PROXY"] = selected_proxy
        os.environ["HTTPS_PROXY"] = selected_proxy
        os.environ["http_proxy"] = selected_proxy
        os.environ["https_proxy"] = selected_proxy
        existing_no_proxy = [item.strip() for item in os.environ.get("NO_PROXY", "").split(",") if item.strip()]
        for host in ("api.github.com", "github.com", "localhost", "127.0.0.1"):
            if host not in existing_no_proxy:
                existing_no_proxy.append(host)
        no_proxy_val = ",".join(existing_no_proxy)
        os.environ["NO_PROXY"] = no_proxy_val
        os.environ["no_proxy"] = no_proxy_val
        _install_proxy_retry_patch()
        print(f"[PROXY] Proxy configured successfully: {_mask_proxy_url(selected_proxy)}")
        print(f"[PROXY] NO_PROXY configured: {no_proxy_val}")
    else:
        print("[PROXY] 直连模式（Direct Connection，直连工学云 9000 端口）")
        try:
            from modules.network_patch import apply_network_patch
            apply_network_patch()
        except Exception as e:
            print(f"[NET_PATCH_WARN] 物理网卡补丁载入提示: {e}")

def send_email(subject, content, recipient=None):
    """
    通过 SMTP 发送邮件通知（发件人、收件人与服务器均从环境变量读取，未配置时安全跳过）
    """
    smtp_password = (os.getenv("SMTP_PASSWORD") or "").strip()
    smtp_user = (os.getenv("SMTP_USER") or "").strip()
    smtp_recipient = (recipient or os.getenv("SMTP_RECIPIENT") or smtp_user).strip()
    smtp_server = (os.getenv("SMTP_SERVER") or "smtp.gmail.com").strip()
    smtp_port_raw = (os.getenv("SMTP_PORT") or "").strip()
    try:
        smtp_port = int(smtp_port_raw) if smtp_port_raw else 465
    except ValueError:
        smtp_port = 465
    if not smtp_password or not smtp_user or not smtp_recipient:
        print("[CLOCK_API_RAW] SMTP credentials or recipient not configured. Email notification skipped.")
        return False
    try:
        msg = MIMEText(content, 'plain', 'utf-8')
        msg['From'] = Header(smtp_user, 'utf-8')
        msg['To'] = Header(smtp_recipient, 'utf-8')
        msg['Subject'] = Header(subject, 'utf-8')
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_server, smtp_port)
        else:
            server = smtplib.SMTP(smtp_server, smtp_port)
            server.starttls()
        server.login(smtp_user, smtp_password)
        server.sendmail(smtp_user, [smtp_recipient], msg.as_string())
        server.quit()
        print("[CLOCK_API_RAW] Email notification sent successfully.")
        return True
    except Exception as e:
        print(f"[CLOCK_API_RAW] Email send error: {e}")
        return False

def submit_reports(users):
    """
    智能周报与月报自动管理：
    遍历所有启用用户，自动检查历史周报与月报，无缝延续已有序号，对漏交的周报进行智能补齐提交
    """
    enabled_users = [u for u in (users or []) if u.get("enable", True)]
    if not enabled_users:
        return {"status": "skipped", "message": "No enabled user found"}

    from modules.get_login_token import get_token
    from modules.report_manager import auto_manage_reports
    from modules.checkin_state import TokenExpiredError

    all_results = []
    for idx, user in enumerate(enabled_users):
        label = user.get("remark") or f"User#{idx + 1}"
        try:
            userInfo = get_token(user)
            if userInfo and userInfo.get("token") and userInfo.get("userId"):
                try:
                    res = auto_manage_reports(user, userInfo["token"], userInfo["userId"])
                except TokenExpiredError as tok_err:
                    print(
                        f"[REPORT_SUBMIT] [{label}] 检测到 token 失效 ({tok_err})，正在强制刷新登录凭证并重试周月报管理...",
                        flush=True,
                    )
                    userInfo = get_token(user, force_refresh=True)
                    if userInfo and userInfo.get("token") and userInfo.get("userId"):
                        res = auto_manage_reports(user, userInfo["token"], userInfo["userId"])
                    else:
                        res = {"status": "error", "message": "刷新登录凭证未返回有效 token/userId"}
                all_results.append({"user": label, **res})
            else:
                all_results.append({"user": label, "status": "error", "message": "登录未返回有效 token/userId，跳过周月报提交"})
        except Exception as e:
            print(f"[REPORT_SUBMIT_WARN] [{label}] 自动提交报告流程异常: {e}")
            all_results.append({"user": label, "status": "error", "message": f"自动提交报告异常: {e}"})

    if len(all_results) == 1:
        single = dict(all_results[0])
        single.pop("user", None)
        print(f"[CLOCK_API_RAW] Report submission result: {json.dumps(single, ensure_ascii=False)}")
        return single

    has_error = any(item.get("status") == "error" for item in all_results)
    has_success = any(item.get("status") == "success" for item in all_results)
    overall_status = "partial_success" if (has_error and has_success) else ("error" if has_error else "success")
    summary = {"status": overall_status, "details": all_results}
    print(f"[CLOCK_API_RAW] Report submission result: {json.dumps(summary, ensure_ascii=False)}")
    return summary

def _persist_checkin_state_and_check_skip(users) -> bool:
    """持久化本次打卡完成状态；若是兜底任务且服务端复核今日已全打过卡，返回 True 以便静默跳过后续流程"""
    enabled_users = [u for u in (users or []) if u.get("enable", True)]
    enabled_count = len(enabled_users)
    try:
        from modules.checkin_state import SHANGHAI_TZ, record_checkin_result
        from modules.send_sign_in import global_sign_outcomes
        from datetime import datetime

        outcomes = list(global_sign_outcomes)
        sign_type_env = os.environ.get("SIGN_TYPE", "").strip().upper()
        if outcomes and outcomes[0].get("sign_type") in ("START", "END"):
            sign_type = outcomes[0]["sign_type"]
        elif sign_type_env in ("START", "END"):
            sign_type = sign_type_env
        else:
            sign_type = "START" if datetime.now(SHANGHAI_TZ).hour < 16 else "END"

        all_done = (
            enabled_count > 0
            and len(outcomes) == enabled_count
            and all(o.get("status") in ("success", "already_signed") for o in outcomes)
        )
        all_already_signed = (
            enabled_count > 0
            and len(outcomes) == enabled_count
            and all(o.get("status") == "already_signed" for o in outcomes)
        )
        detail = "; ".join(str(o.get("detail", "")) for o in outcomes if o.get("detail")) or (
            "打卡完成" if all_done else "打卡未全部完成"
        )
        record_checkin_result(
            sign_type=sign_type,
            ok=all_done,
            detail=detail,
            run_id=os.getenv("GITHUB_RUN_ID", ""),
        )
        is_fallback = os.environ.get("IS_FALLBACK_RUN", "").strip().lower() in ("1", "true", "yes")
        return bool(is_fallback and all_already_signed)
    except Exception as e:
        print(f"[CHECKIN_STATE_WARN] 保存打卡状态失败: {e}", flush=True)
        return False


def run_task(mode="auto"):
    """执行一次完整的工学云自动化流程（支持 auto / clock / report）"""
    print(f"[CLOCK_API_RAW] Initializing GongXueYun Auto with mode={mode}")

    # 1. 节假日智能跳过（默认周六打卡，可通过 WORK_ON_SATURDAY 关闭；报告模式不跳过）
    force_checkin = os.environ.get("FORCE_CHECKIN", "").strip().lower() in ["1", "true", "yes"]
    if mode != "report":
        try:
            from modules.holiday_filter import check_workday_status
            should_checkin, holiday_reason = check_workday_status()
            print(f"[HOLIDAY_CHECK] {holiday_reason}", flush=True)
            if not should_checkin and not force_checkin:
                print(f"[HOLIDAY_CHECK] 任务跳过: {holiday_reason}")
                try:
                    from modules.checkin_state import record_holiday_skip
                    record_holiday_skip(
                        reason=holiday_reason,
                        run_id=os.getenv("GITHUB_RUN_ID", ""),
                    )
                except Exception as state_err:
                    print(f"[CHECKIN_STATE_WARN] 写入休息日状态失败: {state_err}", flush=True)
                compat_adapter.notify_all("工学云休息日提醒", f"📅 {holiday_reason}\n今日不执行自动打卡，祝您休息愉快！")
                return {"status": "skipped", "reason": holiday_reason}
        except Exception as e:
            print(f"[HOLIDAY_CHECK_WARN] 节假日检测异常: {e}，默认继续执行打卡")

    # 2. 拟人化随机延迟 (15~150 秒随机抖动，避免秒级固定打卡特征)
    if os.environ.get("GITHUB_ACTIONS") and not force_checkin and mode != "report":
        import random
        delay_sec = random.randint(15, 150)
        print(f"[JITTER] 开启防风控拟人化时间随机抖动，随机延迟 {delay_sec} 秒后开始打卡...", flush=True)
        time.sleep(delay_sec)

    setup_proxy()

    compat_adapter.ensure_user_env()
    users = load_config()
    if isinstance(users, dict):
        users = [users] if users else []
    print(f"[CLOCK_API_RAW] Loaded {len(users)} user configuration(s)")

    if not users:
        print("[CLOCK_API_RAW] No valid user configuration found. Skipping sign-in.")
        return {"status": "skipped", "reason": "No user"}

    clock_res = {}
    report_res = {}

    if mode == "report":
        print("[CLOCK_API_RAW] 当前为周月报专项模式，跳过打卡直接执行周月报自动管理与补齐", flush=True)
        clock_res = {"status": "skipped", "message": "Report mode"}
        report_res = submit_reports(users)
    elif mode == "clock":
        clock_res = send_sign_in_threading(users)
        print(f"[CLOCK_API_RAW] Clock/Sign-in result: {json.dumps(clock_res, ensure_ascii=False)}")
        silent_skip = _persist_checkin_state_and_check_skip(users)
        if silent_skip:
            print("[FALLBACK] 兜底任务经服务端复核今日已打卡，静默结束不再重复通知。", flush=True)
            return {"clock": clock_res, "report": {"status": "skipped", "message": "Fallback already signed"}}
        report_res = {"status": "skipped", "message": "Clock only mode"}
    else:
        clock_res = send_sign_in_threading(users)
        print(f"[CLOCK_API_RAW] Clock/Sign-in result: {json.dumps(clock_res, ensure_ascii=False)}")
        silent_skip = _persist_checkin_state_and_check_skip(users)
        if silent_skip:
            print("[FALLBACK] 兜底任务经服务端复核今日已打卡，静默跳过周月报与重复通知。", flush=True)
            return {"clock": clock_res, "report": {"status": "skipped", "message": "Fallback already signed"}}
        report_res = submit_reports(users)

    auth_notice = ""
    try:
        from modules.save_user_info import latest_auth_info
        if latest_auth_info and latest_auth_info.get("registerUrl"):
            reg_url = latest_auth_info.get("registerUrl")
            out_no = latest_auth_info.get("outRegisterNo")
            auth_notice = (
                f"\n\n【重要：工学云 304 安全风控提示】\n"
                f"平台检测到异地/海外 IP 访问，需在手机支付宝完成一次实名验证：\n"
                f"1. 最新验证单号: {out_no}\n"
                f"2. 支付宝直跳验证链接: {reg_url}\n"
                f"（提示：若后续在 GitHub Secrets 配置国内 PROXY_URL，可避开海外 IP 风控直接打卡成功）"
            )
            print(f"[CLOCK_API_RAW] {auth_notice}")
    except Exception as e:
        print(f"[CLOCK_API_RAW] Error compiling auth notice: {e}")

    notify_content = (
        f"工学云自动化运行结果 ({mode}):\n"
        f"打卡结果: {json.dumps(clock_res, ensure_ascii=False)}\n"
        f"报告结果: {json.dumps(report_res, ensure_ascii=False)}"
        f"{PROXY_FALLBACK_NOTICE}{auth_notice}"
    )
    compat_adapter.notify_all("工学云打卡与周月报通知", notify_content)

    email_subject = "工学云需要安全验证提醒" if auth_notice else "工学云自动打卡与报告结果通知"
    send_email(email_subject, notify_content)

    # 3. 自动清理与归档已超时的历史 Issue，保持仓库看板清爽干净
    try:
        from modules.clean_issues import clean_old_issues
        clean_old_issues(keep_open_max=2)
    except Exception as e:
        print(f"[ISSUE_CLEAN_WARN] 清理历史 Issue 异常: {e}")

    return {"clock": clock_res, "report": report_res}

def main():
    parser = argparse.ArgumentParser(description="GongXueYun Pass Auto Clock & Report")
    parser.add_argument("--mode", type=str, default="auto", help="Execution mode: auto, clock, report")
    args = parser.parse_args()
    run_task(mode=args.mode)

if __name__ == "__main__":
    main()
