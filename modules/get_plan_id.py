from datetime import datetime, timedelta, timezone
import json
import os
import requests
import urllib3
from modules.map_headers import build_standard_headers, header_user_agent

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
SHANGHAI_TZ = timezone(timedelta(hours=8))
ENDED_STATES = {"END", "FINISHED", "CLOSED", "2", 2}


def _parse_plan_date(date_str):
    """安全解析实习计划日期 YYYY-MM-DD"""
    if not date_str:
        return None
    try:
        return datetime.strptime(str(date_str).strip()[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def select_active_plan(plans: list, now=None, preferred_plan_id: str = ""):
    """
    智能选择当前最活跃的实习计划，返回 (plan_dict, 选择理由)：
    1. 若显式指定 preferred_plan_id 且存在于列表，优先选中；
    2. 筛选当前上海日期落在 [startTime, endTime] 有效期内的计划，若有多个取最新开启者；
    3. 若均未命中有效期，优先排除已结束状态并按 endTime/startTime 降序取最新；最终兜底 plans[0]。
    """
    valid_plans = [p for p in (plans or []) if isinstance(p, dict) and p.get("planId")]
    if not valid_plans:
        raise ValueError("实习计划列表中无有效 planId")

    pref = str(preferred_plan_id or "").strip()
    if pref:
        for p in valid_plans:
            if str(p.get("planId")) == pref:
                return p, f"命中显式指定 planId={pref}"

    cur_dt = now or datetime.now(SHANGHAI_TZ)
    today = (cur_dt.astimezone(SHANGHAI_TZ) if cur_dt.tzinfo else cur_dt).date()

    in_range = []
    for p in valid_plans:
        st = _parse_plan_date(p.get("startTime"))
        et = _parse_plan_date(p.get("endTime"))
        if st and et and st <= today <= et and p.get("state") not in ENDED_STATES:
            in_range.append((st, et, p))

    if in_range:
        in_range.sort(key=lambda item: (item[0], item[1]), reverse=True)
        chosen = in_range[0][2]
        return chosen, f"命中当前有效期内计划 ({chosen.get('startTime', '')[:10]}~{chosen.get('endTime', '')[:10]})"

    non_ended = [p for p in valid_plans if p.get("state") not in ENDED_STATES]
    pool = non_ended if non_ended else valid_plans
    if len(pool) > 1:
        pool_sorted = sorted(
            pool,
            key=lambda p: (str(p.get("endTime") or ""), str(p.get("startTime") or "")),
            reverse=True,
        )
        return pool_sorted[0], "按最新起止时间优选非结束计划"
    return pool[0], "默认选取首个可用计划"


def get_plan_id(user, token: str, sign: str):
    """查询并智能选择学生当前激活的实习计划 planId"""
    url = "https://api.moguding.net:9000/practice/plan/v3/getPlanByStu"
    data = {"state": ""}
    headers2 = build_standard_headers(
        token=token,
        sign=sign,
        extra={"user-agent": header_user_agent(user)},
    )
    res = requests.post(url=url, data=json.dumps(data), headers=headers2, verify=False, timeout=15)
    res_json = res.json()
    plans = res_json.get("data")
    if not plans:
        raise ValueError(f"获取实习计划失败: {res_json.get('msg', res.text)}")
    plan_brief = [
        {
            "planId": p.get("planId"),
            "state": p.get("state"),
            "startTime": p.get("startTime"),
            "endTime": p.get("endTime"),
        }
        for p in plans[:5]
        if isinstance(p, dict)
    ]
    preferred = (user.get("planId") if isinstance(user, dict) else None) or os.environ.get("PLAN_ID", "")
    chosen_plan, reason = select_active_plan(plans, preferred_plan_id=str(preferred or ""))
    print(f"[PLAN_INFO] 账号共 {len(plans)} 个实习计划: {plan_brief} -> 选中 {chosen_plan['planId']} ({reason})", flush=True)
    return chosen_plan["planId"]
