import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os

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
    "17 1 * * *": "START",
    "13 3 * * *": "START",
    "17 8 * * *": "END",
    "23 10 * * *": "END",
}
SIGN_TYPE_CN = {
    "START": "上班",
    "END": "下班",
}
RETENTION_DAYS = 7
REPORT_RETENTION_DAYS = 90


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


def load_checkin_state(state_file=None) -> dict:
    """安全加载打卡与报告状态记录（无任何个人隐私信息）"""
    path = _resolve_state_file(state_file)
    default_state = {"version": 1, "days": {}, "reports": {}}
    if not os.path.exists(path):
        return default_state
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_state
        days = data.get("days")
        if not isinstance(days, dict):
            days = {}
        reports = data.get("reports")
        if not isinstance(reports, dict):
            reports = {}
        return {"version": 1, "days": days, "reports": reports}
    except Exception:
        return default_state


def save_checkin_state(state: dict, state_file=None, now=None) -> dict:
    """保存打卡与报告状态记录并自动清理超过保留天数的历史条目"""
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

    normalized = {"version": 1, "days": cleaned_days, "reports": cleaned_reports}
    parent_dir = os.path.dirname(os.path.abspath(path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)
    return normalized


def _hash_report_user(phone: str) -> str:
    """生成脱敏的用户周月报幂等账本哈希键（不含明文手机号）"""
    p_str = str(phone or "").strip()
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


def record_checkin_result(
    sign_type: str,
    ok: bool,
    detail: str = "",
    run_id: str = "",
    now=None,
    state_file=None,
) -> dict:
    """记录当天某时段（START/END）打卡是否成功；已有成功标记时不轻易被失败覆盖"""
    norm_type = str(sign_type or "START").strip().upper()
    if norm_type not in SIGN_TYPE_CN:
        norm_type = "START"

    current = _now_shanghai(now)
    today_str = current.strftime("%Y-%m-%d")
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")

    state = load_checkin_state(state_file=state_file)
    day_entry = state["days"].setdefault(today_str, {})
    existing = day_entry.get(norm_type)

    # 若当日已记录过成功，除非本次也成功（刷新时间戳），否则保留原成功状态防止误覆盖
    if isinstance(existing, dict) and existing.get("ok") is True and not ok:
        return save_checkin_state(state, state_file=state_file, now=current)

    day_entry[norm_type] = {
        "ok": bool(ok),
        "at": now_str,
        "detail": str(detail or "")[:200],
        "run_id": str(run_id or ""),
    }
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

    state = load_checkin_state(state_file=state_file)
    day_entry = state["days"].setdefault(today_str, {})
    day_entry["holiday_skipped"] = True
    day_entry["holiday_reason"] = str(reason or "")[:200]
    day_entry["at"] = now_str
    day_entry["run_id"] = str(run_id or "")
    return save_checkin_state(state, state_file=state_file, now=current)


def should_run_fallback(
    schedule_expr: str,
    event_name: str,
    now=None,
    state_file=None,
) -> tuple[bool, bool, str]:
    """
    判断当前触发是否需要运行：
    返回 (should_run, is_fallback, reason)
    """
    norm_event = str(event_name or "").strip()
    norm_sched = str(schedule_expr or "").strip()

    if norm_event != "schedule" or norm_sched not in FALLBACK_SCHEDULE_MAP:
        return True, False, "非二次兜底定时触发，正常执行"

    sign_type = FALLBACK_SCHEDULE_MAP[norm_sched]
    type_cn = SIGN_TYPE_CN[sign_type]
    current = _now_shanghai(now)
    today_str = current.strftime("%Y-%m-%d")

    state = load_checkin_state(state_file=state_file)
    day_entry = state["days"].get(today_str, {})
    if not isinstance(day_entry, dict):
        day_entry = {}

    if day_entry.get("holiday_skipped") is True:
        reason_txt = day_entry.get("holiday_reason", "")
        return (
            False,
            True,
            f"今日已确认休息日跳过（{reason_txt}），二次兜底无需运行",
        )

    rec = day_entry.get(sign_type)
    if isinstance(rec, dict) and rec.get("ok") is True:
        at_str = rec.get("at", "")
        return (
            False,
            True,
            f"检测到今日{type_cn}首次打卡已成功（时间: {at_str}），二次兜底任务自动跳过",
        )

    if isinstance(rec, dict):
        prev_detail = rec.get("detail") or "首次打卡未成功"
    else:
        prev_detail = "尚无今日首次打卡成功记录"
    return (
        True,
        True,
        f"检测到今日{type_cn}首次打卡尚未成功（{prev_detail}），开始执行二次兜底补签",
    )


def resolve_schedule_sign_type(schedule_expr: str, event_name: str) -> str:
    """根据 GitHub Actions 定时 cron 精准绑定上班(START)/下班(END)班次，免疫队列跨时延迟"""
    if str(event_name or "").strip() != "schedule":
        return ""
    return SCHEDULE_SIGN_TYPE_MAP.get(str(schedule_expr or "").strip(), "")


def _write_github_output(should_run: bool, is_fallback: bool, sign_type: str = ""):
    """若处于 GitHub Actions 环境，写入 steps outputs"""
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as f:
        f.write(f"should_run={'true' if should_run else 'false'}\n")
        f.write(f"is_fallback={'true' if is_fallback else 'false'}\n")
        f.write(f"sign_type={sign_type}\n")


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
        should_run, is_fallback, reason = should_run_fallback(
            schedule_expr=sched,
            event_name=ev,
            state_file=args.state_file,
        )
        sign_type = resolve_schedule_sign_type(schedule_expr=sched, event_name=ev)
        print(
            f"[FALLBACK_GATE] event={ev!r} schedule={sched!r} "
            f"should_run={should_run} is_fallback={is_fallback} sign_type={sign_type!r} -> {reason}",
            flush=True,
        )
        _write_github_output(should_run, is_fallback, sign_type=sign_type)


if __name__ == "__main__":
    main()
