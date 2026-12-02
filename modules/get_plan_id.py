import json
import requests
import urllib3
from modules.map_headers import build_standard_headers, header_user_agent

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def get_plan_id(user, token: str, sign: str):
    """查询学生当前激活的实习计划 planId"""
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
    print(f"[PLAN_INFO] 账号共 {len(plans)} 个实习计划: {plan_brief}", flush=True)
    return plans[0]["planId"]
