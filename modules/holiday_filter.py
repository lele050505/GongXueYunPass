import json
import os
from datetime import datetime, timezone, timedelta

shanghai_tz = timezone(timedelta(hours=8))
HOLIDAYS_DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "holidays_cn.json")
_WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _is_saturday_workday_enabled():
    """读取周六是否打卡开关（默认开启，可通过 WORK_ON_SATURDAY=false 关闭）"""
    val = (os.getenv("WORK_ON_SATURDAY") or "true").strip().lower()
    return val not in ("0", "false", "no")


def _to_shanghai_datetime(dt=None):
    """统一转换为北京时间（UTC+8）；naive datetime 视为北京时间"""
    if dt is None:
        return datetime.now(shanghai_tz)
    if dt.tzinfo is not None:
        return dt.astimezone(shanghai_tz)
    return dt


def _load_holiday_data(data_file=None):
    """加载仓库内维护的中国法定节假日与调休补班 JSON 配置"""
    path = data_file or HOLIDAYS_DATA_FILE
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("years"), dict):
        raise ValueError("节假日 JSON 格式无效：缺少 years 字典")
    return data


def _evaluate_weekend_or_holiday(is_off_day, holiday_name, weekday, weekday_name, work_on_saturday):
    """
    根据节假日标记与星期几统一判断今日是否执行打卡。
    优先级：
    1. 法定调休补班日（is_off_day=False 且有 holiday_name）> 一切休息规则（补班周日/周六必须正常打卡）
    2. 法定节假日放假（is_off_day=True）> 跳过打卡
    3. 普通周日（weekday == 6）> 跳过打卡
    4. 普通周六（weekday == 5）> 按 WORK_ON_SATURDAY 开关决定（默认打卡）
    5. 普通工作日（周一至周五）> 正常打卡
    """
    if not is_off_day and holiday_name:
        return True, f"今日为法定调休工作日【{holiday_name}补班】（{weekday_name}），正常打卡"
    if is_off_day:
        return False, f"今日为法定节假日【{holiday_name or '节日'}放假】（{weekday_name}），自动跳过打卡"
    if weekday == 6:
        return False, "今日为周日休息日，自动跳过打卡"
    if weekday == 5:
        if work_on_saturday:
            return True, "今日为周六（按配置正常打卡）"
        return False, "今日为周六休息日（WORK_ON_SATURDAY=false），自动跳过打卡"
    return True, f"今日为工作日（{weekday_name}），正常打卡"


def check_workday_status(dt=None, data_file=None):
    """
    检查指定日期（按北京时间 UTC+8）是否需要打卡：
    - 数据源：仓库内本地 JSON（modules/holidays_cn.json），按国务院办公厅正式放假通知维护，
      零外部网络依赖、零第三方库依赖、离线可用。
    - 判定优先级：调休补班日 > 法定节假日 > 周日跳过 > 周六开关 > 普通工作日。
    - Fail-open 策略：当节假日文件缺失、JSON 损坏、字段格式异常或目标年份尚未收录（数据过期）时，
      无法排除当日为国务院调休补班日的可能，遵循「宁可打不可漏打」原则，统一 fail-open 返回 True 正常打卡。
    """
    target_dt = _to_shanghai_datetime(dt)
    date_str = target_dt.strftime("%Y-%m-%d")
    year_str = str(target_dt.year)
    weekday = target_dt.weekday()  # 0=周一, ..., 5=周六, 6=周日
    weekday_name = _WEEKDAY_NAMES[weekday]
    work_on_saturday = _is_saturday_workday_enabled()

    try:
        data = _load_holiday_data(data_file=data_file)
        year_entry = data["years"].get(year_str)
        if not isinstance(year_entry, dict):
            # Fail-open：目标年份未收录（数据过期/尚未更新），无法确认是否调休补班，默认正常打卡（宁可打不可漏打）
            msg = f"节假日数据未覆盖 {year_str} 年（fail-open），默认正常打卡"
            print(f"[HOLIDAY_CHECK_WARN] {msg}", flush=True)
            return True, msg

        holidays = year_entry.get("holidays")
        workdays = year_entry.get("workdays")
        if not isinstance(holidays, dict) or not isinstance(workdays, dict):
            raise ValueError(f"{year_str} 年节假日配置缺少 holidays/workdays 字典")
    except Exception as e:
        # Fail-open：配置文件缺失、解析失败或结构异常时默认正常打卡（宁可打不可漏打）
        msg = f"节假日数据加载异常（fail-open）: {e}，默认正常打卡"
        print(f"[HOLIDAY_CHECK_WARN] {msg}", flush=True)
        return True, msg

    # 1. 调休补班日优先级最高（补班的周日/周六必须正常打卡）
    if date_str in workdays:
        return _evaluate_weekend_or_holiday(False, str(workdays[date_str] or "调休"), weekday, weekday_name, work_on_saturday)

    # 2. 法定节假日放假
    if date_str in holidays:
        return _evaluate_weekend_or_holiday(True, str(holidays[date_str] or "节假日"), weekday, weekday_name, work_on_saturday)

    # 3. 常规周末与工作日判断（周日跳过，周六按 WORK_ON_SATURDAY，周一至周五正常打卡）
    return _evaluate_weekend_or_holiday(False, "", weekday, weekday_name, work_on_saturday)
