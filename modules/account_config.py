# -*- coding: utf-8 -*-
"""
纯标准库账号配置与脱敏唯一事实源模块：
统一承载配置优先级（USERS_JSON > USER > 本地 user.json > legacy PHONE）、
手机号归一化、脱敏/账号哈希、逐账号字段与坐标校验、重复账号去重及坏账号隔离。
不依赖任何第三方库，可供 GitHub Actions 门禁步骤在安装依赖前直接调用。
"""
import hashlib
import json
import os
import re

_CN_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[\s\-]*)?(1[3-9]\d)[\s\-]*\d{4}[\s\-]*(\d{4})(?!\d)")
_VALID_CN_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")


class ConfigError(ValueError):
    """账号配置解析或整体校验失败时抛出，避免静默回退掩盖配置错误"""


def normalize_phone(phone) -> str:
    """
    归一化手机号：
    1. 去除所有空白字符与连字符 '-'；
    2. 去掉 +86 或 13 位 86 前缀，统一归一为 11 位大陆手机号；
    3. 其他非标准格式返回清理空白/连字符后的原始字符串。
    """
    s = re.sub(r"[\s\-]+", "", str(phone or ""))
    if not s:
        return ""
    if s.startswith("+86") and len(s) == 14 and s[3:].isdigit():
        return s[3:]
    if s.startswith("86") and len(s) == 13 and s.isdigit():
        return s[2:]
    return s


def mask_phone(phone) -> str:
    """将手机号归一化后脱敏为 138****8000 形式，确保日志、推送与状态文件不出现明文手机号"""
    s = normalize_phone(phone)
    if not s:
        return "***"
    if len(s) >= 7:
        return f"{s[:3]}****{s[-4:]}"
    if len(s) >= 5:
        return f"{s[:2]}***{s[-2:]}"
    return "***"


def format_account_label(remark="", phone="") -> str:
    """格式化脱敏账号展示标签 [备注/138****8000]"""
    r = str(remark or "").strip() or "Default"
    return f"[{r}/{mask_phone(phone)}]"


def get_account_hash(phone: str) -> str:
    """生成稳定的 12 位脱敏账号哈希键（先归一化手机号，不含明文手机号）"""
    p_str = normalize_phone(phone)
    return hashlib.sha256(f"gxy_acc:{p_str}".encode("utf-8")).hexdigest()[:12]


def redact_sensitive_text(text: str, secrets_list=None) -> str:
    """对输出文本兜底脱敏：遮蔽大陆手机号与传入的密码/token/pushKey"""
    out = str(text or "")
    for sec in secrets_list or ():
        s = str(sec or "").strip()
        if len(s) >= 4 and s in out:
            out = out.replace(s, "***")
    out = _CN_PHONE_RE.sub(r"\1****\2", out)
    return out


def parse_bool_flag(val, default=True):
    """宽容解析布尔开关；None 或空字符串按默认处理，非法值返回 None 供校验报错"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm == "":
            return default
        if norm in ("true", "1", "yes", "on"):
            return True
        if norm in ("false", "0", "no", "off"):
            return False
    return None


def validate_coordinates(longitude, latitude) -> bool:
    """校验经纬度是否为合法数值且在合理地理范围内"""
    if longitude is None or latitude is None:
        return False
    lon_s = str(longitude).strip()
    lat_s = str(latitude).strip()
    if not lon_s or not lat_s:
        return False
    try:
        lon = float(lon_s)
        lat = float(lat_s)
        return -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0
    except (ValueError, TypeError):
        return False


def _parse_json_users(raw_text: str, source_name: str) -> list:
    """解析 JSON 格式的多账户配置（支持数组或单个对象）；非法或空配置显式抛 ConfigError"""
    try:
        data = json.loads(raw_text)
    except Exception as exc:
        raise ConfigError(f"{source_name} JSON 格式解析失败: {exc}") from exc

    if isinstance(data, dict):
        if not data:
            raise ConfigError(f"{source_name} 不能为空对象")
        return [data]
    if isinstance(data, list):
        if len(data) == 0:
            raise ConfigError(f"{source_name} 不能为空数组")
        return data
    raise ConfigError(f"{source_name} 必须是 JSON 数组或对象，当前类型为 {type(data).__name__}")


def _build_legacy_single_user() -> list:
    """兼容旧版单账户环境变量（PHONE/PASSWORD/PROVINCE/...）"""
    phone = normalize_phone(os.environ.get("PHONE"))
    if not phone:
        return []

    lon = (os.environ.get("LONGITUDE") or "").strip()
    lat = (os.environ.get("LATITUDE") or "").strip()
    if lon and lat and not validate_coordinates(lon, lat):
        print(f"警告: 经纬度格式不正确 (LONGITUDE={lon}, LATITUDE={lat})", flush=True)

    report_enabled_raw = os.environ.get("REPORT_ENABLED")
    report_enabled = parse_bool_flag(report_enabled_raw, default=True)
    if report_enabled is None:
        report_enabled = True

    user_config = {
        "remark": (os.environ.get("DESCRIPTION") or "").strip() or "Default",
        "phone": phone,
        "password": os.environ.get("PASSWORD", ""),
        "province": os.environ.get("PROVINCE", ""),
        "city": os.environ.get("CITY", ""),
        "area": os.environ.get("AREA", ""),
        "address": os.environ.get("ADDRESS", ""),
        "longitude": lon,
        "latitude": lat,
        "randomLocation": True,
        "enable": True,
        "reportEnabled": report_enabled,
        "desc": os.environ.get("DESCRIPTION", ""),
        "pushKey": (os.environ.get("PUSHPLUS_TOKEN") or os.environ.get("SECRET") or "").strip(),
    }
    return [user_config]


def _resolve_item_push_key(item: dict, default_push_key: str) -> tuple[str, bool]:
    """
    解析单账号 pushKey：
    - 仅当字段缺失（"pushKey" not in item）时继承全局默认 default_push_key；
    - 显式设置 "pushKey": ""（或 None）时保留空串表示该账号关闭 PushPlus 推送。
    返回 (push_key, is_explicit)
    """
    if "pushKey" in item:
        raw_pk = item.get("pushKey")
        return (str(raw_pk).strip() if raw_pk is not None else ""), True
    return str(default_push_key or "").strip(), False


def validate_and_normalize_users(
    raw_users: list,
    default_push_key: str = "",
    legacy_mode: bool = False,
) -> dict:
    """
    逐账号校验必填字段、坐标、enable/reportEnabled 与归一化手机号去重：
    - 多账户 JSON 模式（legacy_mode=False）：严格校验 phone/password/province/address/longitude/latitude；
    - 旧版单账户模式（legacy_mode=True）：强制校验 phone/password/经纬度，province/address 缺失仅降级告警继续；
    - 重复 phone 策略：手机号归一化后保留首次出现的有效账号，后续重复项跳过并标注原因；
    - pushKey 显式置空 "" 表示该账号不推送，仅字段缺失时继承全局默认。
    """
    valid_users = []
    disabled_users = []
    invalid_users = []
    warnings = []
    seen_phones = set()

    required_fields = (
        ("phone", "password", "longitude", "latitude")
        if legacy_mode
        else ("phone", "password", "province", "address", "longitude", "latitude")
    )

    for idx, item in enumerate(raw_users or []):
        fallback_remark = f"账号#{idx + 1}"
        if not isinstance(item, dict):
            invalid_users.append(
                {
                    "index": idx,
                    "label": f"[{fallback_remark}/***]",
                    "remark": fallback_remark,
                    "pushKey": default_push_key,
                    "reason": f"第 {idx + 1} 项配置不是 JSON 对象",
                }
            )
            continue

        norm_phone = normalize_phone(item.get("phone"))
        raw_remark = str(item.get("remark") or item.get("desc") or "").strip() or fallback_remark
        label = format_account_label(raw_remark, norm_phone)
        item_push_key, pk_explicit = _resolve_item_push_key(item, default_push_key)

        enable_flag = parse_bool_flag(item.get("enable", True), default=True)
        if enable_flag is None:
            invalid_users.append(
                {
                    "index": idx,
                    "label": label,
                    "remark": raw_remark,
                    "pushKey": item_push_key,
                    "reason": "enable 字段必须为布尔值(true/false)",
                }
            )
            continue

        if not enable_flag:
            disabled_item = dict(item)
            disabled_item["remark"] = raw_remark
            disabled_item["phone"] = norm_phone
            disabled_item["enable"] = False
            disabled_item["account_hash"] = get_account_hash(norm_phone) if norm_phone else ""
            disabled_item["label"] = label
            disabled_users.append(disabled_item)
            continue

        report_flag = parse_bool_flag(item.get("reportEnabled", True), default=True)
        if report_flag is None:
            invalid_users.append(
                {
                    "index": idx,
                    "label": label,
                    "remark": raw_remark,
                    "pushKey": item_push_key,
                    "reason": "reportEnabled 字段必须为布尔值(true/false)",
                }
            )
            continue

        missing = []
        for f in required_fields:
            if f == "phone":
                if not norm_phone:
                    missing.append("phone")
            elif item.get(f) is None or not str(item.get(f)).strip():
                missing.append(f)
        if missing:
            invalid_users.append(
                {
                    "index": idx,
                    "label": label,
                    "remark": raw_remark,
                    "pushKey": item_push_key,
                    "reason": f"缺少必填字段: {', '.join(missing)}",
                }
            )
            continue

        if not _VALID_CN_PHONE_RE.match(norm_phone):
            invalid_users.append(
                {
                    "index": idx,
                    "label": label,
                    "remark": raw_remark,
                    "pushKey": item_push_key,
                    "reason": "手机号格式无效（归一化后需为 11 位大陆手机号 ^1[3-9]\\d{9}$）",
                }
            )
            continue

        if not validate_coordinates(item.get("longitude"), item.get("latitude")):
            invalid_users.append(
                {
                    "index": idx,
                    "label": label,
                    "remark": raw_remark,
                    "pushKey": item_push_key,
                    "reason": "经纬度格式或范围无效(longitude需在[-180,180], latitude需在[-90,90])",
                }
            )
            continue

        if norm_phone in seen_phones:
            invalid_users.append(
                {
                    "index": idx,
                    "label": label,
                    "remark": raw_remark,
                    "pushKey": item_push_key,
                    "reason": f"重复手机号({mask_phone(norm_phone)})，已跳过并保留首次配置",
                }
            )
            continue

        if legacy_mode:
            soft_missing = [
                f for f in ("province", "address") if item.get(f) is None or not str(item.get(f)).strip()
            ]
            if soft_missing:
                warn_msg = f"{label} legacy 单账户模式缺少 {', '.join(soft_missing)}，已降级告警并继续执行"
                warnings.append(warn_msg)

        seen_phones.add(norm_phone)
        normalized = dict(item)
        normalized["remark"] = raw_remark
        normalized["phone"] = norm_phone
        normalized["password"] = str(item.get("password") or "")
        normalized["province"] = str(item.get("province") or "").strip()
        normalized["city"] = str(item.get("city") or "").strip()
        normalized["area"] = str(item.get("area") or "").strip()
        normalized["address"] = str(item.get("address") or "").strip()
        normalized["longitude"] = str(item.get("longitude") or "").strip()
        normalized["latitude"] = str(item.get("latitude") or "").strip()
        normalized["desc"] = str(item.get("desc") or "").strip()
        normalized["enable"] = True
        normalized["reportEnabled"] = report_flag
        normalized["pushKey"] = item_push_key
        normalized["_push_key_explicit"] = pk_explicit
        normalized["account_hash"] = get_account_hash(norm_phone)
        normalized["label"] = label
        if "randomLocation" not in normalized:
            normalized["randomLocation"] = True
        valid_users.append(normalized)

    return {
        "valid": valid_users,
        "disabled": disabled_users,
        "invalid": invalid_users,
        "warnings": warnings,
    }


def load_users_with_validation(
    config_path: str = "user.json",
    raise_on_all_invalid: bool = True,
    quiet: bool = False,
) -> dict:
    """
    按唯一优先级加载并校验账号配置（绝不回写修改 os.environ['USER']）：
    1. USERS_JSON 环境变量（最高优先级，解析失败直接抛 ConfigError，不回退）
    2. USER 环境变量（解析失败直接抛 ConfigError，不回退）
    3. 本地 user.json（存在但解析失败直接抛 ConfigError）
    4. legacy 单账户 PHONE/... 环境变量
    返回 {"valid": [...], "disabled": [...], "invalid": [...], "warnings": [...], "source": str}
    """
    default_push_key = (os.environ.get("PUSHPLUS_TOKEN") or os.environ.get("SECRET") or "").strip()

    raw_users = None
    source = "none"

    users_json_env = os.environ.get("USERS_JSON")
    if users_json_env is not None and users_json_env.strip():
        raw_users = _parse_json_users(users_json_env, "USERS_JSON")
        source = "USERS_JSON"
    else:
        user_env = os.environ.get("USER")
        if user_env is not None and user_env.strip():
            raw_users = _parse_json_users(user_env, "USER")
            source = "USER"
        elif config_path and os.path.exists(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    raw_text = f.read()
            except Exception as exc:
                raise ConfigError(f"读取本地配置文件 {config_path} 失败: {exc}") from exc
            raw_users = _parse_json_users(raw_text, config_path)
            source = config_path
        else:
            raw_users = _build_legacy_single_user()
            source = "PHONE" if raw_users else "none"

    if not raw_users:
        if not quiet:
            print("提示: 未检测到 USERS_JSON / USER / PHONE 环境变量配置。已跳过打卡流程以避免报错。", flush=True)
        return {"valid": [], "disabled": [], "invalid": [], "warnings": [], "source": "none"}

    result = validate_and_normalize_users(
        raw_users,
        default_push_key=default_push_key,
        legacy_mode=(source == "PHONE"),
    )
    result["source"] = source

    if not quiet:
        for warn in result["warnings"]:
            print(f"[CONFIG_WARN] {warn}", flush=True)
        for bad in result["invalid"]:
            print(f"[CONFIG_WARN] {bad['label']} 配置校验失败（已跳过）: {bad['reason']}", flush=True)

    if raise_on_all_invalid and not result["valid"] and result["invalid"]:
        reasons = "; ".join(f"{b['label']}: {b['reason']}" for b in result["invalid"])
        raise ConfigError(f"全部账号配置均校验失败（来源: {source}）: {reasons}")

    return result
