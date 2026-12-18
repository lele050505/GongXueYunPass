import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import threading
from modules.account_config import (
    ConfigError,
    format_account_label,
    get_account_hash,
    load_users_with_validation,
    mask_phone,
    normalize_phone,
    parse_bool_flag,
    redact_sensitive_text,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))
DEFAULT_STATE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "checkin_state.json",
)
FALLBACK_SCHEDULE_MAP = {
    "13 3 * * *": "START",
    "23 10 * * *": "END",
}
SCHEDULE_SIGN_TYPE_MAP = {
    "30 1 * * *": "START",
    "13 3 * * *": "START",
    "17 8 * * *": "END",
    "23 10 * * *": "END",
}
SIGN_TYPE_CN = {
    "START": "上班",
    "END": "下班",
}
# GitHub Actions 合法执行时段窗口（北京时间 (start_h, start_m) ~ (end_h, end_m)），
# 防止免费 cron 队列积压跨日/跨班次乱打或提前打卡（workflow_dispatch 仅 END 的 force_checkin=true 手动测试时豁免）
SCHEDULE_VALID_WINDOWS = {
    "START": ((9, 30), (14, 30)),
    "END": ((16, 0), (23, 30)),
}
STATE_VERSION = 2
RETENTION_DAYS = 7
REPORT_RETENTION_DAYS = 90
_STATE_LOCK = threading.Lock()


class TokenExpiredError(Exception):
    """工学云登录凭证已过期（code=401 或 token失效），需要刷新后重试"""


def is_token_expired_response(res_json) -> bool:
    """判断接口响应 JSON 是否表示登录凭证失效"""
    if not isinstance(res_json, dict):
        return False
    code = res_json.get("code")
    msg = str(res_json.get("msg", ""))
    return code == 401 or "token失效" in msg or "重新登录" in msg


def _now_shanghai(now=None) -> datetime:
    """返回上海时区的当前时间"""
    if now is None:
        return datetime.now(SHANGHAI_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=SHANGHAI_TZ)
    return now.astimezone(SHANGHAI_TZ)


def _resolve_state_file(state_file=None) -> str:
    """解析状态文件路径，支持环境变量覆写"""
    if state_file:
        return state_file
    env_path = os.environ.get("CHECKIN_STATE_FILE", "").strip()
    return env_path if env_path else DEFAULT_STATE_FILE


def _atomic_write_json(path: str, payload: dict):
    """使用同目录临时文件原子替换写入 JSON，避免并发或中途断电损坏状态文件"""
    abs_path = os.path.abspath(path)
    parent_dir = os.path.dirname(abs_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, abs_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def load_checkin_state(state_file=None) -> dict:
    """安全加载打卡与报告状态记录（兼容 v1 与 v2，无任何个人隐私信息）"""
    path = _resolve_state_file(state_file)
    default_state = {"version": STATE_VERSION, "days": {}, "reports": {}}
    if not os.path.exists(path):
        return default_state
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_state
        raw_ver = data.get("version", 1)
        days = data.get("days")
        if not isinstance(days, dict):
            days = {}
        reports = data.get("reports")
        if not isinstance(reports, dict):
            reports = {}
        return {
            "version": STATE_VERSION if raw_ver == STATE_VERSION else 1,
            "days": days,
            "reports": reports,
        }
    except Exception:
        return default_state


def save_checkin_state(state: dict, state_file=None, now=None) -> dict:
    """保存 v2 状态记录并自动清理超过保留天数的历史条目（days 保留 7 天，reports 保留 90 天）"""
    path = _resolve_state_file(state_file)
    current = _now_shanghai(now)
    cutoff_date = (current - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    report_cutoff = (current - timedelta(days=REPORT_RETENTION_DAYS)).strftime("%Y-%m-%d")

    days = state.get("days") if isinstance(state, dict) else {}
    if not isinstance(days, dict):
        days = {}

    cleaned_days = {}
    for date_key, entry in days.items():
        if isinstance(date_key, str) and date_key >= cutoff_date and isinstance(entry, dict):
            cleaned_days[date_key] = entry

    reports = state.get("reports") if isinstance(state, dict) else {}
    if not isinstance(reports, dict):
        reports = {}

    cleaned_reports = {}
    for user_hash, bucket in reports.items():
        if not isinstance(user_hash, str) or not isinstance(bucket, dict):
            continue
        user_cleaned = {}
        for rtype in ("weeks", "months"):
            sub = bucket.get(rtype)
            if not isinstance(sub, dict):
                continue
            kept_sub = {}
            for pkey, rec in sub.items():
                if not isinstance(pkey, str) or not isinstance(rec, dict):
                    continue
                rec_date = str(rec.get("at", ""))[:10]
                if not rec_date or rec_date >= report_cutoff:
                    kept_sub[pkey] = rec
            if kept_sub:
                user_cleaned[rtype] = kept_sub
        if user_cleaned:
            cleaned_reports[user_hash] = user_cleaned

    normalized = {"version": STATE_VERSION, "days": cleaned_days, "reports": cleaned_reports}
    _atomic_write_json(path, normalized)
    return normalized


def _hash_report_user(phone: str) -> str:
    """生成脱敏的用户周月报幂等账本哈希键（先归一化手机号，不含明文手机号）"""
    p_str = normalize_phone(phone)
    return hashlib.sha256(f"gxy_rpt:{p_str}".encode("utf-8")).hexdigest()[:12]


def _normalize_report_bucket(report_type: str) -> str:
    return "months" if str(report_type or "").strip().lower() == "month" else "weeks"


def record_report_submitted(
    phone: str,
    report_type: str,
    period_key: str,
    title: str = "",
    now=None,
    state_file=None,
) -> dict:
    """记录指定账号已提交的周报/月报周期键，用于本地幂等防重"""
    pkey = str(period_key or "").strip()
    current = _now_shanghai(now)
    with _STATE_LOCK:
        state = load_checkin_state(state_file=state_file)
        if not pkey:
            return state

        user_hash = _hash_report_user(phone)
        bucket_name = _normalize_report_bucket(report_type)
        user_bucket = state["reports"].setdefault(user_hash, {})
        period_map = user_bucket.setdefault(bucket_name, {})
        period_map[pkey] = {
            "at": current.strftime("%Y-%m-%d %H:%M:%S"),
            "title": str(title or "")[:100],
        }
        return save_checkin_state(state, state_file=state_file, now=current)


def is_report_submitted(
    phone: str,
    report_type: str,
    period_key: str,
    state_file=None,
) -> bool:
    """检查本地幂等账本中是否已存在指定周报/月报周期记录"""
    pkey = str(period_key or "").strip()
    if not pkey:
        return False
    return pkey in get_submitted_report_keys(phone, report_type, state_file=state_file)


def get_submitted_report_keys(
    phone: str,
    report_type: str,
    state_file=None,
) -> set:
    """读取本地幂等账本中指定账号已记录的周报/月报周期键集合"""
    state = load_checkin_state(state_file=state_file)
    user_hash = _hash_report_user(phone)
    bucket_name = _normalize_report_bucket(report_type)
    user_bucket = state.get("reports", {}).get(user_hash, {})
    period_map = user_bucket.get(bucket_name, {}) if isinstance(user_bucket, dict) else {}
    if not isinstance(period_map, dict):
        return set()
    return set(period_map.keys())


def _recompute_shift_summary(shift_entry: dict, now_str: str, run_id: str, expected_hashes=None):
    """根据 accounts 字典重算班次级汇总 ok/at/detail（保持兼容旧版读取 days[date][shift]['ok']）"""
    accounts = shift_entry.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        return
    check_hashes = []
    if expected_hashes:
        check_hashes = list(dict.fromkeys(h for h in expected_hashes if h))
        ok_count = sum(
            1 for h in check_hashes if isinstance(accounts.get(h), dict) and accounts[h].get("ok") is True
        )
        all_ok = len(check_hashes) > 0 and ok_count == len(check_hashes)
        total_cnt = len(check_hashes)
    else:
        ok_count = sum(
            1 for rec in accounts.values() if isinstance(rec, dict) and rec.get("ok") is True
        )
        total_cnt = len(accounts)
        all_ok = total_cnt > 0 and ok_count == total_cnt

    shift_entry["ok"] = all_ok
    shift_entry["at"] = now_str
    shift_entry["run_id"] = str(run_id or "")
    if total_cnt == 1:
        sole = accounts.get(check_hashes[0]) if check_hashes else next(iter(accounts.values()))
        sole_detail = sole.get("detail") if isinstance(sole, dict) else ""
        shift_entry["detail"] = str(sole_detail or ("打卡成功" if all_ok else "打卡未成功"))[:200]
    else:
        fail_cnt = total_cnt - ok_count
        shift_entry["detail"] = f"多账号汇总: 成功 {ok_count}/{total_cnt}" + (
            f" (待补 {fail_cnt})" if fail_cnt > 0 else ""
        )


def _upsert_account_entry(accounts: dict, acc_hash: str, ok: bool, status: str, detail: str, now_str: str, run_id: str):
    """写入单账号状态，已有成功标记时不轻易被失败覆盖"""
    existing = accounts.get(acc_hash)
    if isinstance(existing, dict) and existing.get("ok") is True and not ok:
        return
    norm_status = str(status or ("success" if ok else "failed")).strip()
    accounts[acc_hash] = {
        "ok": bool(ok),
        "status": norm_status,
        "at": now_str,
        "detail": redact_sensitive_text(str(detail or ""))[:200],
        "run_id": str(run_id or ""),
    }


def record_account_checkin_result(
    phone: str,
    sign_type: str,
    ok: bool,
    status: str = "",
    detail: str = "",
    run_id: str = "",
    now=None,
    state_file=None,
    account_hash: str = None,
    expected_hashes=None,
) -> dict:
    """按账号哈希持久化某时段（START/END）打卡结果（v2 结构，成功态防覆盖保护）"""
    norm_type = str(sign_type or "START").strip().upper()
    if norm_type not in SIGN_TYPE_CN:
        norm_type = "START"

    acc_hash = str(account_hash or "").strip() or get_account_hash(phone)
    current = _now_shanghai(now)
    today_str = current.strftime("%Y-%m-%d")
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")

    with _STATE_LOCK:
        state = load_checkin_state(state_file=state_file)
        day_entry = state["days"].setdefault(today_str, {})
        shift_entry = day_entry.get(norm_type)
        if not isinstance(shift_entry, dict):
            shift_entry = {}
            day_entry[norm_type] = shift_entry
        accounts = shift_entry.get("accounts")
        if not isinstance(accounts, dict):
            accounts = {}
            shift_entry["accounts"] = accounts

        _upsert_account_entry(accounts, acc_hash, ok, status, detail, now_str, run_id)
        _recompute_shift_summary(shift_entry, now_str, run_id, expected_hashes=expected_hashes)
        return save_checkin_state(state, state_file=state_file, now=current)


def record_batch_checkin_results(
    sign_type: str,
    account_records: list,
    run_id: str = "",
    now=None,
    state_file=None,
    expected_hashes=None,
) -> dict:
    """批量按账号哈希持久化本次打卡结果（v2 结构）；若无有效记录则不创建空 accounts 也不覆写已有汇总"""
    norm_type = str(sign_type or "START").strip().upper()
    if norm_type not in SIGN_TYPE_CN:
        norm_type = "START"

    normalized_records = []
    for rec in account_records or []:
        if not isinstance(rec, dict):
            continue
        acc_hash = str(rec.get("account_hash") or "").strip()
        if not acc_hash and rec.get("phone"):
            acc_hash = get_account_hash(rec["phone"])
        if not acc_hash:
            continue
        normalized_records.append(
            {
                "account_hash": acc_hash,
                "ok": bool(rec.get("ok")),
                "status": str(rec.get("status") or ""),
                "detail": str(rec.get("detail") or ""),
            }
        )

    with _STATE_LOCK:
        state = load_checkin_state(state_file=state_file)
        if not normalized_records:
            return state

        current = _now_shanghai(now)
        today_str = current.strftime("%Y-%m-%d")
        now_str = current.strftime("%Y-%m-%d %H:%M:%S")
        day_entry = state["days"].setdefault(today_str, {})
        shift_entry = day_entry.get(norm_type)
        if not isinstance(shift_entry, dict):
            shift_entry = {}
            day_entry[norm_type] = shift_entry
        accounts = shift_entry.get("accounts")
        if not isinstance(accounts, dict):
            accounts = {}
            shift_entry["accounts"] = accounts

        for rec in normalized_records:
            _upsert_account_entry(
                accounts,
                rec["account_hash"],
                rec["ok"],
                rec["status"],
                rec["detail"],
                now_str,
                run_id,
            )

        _recompute_shift_summary(shift_entry, now_str, run_id, expected_hashes=expected_hashes)
        return save_checkin_state(state, state_file=state_file, now=current)


def record_checkin_result(
    sign_type: str,
    ok: bool,
    detail: str = "",
    run_id: str = "",
    now=None,
    state_file=None,
    phone: str = None,
    account_hash: str = None,
    status: str = "",
    expected_hashes=None,
) -> dict:
    """记录当天某时段（START/END）打卡结果；提供 phone/account_hash 时写入 v2 accounts，否则兼容旧式全局记录"""
    if phone or account_hash:
        return record_account_checkin_result(
            phone=phone or "",
            sign_type=sign_type,
            ok=ok,
            status=status,
            detail=detail,
            run_id=run_id,
            now=now,
            state_file=state_file,
            account_hash=account_hash,
            expected_hashes=expected_hashes,
        )

    norm_type = str(sign_type or "START").strip().upper()
    if norm_type not in SIGN_TYPE_CN:
        norm_type = "START"

    current = _now_shanghai(now)
    today_str = current.strftime("%Y-%m-%d")
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")

    with _STATE_LOCK:
        state = load_checkin_state(state_file=state_file)
        day_entry = state["days"].setdefault(today_str, {})
        existing = day_entry.get(norm_type)

        # 若当日已记录过成功，除非本次也成功（刷新时间戳），否则保留原成功状态防止误覆盖
        if isinstance(existing, dict) and existing.get("ok") is True and not ok:
            return save_checkin_state(state, state_file=state_file, now=current)

        new_entry = {
            "ok": bool(ok),
            "at": now_str,
            "detail": redact_sensitive_text(str(detail or ""))[:200],
            "run_id": str(run_id or ""),
        }
        if isinstance(existing, dict) and isinstance(existing.get("accounts"), dict):
            new_entry["accounts"] = existing["accounts"]
        day_entry[norm_type] = new_entry
        return save_checkin_state(state, state_file=state_file, now=current)


def record_holiday_skip(
    reason: str = "",
    run_id: str = "",
    now=None,
    state_file=None,
) -> dict:
    """记录当天已识别为休息日/节假日跳过，供二次兜底直接免启动"""
    current = _now_shanghai(now)
    today_str = current.strftime("%Y-%m-%d")
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")

    with _STATE_LOCK:
        state = load_checkin_state(state_file=state_file)
        day_entry = state["days"].setdefault(today_str, {})
        day_entry["holiday_skipped"] = True
        day_entry["holiday_reason"] = str(reason or "")[:200]
        day_entry["at"] = now_str
        day_entry["run_id"] = str(run_id or "")
        return save_checkin_state(state, state_file=state_file, now=current)


def is_account_checked_in(
    state: dict,
    date_key: str,
    sign_type: str,
    phone_or_hash: str,
    total_accounts: int = 1,
    is_hash: bool = False,
) -> bool:
    """
    检查指定账号在给定日期与班次是否已成功打卡：
    - v2 状态（含 accounts 字典）：严格按该账号哈希判定；
    - v1 旧状态（无 accounts 字典，仅有顶层全局 ok）：仅在单账户（total_accounts == 1）时认可旧全局 ok，
      多账户时绝不误判新加账号已完成。
    """
    days = state.get("days") if isinstance(state, dict) else {}
    day_entry = days.get(date_key, {}) if isinstance(days, dict) else {}
    if not isinstance(day_entry, dict):
        return False
    shift_entry = day_entry.get(sign_type)
    if not isinstance(shift_entry, dict):
        return False

    accounts = shift_entry.get("accounts")
    if isinstance(accounts, dict) and len(accounts) > 0:
        acc_hash = str(phone_or_hash or "").strip() if is_hash else get_account_hash(phone_or_hash)
        rec = accounts.get(acc_hash)
        return isinstance(rec, dict) and rec.get("ok") is True

    # v1 兼容分支（含 accounts 为空 dict 的异常退化）：旧全局 ok 只代表旧单账户完成，多账户下不能误跳过新加账号
    if total_accounts <= 1 and shift_entry.get("ok") is True:
        return True
    return False


def get_pending_account_hashes(
    state: dict,
    date_key: str,
    sign_type: str,
    target_hashes: list,
) -> list:
    """根据当前启用账号哈希列表，计算该日期该班次仍待补打的账号哈希列表"""
    unique_hashes = list(dict.fromkeys(h for h in (target_hashes or []) if h))
    total = len(unique_hashes)
    if total == 0:
        return []
    pending = []
    for h in unique_hashes:
        if not is_account_checked_in(state, date_key, sign_type, h, total_accounts=total, is_hash=True):
            pending.append(h)
    return pending


def extract_enabled_account_hashes_from_env(config_path: str = "user.json"):
    """
    委托 modules.account_config 唯一事实源解析当前校验通过的启用账号脱敏哈希列表：
    - pending 只包含校验通过的启用账号，避免注定被校验拒绝的坏账号混入 pending；
    - 配置坏账号数单独统计；若配置 JSON 解析失败或全部坏账号，返回 (None, error_msg, invalid_count) 放行主脚本显式报错。
    """
    try:
        loaded = load_users_with_validation(
            config_path=config_path,
            raise_on_all_invalid=True,
            quiet=True,
        )
    except ConfigError as exc:
        return None, str(exc), 0

    hashes = [u["account_hash"] for u in loaded.get("valid", []) if u.get("account_hash")]
    invalid_count = len(loaded.get("invalid") or [])
    return hashes, "", invalid_count


def is_within_schedule_window(sign_type: str, now=None) -> tuple[bool, str]:
    """检查当前北京时间是否落在 schedule 定时允许的合法班次窗口内，防止严重延迟跨日乱打"""
    norm_type = str(sign_type or "").strip().upper()
    window = SCHEDULE_VALID_WINDOWS.get(norm_type)
    if not window:
        return True, ""
    current = _now_shanghai(now)
    (sh, sm), (eh, em) = window
    cur_mins = current.hour * 60 + current.minute
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em
    window_str = f"{sh:02d}:{sm:02d}~{eh:02d}:{em:02d}"
    if start_mins <= cur_mins <= end_mins:
        return True, window_str
    return False, f"当前时间 {current.strftime('%H:%M')} 已偏离{SIGN_TYPE_CN.get(norm_type, norm_type)}合法窗口({window_str})"


def evaluate_fallback_gate(
    schedule_expr: str,
    event_name: str,
    now=None,
    state_file=None,
    account_hashes=None,
    dispatch_is_fallback: bool = False,
    dispatch_sign_type: str = "",
    dispatch_force: bool = False,
) -> dict:
    """
    综合评估当前触发是否需要运行及待补账号哈希列表：
    - schedule 定时先做表达式识别（未识别 fail-closed）与合法时段窗口校验（防止 GitHub 队列严重积压导致跨日/跨班次/提前乱打）；
    - workflow_dispatch 同样受合法时段窗口约束（仅 END 的 force_checkin=true 手动测试豁免）；
    - 支持 schedule 兜底定时以及 workflow_dispatch(is_fallback=true, sign_type=START|END)（如 ECS crontab 准点兜底）；
    - 休息日已跳过：秒跳过；
    - 多账号兜底：仅当全部启用账号今日该班次均已成功才秒跳过，部分成功时仅输出待补账号哈希。
    """
    norm_event = str(event_name or "").strip()
    norm_sched = str(schedule_expr or "").strip()
    sign_type = resolve_schedule_sign_type(norm_sched, norm_event)
    norm_dispatch_type = str(dispatch_sign_type or "").strip().upper()

    # 1. 未识别的 schedule 表达式 fail-closed 拦截
    if norm_event == "schedule" and not sign_type:
        return {
            "should_run": False,
            "is_fallback": False,
            "reason": f"[SCHEDULE_UNKNOWN_GUARD] 未识别的 schedule 表达式({norm_sched})，fail-closed 跳过",
            "sign_type": "",
            "pending_hashes": [],
            "completed_hashes": [],
            "total_accounts": len(account_hashes) if isinstance(account_hashes, list) else 0,
        }

    # 2. 合法时段窗口熔断（schedule 与非 force_checkin 的 workflow_dispatch 均受约束）
    if norm_event == "schedule" and sign_type:
        in_win, win_info = is_within_schedule_window(sign_type, now=now)
        if not in_win:
            return {
                "should_run": False,
                "is_fallback": norm_sched in FALLBACK_SCHEDULE_MAP,
                "reason": f"[SCHEDULE_WINDOW_GUARD] GitHub定时({norm_sched})严重延迟，{win_info}，自动跳过防止乱打",
                "sign_type": sign_type,
                "pending_hashes": [],
                "completed_hashes": [],
                "total_accounts": len(account_hashes) if isinstance(account_hashes, list) else 0,
            }
    elif (
        norm_event == "workflow_dispatch"
        and norm_dispatch_type in SIGN_TYPE_CN
        and (norm_dispatch_type == "START" or not dispatch_force)
    ):
        in_win, win_info = is_within_schedule_window(norm_dispatch_type, now=now)
        if not in_win:
            return {
                "should_run": False,
                "is_fallback": bool(dispatch_is_fallback),
                "reason": f"[WINDOW_GUARD] {win_info}，自动跳过防止提前或非时段误打",
                "sign_type": norm_dispatch_type,
                "pending_hashes": [],
                "completed_hashes": [],
                "total_accounts": len(account_hashes) if isinstance(account_hashes, list) else 0,
            }

    is_sched_fallback = norm_event == "schedule" and norm_sched in FALLBACK_SCHEDULE_MAP
    is_dispatch_fb = (
        norm_event == "workflow_dispatch"
        and bool(dispatch_is_fallback)
        and norm_dispatch_type in SIGN_TYPE_CN
    )

    if not is_sched_fallback and not is_dispatch_fb:
        return {
            "should_run": True,
            "is_fallback": False,
            "reason": "非二次兜底定时触发，正常执行",
            "sign_type": sign_type or (norm_dispatch_type if norm_dispatch_type in SIGN_TYPE_CN else ""),
            "pending_hashes": list(account_hashes) if isinstance(account_hashes, list) else [],
            "completed_hashes": [],
            "total_accounts": len(account_hashes) if isinstance(account_hashes, list) else 0,
        }

    fb_sign_type = FALLBACK_SCHEDULE_MAP[norm_sched] if is_sched_fallback else norm_dispatch_type
    type_cn = SIGN_TYPE_CN[fb_sign_type]
    current = _now_shanghai(now)
    today_str = current.strftime("%Y-%m-%d")

    state = load_checkin_state(state_file=state_file)
    day_entry = state["days"].get(today_str, {})
    if not isinstance(day_entry, dict):
        day_entry = {}

    if day_entry.get("holiday_skipped") is True:
        reason_txt = day_entry.get("holiday_reason", "")
        return {
            "should_run": False,
            "is_fallback": True,
            "reason": f"今日已确认休息日跳过（{reason_txt}），二次兜底无需运行",
            "sign_type": fb_sign_type,
            "pending_hashes": [],
            "completed_hashes": [],
            "total_accounts": len(account_hashes) if isinstance(account_hashes, list) else 0,
        }

    # 若提供了账号哈希列表（多账号或云端注入了账号配置），逐账号精确计算待补名单
    if isinstance(account_hashes, list) and len(account_hashes) > 0:
        unique_hashes = list(dict.fromkeys(h for h in account_hashes if h))
        pending = get_pending_account_hashes(state, today_str, fb_sign_type, unique_hashes)
        completed = [h for h in unique_hashes if h not in pending]
        total = len(unique_hashes)
        if not pending:
            return {
                "should_run": False,
                "is_fallback": True,
                "reason": f"检测到今日{type_cn}全部 {total} 个启用账号均已打卡成功，二次兜底任务自动跳过",
                "sign_type": fb_sign_type,
                "pending_hashes": [],
                "completed_hashes": completed,
                "total_accounts": total,
            }
        return {
            "should_run": True,
            "is_fallback": True,
            "reason": (
                f"检测到今日{type_cn}尚有 {len(pending)}/{total} 个账号未完成打卡"
                f"（已完成 {len(completed)} 个），开始执行二次兜底仅补打未成功账号"
            ),
            "sign_type": fb_sign_type,
            "pending_hashes": pending,
            "completed_hashes": completed,
            "total_accounts": total,
        }

    # 无账号列表时的向后兼容路径（如旧单测直接调用 should_run_fallback）
    rec = day_entry.get(fb_sign_type)
    if isinstance(rec, dict) and rec.get("ok") is True:
        at_str = rec.get("at", "")
        return {
            "should_run": False,
            "is_fallback": True,
            "reason": f"检测到今日{type_cn}首次打卡已成功（时间: {at_str}），二次兜底任务自动跳过",
            "sign_type": fb_sign_type,
            "pending_hashes": [],
            "completed_hashes": [],
            "total_accounts": 0,
        }

    if isinstance(rec, dict):
        prev_detail = rec.get("detail") or "首次打卡未成功"
    else:
        prev_detail = "尚无今日首次打卡成功记录"
    return {
        "should_run": True,
        "is_fallback": True,
        "reason": f"检测到今日{type_cn}首次打卡尚未成功（{prev_detail}），开始执行二次兜底补签",
        "sign_type": fb_sign_type,
        "pending_hashes": [],
        "completed_hashes": [],
        "total_accounts": 0,
    }


def should_run_fallback(
    schedule_expr: str,
    event_name: str,
    now=None,
    state_file=None,
    account_hashes=None,
) -> tuple[bool, bool, str]:
    """
    判断当前触发是否需要运行：
    返回 (should_run, is_fallback, reason)
    """
    result = evaluate_fallback_gate(
        schedule_expr=schedule_expr,
        event_name=event_name,
        now=now,
        state_file=state_file,
        account_hashes=account_hashes,
    )
    return result["should_run"], result["is_fallback"], result["reason"]


def resolve_schedule_sign_type(schedule_expr: str, event_name: str) -> str:
    """根据 GitHub Actions 定时 cron 精准绑定上班(START)/下班(END)班次，免疫队列跨时延迟"""
    if str(event_name or "").strip() != "schedule":
        return ""
    return SCHEDULE_SIGN_TYPE_MAP.get(str(schedule_expr or "").strip(), "")


def _write_github_output(should_run: bool, is_fallback: bool, sign_type: str = "", pending_hashes=None):
    """若处于 GitHub Actions 环境，写入 steps outputs（仅含脱敏账号哈希，无明文隐私）"""
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    pending_csv = ",".join(pending_hashes or [])
    with open(out_path, "a", encoding="utf-8") as f:
        f.write(f"should_run={'true' if should_run else 'false'}\n")
        f.write(f"is_fallback={'true' if is_fallback else 'false'}\n")
        f.write(f"sign_type={sign_type}\n")
        f.write(f"pending_accounts={pending_csv}\n")


def main():
    parser = argparse.ArgumentParser(description="GongXueYun fallback checkin state gate")
    subparsers = parser.add_subparsers(dest="command")

    check_parser = subparsers.add_parser("check", help="Check whether fallback run should proceed")
    check_parser.add_argument("--schedule", default=None, help="GitHub event schedule cron expression")
    check_parser.add_argument("--event", default=None, help="GitHub event name")
    check_parser.add_argument("--state-file", default=None, help="Optional state file path")

    args = parser.parse_args()
    if args.command == "check":
        sched = args.schedule if args.schedule is not None else os.environ.get("GITHUB_EVENT_SCHEDULE", "")
        ev = args.event if args.event is not None else os.environ.get("GITHUB_EVENT_NAME", "")
        dispatch_is_fb = parse_bool_flag(os.environ.get("INPUT_IS_FALLBACK"), default=False) is True
        dispatch_sign_type = os.environ.get("INPUT_SIGN_TYPE", "").strip().upper()
        dispatch_force = parse_bool_flag(os.environ.get("INPUT_FORCE_CHECKIN"), default=False) is True
        acc_hashes, cfg_err, invalid_count = extract_enabled_account_hashes_from_env()
        # 窗口门禁优先于一切放行（含配置异常放行），防延迟/误触发凌晨打卡
        _ev = str(ev or "").strip()
        _sign = resolve_schedule_sign_type(schedule_expr=sched, event_name=ev) or dispatch_sign_type
        _guard_type = _sign if _ev == "schedule" else (dispatch_sign_type if _ev == "workflow_dispatch" and not dispatch_force else "")
        if _ev == "schedule" and not _sign:
            print(f"[FALLBACK_GATE] event={ev!r} schedule={sched!r} should_run=False -> [SCHEDULE_UNKNOWN_GUARD] 未识别的 schedule 表达式，fail-closed 跳过", flush=True)
            _write_github_output(False, False, sign_type="", pending_hashes=[])
            return
        if _guard_type in SIGN_TYPE_CN:
            _in_win, _win_info = is_within_schedule_window(_guard_type)
            if not _in_win:
                _is_fb = str(sched or "").strip() in FALLBACK_SCHEDULE_MAP or dispatch_is_fb
                print(f"[FALLBACK_GATE] event={ev!r} schedule={sched!r} should_run=False is_fallback={_is_fb} sign_type={_guard_type!r} -> [WINDOW_GUARD] {_win_info}，自动跳过防止凌晨误打", flush=True)
                _write_github_output(False, _is_fb, sign_type=_guard_type, pending_hashes=[])
                return
        if cfg_err:
            # 配置解析异常时不静默跳过，放行主脚本显式报错告警（仅窗口内）
            sign_type = _sign
            is_fb = (str(ev or "").strip() == "schedule" and str(sched or "").strip() in FALLBACK_SCHEDULE_MAP) or (
                str(ev or "").strip() == "workflow_dispatch" and dispatch_is_fb
            )
            print(
                f"[FALLBACK_GATE] event={ev!r} schedule={sched!r} "
                f"should_run=True is_fallback={is_fb} sign_type={sign_type!r} -> 账号配置存在解析异常({cfg_err})，放行主脚本显式报错",
                flush=True,
            )
            _write_github_output(True, is_fb, sign_type=sign_type, pending_hashes=[])
            return

        gate = evaluate_fallback_gate(
            schedule_expr=sched,
            event_name=ev,
            state_file=args.state_file,
            account_hashes=acc_hashes if acc_hashes else None,
            dispatch_is_fallback=dispatch_is_fb,
            dispatch_sign_type=dispatch_sign_type,
            dispatch_force=dispatch_force,
        )
        pending_hashes = gate["pending_hashes"]
        invalid_note = f" invalid_accounts={invalid_count}" if invalid_count else ""
        print(
            f"[FALLBACK_GATE] event={ev!r} schedule={sched!r} "
            f"should_run={gate['should_run']} is_fallback={gate['is_fallback']} "
            f"sign_type={gate['sign_type']!r} pending_count={len(pending_hashes)} "
            f"total_accounts={gate['total_accounts']}{invalid_note} -> {gate['reason']}",
            flush=True,
        )
        _write_github_output(
            gate["should_run"],
            gate["is_fallback"],
            sign_type=gate["sign_type"],
            pending_hashes=pending_hashes,
        )


if __name__ == "__main__":
    main()
