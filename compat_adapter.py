import os
import requests
from modules.account_config import (
    ConfigError,
    format_account_label,
    get_account_hash,
    load_users_with_validation as _load_users_core,
    mask_phone,
    normalize_phone,
    parse_bool_flag,
    redact_sensitive_text,
    validate_and_normalize_users,
    validate_coordinates,
)

_LAST_LOAD_REPORT = {"valid": [], "disabled": [], "invalid": [], "warnings": [], "source": "none"}


def get_last_invalid_users() -> list:
    """返回最近一次配置校验中被跳过的不合法/重复账号列表（已脱敏）"""
    return list(_LAST_LOAD_REPORT.get("invalid") or [])


def get_last_warnings() -> list:
    """返回最近一次配置校验产生的降级警告列表（已脱敏）"""
    return list(_LAST_LOAD_REPORT.get("warnings") or [])


def send_serverchan(sendkey, title, content):
    if not sendkey:
        return None
    url = f"https://sctapi.ftqq.com/{sendkey}.send"
    data = {
        "title": title,
        "desp": content,
    }
    try:
        res = requests.post(url, data=data, timeout=10)
        return res.json()
    except Exception as e:
        print(f"Server酱推送失败: {redact_sensitive_text(str(e), [sendkey])}")
        return None


def notify_all(title, content):
    sendkey = (os.environ.get("SENDKEY") or "").strip()
    if sendkey:
        send_serverchan(sendkey, title, content)


def load_users_with_validation(config_path: str = "user.json") -> dict:
    """委托 modules.account_config 加载并校验配置，同时缓存本次校验报告供主流程汇总"""
    global _LAST_LOAD_REPORT
    _LAST_LOAD_REPORT = {"valid": [], "disabled": [], "invalid": [], "warnings": [], "source": "none"}
    result = _load_users_core(
        config_path=config_path,
        raise_on_all_invalid=True,
        quiet=False,
    )
    _LAST_LOAD_REPORT = dict(result)
    return result


def ensure_user_env(config_path: str = "user.json") -> list:
    """
    兼容入口：按 USERS_JSON > USER > user.json > PHONE 加载并校验账号，返回所有有效启用账号列表。
    当 USERS_JSON / USER 已设置但解析失败或全部账号均无效时，显式抛出 ConfigError。
    """
    loaded = load_users_with_validation(config_path=config_path)
    return loaded["valid"]
