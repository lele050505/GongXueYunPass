import json
import os
import urllib.request
from datetime import datetime, timezone, timedelta

shanghai_tz = timezone(timedelta(hours=8))
# 公历固定法定假日兜底表（所有外部节假日接口均不可达时的安全保护）
FALLBACK_FIXED_HOLIDAYS = {
    "01-01": "元旦",
    "05-01": "劳动节",
    "10-01": "国庆节",
    "10-02": "国庆节",
    "10-03": "国庆节",
}


def _is_saturday_workday_enabled():
    """读取周六是否打卡开关（默认开启，可通过 WORK_ON_SATURDAY=false 关闭）"""
    val = (os.getenv("WORK_ON_SATURDAY") or "true").strip().lower()
    return val not in ("0", "false", "no")


def _evaluate_weekend_or_holiday(is_off_day, holiday_name, weekday, weekday_name, work_on_saturday):
    """根据节假日标记与星期几统一判断今日是否执行打卡"""
    if is_off_day:
        return False, f"今日为法定节假日【{holiday_name or '节日'}放假】，自动跳过打卡"
    if holiday_name:
        return True, f"今日为法定调休工作日【{holiday_name}补班】，正常打卡"
    if weekday == 6:
        return False, "今日为周日休息日，自动跳过打卡"
    if weekday == 5:
        if work_on_saturday:
            return True, "今日为周六（按配置正常打卡）"
        return False, "今日为周六休息日（WORK_ON_SATURDAY=false），自动跳过打卡"
    return True, f"今日为工作日（{weekday_name}），正常打卡"


def check_workday_status(dt=None):
    """
    检查指定日期是否需要打卡（支持法定节假日跳过、调休补班识别及周六开关）：
    数据源按稳定性排序：
    1. jsDelivr CDN (NateScarlet/holiday-cn) —— 对 GitHub Actions 海外节点最稳定
    2. jiejiariapi.com
    3. timor.tech
    4. 本地星期兜底规则
    """
    if dt is None:
        dt = datetime.now(shanghai_tz)

    date_str = dt.strftime("%Y-%m-%d")
    weekday = dt.weekday()  # 0=周一, ..., 5=周六, 6=周日
    weekday_name = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][weekday]
    work_on_saturday = _is_saturday_workday_enabled()

    # 1. 优先从 jsDelivr 静态 CDN 查询中国节假日 JSON（海外节点低延迟且无 403）
    try:
        req = urllib.request.Request(
            f"https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{dt.year}.json",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            days = data.get("days") if isinstance(data, dict) else None
            if isinstance(days, list):
                for item in days:
                    if item.get("date") == date_str:
                        return _evaluate_weekend_or_holiday(
                            bool(item.get("isOffDay", False)),
                            item.get("name", ""),
                            weekday,
                            weekday_name,
                            work_on_saturday,
                        )
                return _evaluate_weekend_or_holiday(False, "", weekday, weekday_name, work_on_saturday)
    except Exception as e:
        print(f"[HOLIDAY_API_WARN] holiday-cn CDN 请求失败: {e}，尝试备用接口...", flush=True)

    # 2. 尝试从 jiejiariapi.com 备用接口查询
    try:
        req = urllib.request.Request(
            f"https://api.jiejiariapi.com/v1/holidays/{dt.year}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                day_info = data.get(date_str)
                if day_info:
                    return _evaluate_weekend_or_holiday(
                        bool(day_info.get("isOffDay", False)),
                        day_info.get("name", "节假日"),
                        weekday,
                        weekday_name,
                        work_on_saturday,
                    )
                if data:
                    return _evaluate_weekend_or_holiday(False, "", weekday, weekday_name, work_on_saturday)
    except Exception as e:
        print(f"[HOLIDAY_API_WARN] jiejiariapi API 请求失败: {e}，尝试备用接口...", flush=True)

    # 3. 尝试从 timor.tech 查询
    try:
        req = urllib.request.Request(
            f"https://timor.tech/api/holiday/info/{date_str}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("code") == 0 and "type" in data:
                t = data["type"].get("type")
                holiday_info = data.get("holiday")
                holiday_name = holiday_info.get("name", "") if holiday_info else ""
                if t == 2:
                    return False, f"今日为法定节假日【{holiday_name or '节日'}放假】，自动跳过打卡"
                if t == 3:
                    return True, f"今日为法定调休工作日【{holiday_name or '补班'}】，正常打卡"
                return _evaluate_weekend_or_holiday(False, "", weekday, weekday_name, work_on_saturday)
    except Exception as e:
        print(f"[HOLIDAY_API_WARN] timor.tech API 请求失败: {e}，启用内置兜底规则...", flush=True)

    # 4. 兜底本地规则（若所有外部 API 均不可达）
    mm_dd = dt.strftime("%m-%d")
    if mm_dd in FALLBACK_FIXED_HOLIDAYS:
        return False, f"今日为法定节假日【{FALLBACK_FIXED_HOLIDAYS[mm_dd]}放假】（本地兜底规则），自动跳过打卡"
    if weekday == 6:
        return False, "今日为周日休息日（本地规则），自动跳过打卡"
    if weekday == 5:
        if work_on_saturday:
            return True, "今日为周六（本地规则，按配置正常打卡）"
        return False, "今日为周六休息日（本地规则，WORK_ON_SATURDAY=false），自动跳过打卡"
    return True, f"今日为常规工作日（本地规则，{weekday_name}），正常打卡"
