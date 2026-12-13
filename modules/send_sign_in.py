import os, random, threading
from modules.get_plan_id import get_plan_id
from modules.get_login_token import get_token
from modules.crypto_aes import create_sign
from modules.check_sign_in import check_sign, CheckSignQueryError
from modules.checkin_state import (
    TokenExpiredError,
    SHANGHAI_TZ,
    format_account_label,
    get_account_hash,
    is_account_checked_in,
    load_checkin_state,
    normalize_phone,
    redact_sensitive_text,
)
from modules.save_user_info import save_user_info
from datetime import datetime, timezone, timedelta
from modules.load_config import dprint


# 操作地时区设置
shanghai_tz = timezone(timedelta(hours=8))
# 兼容外部模块导入（函数内部仍动态获取当前时间）
gmt_time = datetime.now(shanghai_tz)
# 中文映射字典, 用于控制台输出
sign_type_mapping = {"START": "上班", "END": "下班"}
# 收集所有线程签到结果（已脱敏，不含明文手机号）
global_sign_results = []
# 收集结构化签到状态（含 account_hash、脱敏 label 与内存 push_key，供状态持久化、兜底门禁与精准分组推送）
global_sign_outcomes = []
_RESULT_LOCK = threading.Lock()
# 覆盖打卡，设置为True会导致每次运行都不检查签到历史从而重复签到，用于测试环境调试
RepeatCheckIn = False


def has_outcome_for_account(account_hash: str) -> bool:
    """线程安全检查指定账号哈希在本轮是否已记录过 outcome，避免同一账号被重复记账"""
    key = str(account_hash or "").strip()
    if not key:
        return False
    with _RESULT_LOCK:
        return any(str(item.get("account_hash") or "").strip() == key for item in global_sign_outcomes)


def dedupe_outcomes_by_account(outcomes: list) -> list:
    """
    按 account_hash 去重防御：若同一账号意外存在多条 outcome，保留最先记录的权威结果
    （若后续存在成功态且前一条为失败态则升级，若前一条已成功/已打卡则绝不被后续失败覆盖）。
    无 account_hash 的条目原样保留。
    """
    deduped = []
    index_by_hash = {}
    ok_statuses = ("success", "already_signed")
    for item in outcomes or []:
        if not isinstance(item, dict):
            continue
        h = str(item.get("account_hash") or "").strip()
        if not h:
            deduped.append(item)
            continue
        if h not in index_by_hash:
            index_by_hash[h] = len(deduped)
            deduped.append(item)
        else:
            prev_idx = index_by_hash[h]
            prev = deduped[prev_idx]
            if prev.get("status") not in ok_statuses and item.get("status") in ok_statuses:
                deduped[prev_idx] = item
    return deduped


def _record_outcome(
    result_text: str,
    sign_type: str,
    status: str,
    detail: str,
    account_hash: str = "",
    label: str = "",
    remark: str = "",
    push_key: str = "",
):
    """线程安全地记录单用户脱敏打卡回执与结构化结果"""
    safe_text = redact_sensitive_text(result_text, [push_key])
    safe_detail = redact_sensitive_text(detail, [push_key])
    with _RESULT_LOCK:
        global_sign_results.append(safe_text)
        global_sign_outcomes.append(
            {
                "account_hash": account_hash,
                "label": label,
                "remark": remark,
                "push_key": push_key,
                "sign_type": sign_type,
                "status": status,
                "detail": safe_detail,
                "result_text": safe_text,
            }
        )


# 处理单个用户的签到流程, 包括获取登录令牌、签到计划 ID、检查是否已签到以及执行签到操作。
def send_sign_in(user_info, timeout=10):
    user_info = dict(user_info or {})
    now = datetime.now(shanghai_tz)
    # 以16时为分界线, 判断打卡是上班还是下班 (适配下午17:30的下班打卡)
    is_start = now.hour < 16
    sign_type_env = os.environ.get("SIGN_TYPE", "").strip().upper()
    inferred_sign_type = sign_type_env if sign_type_env in ["START", "END"] else ("START" if is_start else "END")

    phone = normalize_phone(user_info.get("phone"))
    user_info["phone"] = phone
    remark = str(user_info.get("remark") or user_info.get("desc") or "").strip() or "Default"
    acc_hash = str(user_info.get("account_hash") or "").strip() or get_account_hash(phone)
    push_key = str(user_info.get("pushKey") or "").strip()
    total_accounts = int(user_info.get("_total_accounts") or 1)
    user_info["account_hash"] = acc_hash
    user_info_prefix = format_account_label(remark, phone)
    user_info["label"] = user_info_prefix
    sensitive_vals = [user_info.get("password"), push_key]

    try:
        userInfo = get_token(user_info)
    except Exception as login_err:
        safe_err = redact_sensitive_text(str(login_err), sensitive_vals)
        _record_outcome(
            f"{user_info_prefix}打卡失败, 错误原因: {safe_err}\n",
            inferred_sign_type,
            "failed",
            f"登录异常: {safe_err}",
            account_hash=acc_hash,
            label=user_info_prefix,
            remark=remark,
            push_key=push_key,
        )
        return

    if not userInfo or not isinstance(userInfo, dict) or not userInfo.get("token") or not userInfo.get("userId"):
        err_msg = userInfo.get("msg", "登录未返回有效凭证") if isinstance(userInfo, dict) else "登录返回空结果"
        safe_err = redact_sensitive_text(str(err_msg), sensitive_vals)
        _record_outcome(
            f"{user_info_prefix}打卡失败, 错误原因: {safe_err}\n",
            inferred_sign_type,
            "failed",
            f"登录失败: {safe_err}",
            account_hash=acc_hash,
            label=user_info_prefix,
            remark=remark,
            push_key=push_key,
        )
        return

    # 智能拟人化 GPS 经纬度微小漂移 (约 20~60 米范围内随机自然浮动，模拟真实定位误差与不同站位)
    if user_info.get("randomLocation", True):
        try:
            base_lat = float(user_info.get("latitude", 0))
            base_lng = float(user_info.get("longitude", 0))
            if base_lat != 0 and base_lng != 0:
                # 0.0001 纬度约等于 11 米；0.0001 经度约等于 9 米
                delta_lat = random.uniform(-0.00035, 0.00035)
                delta_lng = random.uniform(-0.00035, 0.00035)
                user_info["latitude"] = f"{base_lat + delta_lat:.6f}"
                user_info["longitude"] = f"{base_lng + delta_lng:.6f}"
                dprint(f"{user_info_prefix} GPS拟真坐标微调完成\n")
        except Exception as e:
            dprint(f"{user_info_prefix} GPS拟真浮动计算异常: {e}\n")

    userId = userInfo["userId"]
    token = userInfo["token"]
    sensitive_vals.append(token)
    sign_info = create_sign(str(userId) + "student")
    signType = inferred_sign_type

    def _query_plan_and_signed():
        pid = get_plan_id(user_info, token, sign_info)
        try:
            signed = check_sign(token, signType, userId=userId, sign_info=sign_info, plan_id=pid)
        except CheckSignQueryError as q_err:
            today_key = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
            state_data = load_checkin_state()
            local_ok = is_account_checked_in(
                state_data,
                today_key,
                signType,
                acc_hash,
                total_accounts=total_accounts,
                is_hash=True,
            )
            is_fallback = os.environ.get("IS_FALLBACK_RUN", "").strip().lower() in ("1", "true", "yes")
            if local_ok:
                print(
                    f"{user_info_prefix} [CHECK_SIGN_GUARD] 查询接口异常({q_err})，但本地状态显示今日 {signType} 已成功，保守跳过防重复！",
                    flush=True,
                )
                signed = True
            elif is_fallback:
                print(
                    f"{user_info_prefix} [CHECK_SIGN_GUARD] 兜底任务查询接口异常({q_err})，保守跳过避免盲打触发风控！",
                    flush=True,
                )
                raise
            else:
                print(
                    f"{user_info_prefix} [CHECK_SIGN_WARN] 查询接口异常({q_err})且本地无成功记录，谨慎继续执行首次打卡",
                    flush=True,
                )
                signed = False
        return pid, signed

    try:
        planId, already_signed = _query_plan_and_signed()
    except CheckSignQueryError as q_err:
        safe_err = redact_sensitive_text(str(q_err), sensitive_vals)
        _record_outcome(
            f"{user_info_prefix}兜底打卡前置查询异常，保守跳过: {safe_err}\n",
            signType,
            "failed",
            "兜底前置查询异常保守跳过",
            account_hash=acc_hash,
            label=user_info_prefix,
            remark=remark,
            push_key=push_key,
        )
        return
    except Exception as auth_err:
        err_str = str(auth_err)
        if isinstance(auth_err, TokenExpiredError) or "token失效" in err_str or "401" in err_str:
            print(f"{user_info_prefix} [SESSION] 查询计划或打卡记录时 token 失效，自动刷新凭证后重试...", flush=True)
            try:
                refreshed = get_token(user_info, force_refresh=True)
                if not refreshed or not isinstance(refreshed, dict) or not refreshed.get("token") or not refreshed.get("userId"):
                    raise RuntimeError("Token失效后强制刷新登录失败") from auth_err
                userId = refreshed["userId"]
                token = refreshed["token"]
                sensitive_vals.append(token)
                sign_info = create_sign(str(userId) + "student")
                planId, already_signed = _query_plan_and_signed()
            except Exception as retry_err:
                safe_err = redact_sensitive_text(str(retry_err), sensitive_vals)
                _record_outcome(
                    f"{user_info_prefix}打卡失败, 错误原因: {safe_err}\n",
                    signType,
                    "failed",
                    f"刷新凭证或查询异常: {safe_err}",
                    account_hash=acc_hash,
                    label=user_info_prefix,
                    remark=remark,
                    push_key=push_key,
                )
                return
        else:
            safe_err = redact_sensitive_text(err_str, sensitive_vals)
            _record_outcome(
                f"{user_info_prefix}打卡失败, 错误原因: {safe_err}\n",
                signType,
                "failed",
                f"前置查询失败: {safe_err}",
                account_hash=acc_hash,
                label=user_info_prefix,
                remark=remark,
                push_key=push_key,
            )
            return

    # 检查是否已经打过卡，避免重复打卡
    force_checkin = os.environ.get("FORCE_CHECKIN", "").strip().lower() in ["1", "true", "yes"]
    if already_signed and not RepeatCheckIn and not force_checkin:
        msg_skipped = f"{user_info_prefix}今日已打过{sign_type_mapping[signType]}卡，无需重复打卡（任务正常跳过）。\n"
        print(f"{user_info_prefix} 已打过{sign_type_mapping[signType]}卡, 任务跳过。\n")
        _record_outcome(
            msg_skipped,
            signType,
            "already_signed",
            "服务端确认今日已打卡",
            account_hash=acc_hash,
            label=user_info_prefix,
            remark=remark,
            push_key=push_key,
        )
        return
    print(f"{user_info_prefix} 准备{sign_type_mapping[signType]}打卡\n")

    def _verify_clock_saved():
        try:
            return check_sign(token, signType, userId=userId, sign_info=sign_info, plan_id=planId)
        except TokenExpiredError:
            ref = get_token(user_info, force_refresh=True)
            if isinstance(ref, dict) and ref.get("token") and ref.get("userId"):
                return check_sign(
                    ref["token"],
                    signType,
                    userId=ref["userId"],
                    sign_info=create_sign(str(ref["userId"]) + "student"),
                    plan_id=planId,
                )
            raise

    def _refresh_auth_for_clock():
        return get_token(user_info, force_refresh=True)

    # 发送请求
    try:
        signResp, msg, full_response = save_user_info(
            user_info,
            userId,
            token,
            planId,
            user_info["province"],
            user_info["address"],
            signType=signType,
            latitude=user_info["latitude"],
            longitude=user_info["longitude"],
            verify_exists_fn=_verify_clock_saved,
            refresh_auth_fn=_refresh_auth_for_clock,
        )
        dprint(f"{user_info_prefix}打卡响应状态: {signResp.status_code}, 响应内容: {redact_sensitive_text(str(msg), sensitive_vals)}\n")
    except Exception as e:
        safe_err = redact_sensitive_text(str(e), sensitive_vals)
        error_message = f"{user_info_prefix}打卡失败, 错误原因: {safe_err}\n"
        dprint(error_message)
        _record_outcome(
            error_message,
            signType,
            "failed",
            f"打卡请求异常: {safe_err}",
            account_hash=acc_hash,
            label=user_info_prefix,
            remark=remark,
            push_key=push_key,
        )
        return

    # 构建推送消息
    pushSignType = "上班" if signType == "START" else "下班"
    status_detail = ""
    outcome_status = "failed"
    try:
        resp_dict = full_response.json()
        code = resp_dict.get("code")
        msg_str = str(resp_dict.get("msg", ""))
        if code == 200 and msg_str != "304":
            status_detail = "成功！"
            outcome_status = "success"
        elif msg_str == "304" or "304" in msg_str:
            status_detail = "需支付宝实名安全验证(已生成验证链接)"
            outcome_status = "auth_required"
        else:
            status_detail = f"失败({msg_str})"
    except Exception:
        if signResp.status_code == 200:
            status_detail = "成功！"
            outcome_status = "success"
        else:
            status_detail = f"失败({signResp.status_code})"

    is_fb = os.environ.get("IS_FALLBACK_RUN", "").strip().lower() in ("1", "true", "yes")
    signStatus = "补签" if (is_fb or now.hour in (11, 18, 19)) else "打卡"
    _record_outcome(
        f"{user_info_prefix}工学云{pushSignType}{signStatus}{status_detail}\n",
        signType,
        outcome_status,
        f"工学云{pushSignType}{signStatus}{status_detail}",
        account_hash=acc_hash,
        label=user_info_prefix,
        remark=remark,
        push_key=push_key,
    )
