# -*- coding: utf-8 -*-
"""
公共请求头与客户端版本常量定义
"""

DART_USER_AGENT = "Dart/3.7 (dart:io)"
APP_VERSION = "6.0.0"
PROTOCOL_VERSION = "v6.0"


def header_user_agent(user=None):
    """返回统一客户端 User-Agent，并按需写入 user 字典"""
    ua = DART_USER_AGENT
    if user and isinstance(user, dict):
        user["user-agent"] = ua
    return ua


def build_standard_headers(token=None, user_id=None, sign=None, device="Android", extra=None):
    """构造工学云 v6.0 标准请求头"""
    headers = {
        "roleKey": "student",
        "rolekey": "student",
        "version": PROTOCOL_VERSION,
        "appversion": APP_VERSION,
        "device": device,
        "user-agent": DART_USER_AGENT,
        "accept-encoding": "gzip",
        "content-type": "application/json; charset=utf-8",
    }
    if user_id:
        headers["userid"] = str(user_id)
    if token:
        headers["authorization"] = token
    if sign:
        headers["sign"] = sign
    if extra and isinstance(extra, dict):
        headers.update(extra)
    return headers
