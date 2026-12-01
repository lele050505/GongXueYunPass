import os
import threading
from datetime import datetime, timezone, timedelta
from modules.msg_pusher import push_to_pushplus
from modules.load_config import dprint
from modules.send_sign_in import (
    send_sign_in,
    global_sign_results,
    global_sign_outcomes,
    gmt_time,
)

shanghai_tz = timezone(timedelta(hours=8))


# 并发签到
def send_sign_in_threading(users):
    global_sign_results.clear()
    global_sign_outcomes.clear()
    threads = []
    for user in users:
        if not user["enable"]:
            continue
        thread = threading.Thread(target=send_sign_in, args=(user, 10))
        threads.append(thread)
        thread.start()

    # 等待所有线程完成
    for thread in threads:
        thread.join()

    # 若为二次兜底任务且服务端复核全部账号今日均已打过卡，静默跳过重复 PushPlus 推送
    is_fallback = os.environ.get("IS_FALLBACK_RUN", "").strip().lower() in ("1", "true", "yes")
    if (
        is_fallback
        and global_sign_outcomes
        and all(item.get("status") == "already_signed" for item in global_sign_outcomes)
    ):
        print("[FALLBACK] 服务端复核全部账号今日均已打卡，静默跳过重复推送", flush=True)
        return list(global_sign_results)

    # 统一推送消息
    push_messages = {}
    for result in global_sign_results:
        for user in users:
            if f"[{user.get('remark', '')}/{user['phone']}" in result:
                pushKey = user["pushKey"]
                push_messages.setdefault(pushKey, []).append(result)
                break

    now_str = datetime.now(shanghai_tz).strftime('%Y-%m-%d %H:%M:%S')
    for pushKey, messages in push_messages.items():
        users_with_same_pushkey = [user for user in users if user["pushKey"] == pushKey]
        title = "工学云打卡通知"
        title += f"[{len([m for m in messages if '成功' in m])}/{len(messages)}]"
        content = "".join(messages)
        content += f"\n打卡时间: {now_str}\n"
        try:
            push_to_pushplus(users_with_same_pushkey, title, content, pushKey)
        except Exception as e:
            print(f"推送失败, 错误原因请在主程序设置debug=True后重新运行程序查看。")
            dprint(f"{str(e)}")

    return list(global_sign_results)
