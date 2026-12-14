# 🎓 GongXueYunPass - 工学云全自动打卡与周月报提交系统

[![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-Automated-green.svg)](https://github.com/lele050505/GongXueYunPass/actions)
[![Python Version](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-orange.svg)](LICENSE)
[![QQ Group](https://img.shields.io/badge/QQ%E4%BA%A4%E6%B5%81%E7%BE%A4-1128282535-12B7F5.svg)](#-%E5%BC%80%E5%8F%91%E4%B8%8E%E4%BA%A4%E6%B5%81)

> [!IMPORTANT]
> **重要声明**：本项目仅用于技术学习与开发研究使用，**不用于任何形式的售卖或商业牟利**。因使用或滥用本项目产生的一切后果均由使用者自行承担，项目作者不承担任何法律责任。

> 🚀 **全面适配工学云（蘑菇钉）最新 v6.0 API**。支持上下班双保险自动打卡、节假日跳过（周六保留）、周报问卷首项自动填写与历史去重延续、**短效动态代理自动重试与 30 分钟手机刷脸轮询断连保护**、微信/邮件/GitHub Issue 联动通知，纯 **GitHub Actions 云端 0 设备全托管**。

---

## 🌟 核心功能特性

- **⚡ 完整支持最新官方接口**：适配工学云/蘑菇钉 `v6.0` 协议，支持滑动拼图验证码识别、AES 加密鉴权、固定设备指纹及**跨次 AES 加密会话凭证缓存**（支持 12 小时软 TTL 主动续签、多线程原子写锁与遇 `401 token失效` 自动熔断重登重试）。
- **👥 多账户并发隔离与精准兜底**：
  - 支持通过 `USERS_JSON`（推荐，最高优先级）、`USER` 或旧版单账户 `PHONE` Secrets 配置；逐账号校验必填字段、坐标与重复手机号（保留首次配置、跳过重复项并告警），单账号配置坏或运行异常不拖垮其余账号；
  - 打卡状态按脱敏账号哈希独立落盘（`v2` 结构，兼容读取旧 `v1`），主打卡部分成功时，二次兜底仅补打未成功账号，已成功账号绝不重复打卡、不重复推送、不重复提交周月报；
  - 内置并发线程数封顶（`MAX_WORKERS`，默认 `3`）、账号间随机错峰启动、304 人脸核验按账号独立归属（多账号互不覆盖）与 PushPlus 按 `pushKey` 分组汇总；日志/推送/状态文件全链路手机号脱敏（`138****8000`）。
- **⏰ 智能定时与灵活策略**：
  - **上班打卡**：`09:17`（北京时间）主打卡 + `11:13` 二次兜底（前置检测当天上班未成功才启动，已成功则安装前秒跳过）。
  - **下班打卡**：`16:17`（北京时间）主打卡 + `18:23` 二次兜底（前置检测当天下班未成功才启动，已成功则安装前秒跳过；提前 1 小时以抵消 GitHub Actions 排队延迟）。
  - **节假日与周六策略**：优先查询稳定静态节假日 CDN，自动跳过法定节假日与周日（支持 `WORK_ON_SATURDAY` 开关控制周六是否打卡，默认开启）；内置 15~150 秒拟人化随机时间抖动与 GPS 坐标微漂移。
  - **手动按需触发**：支持在 GitHub Actions 选择 `mode`（`auto` / `clock` / `report`）、`sign_type`（`START` / `END`）和 `force_checkin`。
- **📝 周报 & 月报全自动提交（含三重防重复机制）**：
  - **三重防重复提交**：云端多维去重（周区间/周次名称/驼峰年月字段）+ 跨次脱敏本地幂等账本 + 写接口超时禁用盲重发并先复核服务端入库状态，彻底杜绝同一周期重复提交；
  - 自动读取学校最新的问卷模板并勾选首项（`optionEntity[0]`），支持未批阅周报缺失问卷的 `v3/update` 原位补填；
  - 支持内置高质量轮换模板，也支持配置 `GEMINI_API_KEY` / `AI_API_KEY` 智能生成。
- **🌐 国内代理与高可用容错（防 304 风控 + 自动探测降级）**：
  - 支持 `PROXY_URL`（静态/鉴权代理）与 `PROXY_API_URL`（动态短效代理提取 API）；
  - **安全隔离**：自动设置 `NO_PROXY` 排除 `api.github.com` / `github.com` 确保 Issue 通知直连，并在日志中自动对代理账密脱敏（`http://***@host:port`）；
  - **健康探测与熔断降级**：每次启动先做轻量代理连通探测，异常时自动降级为直连模式并附带告警通知，避免代理单点故障导致漏卡；运行过程中遇 `ProxyError` / `SSLEOFError` / `RemoteDisconnected` 自动清理连接池并退避重试；
  - 若使用固定公网 IP 的国内服务器中转白名单短效代理，可直接使用 [deploy/ecs_proxy_template.py](deploy/ecs_proxy_template.py)。
- **🛡️ 304 风控闭环：30 分钟长效轮询 + 手机直跳**：
  - 触发 304 安全风控时自动创建支付宝核验单并推送微信（PushPlus / Server酱）与 GitHub Issue 提醒；
  - 后台每 8 秒轮询检测长达 **30 分钟**（遇网络波动自动重建会话不中断，单号满 280 秒自动无缝续期并保留 **60 秒旧单号宽限期**；若触发「验证环境异常」则**立即废弃旧单号并自动换新通知**，无需死等 5 分钟），刷脸通过后数秒内自动入库并关闭 Issue。

---

## 🚀 快速上手部署（GitHub Actions 云端全托管）

### 1. Fork 本仓库并开启 Actions
1. 点击页面右上角 **Fork** 将本仓库复制到你的 GitHub 个人账号；
2. 进入 Fork 后的仓库，点击顶部导航栏的 **Actions**，开启工作流（Workflows）；
3. 如需启用微信备用中转跳转页，可在 **Settings** -> **Pages** 开启 GitHub Pages（源选 `main` 分支根目录，对应 `jump.html`）。

### 2. 配置 Repository Secrets（环境变量）
进入仓库的 **Settings** -> **Secrets and variables** -> **Actions**，点击 **New repository secret** 配置以下变量：

| Secret 键名 | 是否必填 | 说明 | 示例 |
| :--- | :--- | :--- | :--- |
| `USERS_JSON` | **多账户推荐** | 多账户 JSON 数组配置（最高优先级，字段同 `user.json.example`；配置后无需单账户字段） | 见下方多账户示例 |
| `USER` | 选填 | 次优先级 JSON 配置（兼容单对象 `{...}` 或数组 `[{...}]`） | `[{"phone":"13800138001",...}]` |
| `PHONE` | 单账户必填 | 旧版单账户工学云登录手机号（未配 `USERS_JSON`/`USER` 时生效） | `13800138000` |
| `PASSWORD` | **必填** | 工学云登录密码 | `your_password` |
| `PROVINCE` | **必填** | 打卡所在省份 | `浙江省` |
| `CITY` | **必填** | 打卡所在城市 | `杭州市` |
| `AREA` | **必填** | 打卡所在区/县 | `西湖区` |
| `ADDRESS` | **必填** | 打卡详细地址描述 | `杭州市西湖区XX科技园` |
| `LONGITUDE` | **必填** | 经度（精确到后 6 位） | `120.155070` |
| `LATITUDE` | **必填** | 纬度（精确到后 6 位） | `30.274085` |
| `DESCRIPTION`| 选填 | 打卡备注/签到描述 | `日常实习打卡` |
| `PUSHPLUS_TOKEN` | **建议** | PushPlus 微信推送 Token（[pushplus.plus](https://www.pushplus.plus/) 免费获取） | `your_pushplus_token` |
| `SENDKEY` | 选填 | Server酱 SendKey | `SCTxxxxxxxx` |
| `PROXY_URL` | 选填 | 国内 HTTP/SOCKS 代理地址（支持账密鉴权，避开海外 IP 风控） | `http://user:pass@proxy.example.com:18888` |
| `PROXY_API_URL` | 选填 | 动态代理提取 API 地址（返回 `ip:port`、`user:pass@ip:port` 或 JSON） | `https://api.example.com/getip` |
| `WORK_ON_SATURDAY` | 选填 | 周六是否打卡（默认 `true`，双休可设为 `false`） | `false` |
| `SMTP_USER` | 选填 | 邮件通知发件邮箱账号（不配则跳过邮件） | `sender@example.com` |
| `SMTP_PASSWORD` | 选填 | 邮箱授权码 / 应用专用密码 | `your_smtp_app_password` |
| `SMTP_RECIPIENT` | 选填 | 邮件通知收件人邮箱（默认同 `SMTP_USER`） | `receiver@example.com` |
| `SMTP_SERVER` | 选填 | SMTP 服务器地址（默认 `smtp.gmail.com`） | `smtp.qq.com` |
| `SMTP_PORT` | 选填 | SMTP 端口（默认 `465`） | `465` |
| `REPORT_START_DATE` | 选填 | 周报补交/问卷核查起始日期（默认自适应历史最新周次或近 30 天） | `2026-09-01` |
| `REPORT_START_MONTH` | 选填 | 月报补交起始月份（默认自适应历史最新月份或当月） | `2026-09` |
| `SESSION_CACHE_TTL` | 选填 | 会话缓存安全复用时长（秒，默认 `43200` 即 12 小时） | `43200` |
| `PAGES_JUMP_BASE_URL` | 选填 | 自定义支付宝跳转中转页 URL（默认自动按当前仓库拼接 GitHub Pages 地址） | `https://yourname.github.io/GongXueYunPass/jump.html` |
| `GEMINI_API_KEY` | 选填 | Google Gemini API Key（用于 AI 个性化撰写周月报，未配走内置模板库） | `AIza...` |
| `MAX_WORKERS` | 选填（推荐配在 `Variables`） | 多账户打卡并发线程数上限（默认 `3`，上限钳制为 `10`；优先读 `vars`，兼容 `secrets`） | `3` |
| `ACCOUNT_STAGGER_MIN` | 选填（推荐配在 `Variables`） | 多账户启动错峰最小间隔秒数（默认 `3`；优先读 `vars`，兼容 `secrets`） | `3` |
| `ACCOUNT_STAGGER_MAX` | 选填（推荐配在 `Variables`） | 多账户启动错峰最大间隔秒数（默认 `8`，上限钳制 `60`，设为 `0` 可关闭；优先读 `vars`，兼容 `secrets`） | `8` |
| `REPORT_ENABLED` | 选填（推荐配在 `Variables`） | 单账户模式周月报总开关（默认 `true`，优先读 `vars`，兼容 `secrets`；多账户请在每个账号内设置 `reportEnabled`） | `true` |

#### 多账户配置示例（`USERS_JSON` Secret，全部为假数据示例）
在仓库 **Settings -> Secrets and variables -> Actions** 中新增 `USERS_JSON`，填入如下 JSON 数组（也可参考 [user.json.example](user.json.example)）：

```json
[
  {
    "remark": "同学A",
    "phone": "13800138001",
    "password": "example_password_a",
    "province": "浙江省",
    "city": "杭州市",
    "area": "西湖区",
    "address": "浙江省 · 杭州市 · 西湖区XX科技园",
    "longitude": "120.155070",
    "latitude": "30.274085",
    "randomLocation": true,
    "enable": true,
    "reportEnabled": true,
    "desc": "日常实习打卡",
    "pushKey": "example_pushplus_token_a"
  },
  {
    "remark": "同学B",
    "phone": "13900139002",
    "password": "example_password_b",
    "province": "江苏省",
    "city": "南京市",
    "area": "鼓楼区",
    "address": "江苏省 · 南京市 · 鼓楼区XX软件园",
    "longitude": "118.769000",
    "latitude": "32.066000",
    "randomLocation": true,
    "enable": true,
    "reportEnabled": false,
    "desc": "日常实习打卡",
    "pushKey": "example_pushplus_token_b"
  }
]
```

> **🔄 从旧版单账户平滑迁移至多账户**：
> 1. **零改动向后兼容**：现有单账户用户如果不新增 `USERS_JSON` / `USER`，原有的 `PHONE` / `PASSWORD` / `PROVINCE` 等 Secrets 可原封不动继续稳定运行；legacy 单账户模式仅强制校验 `PHONE`/`PASSWORD`/经纬度，若 `PROVINCE`/`ADDRESS` 缺失仅输出告警并展示在汇总通知的「配置警告」中后继续执行（`USERS_JSON` 多账户模式则严格校验所有必填项）；
> 2. **平滑升级步骤**：将原单账户信息作为数组第 1 项、新增账号作为第 2..N 项写入 `USERS_JSON` Secret 即可生效（优先级：`USERS_JSON` > `USER` > `PHONE`）；手机号会自动归一化（去除空格/连字符与 `+86`/`86` 前缀，并校验为合法 11 位大陆手机号，归一化后去重）；
> 3. **防误掩盖保护**：配置校验在节假日判断与随机延迟之前执行；一旦设置了 `USERS_JSON` 或 `USER`，若 JSON 语法有误会立即明确报错并通知告警，**绝不静默退回单账户**；
> 4. **可按账号独立控制**：每个账号可单独设置 `enable`（启停，空串/省略默认 `true`）、`reportEnabled`（是否提交周月报，空串/省略默认 `true`）、`pushKey`（独立微信接收人：**省略该字段**时继承全局 `PUSHPLUS_TOKEN`，**显式设为 `""`** 表示该账号关闭 PushPlus 推送，不继承全局默认）以及 `planId`（多实习计划显式指定）；非敏感调优参数（`MAX_WORKERS`、`ACCOUNT_STAGGER_MIN/MAX`、`REPORT_ENABLED`）**优先读取 Repository Variables（`vars`）**，兼容旧 `Secrets`，超上限或非法值会输出 `[CONFIG_WARN]` 并钳制/回退默认值。

> **⚠️ 关于代理的说明**：工学云接口运行在 `https://api.moguding.net:9000`（非标准 9000 端口），且部分云厂商公网 IP 段可能被目标风控屏蔽或拦截；建议优先使用支持账密验证的国内住宅/家宽代理（`PROXY_API_URL`），或通过带固定公网 IP 的中转节点配合 [deploy/ecs_proxy_template.py](deploy/ecs_proxy_template.py) 转发白名单家宽 IP。

---

### 3. 打卡与人脸验证流程演示

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户 (手机)
    participant GH as GitHub Actions (云端)
    participant Proxy as 国内代理 / 中转节点
    participant GX as 工学云 API (:9000)
    participant WX as PushPlus / GitHub Issue
    participant Ali as 支付宝 (实名核验)

    Note over GH: 每天 09:17 / 11:13 / 16:17 / 18:23 自动触发
    GH->>Proxy: 发起打卡请求 (含断连自动重试)
    Proxy->>GX: 国内家宽出口请求打卡
    alt 无风控直过
        GX-->>GH: 返回打卡成功 200
        GH->>WX: 推送打卡成功通知
    else 触发 304 异地风控
        GX-->>GH: 返回 304 并下发 outRegisterNo
        GH->>WX: 推送核验链接 (微信/Issue 通知)
        Note over GH: 进入 30 分钟长效轮询 (每8秒检测，断连自愈+单号自动续期)
        User->>WX: 收到微信/邮件提醒
        User->>Ali: 点击链接跳转支付宝刷脸
        Ali-->>GX: 支付宝下发人脸核验通过凭证
        loop 轮询检测
            GH->>GX: 检查验证凭据状态
            GX-->>GH: 状态更新: 核验已通过 (200 OK)
        end
        GH-->>GH: 自动完成最终打卡入库
        GH->>WX: 更新并关闭通知 Issue，推送成功回执
    end
```

---

### 4. 手动测试运行
1. 进入仓库的 **Actions** 标签页；
2. 在左侧选择 **`GongXueYun Auto CheckIn & Report`**；
3. 点击右侧 **`Run workflow`**：
   - `mode`：可选 `auto`（打卡+周月报）、`clock`（仅打卡）、`report`（仅周月报）；
   - `sign_type`：可选填 `START`（上班）或 `END`（下班），留空则按当前时间自动判断；
   - `force_checkin`：设为 `true` 可强制跳过当日防重与随机延迟立即测试；
4. 点击绿色按钮开始运行，在任务日志中可实时查看脱敏后的运行详情与回执。

---

## 📁 项目目录结构

```text
GongXueYunPass/
├── gongxueyun_auto.py         # 主入口（定时调度、代理探活与重试、打卡与周月报编排）
├── compat_adapter.py          # 环境变量与多账号配置兼容适配
├── modules/                   # 核心业务模块
│   ├── checkin_state.py       # 二次兜底前置门禁 & 周月报脱敏本地幂等账本
│   ├── get_login_token.py     # 登录滑块识别、固定设备指纹与加密会话缓存
│   ├── send_sign_in.py        # 签到核心与 GPS 拟真微漂移
│   ├── save_user_info.py      # 打卡提交与 304 支付宝 30 分钟长效轮询
│   ├── report_manager.py      # 周/月报多维去重、问卷自动填写与异常复核
│   └── holiday_filter.py      # 法定节假日 CDN 检测与周六开关
├── deploy/
│   └── ecs_proxy_template.py  # 固定 IP 中转鉴权代理模板（适用于白名单动态短效 IP）
├── tests/
│   └── test_compat.py         # 单元测试套件
└── .github/workflows/         # clock.yml（自动打卡调度）与 ci.yml（自动化测试）
```

---

## 🧪 本地开发与测试

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

---

## 📄 免责声明

1. **仅限技术学习与开发研究**：本项目仅用于技术学习、研究 Python 接口调用、自动化工作流及 GitHub Actions 流程编排使用。
2. **严禁售卖与商业用途**：本项目完全开源免费，**不用于任何形式的售卖、代跑或商业牟利**，严禁将其用于任何违法违规用途。
3. **合规使用义务**：请严格遵守所在高校、实习单位及相关平台的规章制度。
4. **免责条款**：任何个人或组织使用、修改、分发本项目所产生的一切直接或间接后果均由使用者本人自行承担，项目作者及贡献者**不承担任何法律责任**。

---

## 💬 开发与交流

- **QQ 开发交流群**：`1128282535`（欢迎加入交流项目开发、部署排障与功能建议）
- **隐私提醒**：在群内或 Issue 提问时，请务必对手机号、密码、Token、代理账密与真实定位做好脱敏处理。

---

## ☕ 开发赞助（纯属自愿）

本项目完全开源免费，所有功能均可自由学习与使用。如果你觉得本项目对你的学习或开发有所帮助，欢迎凭个人意愿自愿请作者喝杯咖啡，支持项目持续维护与更新（赞助纯属自愿，不附带任何商业售卖或强制义务）：

<p align="left">
  <img src="assets/sponsor_wechat.jpg" alt="微信开发赞助码" width="240" />
</p>

---

## 🤝 致谢与贡献

- 感谢开源社区对工学云/蘑菇钉 API 协议及加解密算法研究的先驱贡献者。
- 欢迎提交 Issue 与 Pull Request 共同改进！
