import os
from modules.account_config import ConfigError, load_users_with_validation

# 配置文件本地路径
config_path = "user.json"
# 环境变量名称
config_sys = "USER"


# 环境变量/本地配置加载器（委托 modules.account_config 唯一事实源，解析失败显式抛 ConfigError）
def load_config():
    full_config_path = os.path.join(config_path)
    print("\n>>>>>>>>>> 打卡任务启动! <<<<<<<<<<\n\n")
    dprint(
        "❗当前模式会输出隐私信息, 如您处于线上环境请为index.py文件内容设置debug=False"
    )
    loaded = load_users_with_validation(
        config_path=full_config_path,
        raise_on_all_invalid=True,
        quiet=False,
    )
    source = loaded.get("source", "none")
    if source != "none":
        print(f">>> 配置载入成功 (来源: {source}, 有效启用账号: {len(loaded['valid'])})\n")
    else:
        print(
            f"XXX 未找到配置信息，请检查是否设置了环境变量 USERS_JSON / {config_sys} / PHONE，或是本地文件路径 {config_path}!\n"
        )
    return loaded["valid"]


# 控制台输出, 此处的开关（布尔值）由主程序定义，否则默认不输出
def dprint(*args, **kwargs):
    if dprint.DEBUG:
        print(*args, **kwargs)


dprint.DEBUG = False
