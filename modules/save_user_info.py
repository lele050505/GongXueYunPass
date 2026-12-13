import json, time, requests, os, threading, urllib3, urllib.parse, urllib.request
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from modules.map_headers import header_user_agent
from modules.crypto_aes import aes_encrypt, create_sign
from modules.checkin_state import (
    format_account_label,
    get_account_hash,
    is_token_expired_response,
    redact_sensitive_text,
)

# 全局收集 304 安全验证详情：按账号隔离避免多账号并发相互覆盖（保留 latest_auth_info 兼容旧引用）
_AUTH_INFO_LOCK = threading.Lock()
latest_auth_info_by_account = {}
latest_auth_info = {}
# 续期后旧单号宽限并行轮询时长（秒），避免用户在临近续期边界刷完旧链接却被丢弃
GRACE_WINDOW_SECONDS = 60
# 触发「验证环境异常」立即换单的最小冷却间隔（秒）与最大换单次数，防止极端场景刷屏
ENV_REFRESH_COOLDOWN_SECONDS = 20
MAX_ENV_ERROR_REFRESHES = 6


def _resolve_account_key(user=None, user_id="") -> str:
    """生成稳定的脱敏账号标识键，用于隔离多账号 304 状态与单号文件"""
    if isinstance(user, dict):
        acc_hash = str(user.get("account_hash") or "").strip()
        if acc_hash:
            return acc_hash
        phone = str(user.get("phone") or "").strip()
        if phone:
            return get_account_hash(phone)
    uid = str(user_id or "").strip()
    if uid:
        return get_account_hash(f"uid:{uid}")
    return "default"


def _resolve_account_label(user=None) -> str:
    """生成脱敏后的账号展示标签，用于 304 通知与日志归属"""
    if isinstance(user, dict):
        if user.get("label"):
            return str(user["label"])
        phone = str(user.get("phone") or "").strip()
        remark = str(user.get("remark") or user.get("desc") or "").strip()
        if phone or remark:
            return format_account_label(remark or "Default", phone)
    return "[Default/***]"


def set_account_auth_info(account_key: str, info: dict):
    """线程安全地按账号记录 304 核验详情，绝不覆盖其他账号"""
    global latest_auth_info
    key = str(account_key or "default")
    snapshot = dict(info or {})
    snapshot["account_hash"] = key
    with _AUTH_INFO_LOCK:
        latest_auth_info_by_account[key] = snapshot
        latest_auth_info = dict(snapshot)


def clear_account_auth_info(account_key: str):
    """线程安全地清理指定账号的 304 核验详情"""
    global latest_auth_info
    key = str(account_key or "default")
    with _AUTH_INFO_LOCK:
        latest_auth_info_by_account.pop(key, None)
        if latest_auth_info_by_account:
            latest_auth_info = dict(next(reversed(latest_auth_info_by_account.values())))
        else:
            latest_auth_info = {}


def get_all_auth_infos() -> list:
    """线程安全地返回当前所有待人工核验的账号 304 信息列表"""
    with _AUTH_INFO_LOCK:
        return [dict(v) for v in latest_auth_info_by_account.values() if v.get("registerUrl")]


def clear_all_auth_infos():
    """任务开始前重置所有账号的 304 核验缓存"""
    global latest_auth_info
    with _AUTH_INFO_LOCK:
        latest_auth_info_by_account.clear()
        latest_auth_info = {}


class _VerifiedSuccessResponse:
    """当打卡写请求超时但经服务端复核确认已入库时返回的轻量成功响应"""

    def __init__(self):
        self.status_code = 200
        self.text = '{"code":200,"msg":"success","data":{"verified":true}}'

    def json(self):
        return {"code": 200, "msg": "success", "data": {"verified": True}}


def _parse_json_dict(text: str):
    """安全解析 JSON 对象；非字典或解析失败返回 None"""
    if not text or not isinstance(text, str):
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def is_304_risk_response(resp_text: str) -> bool:
    """结构化判断打卡接口是否触发 304 安全/人脸核验，免疫 UUID 含 304 的误报"""
    parsed = _parse_json_dict(resp_text)
    if parsed is not None:
        code = parsed.get("code")
        msg = str(parsed.get("msg") or "").strip()
        return (
            code == 304
            or msg == "304"
            or "验证已过期" in msg
            or "人脸核验失败" in msg
            or "安全验证" in msg
        )
    text_str = str(resp_text or "")
    return "验证已过期" in text_str or "人脸核验失败" in text_str


def is_clock_save_success(resp_text: str) -> bool:
    """结构化判断打卡接口是否成功入库，免疫 JSON 空格格式差异与 UUID 含 304"""
    parsed = _parse_json_dict(resp_text)
    if parsed is None or is_304_risk_response(resp_text):
        return False
    if parsed.get("code") != 200:
        return False
    msg = str(parsed.get("msg") or "").strip().lower()
    data = parsed.get("data")
    has_record = isinstance(data, dict) and bool(data.get("attendanceId") or data.get("createTime"))
    return msg == "success" or has_record


def is_ticket_expired_response(resp_text: str) -> bool:
    """判断核验轮询响应是否提示验证单号已过期"""
    parsed = _parse_json_dict(resp_text)
    if parsed is not None:
        msg = str(parsed.get("msg") or "")
        return "验证已过期" in msg
    return "验证已过期" in str(resp_text or "")


def is_ticket_invalid_env_response(resp_text: str) -> bool:
    """判断核验轮询响应是否提示当前单号因环境异常/失效而被服务端永久作废"""
    keywords = ("验证环境异常", "请在签到地重新验证", "验证已失效", "单号无效")
    parsed = _parse_json_dict(resp_text)
    if parsed is not None:
        if parsed.get("code") == 200:
            return False
        msg = str(parsed.get("msg") or "")
        return any(kw in msg for kw in keywords)
    text_str = str(resp_text or "")
    return any(kw in text_str for kw in keywords)

def _resolve_out_reg_path(user=None) -> str:
    """按账号隔离 out_register_no 持久化文件，避免多账号并发相互覆写"""
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if isinstance(user, dict) and (user.get("account_hash") or user.get("phone")):
        acc_key = _resolve_account_key(user)
        return os.path.join(base_dir, f"out_register_no_{acc_key}.txt")
    return os.path.join(base_dir, "out_register_no.txt")


def get_saved_out_reg(user=None):
    """
    获取持久化的 outRegisterNo：
    - 优先读取账号自身的 user['outRegisterNo']；
    - 仅在单账户（或未传 user 的旧调用）时允许回退全局 OUT_REGISTER_NO 环境变量，
      多账户（_total_accounts > 1）严禁读取全局单值环境变量防止串单；
    - 其次读取按账号哈希隔离的本地单号文件。
    """
    if isinstance(user, dict) and user.get("outRegisterNo"):
        return str(user["outRegisterNo"]).strip()
    is_multi = isinstance(user, dict) and int(user.get("_total_accounts") or 1) > 1
    if not is_multi:
        env_no = os.getenv("OUT_REGISTER_NO", "").strip()
        if env_no:
            return env_no
    txt_path = _resolve_out_reg_path(user)
    if os.path.exists(txt_path):
        try:
            with open(txt_path, "r", encoding="utf-8") as f:
                c = f.read().strip()
                if c:
                    return c
        except Exception:
            pass
    return ""


def persist_out_reg(out_no, user=None):
    if not out_no:
        return
    txt_path = _resolve_out_reg_path(user)
    try:
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(out_no)
    except Exception:
        pass


def clear_out_reg(user=None):
    """清理已过期或已使用完毕的持久化验证单号，避免下次打卡携带毒丸单号"""
    txt_path = _resolve_out_reg_path(user)
    if os.path.exists(txt_path):
        try:
            os.remove(txt_path)
        except Exception:
            pass


def download_alipay_qr(reg_url, account_key=""):
    try:
        encoded = urllib.parse.quote(reg_url)
        api_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={encoded}"
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        fname = f"alipay_qr_{account_key}.png" if account_key else "alipay_qr.png"
        local_qr = os.path.join(base_dir, fname)
        urllib.request.urlretrieve(api_url, local_qr)
        return local_qr
    except Exception as e:
        print(f"[ALIPAY_QR_ERROR] 下载二维码失败: {e}", flush=True)
        return None

def popup_windows_notice(title, message, timeout_sec=12):
    if os.name != "nt" or os.getenv("GITHUB_ACTIONS"):
        return
    try:
        import subprocess
        ps_cmd = (
            f"$ws = New-Object -ComObject WScript.Shell; "
            f"$null = $ws.Popup('{message}', {timeout_sec}, '{title}', 4160)"
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
            creationflags=0x08000000
        )
    except Exception:
        pass

def dispatch_cloud_notice(
    out_no,
    reg_url,
    sign_type="打卡",
    is_refresh=False,
    refresh_reason="",
    account_label="",
    push_key_override=None,
):
    """
    云端/本地多渠道即时推送实名核验链接（明确标明脱敏账号归属，避免多账号混淆）：
    1. GitHub Issue 自动触发邮件和手机 App 推送 (无需额外密码)
    2. PushPlus 微信公众号推送（优先使用该账号专属 pushKey）
    3. Server酱推送
    """
    issue_id = None
    gh_token = os.getenv("GITHUB_TOKEN")
    gh_repo = os.getenv("GITHUB_REPOSITORY")
    safe_label = redact_sensitive_text(account_label or "").strip()
    label_prefix = f"{safe_label} " if safe_label else ""

    # 1. 尝试通过 GitHub Issue 触发官方邮件推送
    if gh_token and gh_repo:
        try:
            gh_headers = {
                "Authorization": f"token {gh_token}",
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "GongXueYun-Notifier"
            }
            issue_title = f"【工学云{sign_type}】{label_prefix}请在手机上点击链接完成人脸安全验证"
            if is_refresh:
                issue_title = f"【工学云{sign_type}】{label_prefix}验证已自动续期，请用最新链接完成人脸核验"
            reason_md = f"\n> ⚠️ **刷新原因**：{refresh_reason}\n" if refresh_reason else ""
            acct_md = f"- **触发账号**: `{safe_label}`\n" if safe_label else ""
            issue_body = (
                f"## 📱 工学云打卡安全验证提醒\n\n"
                f"GitHub Actions 云端正在执行工学云 **{sign_type}** 任务。\n"
                f"因工学云风控检测到云服务器访问，需进行一次手机实名/人脸核验：\n"
                f"{reason_md}\n"
                f"{acct_md}"
                f"- **最新验证单号**: `{out_no}`\n"
                f"- **👉 支付宝核验直跳链接**:\n```text\n{reg_url}\n```\n\n"
                f"> ⏱️ **云端后台已开启长效自动续期（总计最长等待 30 分钟）**\n"
                f"> 平台官方单号每 5 分钟失效一次，若过期或触发环境异常，云端将**自动刷新单号并更新通知**。\n"
                f"> 请在收到最新链接后尽量在 **30 秒内**完成支付宝刷脸，云端将**自动完成打卡**并关闭本通知！"
            )
            r = requests.post(
                f"https://api.github.com/repos/{gh_repo}/issues",
                headers=gh_headers,
                json={"title": issue_title, "body": issue_body},
                timeout=10
            )
            if r.status_code == 201:
                issue_id = r.json().get("number")
                print(f"[CLOUD_NOTICE] {label_prefix}GitHub Issue #{issue_id} 创建成功，已自动发送邮件/移动端通知！", flush=True)
            else:
                print(f"[CLOUD_NOTICE_WARN] {label_prefix}创建 GitHub Issue 响应码 {r.status_code}", flush=True)
        except Exception as e:
            print(f"[CLOUD_NOTICE_ERROR] {label_prefix}GitHub Issue 创建异常: {redact_sensitive_text(str(e), [gh_token])}", flush=True)

    # 2. 尝试 PushPlus 微信推送：push_key_override=None 时才回退全局默认；显式 "" 表示该账号关闭 PushPlus 推送
    if push_key_override is None:
        push_key = (os.getenv("PUSHPLUS_TOKEN") or os.getenv("SECRET") or "").strip()
    else:
        push_key = str(push_key_override).strip()
    if push_key:
        try:
            pp_url = "https://www.pushplus.plus/send"
            encoded_url = urllib.parse.quote(reg_url)
            alipay_ds_url = f"https://ds.alipay.com/?scheme={encoded_url}"
            pages_base = (os.getenv("PAGES_JUMP_BASE_URL") or "").strip().rstrip("/")
            if not pages_base:
                gh_repo_env = (os.getenv("GITHUB_REPOSITORY") or "").strip()
                if "/" in gh_repo_env:
                    gh_owner, gh_name = gh_repo_env.split("/", 1)
                    pages_base = f"https://{gh_owner}.github.io/{gh_name}/jump.html"
            pages_jump_html = ""
            if pages_base:
                pages_jump_url = f"{pages_base}?url={encoded_url}"
                pages_jump_html = (
                    f"<div style='background:#fffbe6;border:1px solid #ffe58f;border-radius:8px;padding:10px 12px;margin:12px 0;font-size:13px;color:#ad6800;text-align:left;'>"
                    f"  <b>📌 备用跳转（中转页）：</b><br>"
                    f"  <a href='{pages_jump_url}'>👉 点此前往打卡中转页</a><br>"
                    f"  若微信提示被拦截，只需点击右上角 <b>【···】</b> 选择 <b>【在浏览器打开】</b> 即可秒进支付宝！"
                    f"</div>"
                )
            refresh_badge = "（已自动续期最新链接）" if is_refresh else ""
            acct_html = f"<p style='font-size:13px;color:#1677ff;font-weight:600;margin:6px 0;'>触发账号：{safe_label}</p>" if safe_label else ""
            reason_html = ""
            if refresh_reason:
                reason_html = (
                    f"<div style='background:#fff2f0;border:1px solid #ffccc7;border-radius:8px;padding:10px 12px;margin:10px 0;font-size:13px;color:#cf1322;text-align:left;'>"
                    f"  <b>⚠️ 刷新原因：</b>{refresh_reason}"
                    f"</div>"
                )
            content_html = (
                f"<h3>工学云{sign_type}安全核验提醒{refresh_badge}</h3>"
                f"{acct_html}"
                f"{reason_html}"
                f"<p style='color:#666;'>检测到需要支付宝人脸/实名验证，云端后台已开启 <b>自动续期轮询</b>（最长等待 30 分钟，建议收到后 <b>30 秒内</b>完成刷脸）：</p>"
                f"<div style='background:#f0f5ff;border:1px solid #adc6ff;border-radius:10px;padding:14px;margin:12px 0;text-align:center;'>"
                f"  <a href='{alipay_ds_url}' style='display:inline-block;background:#1677ff;color:#ffffff;font-size:16px;font-weight:bold;padding:12px 24px;border-radius:24px;text-decoration:none;'>👉 点击直跳支付宝刷脸</a>"
                f"</div>"
                f"{pages_jump_html}"
                f"<p style='font-size:12px;color:#8c8c8c;'>最新单号: {out_no}<br>如超时或遇环境异常，云端会自动刷新链接。请点击最新一条通知完成刷脸，刷脸后数秒内自动打卡入库。</p>"
            )
            r = requests.post(pp_url, json={
                "token": push_key,
                "title": f"工学云{sign_type}安全验证{label_prefix}{refresh_badge}".strip(),
                "content": content_html,
                "template": "html"
            }, timeout=10)
            print(f"[CLOUD_NOTICE] {label_prefix}PushPlus 微信通知发送结果: status={r.status_code}", flush=True)
        except Exception as e:
            print(f"[CLOUD_NOTICE_WARN] {label_prefix}PushPlus 推送失败: {redact_sensitive_text(str(e), [push_key])}", flush=True)

    # 3. 尝试 Server酱 推送
    send_key = (os.getenv("SENDKEY") or "").strip()
    if send_key and send_key != push_key:
        try:
            s_url = f"https://sctapi.ftqq.com/{send_key}.send"
            acct_line = f"触发账号: {safe_label}\n\n" if safe_label else ""
            requests.post(s_url, data={
                "title": f"工学云{sign_type}需要安全验证 {safe_label}".strip(),
                "desp": f"{acct_line}请点击完成验证: [前往支付宝]({reg_url})\n\n单号: {out_no}"
            }, timeout=10)
            print(f"[CLOUD_NOTICE] {label_prefix}Server酱通知已发送", flush=True)
        except Exception as e:
            print(f"[CLOUD_NOTICE_WARN] {label_prefix}Server酱推送失败: {redact_sensitive_text(str(e), [send_key])}", flush=True)

    return issue_id

# 保存用户的签到信息
def save_user_info(
    user,
    userId,
    token,
    planId,
    province,
    address,
    signType="START",
    device="Android",
    latitude=None,
    longitude=None,
    verify_exists_fn=None,
    refresh_auth_fn=None,
):
    account_key = _resolve_account_key(user, user_id=userId)
    account_label = _resolve_account_label(user)
    if isinstance(user, dict) and "pushKey" in user:
        raw_pk = user.get("pushKey")
        account_push_key = str(raw_pk).strip() if raw_pk is not None else ""
    else:
        account_push_key = None

    url = "https://api.moguding.net:9000/attendence/clock/v6/save"
    text = device + signType + planId + str(userId) + address
    headers = {
        "roleKey": "student",
        "version": "v6.0",
        "user-agent": "Dart/3.7 (dart:io)",
        "appversion": "6.0.0",
        "device": "Android",
        "accept-encoding": "gzip",
        "host": "api.moguding.net:9000",
        "sign": create_sign(text),
        "authorization": token,
        "content-type": "application/json; charset=utf-8"
    }
    session = requests.Session()
    out_reg = get_saved_out_reg(user)
    data = {
        "country": "中国",
        "address": address,
        "province": province,
        "city": user.get("city", ""),
        "area": user.get("area", ""),
        "latitude": latitude,
        "description": user.get("desc", ""),
        "planId": planId,
        "type": signType,
        "device": device,
        "longitude": longitude,
        "state": "NORMAL",
        "attendanceType": "",
        "keys": {},
        "t": aes_encrypt(str(int(time.time() * 1000))),
        "sign": create_sign(text),
        "outRegisterNo": out_reg if out_reg else None
    }

    def _apply_refreshed_auth() -> bool:
        nonlocal userId, token, text
        if refresh_auth_fn is None:
            return False
        try:
            refreshed = refresh_auth_fn()
        except Exception as ref_err:
            print(f"[CLOCK_AUTH_WARN] 刷新登录凭证失败: {ref_err}", flush=True)
            return False
        if not isinstance(refreshed, dict) or not refreshed.get("token") or not refreshed.get("userId"):
            return False
        userId = refreshed["userId"]
        token = refreshed["token"]
        text = device + signType + planId + str(userId) + address
        new_sign = create_sign(text)
        headers["authorization"] = token
        headers["sign"] = new_sign
        data["sign"] = new_sign
        print("[CLOCK_AUTH] 打卡流程中已成功刷新登录凭证", flush=True)
        return True

    def _post_clock_once():
        nonlocal session
        try:
            return session.post(url, headers=headers, json=data, verify=False, timeout=25)
        except Exception as first_err:
            print(f"[CLOCK_SAVE_WARN] 打卡提交遇网络/代理异常 ({first_err})，先复核服务端状态防重复...", flush=True)
            if verify_exists_fn is None:
                raise
            time.sleep(1.5)
            try:
                if verify_exists_fn():
                    print("[CLOCK_SAVE_VERIFIED] 复核确认服务端今日已成功入库，直接跳过重试防重复！", flush=True)
                    return _VerifiedSuccessResponse()
            except Exception as verify_err:
                raise RuntimeError(f"打卡提交异常且无法复核服务端状态，保守中止防重复: {verify_err}") from first_err
            try:
                session.close()
            except Exception:
                pass
            session = requests.Session()
            data["t"] = aes_encrypt(str(int(time.time() * 1000)))
            return session.post(url, headers=headers, json=data, verify=False, timeout=25)

    res = _post_clock_once()
    if is_token_expired_response(_parse_json_dict(res.text)) and _apply_refreshed_auth():
        data["t"] = aes_encrypt(str(int(time.time() * 1000)))
        res = _post_clock_once()

    res_text = res.text
    print(f"[CLOCK_API_FIRST] {account_label} status={res.status_code} body={res.text}", flush=True)
    if is_clock_save_success(res.text):
        clear_out_reg(user=user)
        clear_account_auth_info(account_key)

    if is_304_risk_response(res.text):
        h2 = headers.copy()
        h2["client_id"] = "428a8310cd442757ae699df5d89vmgh"
        alipay_url = url.replace("/attendence/clock/v6/save", "/usercenter/alipay/v1/createAxdjk")

        def fetch_new_alipay_ticket(reset_session: bool = False):
            nonlocal session
            if reset_session:
                # 续期或环境异常换单前主动重置会话，避免复用已过期或受损的短效代理旧连接
                try:
                    session.close()
                except Exception:
                    pass
                session = requests.Session()
            for attempt_idx in range(2):
                try:
                    h2["authorization"] = headers["authorization"]
                    h2["sign"] = headers["sign"]
                    r_create = session.post(alipay_url, headers=h2, json={}, verify=False, timeout=20)
                    j = r_create.json()
                    print(f"[ALIPAY_304_CREATE] {r_create.text}", flush=True)
                    if is_token_expired_response(j) and attempt_idx == 0 and _apply_refreshed_auth():
                        continue
                    if j.get("code") == 200 and isinstance(j.get("data"), dict):
                        data_dict = j["data"]
                        return data_dict.get("outRegisterNo"), data_dict.get("registerUrl")
                    return None, None
                except Exception as ex:
                    print(f"[ALIPAY_304_CREATE_ERROR] {ex}", flush=True)
                    try:
                        session.close()
                    except Exception:
                        pass
                    session = requests.Session()
                    return None, None
            return None, None

        try:
            out_no, reg_url = fetch_new_alipay_ticket()
            if out_no and reg_url:
                display_type = "上班" if signType == "START" else "下班"
                set_account_auth_info(
                    account_key,
                    {
                        "account_label": account_label,
                        "signType": signType,
                        "outRegisterNo": out_no,
                        "registerUrl": reg_url,
                    },
                )
                persist_out_reg(out_no, user=user)
                local_qr = download_alipay_qr(reg_url, account_key=account_key)
                print(f"\n[ALIPAY_AUTH_NOTICE] {account_label} >>> 请在手机支付宝打开以下链接完成实名安全验证 <<<", flush=True)
                print(f"[ALIPAY_AUTH_NOTICE] {account_label} 验证单号: {out_no}", flush=True)
                print(f"[ALIPAY_AUTH_NOTICE] {account_label} 验证链接: {reg_url}\n", flush=True)

                # 1. 本地 Windows 弹窗与展示二维码
                if os.name == "nt" and not os.getenv("GITHUB_ACTIONS"):
                    if local_qr and os.path.exists(local_qr):
                        try:
                            os.startfile(local_qr)
                        except Exception:
                            pass
                    popup_windows_notice(
                        f"工学云打卡 {account_label} - 需支付宝扫码验证",
                        f"检测到账号 {account_label} 当前打卡需要一次支付宝实名验证！\\n\\n已为您自动打开二维码图片，请用【手机支付宝】扫一扫完成验证。\\n验证完成后程序将在数秒内【自动完成打卡】，无需手动操作！",
                        timeout_sec=25
                    )

                # 2. 触发云端通知 (GitHub Issue 邮件 / PushPlus 微信 / Server酱)
                issue_id = dispatch_cloud_notice(
                    out_no,
                    reg_url,
                    sign_type=display_type,
                    is_refresh=False,
                    refresh_reason="",
                    account_label=account_label,
                    push_key_override=account_push_key,
                )
                active_issue_ids = [issue_id] if issue_id else []

                # 3. 统一轮询等待用户在手机端完成验证 (最长等待 30 分钟，遇单号过期/环境异常自动续期，续期后保留旧单号 60 秒宽限期)
                print(f"[ALIPAY_AUTO_POLL] {account_label} 正在等待手机支付宝完成验证 (长效自动续期，最长等待 30 分钟，每 8 秒自动检测一次)...", flush=True)
                verified_success = False
                current_ticket_start = time.time()
                overall_start = time.time()
                grace_out_no = ""
                grace_expire_at = 0.0
                env_refresh_count = 0
                last_poll_body = ""

                def _poll_with_ticket(ticket_no: str):
                    nonlocal session
                    data["outRegisterNo"] = ticket_no
                    data["t"] = aes_encrypt(str(int(time.time() * 1000)))
                    data["sign"] = create_sign(text)
                    return session.post(url, headers=headers, json=data, verify=False, timeout=20)

                attempt = 0
                while time.time() - overall_start < 1800:
                    attempt += 1
                    time.sleep(8)
                    res_poll = None
                    try:
                        res_poll = _poll_with_ticket(out_no)
                    except Exception as poll_err:
                        elapsed_total = int(time.time() - overall_start)
                        print(
                            f"[ALIPAY_AUTO_POLL_WARN #{attempt} / {elapsed_total}s] 轮询网络/代理波动（已重置会话继续等待）: {poll_err}",
                            flush=True,
                        )
                        try:
                            session.close()
                        except Exception:
                            pass
                        session = requests.Session()

                    if res_poll is not None:
                        if is_token_expired_response(_parse_json_dict(res_poll.text)):
                            print("[ALIPAY_AUTO_POLL] 轮询期间检测到 token 失效，正在自动刷新登录凭证...", flush=True)
                            if _apply_refreshed_auth():
                                continue
                        poll_ok = is_clock_save_success(res_poll.text)
                        body_changed = res_poll.text != last_poll_body
                        if attempt % 5 == 0 or poll_ok or body_changed:
                            elapsed_total = int(time.time() - overall_start)
                            print(f"[ALIPAY_AUTO_POLL #{attempt} / {elapsed_total}s] status={res_poll.status_code} body={res_poll.text}", flush=True)
                            last_poll_body = res_poll.text

                        # 成功入库
                        if poll_ok:
                            res = res_poll
                            res_text = res_poll.text
                            clear_account_auth_info(account_key)
                            verified_success = True
                            clear_out_reg(user=user)
                            popup_windows_notice(
                                f"工学云自动打卡成功 {account_label}",
                                f"已检测到账号 {account_label} 支付宝验证通过，工学云打卡已自动完成！\\n响应: {res_text}",
                                timeout_sec=15
                            )
                            break

                    # 宽限期兼容：若刚刚定时续期换过单，60 秒内同步兼容上一个未作废的旧单号，防止用户卡在续期边界白刷脸
                    if grace_out_no:
                        if time.time() >= grace_expire_at:
                            grace_out_no = ""
                        else:
                            try:
                                res_grace = _poll_with_ticket(grace_out_no)
                                if is_clock_save_success(res_grace.text):
                                    elapsed_total = int(time.time() - overall_start)
                                    print(
                                        f"[ALIPAY_AUTO_POLL #{attempt} / {elapsed_total}s] {account_label} 通过宽限期旧单号({grace_out_no})检测到验证通过！body={res_grace.text}",
                                        flush=True,
                                    )
                                    res = res_grace
                                    res_text = res_grace.text
                                    clear_account_auth_info(account_key)
                                    verified_success = True
                                    clear_out_reg(user=user)
                                    popup_windows_notice(
                                        f"工学云自动打卡成功 {account_label}",
                                        f"已检测到账号 {account_label} 支付宝验证通过，工学云打卡已自动完成！\\n响应: {res_text}",
                                        timeout_sec=15
                                    )
                                    break
                                if is_ticket_expired_response(res_grace.text) or is_ticket_invalid_env_response(res_grace.text):
                                    grace_out_no = ""
                            except Exception as grace_err:
                                print(f"[ALIPAY_GRACE_POLL_WARN] 宽限期旧单号轮询波动（已忽略继续）: {grace_err}", flush=True)
                                try:
                                    session.close()
                                except Exception:
                                    pass
                                session = requests.Session()

                    # 检测单号是否已过期、临近过期（满 280 秒），或触发「验证环境异常」已被服务端作废
                    now_ts = time.time()
                    ticket_age = now_ts - current_ticket_start
                    poll_body = res_poll.text if res_poll is not None else ""
                    is_server_expired = is_ticket_expired_response(poll_body)
                    is_env_invalid = is_ticket_invalid_env_response(poll_body)
                    is_expired = is_server_expired or ticket_age >= 280
                    should_env_refresh = (
                        is_env_invalid
                        and ticket_age >= ENV_REFRESH_COOLDOWN_SECONDS
                        and env_refresh_count < MAX_ENV_ERROR_REFRESHES
                    )

                    if (is_expired or should_env_refresh) and (now_ts - overall_start < 1700):
                        old_out_no = out_no
                        refresh_reason = ""
                        if should_env_refresh and not is_expired:
                            env_refresh_count += 1
                            refresh_reason = (
                                "上一验证单号触发「验证环境异常」（多因短效代理 IP 在刷脸期间切换），"
                                "已立即废弃旧单号并申请新链接，请用本条最新链接尽量在 30 秒内完成刷脸。"
                            )
                            print(
                                f"[ALIPAY_AUTO_REFRESH] 检测到单号 {old_out_no} 触发环境异常 (已用时 {int(ticket_age)}s, 第 {env_refresh_count}/{MAX_ENV_ERROR_REFRESHES} 次立即换单)，正在立即申请新单号...",
                                flush=True,
                            )
                        else:
                            print(
                                f"[ALIPAY_AUTO_REFRESH] 检测到单号 {old_out_no} 已过期/临近过期 (已用时 {int(ticket_age)}s)，正在自动申请新单号...",
                                flush=True,
                            )

                        new_out_no, new_reg_url = fetch_new_alipay_ticket(reset_session=True)
                        if new_out_no and new_reg_url:
                            # 仅当旧单号尚未被服务端明确判废/判过期时，将其放入 60 秒宽限期继续兜底轮询
                            if not is_server_expired and not is_env_invalid:
                                grace_out_no = old_out_no
                                grace_expire_at = time.time() + GRACE_WINDOW_SECONDS
                                print(
                                    f"[ALIPAY_AUTO_REFRESH] 已为旧单号 {grace_out_no} 开启 {GRACE_WINDOW_SECONDS}s 宽限期兼容轮询",
                                    flush=True,
                                )
                            else:
                                grace_out_no = ""

                            out_no = new_out_no
                            reg_url = new_reg_url
                            current_ticket_start = time.time()
                            last_poll_body = ""
                            set_account_auth_info(
                                account_key,
                                {
                                    "account_label": account_label,
                                    "signType": signType,
                                    "outRegisterNo": out_no,
                                    "registerUrl": reg_url,
                                },
                            )
                            persist_out_reg(out_no, user=user)
                            print(f"[ALIPAY_AUTO_REFRESH] {account_label} >>> 单号自动续期成功！最新单号: {out_no} <<<", flush=True)
                            print(f"[ALIPAY_AUTO_REFRESH] {account_label} 最新验证链接: {reg_url}", flush=True)

                            # 重新推送最新通知，并自动关闭刚过期的上一条 Issue，避免点错旧链接
                            new_issue_id = dispatch_cloud_notice(
                                out_no,
                                reg_url,
                                sign_type=display_type,
                                is_refresh=True,
                                refresh_reason=refresh_reason,
                                account_label=account_label,
                                push_key_override=account_push_key,
                            )
                            if new_issue_id:
                                gh_token_tmp = os.getenv("GITHUB_TOKEN")
                                gh_repo_tmp = os.getenv("GITHUB_REPOSITORY")
                                if gh_token_tmp and gh_repo_tmp and active_issue_ids:
                                    gh_h = {
                                        "Authorization": f"token {gh_token_tmp}",
                                        "Accept": "application/vnd.github.v3+json",
                                        "User-Agent": "GongXueYun-Notifier"
                                    }
                                    close_reason_txt = (
                                        "触发「验证环境异常」已作废"
                                        if (should_env_refresh and not is_expired)
                                        else "已过期"
                                    )
                                    for old_id in list(active_issue_ids):
                                        try:
                                            requests.post(
                                                f"https://api.github.com/repos/{gh_repo_tmp}/issues/{old_id}/comments",
                                                headers=gh_h,
                                                json={"body": f"🔄 该验证单号{close_reason_txt}，云端已自动生成最新链接，请移步至最新 Issue #{new_issue_id} 完成人脸核验。"},
                                                timeout=8
                                            )
                                            requests.patch(
                                                f"https://api.github.com/repos/{gh_repo_tmp}/issues/{old_id}",
                                                headers=gh_h,
                                                json={"state": "closed"},
                                                timeout=8
                                            )
                                            active_issue_ids.remove(old_id)
                                        except Exception:
                                            pass
                                active_issue_ids.append(new_issue_id)
                        else:
                            print(f"[ALIPAY_AUTO_REFRESH_WARN] 申请新单号失败，将在下个周期重试", flush=True)

                if not verified_success:
                    clear_out_reg(user=user)
                # 4. 若通过 GitHub Issue 发起通知，打卡完成后自动更新并关闭相关的 Issue
                gh_token = os.getenv("GITHUB_TOKEN")
                gh_repo = os.getenv("GITHUB_REPOSITORY")
                if gh_token and gh_repo and active_issue_ids:
                    try:
                        gh_headers = {
                            "Authorization": f"token {gh_token}",
                            "Accept": "application/vnd.github.v3+json",
                            "User-Agent": "GongXueYun-Notifier"
                        }
                        for single_issue_id in active_issue_ids:
                            if verified_success:
                                requests.post(
                                    f"https://api.github.com/repos/{gh_repo}/issues/{single_issue_id}/comments",
                                    headers=gh_headers,
                                    json={"body": f"✅ **工学云{display_type}打卡成功！**\n\n已检测到支付宝实名核验通过，后台已自动完成签到提交。"},
                                    timeout=10
                                )
                                requests.patch(
                                    f"https://api.github.com/repos/{gh_repo}/issues/{single_issue_id}",
                                    headers=gh_headers,
                                    json={"state": "closed"},
                                    timeout=10
                                )
                            else:
                                requests.post(
                                    f"https://api.github.com/repos/{gh_repo}/issues/{single_issue_id}/comments",
                                    headers=gh_headers,
                                    json={"body": f"⚠️ **等待超时（超过30分钟）**\n\n30分钟内未在手机上完成最新支付宝人脸验证，本次打卡任务已结束。"},
                                    timeout=10
                                )
                                requests.patch(
                                    f"https://api.github.com/repos/{gh_repo}/issues/{single_issue_id}",
                                    headers=gh_headers,
                                    json={"state": "closed"},
                                    timeout=10
                                )
                    except Exception as e:
                        print(f"[CLOUD_NOTICE_WARN] 批量更新 GitHub Issue 失败: {e}", flush=True)
        except Exception as e:
            print(f"[ALIPAY_304_CREATE_ERROR] {e}", flush=True)

    return res, res_text, res
