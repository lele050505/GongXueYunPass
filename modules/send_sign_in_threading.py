from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import random
import time
from datetime import datetime, timezone, timedelta
from modules.checkin_state import (
    format_account_label,
    get_account_hash,
    redact_sensitive_text,
)
from modules.msg_pusher import push_to_pushplus
from modules.load_config import dprint
from modules.save_user_info import clear_all_auth_infos
from modules.send_sign_in import (
    send_sign_in,
    global_sign_results,
    global_sign_outcomes,
    _RESULT_LOCK,
    _record_outcome,
    has_outcome_for_account,
    dedupe_outcomes_by_account,
    gmt_time,
)

shanghai_tz = timezone(timedelta(hours=8))
DEFAULT_MAX_WORKERS = 3
MAX_WORKERS_UPPER_BOUND = 10
DEFAULT_STAGGER_MIN = 3.0
DEFAULT_STAGGER_MAX = 8.0
STAGGER_MAX_UPPER_BOUND = 60.0


def _get_max_workers(task_count: int) -> int:
    """读取 MAX_WORKERS 环境变量（默认 3，上限钳制为 10）；非法值打 [CONFIG_WARN] 并回退默认"""
    raw = (os.environ.get("MAX_WORKERS") or "").strip()
    limit = DEFAULT_MAX_WORKERS
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                if val > MAX_WORKERS_UPPER_BOUND:
                    print(
                        f"[CONFIG_WARN] MAX_WORKERS={raw} 超过上限 {MAX_WORKERS_UPPER_BOUND}，已钳制为 {MAX_WORKERS_UPPER_BOUND}",
                        flush=True,
                    )
                limit = min(val, MAX_WORKERS_UPPER_BOUND)
            else:
                print(
                    f"[CONFIG_WARN] MAX_WORKERS={raw} 必须为正整数，已回退默认值 {DEFAULT_MAX_WORKERS}",
                    flush=True,
                )
        except ValueError:
            print(
                f"[CONFIG_WARN] MAX_WORKERS={raw!r} 不是有效整数，已回退默认值 {DEFAULT_MAX_WORKERS}",
                flush=True,
            )
    return max(1, min(limit, max(1, task_count)))


def _get_stagger_range() -> tuple[float, float]:
    """读取账号间错峰启动区间（秒，上限钳制 60s）；非法或负值打 [CONFIG_WARN] 并回退默认"""
    fixed_raw = (os.environ.get("ACCOUNT_STAGGER_SECONDS") or "").strip()
    if fixed_raw:
        try:
            v = float(fixed_raw)
            if v < 0:
                print(
                    f"[CONFIG_WARN] ACCOUNT_STAGGER_SECONDS={fixed_raw} 不能为负数，已回退默认区间 ({DEFAULT_STAGGER_MIN}~{DEFAULT_STAGGER_MAX}s)",
                    flush=True,
                )
            else:
                if v > STAGGER_MAX_UPPER_BOUND:
                    print(
                        f"[CONFIG_WARN] ACCOUNT_STAGGER_SECONDS={fixed_raw} 超过上限 {STAGGER_MAX_UPPER_BOUND}s，已钳制为 {STAGGER_MAX_UPPER_BOUND}s",
                        flush=True,
                    )
                clamped = min(v, STAGGER_MAX_UPPER_BOUND)
                return clamped, clamped
        except ValueError:
            print(
                f"[CONFIG_WARN] ACCOUNT_STAGGER_SECONDS={fixed_raw!r} 不是有效数字，已回退默认区间 ({DEFAULT_STAGGER_MIN}~{DEFAULT_STAGGER_MAX}s)",
                flush=True,
            )

    min_raw = (os.environ.get("ACCOUNT_STAGGER_MIN") or "").strip()
    max_raw = (os.environ.get("ACCOUNT_STAGGER_MAX") or "").strip()
    low = DEFAULT_STAGGER_MIN
    high = DEFAULT_STAGGER_MAX
    if max_raw:
        try:
            v_max = float(max_raw)
            if v_max < 0:
                print(
                    f"[CONFIG_WARN] ACCOUNT_STAGGER_MAX={max_raw} 不能为负数，已回退默认值 {DEFAULT_STAGGER_MAX}s",
                    flush=True,
                )
            else:
                if v_max > STAGGER_MAX_UPPER_BOUND:
                    print(
                        f"[CONFIG_WARN] ACCOUNT_STAGGER_MAX={max_raw} 超过上限 {STAGGER_MAX_UPPER_BOUND}s，已钳制为 {STAGGER_MAX_UPPER_BOUND}s",
                        flush=True,
                    )
                high = min(v_max, STAGGER_MAX_UPPER_BOUND)
        except ValueError:
            print(
                f"[CONFIG_WARN] ACCOUNT_STAGGER_MAX={max_raw!r} 不是有效数字，已回退默认值 {DEFAULT_STAGGER_MAX}s",
                flush=True,
            )
    if min_raw:
        try:
            v_min = float(min_raw)
            if v_min < 0:
                print(
                    f"[CONFIG_WARN] ACCOUNT_STAGGER_MIN={min_raw} 不能为负数，已回退默认值 {DEFAULT_STAGGER_MIN}s",
                    flush=True,
                )
            else:
                low = v_min
        except ValueError:
            print(
                f"[CONFIG_WARN] ACCOUNT_STAGGER_MIN={min_raw!r} 不是有效数字，已回退默认值 {DEFAULT_STAGGER_MIN}s",
                flush=True,
            )
    high = min(high, STAGGER_MAX_UPPER_BOUND)
    if high <= 0:
        return 0.0, 0.0
    low = min(low, high)
    return low, high


def _format_outcome_line(outcome: dict) -> str:
    """将单账号结构化打卡结果格式化为清晰可读的逐行汇总文本"""
    label = outcome.get("label") or format_account_label(outcome.get("remark", ""), "")
    status = outcome.get("status", "failed")
    detail = str(outcome.get("detail") or "").strip()
    if status == "success":
        return f"✅ {label} {detail or '打卡成功'}"
    if status == "already_signed":
        return f"⏭️ {label} 今日已打卡（跳过）"
    if status == "auth_required":
        return f"⚠️ {label} {detail or '需支付宝实名安全验证'}"
    return f"❌ {label} 失败：{detail or '未知错误'}"


def _run_single_account(user: dict, total_accounts: int):
    """隔离执行单账号打卡，捕获任何未预期异常防止拖垮其他账号；若该账号已记录 outcome 则不重复追加"""
    worker_user = dict(user or {})
    worker_user["_total_accounts"] = total_accounts
    phone = str(worker_user.get("phone") or "").strip()
    acc_hash = str(worker_user.get("account_hash") or "").strip() or get_account_hash(phone)
    worker_user["account_hash"] = acc_hash
    try:
        send_sign_in(worker_user, 10)
    except Exception as exc:
        remark = str(worker_user.get("remark") or worker_user.get("desc") or "").strip() or "Default"
        label = format_account_label(remark, phone)
        push_key = str(worker_user.get("pushKey") or "").strip()
        safe_err = redact_sensitive_text(str(exc), [worker_user.get("password"), push_key])
        if has_outcome_for_account(acc_hash):
            print(
                f"[SIGN_WORKER_WARN] {label} 已记录打卡结果后发生尾部异常（保留原结果不重复记账）: {safe_err}",
                flush=True,
            )
            return
        sign_type_env = os.environ.get("SIGN_TYPE", "").strip().upper()
        sign_type = sign_type_env if sign_type_env in ("START", "END") else (
            "START" if datetime.now(shanghai_tz).hour < 16 else "END"
        )
        print(f"[SIGN_WORKER_ERROR] {label} 执行异常（已隔离不影响其他账号）: {safe_err}", flush=True)
        _record_outcome(
            f"{label}打卡失败, 错误原因: {safe_err}\n",
            sign_type,
            "failed",
            f"执行异常: {safe_err}",
            account_hash=acc_hash,
            label=label,
            remark=remark,
            push_key=push_key,
        )


# 并发签到（封顶并发 + 账号间错峰启动 + 异常隔离 + 按 pushKey 精准分组推送）
def send_sign_in_threading(users, invalid_users=None, total_accounts=None):
    with _RESULT_LOCK:
        global_sign_results.clear()
        global_sign_outcomes.clear()
    clear_all_auth_infos()

    enabled_users = [u for u in (users or []) if u.get("enable", True)]
    if not enabled_users and not invalid_users:
        return []

    total_cnt = int(total_accounts) if total_accounts else len(enabled_users)
    max_workers = _get_max_workers(len(enabled_users))
    stagger_min, stagger_max = _get_stagger_range()

    if enabled_users:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = []
            for idx, user in enumerate(enabled_users):
                if idx > 0 and stagger_max > 0:
                    gap = random.uniform(stagger_min, stagger_max)
                    if gap > 0:
                        time.sleep(gap)
                futures.append(executor.submit(_run_single_account, user, total_cnt))
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as exc:
                    print(f"[SIGN_POOL_ERROR] 线程池任务异常: {redact_sensitive_text(str(exc))}", flush=True)

    # 按输入配置顺序建立索引，确保并发完成顺序随机时汇总与 PushPlus 顺序依然稳定与配置一致
    order_index = {}
    for idx, user in enumerate(enabled_users):
        u_hash = str(user.get("account_hash") or "").strip() or get_account_hash(str(user.get("phone") or "").strip())
        if u_hash and u_hash not in order_index:
            order_index[u_hash] = idx

    with _RESULT_LOCK:
        deduped_outcomes = dedupe_outcomes_by_account(list(global_sign_outcomes))
        outcomes_snapshot = sorted(
            deduped_outcomes,
            key=lambda item: order_index.get(str(item.get("account_hash") or "").strip(), len(order_index)),
        )
        global_sign_outcomes[:] = outcomes_snapshot
        results_snapshot = [
            o.get("result_text", "") for o in outcomes_snapshot if o.get("result_text")
        ] or list(global_sign_results)
        global_sign_results[:] = results_snapshot

    # 非强制运行时，若服务端复核全部账号今日均已打卡且无配置坏账号，静默跳过重复 PushPlus 推送
    force_checkin = os.environ.get("FORCE_CHECKIN", "").strip().lower() in ("1", "true", "yes")
    if (
        not force_checkin
        and not invalid_users
        and outcomes_snapshot
        and all(item.get("status") == "already_signed" for item in outcomes_snapshot)
    ):
        print("[SILENT_SKIP] 服务端复核全部账号今日均已打卡，静默跳过重复推送", flush=True)
        return results_snapshot

    # 按 pushKey 精准分组（使用结构化 outcome，不再依赖明文手机号字符串匹配）
    grouped = {}
    for outcome in outcomes_snapshot:
        pk = (outcome.get("push_key") or "").strip()
        if pk:
            grouped.setdefault(pk, {"outcomes": [], "invalid": []})["outcomes"].append(outcome)

    for bad in (invalid_users or []):
        pk = (bad.get("pushKey") or "").strip()
        if pk:
            grouped.setdefault(pk, {"outcomes": [], "invalid": []})["invalid"].append(bad)

    now_str = datetime.now(shanghai_tz).strftime("%Y-%m-%d %H:%M:%S")
    for push_key, bucket in grouped.items():
        users_with_same_pushkey = [
            user for user in enabled_users if (user.get("pushKey") or "").strip() == push_key
        ]
        bucket_outcomes = bucket["outcomes"]
        bucket_invalid = bucket["invalid"]
        # 非强制运行且该推送组全部账号今日均已打卡且无配置坏账号：不重复推送 PushPlus
        if (
            not force_checkin
            and bucket_outcomes
            and not bucket_invalid
            and all(o.get("status") == "already_signed" for o in bucket_outcomes)
        ):
            print("[SILENT_SKIP] 该推送组全部账号今日已打卡，跳过 PushPlus 重复推送", flush=True)
            continue
        total_items = len(bucket_outcomes) + len(bucket_invalid)
        ok_items = sum(1 for o in bucket_outcomes if o.get("status") in ("success", "already_signed"))
        fail_items = total_items - ok_items

        lines = [_format_outcome_line(o) for o in bucket_outcomes]
        for bad in bucket_invalid:
            lines.append(f"❌ {bad.get('label', '[账号/***]') } 配置无效（已跳过）：{bad.get('reason', '配置错误')}")

        if fail_items > 0 and ok_items > 0:
            title_tag = "部分成功"
        elif fail_items > 0:
            title_tag = "存在异常"
        else:
            title_tag = "全部成功"

        title = f"工学云打卡通知[{ok_items}/{total_items} · {title_tag}]"
        content = "\n".join(lines) + f"\n\n打卡时间: {now_str}\n"
        try:
            push_to_pushplus(users_with_same_pushkey, title, content, push_key)
        except Exception as e:
            print("推送失败, 错误原因请在主程序设置debug=True后重新运行程序查看。")
            dprint(redact_sensitive_text(str(e), [push_key]))

    return results_snapshot
