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
    遍历所有启用且开启 reportEnabled（默认 true）的用户，自动检查历史周报与月报，
    无缝延续已有序号，对漏交的周报进行智能补齐提交；单账号异常不影响其他账号。
    """
    from modules.checkin_state import (
        TokenExpiredError,
        format_account_label,
        get_account_hash,
        parse_bool_flag,
        redact_sensitive_text,
    )

    enabled_users = [u for u in (users or []) if u.get("enable", True)]
    if not enabled_users:
        return {"status": "skipped", "message": "No enabled user found"}

    from modules.get_login_token import get_token
    from modules.report_manager import auto_manage_reports

    all_results = []
    for idx, user in enumerate(enabled_users):
        phone = str(user.get("phone") or "").strip()
        remark = str(user.get("remark") or user.get("desc") or "").strip() or f"User#{idx + 1}"
        label = user.get("label") or format_account_label(remark, phone)
        acc_hash = str(user.get("account_hash") or "").strip() or get_account_hash(phone)
        sensitive_vals = [user.get("password"), user.get("pushKey")]

        report_enabled = parse_bool_flag(user.get("reportEnabled", True), default=True)
        if report_enabled is False:
            print(f"[REPORT_SUBMIT] {label} 已关闭周月报自动提交 (reportEnabled=false)，跳过", flush=True)
            all_results.append(
                {
                    "user": label,
                    "account_hash": acc_hash,
                    "status": "skipped",
                    "message": "已关闭周月报(reportEnabled=false)",
                }
            )
            continue

        try:
            userInfo = get_token(user)
            if userInfo and userInfo.get("token") and userInfo.get("userId"):
                sensitive_vals.append(userInfo.get("token"))
                try:
                    res = auto_manage_reports(user, userInfo["token"], userInfo["userId"])
                except TokenExpiredError as tok_err:
                    print(
                        f"[REPORT_SUBMIT] {label} 检测到 token 失效 ({tok_err})，正在强制刷新登录凭证并重试周月报管理...",
                        flush=True,
                    )
                    userInfo = get_token(user, force_refresh=True)
                    if userInfo and userInfo.get("token") and userInfo.get("userId"):
                        sensitive_vals.append(userInfo.get("token"))
                        res = auto_manage_reports(user, userInfo["token"], userInfo["userId"])
                    else:
                        res = {"status": "error", "message": "刷新登录凭证未返回有效 token/userId"}
                all_results.append({"user": label, "account_hash": acc_hash, **res})
            else:
                all_results.append(
                    {
                        "user": label,
                        "account_hash": acc_hash,
                        "status": "error",
                        "message": "登录未返回有效 token/userId，跳过周月报提交",
                    }
                )
        except Exception as e:
            safe_err = redact_sensitive_text(str(e), sensitive_vals)
            print(f"[REPORT_SUBMIT_WARN] {label} 自动提交报告流程异常: {safe_err}", flush=True)
            all_results.append(
                {
                    "user": label,
                    "account_hash": acc_hash,
                    "status": "error",
                    "message": f"自动提交报告异常: {safe_err}",
                }
            )

    if len(all_results) == 1:
        single = dict(all_results[0])
        single.pop("account_hash", None)
        print(f"[CLOCK_API_RAW] Report submission result: {redact_sensitive_text(json.dumps(single, ensure_ascii=False))}")
        return single

    has_error = any(item.get("status") == "error" for item in all_results)
    has_partial = any(item.get("status") == "partial_success" for item in all_results)
    has_success = any(item.get("status") == "success" for item in all_results)
    all_skipped = all(item.get("status") == "skipped" for item in all_results)

    if all_skipped:
        overall_status = "skipped"
    elif has_partial or (has_error and has_success):
        overall_status = "partial_success"
    elif has_error:
        overall_status = "error"
    else:
        overall_status = "success"
    summary = {"status": overall_status, "details": all_results}
    print(f"[CLOCK_API_RAW] Report submission result: {redact_sensitive_text(json.dumps(summary, ensure_ascii=False))}")
    return summary


def _resolve_current_sign_type() -> str:
    """解析本次运行的班次（START / END）"""
    from datetime import datetime
    from modules.checkin_state import SHANGHAI_TZ

    sign_type_env = os.environ.get("SIGN_TYPE", "").strip().upper()
    if sign_type_env in ("START", "END"):
        return sign_type_env
    return "START" if datetime.now(SHANGHAI_TZ).hour < 16 else "END"


def _filter_fallback_target_users(enabled_users: list, sign_type: str, force_checkin: bool) -> tuple[list, list]:
    """
    兜底模式只保留尚未成功的账号，已成功账号直接跳过（不重打、不重推、不重跑周月报）。
    返回 (target_users, skipped_completed_users)
    """
    is_fallback = os.environ.get("IS_FALLBACK_RUN", "").strip().lower() in ("1", "true", "yes")
    if not is_fallback or force_checkin or not enabled_users:
        return list(enabled_users), []

    from datetime import datetime
    from modules.checkin_state import (
        SHANGHAI_TZ,
        get_account_hash,
        get_pending_account_hashes,
        load_checkin_state,
    )

    all_hashes = [
        str(u.get("account_hash") or "").strip() or get_account_hash(str(u.get("phone") or "").strip())
        for u in enabled_users
    ]
    today_key = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    state = load_checkin_state()
    state_pending_set = set(get_pending_account_hashes(state, today_key, sign_type, all_hashes))

    pending_env = (os.environ.get("PENDING_ACCOUNTS") or "").strip()
    if pending_env:
        env_pending_set = {h.strip() for h in pending_env.split(",") if h.strip()}
        # 与本地 state 计算的待补集合取交集：本地已成功账号即使误入 PENDING_ACCOUNTS 也坚决跳过
        pending_set = env_pending_set & state_pending_set
    else:
        pending_set = state_pending_set

    target_users = []
    skipped_users = []
    for u, h in zip(enabled_users, all_hashes):
        if h in pending_set:
            target_users.append(u)
        else:
            skipped_users.append(u)
    return target_users, skipped_users


def _persist_checkin_state_and_check_skip(target_users, all_enabled_users=None, invalid_users=None) -> bool:
    """
    按账号哈希持久化 v2 打卡状态；
    非强制运行时，若本次目标账号经服务端复核均已打过卡且无配置坏账号，返回 True 以便静默跳过后续流程。
    """
    target_enabled = [u for u in (target_users or []) if u.get("enable", True)]
    all_enabled = [u for u in (all_enabled_users if all_enabled_users is not None else target_enabled) if u.get("enable", True)]
    target_count = len(target_enabled)
    try:
        from modules.checkin_state import (
            get_account_hash,
            record_batch_checkin_results,
        )
        from modules.send_sign_in import dedupe_outcomes_by_account, global_sign_outcomes

        outcomes = dedupe_outcomes_by_account(list(global_sign_outcomes))
        default_sign_type = _resolve_current_sign_type()

        expected_hashes = [
            str(u.get("account_hash") or "").strip() or get_account_hash(str(u.get("phone") or "").strip())
            for u in all_enabled
            if u.get("account_hash") or u.get("phone")
        ]

        # 按每个 outcome 各自的 sign_type 分组落盘，避免错峰跨 16:00 班次边界时错记到同一班次
        records_by_shift = {}
        for idx, o in enumerate(outcomes):
            acc_hash = str(o.get("account_hash") or "").strip()
            if not acc_hash and idx < len(target_enabled):
                acc_hash = str(target_enabled[idx].get("account_hash") or "").strip() or get_account_hash(
                    str(target_enabled[idx].get("phone") or "").strip()
                )
            if not acc_hash:
                continue
            item_sign_type = str(o.get("sign_type") or "").strip().upper()
            if item_sign_type not in ("START", "END"):
                item_sign_type = default_sign_type
            st = str(o.get("status") or "failed")
            records_by_shift.setdefault(item_sign_type, []).append(
                {
                    "account_hash": acc_hash,
                    "ok": st in ("success", "already_signed"),
                    "status": st,
                    "detail": str(o.get("detail") or ""),
                }
            )

        for shift_type, shift_records in records_by_shift.items():
            record_batch_checkin_results(
                sign_type=shift_type,
                account_records=shift_records,
                run_id=os.getenv("GITHUB_RUN_ID", ""),
                expected_hashes=expected_hashes if (len(records_by_shift) == 1 and expected_hashes) else None,
            )

        all_already_signed = (
            target_count > 0
            and len(outcomes) == target_count
            and all(o.get("status") == "already_signed" for o in outcomes)
        )
        force_checkin = os.environ.get("FORCE_CHECKIN", "").strip().lower() in ("1", "true", "yes")
        return bool(not force_checkin and not invalid_users and all_already_signed)
    except Exception as e:
        print(f"[CHECKIN_STATE_WARN] 保存打卡状态失败: {e}", flush=True)
        return False


def format_summary_text(
    mode: str,
    outcomes: list,
    report_res: dict,
    invalid_users: list = None,
    warnings: list = None,
    skipped_completed_count: int = 0,
    auth_infos: list = None,
    proxy_notice: str = "",
) -> tuple[str, str]:
    """
    构造面向邮件与 Server酱的逐账号可读汇总文本（不再 dump 原始 JSON），
    返回 (overall_tag, body_text)。
    """
    from modules.checkin_state import redact_sensitive_text
    from modules.send_sign_in import dedupe_outcomes_by_account

    outcomes = dedupe_outcomes_by_account(list(outcomes or []))
    invalid_users = list(invalid_users or [])
    warnings = list(warnings or [])
    auth_infos = list(auth_infos or [])

    clock_ok = sum(1 for o in outcomes if o.get("status") in ("success", "already_signed"))
    clock_fail = sum(1 for o in outcomes if o.get("status") not in ("success", "already_signed"))
    bad_cnt = len(invalid_users)

    report_status = report_res.get("status", "") if isinstance(report_res, dict) else ""
    report_has_err = report_status in ("error", "partial_success")
    report_has_ok = report_status in ("success", "partial_success")

    has_any_fail = clock_fail > 0 or bad_cnt > 0 or report_has_err or bool(auth_infos)
    has_any_ok = clock_ok > 0 or skipped_completed_count > 0 or report_has_ok

    if auth_infos:
        overall_tag = "需安全验证"
    elif has_any_fail and has_any_ok:
        overall_tag = "部分成功"
    elif has_any_fail:
        overall_tag = "存在异常"
    elif has_any_ok:
        overall_tag = "全部成功"
    else:
        overall_tag = "已跳过"

    lines = [f"工学云自动化运行汇总（模式: {mode} | 状态: {overall_tag}）"]

    if mode != "report":
        lines.append("\n【打卡明细】")
        if skipped_completed_count > 0:
            lines.append(f"- ⏭️ 已跳过今日此前已成功的账号: {skipped_completed_count} 个")
        if outcomes:
            for o in outcomes:
                label = o.get("label") or f"[{o.get('remark', 'Default')}/***]"
                st = o.get("status", "failed")
                detail = str(o.get("detail") or "").strip()
                if st == "success":
                    lines.append(f"- ✅ {label} 成功（{detail or '打卡成功'}）")
                elif st == "already_signed":
                    lines.append(f"- ⏭️ {label} 今日已打卡（跳过）")
                elif st == "auth_required":
                    lines.append(f"- ⚠️ {label} 需支付宝实名核验（{detail}）")
                else:
                    lines.append(f"- ❌ {label} 失败（{detail or '未知错误'}）")
        elif skipped_completed_count == 0:
            lines.append("- 无本次执行打卡记录")

    if invalid_users:
        lines.append("\n【配置异常账号（已跳过）】")
        for bad in invalid_users:
            lines.append(f"- ❌ {bad.get('label', '[账号/***]')}: {bad.get('reason', '配置校验失败')}")

    if warnings:
        lines.append("\n【配置警告】")
        for warn in warnings:
            lines.append(f"- ⚠️ {redact_sensitive_text(str(warn))}")

    if mode != "clock" and isinstance(report_res, dict):
        lines.append("\n【周月报明细】")
        details = report_res.get("details")
        if isinstance(details, list) and details:
            for item in details:
                u_label = item.get("user", "[账号/***]")
                st = item.get("status", "unknown")
                msg = str(item.get("message") or "").strip()
                icon = "✅" if st == "success" else ("⏭️" if st == "skipped" else ("⚠️" if st == "partial_success" else "❌"))
                lines.append(f"- {icon} {u_label} [{st}] {msg}")
        else:
            u_label = str(report_res.get("user") or "").strip()
            st = report_res.get("status", "skipped")
            msg = str(report_res.get("message") or "").strip()
            icon = "✅" if st == "success" else ("⏭️" if st == "skipped" else ("⚠️" if st == "partial_success" else "❌"))
            prefix = f"{u_label} " if u_label else ""
            lines.append(f"- {icon} {prefix}[{st}] {msg}")

    if auth_infos:
        lines.append("\n【重要：工学云 304 安全风控提示】")
        for info in auth_infos:
            a_label = info.get("account_label") or "[Default/***]"
            out_no = info.get("outRegisterNo", "")
            reg_url = info.get("registerUrl", "")
            lines.append(f"- 触发账号: {a_label}")
            lines.append(f"  验证单号: {out_no}")
            lines.append(f"  支付宝直跳链接: {reg_url}")

    body = "\n".join(lines)
    if proxy_notice:
        body += proxy_notice
    return overall_tag, redact_sensitive_text(body)


def run_task(mode="auto"):
    """执行一次完整的工学云自动化流程（支持 auto / clock / report，完整支持多账户与单账户向后兼容）"""
    from modules.checkin_state import is_within_schedule_window, redact_sensitive_text, resolve_schedule_sign_type
    from modules.save_user_info import clear_all_auth_infos, get_all_auth_infos

    print(f"[CLOCK_API_RAW] Initializing GongXueYun Auto with mode={mode}")

    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    scheduled_sign_type = resolve_schedule_sign_type(os.environ.get("GITHUB_EVENT_SCHEDULE", ""), event_name)
    if event_name == "schedule" and not scheduled_sign_type:
        print("[SCHEDULE_UNKNOWN_GUARD] 未识别的 schedule 表达式，跳过", flush=True)
        return {"status": "skipped", "reason": "Unknown schedule"}

    # 0. 全模式入口清理 304 内存残留，防止 report 模式或同进程复用串入上轮验证链接
    clear_all_auth_infos()

    # 1. 配置加载与校验前置到节假日判断与 jitter 延迟之前：即使在节假日遇到坏 USERS_JSON 也要当天告警
    try:
        users = compat_adapter.ensure_user_env()
        invalid_users = compat_adapter.get_last_invalid_users()
        config_warnings = compat_adapter.get_last_warnings()
    except compat_adapter.ConfigError as cfg_err:
        err_msg = redact_sensitive_text(str(cfg_err))
        print(f"[CONFIG_ERROR] {err_msg}", flush=True)
        compat_adapter.notify_all("工学云配置错误告警", f"❌ 账号配置加载或校验失败：\n{err_msg}")
        send_email("工学云配置错误告警", f"❌ 账号配置加载或校验失败：\n{err_msg}")
        raise

    print(
        f"[CLOCK_API_RAW] Loaded {len(users)} valid enabled user configuration(s)"
        + (f" ({len(invalid_users)} invalid skipped)" if invalid_users else "")
    )

    if not users and not invalid_users:
        print("[CLOCK_API_RAW] No valid user configuration found. Skipping sign-in.")
        return {"status": "skipped", "reason": "No user"}

    # 2. 节假日与周日智能跳过（调休补班日正常打；默认周六打卡，可通过 WORK_ON_SATURDAY 关闭；报告模式不跳过）
    force_checkin = os.environ.get("FORCE_CHECKIN", "").strip().lower() in ["1", "true", "yes"]
    if mode != "report":
        try:
            from modules.holiday_filter import check_workday_status
            should_checkin, holiday_reason = check_workday_status()
            print(f"[HOLIDAY_CHECK] {holiday_reason}", flush=True)
            if not should_checkin and not force_checkin:
                # 静默跳过：不打卡、不推送 PushPlus / 邮件通知，仅记录日志与本地休息日状态
                print(f"[SKIP] {holiday_reason}", flush=True)
                try:
                    from modules.checkin_state import record_holiday_skip
                    record_holiday_skip(
                        reason=holiday_reason,
                        run_id=os.getenv("GITHUB_RUN_ID", ""),
                    )
                except Exception as state_err:
                    print(f"[CHECKIN_STATE_WARN] 写入休息日状态失败: {state_err}", flush=True)
                return {"status": "skipped", "reason": holiday_reason}
            if not should_checkin and force_checkin:
                print(f"[HOLIDAY_CHECK] FORCE_CHECKIN=true 绕过休息日跳过: {holiday_reason}", flush=True)
        except Exception as e:
            # Fail-open：节假日检测异常时默认继续执行打卡（宁可打不可漏打）
            print(f"[HOLIDAY_CHECK_WARN] 节假日检测异常: {e}，fail-open 默认继续执行打卡", flush=True)

    # 3. 拟人化随机延迟 (5~30 秒随机抖动，避免秒级固定打卡特征)
    if os.environ.get("GITHUB_ACTIONS") and not force_checkin and mode != "report":
        import random
        delay_sec = random.randint(5, 30)
        print(f"[JITTER] 开启防风控拟人化时间随机抖动，随机延迟 {delay_sec} 秒后开始打卡...", flush=True)
        time.sleep(delay_sec)

    setup_proxy()

    enabled_users = [u for u in users if u.get("enable", True)]
    current_sign_type = scheduled_sign_type or _resolve_current_sign_type()
    if mode != "report" and (
        scheduled_sign_type
        or (event_name == "workflow_dispatch" and (current_sign_type == "START" or not force_checkin))
    ):
        in_window, reason = is_within_schedule_window(current_sign_type)
        if not in_window:
            print(f"[WINDOW_GUARD] {reason}，跳过打卡", flush=True)
            return {"status": "skipped", "reason": reason}

    clock_res = []
    report_res = {}
    skipped_completed_users = []
    outcomes_snapshot = []

    if mode == "report":
        print("[CLOCK_API_RAW] 当前为周月报专项模式，跳过打卡直接执行周月报自动管理与补齐", flush=True)
        clock_res = {"status": "skipped", "message": "Report mode"}
        report_res = submit_reports(enabled_users)
    else:
        target_users, skipped_completed_users = _filter_fallback_target_users(
            enabled_users,
            sign_type=current_sign_type,
            force_checkin=force_checkin,
        )
        if skipped_completed_users:
            print(
                f"[FALLBACK] 已跳过今日 {current_sign_type} 已成功的 {len(skipped_completed_users)} 个账号，"
                f"仅对剩余 {len(target_users)} 个未成功账号执行补打",
                flush=True,
            )

        if not target_users and not invalid_users:
            print("[FALLBACK] 所有启用账号今日均已成功完成打卡，静默跳过后续流程。", flush=True)
            return {"clock": [], "report": {"status": "skipped", "message": "All accounts already completed"}}

        clock_res = send_sign_in_threading(
            target_users,
            invalid_users=invalid_users,
            total_accounts=len(enabled_users),
        )

        from modules.send_sign_in import dedupe_outcomes_by_account, global_sign_outcomes
        outcomes_snapshot = dedupe_outcomes_by_account(list(global_sign_outcomes))
        print(f"[CLOCK_API_RAW] Clock/Sign-in result: {redact_sensitive_text(json.dumps(clock_res, ensure_ascii=False))}")

        silent_skip = _persist_checkin_state_and_check_skip(
            target_users,
            all_enabled_users=enabled_users,
            invalid_users=invalid_users,
        )
        if silent_skip:
            msg_skip = (
                "[SILENT_SKIP] 经服务端复核全部账号今日均已打卡，静默结束不再重复通知。"
                if mode == "clock"
                else "[SILENT_SKIP] 经服务端复核全部账号今日均已打卡，静默跳过周月报与重复通知。"
            )
            print(msg_skip, flush=True)
            return {"clock": clock_res, "report": {"status": "skipped", "message": "Already signed"}}

        if mode == "clock":
            report_res = {"status": "skipped", "message": "Clock only mode"}
        else:
            # 兜底模式只对本次待补账号执行周月报，已成功跳过账号绝不重复执行周月报
            report_res = submit_reports(target_users)

    auth_infos = []
    try:
        auth_infos = get_all_auth_infos()
    except Exception as e:
        print(f"[CLOCK_API_RAW] Error compiling auth notice: {e}")

    overall_tag, notify_content = format_summary_text(
        mode=mode,
        outcomes=outcomes_snapshot,
        report_res=report_res,
        invalid_users=invalid_users,
        warnings=config_warnings,
        skipped_completed_count=len(skipped_completed_users),
        auth_infos=auth_infos,
        proxy_notice=PROXY_FALLBACK_NOTICE,
    )
    if auth_infos:
        print(f"[CLOCK_API_RAW] 存在 {len(auth_infos)} 个账号待完成 304 安全验证", flush=True)

    compat_adapter.notify_all(f"工学云打卡与周月报通知（{overall_tag}）", notify_content)

    email_subject = (
        f"工学云需要安全验证提醒（{len(auth_infos)}个账号）"
        if auth_infos
        else f"工学云自动打卡与报告结果通知（{overall_tag}）"
    )
    send_email(email_subject, notify_content)

    # 4. 自动清理与归档已超时的历史 Issue，保持仓库看板清爽干净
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
