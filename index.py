# -*- coding: utf-8 -*-
"""
云函数 / Serverless 标准无副作用入口（仅导出 handler，导入时不自动触发任务）
"""
import gongxueyun_auto


def handler(event=None, context=None):
    """云函数标准入口函数，复用主调度流程"""
    mode = "auto"
    if isinstance(event, dict) and event.get("mode"):
        mode = str(event["mode"])
    return gongxueyun_auto.run_task(mode=mode)


if __name__ == "__main__":
    handler()
