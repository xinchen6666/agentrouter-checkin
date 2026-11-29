<div align="center">

# agentrouter-checkin

**面向个人自用的 AgentRouter / AnyRouter 保守核验签到管理台**

基于 FastAPI · SQLite WAL · 本地 HTMX 构建的轻量单实例控制台，内置全密文凭据保险箱、零盲目重放核验引擎与飞书 / Telegram 双向控制

[![CI Status](https://github.com/xinchen6666/agentrouter-checkin/actions/workflows/ci.yml/badge.svg)](https://github.com/xinchen6666/agentrouter-checkin/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/xinchen6666/agentrouter-checkin?include_prereleases&label=Release&color=0d9488)](https://github.com/xinchen6666/agentrouter-checkin/releases)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Docker](https://img.shields.io/badge/Docker-Compose_v2-2496ED?logo=docker&logoColor=white)](compose.yaml)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](LICENSE)

[**5 分钟快速部署**](#-5-分钟快速部署docker-compose) · [**账号与代理接入**](#-账号接入指南) · [**飞书 / TG 机器人**](#-飞书与-telegram-双向控制) · [**生产部署手册**](docs/DEPLOYMENT.md) · [**技术架构**](docs/ARCHITECTURE.md) · [**安全边界**](SECURITY.md)

</div>

---

> [!IMPORTANT]
> **版本状态：`v0.1.0a1`（Alpha 开发预览版 · Python 模块名 `checkin_app`）**
> 本版本已完成 **379 项全离线回归测试**（涵盖协议核验、真实 WAL 并发竞争、`os._exit` 硬崩溃恢复、全新虚拟环境哈希锁打包及只读容器 `seccomp` 沙箱冒烟）。部署上线后的连通性探测与 7 天观察步骤请参阅 **[生产部署与上线验收指南](docs/DEPLOYMENT.md)**。

---

## ✨ 为什么选择这个设计？

市面上常见的签到脚本通常直接用明文配置跑定时任务，一旦遇到上游 `502/504` 超时、WAF 拦截或午夜跨日，极易出现**重复提交触发风控、误把充值/消耗波动当成签到成功、后台旧任务覆盖刚换的新 Cookie** 等问题。`agentrouter-checkin` 专为长期稳定自用而设计：

| 核心能力 | 工程实现亮点 |
| :--- | :--- |
| **双站点保守核验协议** | 区分「动作受理」与「流水落账」：无论登录或调用 `sign_in`，一律以站点时区当日 `GET /api/log/self?type=4` 签到流水为准，余额差值仅作参考展示，杜绝误报。 |
| **写操作零盲目重放** | 登录、退出或签到遇到超时、`5xx`、连接中断时自动进入 `WriteUncertain` 流程——先只读回查当日流水，确认已签即止；未确认则标记 `UNVERIFIED` 并抑制同日自动重试。 |
| **双层 JSL / acw WAF 求解** | 第一层纯 Python `0ms` 极速计算挑战 Cookie；若候选被拒则自动升级至 **空环境 + `RLIMIT_FSIZE=0` + Linux `seccomp` 内核级禁网** 的独立 Node.js VM 沙箱求解，仅被站点实际接受的 Cookie 才按 `(域名, 代理)` 分桶缓存。 |
| **全密文保险箱与代理隔离** | 账号密码、Session Cookie、Bot 密钥、**账号级代理（`proxy_override`）与站点级代理（`proxy_url`）** 均由独立 `0600` 密钥文件（Fernet `SecretBox`）认证加密落库；页面与日志全程脱敏。 |
| **事务级防竞争与崩溃恢复** | `BEGIN IMMEDIATE` + `credential_version` 原子串行化凭据修改与任务抢占；持久化 `claimed / submitted` 执行阶段，遭遇 `SIGKILL`/断电重启后自动收敛为待核验 + 人工暂停（`manual_hold`）。 |
| **飞书优先 + Telegram 双向控制** | 通知走数据库 `NotificationOutbox` 独立退避投递，通知失败绝不重跑签到；飞书采用**官方长连接**（免公网暴露回调端口），支持一次性 Web 绑定码、管理员授权/撤权与持久消息去重。 |

---

## 🧭 支持站点矩阵

| 站点 (`site_key`) | 默认主备受信域名 | 推荐认证方式 | 签到与核验链路 |
| :--- | :--- | :--- | :--- |
| **AgentRouter** (`agentrouter`) | 主：`https://ps.air-outer.com`<br>备：`https://agentrouter.org` | 邮箱 + 密码 | 若持有旧会话先 `GET /api/user/logout`（`404/405` 单次兼容 `POST`）→ 干净上下文登录 → 零额度偶发延迟单次复读 → 核验当日 `type=4` 流水 |
| **AnyRouter** (`anyrouter`) | 主：`https://anyrouter.top` | 导入本站 `session` Cookie<br>（兼容 LinuxDO 授权账号） | 预过 JSL/acw 挑战 → `POST /api/user/sign_in` → 核验当日 `type=4` 流水与 `quota` 奖励 |
| **自定义 NewAPI** (`SITES_JSON` / Web) | 自定义纯 `https://` 域名 | Session Cookie / 密码 / Token | 按所选协议（`newapi` / `anyrouter` / `agentrouter`）复用完整传输白名单、加密代理与流水核验 |

---

## 🏗️ 系统运行拓扑

```mermaid
flowchart LR
    Admin(["管理员浏览器"]) == "HTTPS + Basic Auth" ==> Nginx["Nginx / Caddy 反代<br/>注入 X-Admin-Token"]
    Nginx == "127.0.0.1:8000" ==> Web["FastAPI + 本地 HTMX<br/>CSRF / CSP 防护"]
    BotUser(["飞书 / Telegram 客户端"]) <== "飞书 WS 长连接 / TG 轮询" ==> Bot["BotAdminGate +<br/>持久去重 CommandRouter"]

    Web --> Services["Account / Checkin / Site Service"]
    Bot --> Services
    Cron["CheckinScheduler<br/>随机抖动 + 避峰窗口"] --> Runner["CheckinRunner<br/>同站串行 · 全局并发≤3"]
    Services --> Runner

    Runner --> Providers["AgentRouter / NewAPI Provider"]
    Providers --> Client["AsyncSiteClient<br/>受信 Origin + Python/Node WAF"]
    Runner <--> DB[("SQLite WAL<br/>+ SecretBox 0600 密钥")]
    DB --> Outbox["NotificationDispatcher<br/>指数退避独立投递"]
```

<details>
<summary><b>📂 点击展开源码目录结构</b></summary>

```text
agentrouter-checkin/
├── checkin_app/               # 核心 Python 包
│   ├── providers/             # AsyncSiteClient 传输层、Origin 白名单、JSL/acw 沙箱、NewAPI/AgentRouter 适配器
│   ├── infra/                 # SQLite WAL 引擎、SecretBox 加密盒、ORM 模型、事务性 Schema/代理升级迁移
│   ├── core/                  # 唯一执行入口 CheckinRunner、防洪峰调度器 CheckinScheduler、公开业务门面
│   ├── notify/                # Outbox 分发器、飞书卡片/Webhook 发送器、Telegram 发送器、脱敏格式化
│   ├── bot/                   # Web 绑定门禁 BotAdminGate、持久去重 CommandRouter、飞书 WS / TG 轮询服务
│   └── web/                   # FastAPI 路由、X-Admin-Token + 签名 CSRF、Jinja2 模板与内置 HTMX 2.0.4
├── deploy/                    # Nginx HTTPS 反代配置模板 (nginx.conf) 与 SQLite 在线热备工具 (backup.py)
├── scripts/                   # 连通性探针 (verify_links.py)、干净包验证 (check_release.py)、容器冒烟 (docker_smoke.py)
├── docs/                      # 生产部署手册 (DEPLOYMENT.md)、架构设计 (ARCHITECTURE.md)、版本记录 (RELEASE_NOTES.md)
├── tests/                     # 379 项全离线单元、协议、WAL 并发、崩溃恢复与 Web 路由回归套件
├── Dockerfile                 # 多阶段构建、哈希锁校验、UID 10001 非特权运行镜像
└── compose.yaml               # 只读根文件系统、cap_drop ALL、双命名卷隔离编排
```

</details>

---

## 🚀 5 分钟快速部署（Docker Compose）

**前置要求**：Linux `x86_64` 服务器、Docker Engine + Compose v2、已解析域名及 HTTPS 证书。应用固定以 **单容器实例、`--workers 1`、只读根文件系统、UID `10001`** 运行。

### 第 1 步：克隆仓库并生成高熵密钥

```bash
git clone https://github.com/xinchen6666/agentrouter-checkin.git
cd agentrouter-checkin

cp .env.example .env
chmod 600 .env
python3 - <<'PY'
from pathlib import Path
import secrets
p = Path(".env")
p.write_text(p.read_text().replace("replace-with-a-long-random-token", secrets.token_urlsafe(48)))
p.chmod(0o600)
PY
```

编辑 `.env`，设置你的外部访问 HTTPS Origin（**必填，无路径或末尾斜杠**）：

```dotenv
PUBLIC_BASE_URL=https://checkin.example.com
NOTIFY_STRATEGY=fail_only
```

### 第 2 步：构建并启动单实例容器

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
# 预期输出: {"status":"ok"}
```

<details>
<summary><b>🌐 国内或受限网络构建加速参数（可选）</b></summary>

若拉取官方基础镜像或 PyPI 较慢，可通过构建参数切换镜像源（**切勿在 `--build-arg` 中传入任何密码或含认证的代理 URL**）：

```bash
docker build \
  --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
  --build-arg DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  -t agentrouter-checkin:0.1.0a1 .
docker compose up -d --no-build
```

</details>

### 第 3 步：配置 Nginx HTTPS 反代鉴权

容器仅监听本机 `127.0.0.1:8000`。由 Nginx 负责 HTTPS 与浏览器 Basic 登录，并在服务端注入私密 `X-Admin-Token`（完整说明见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)）：

```bash
# 1. 创建浏览器管理员登录账号
sudo htpasswd -c /etc/nginx/checkin.htpasswd admin

# 2. 自动提取 .env 中的 ADMIN_TOKEN 写入 0600 权限的 Nginx 片段
sudo install -d -m 0755 /etc/nginx/snippets
python3 - <<'PY' | sudo tee /etc/nginx/snippets/checkin-admin-token.conf >/dev/null
from pathlib import Path
for line in Path(".env").read_text().splitlines():
    if line.startswith("ADMIN_TOKEN="):
        print(f'proxy_set_header X-Admin-Token "{line.split("=", 1)[1].strip()}";')
        break
PY
sudo chmod 0600 /etc/nginx/snippets/checkin-admin-token.conf

# 3. 参考 deploy/nginx.conf 替换域名与证书路径后启用重载
sudo nginx -t && sudo systemctl reload nginx
```

浏览器打开 `https://checkin.example.com`，输入刚刚设置的 Basic 账号密码即可进入管理台。

---

## 🔐 账号接入指南

### 1. AgentRouter（邮箱 + 密码）
1. 进入管理台 **账号** 页面 → 展开 **添加账号**。
2. 站点选择 `AgentRouter`，认证方式选择 **密码**，填写注册邮箱与登录密码。
3. 设置 Cron（默认 `0 1 * * *`，按站点时区 `Asia/Shanghai` 计算）与随机延迟上限（默认 `1800` 秒），点击 **加密保存账号**。

### 2. AnyRouter（LinuxDO 授权后导入本站 Session）
1. 在你自己的浏览器打开 `https://anyrouter.top`，点击使用 **LinuxDO** 完成登录授权。
2. 按 `F12` 打开开发者工具 → **Network（网络）**，刷新页面，选中任意一条发往 `anyrouter.top` 的请求，复制请求头中的 `Cookie` 值，或直接右键 **Copy as cURL**。
3. 回到管理台 **账号** 页面 → 站点选 `AnyRouter` → 认证方式选 **Session Cookie** → 直接粘贴（支持自动从 cURL 文本提取 Cookie 与 `new-api-user` 用户 ID；**纯文本解析，绝不执行 shell 命令**）。

> [!WARNING]
> 请务必复制发往 **`anyrouter.top` 本站** 的请求 Cookie，**切勿粘贴 `linux.do` 或 `github.com` 域名的第三方登录 Cookie**。当上游 Session 过期返回 `401/403` 时，账号会自动转入 `人工暂停（manual_hold）` 并推送告警，在网页更新凭据后点击 **解除人工暂停** 即可恢复。

### 3. 代理与内置站点运行设置
- **优先级**：`账号独立代理 (proxy_override)` ＞ `站点默认代理 (proxy_url)` ＞ `服务器直连`。
- **支持协议**：`http://`、`https://`、`socks5://`、`socks5h://`（含用户名密码的完整 URL 由 `SecretBox` 密文存储，界面仅显示无密码主机名）。
- **站点级调整**：进入 **站点** 页面，点击 `agentrouter` 或 `anyrouter` 行右侧的 **“配置代理 / 退出 / 启停”**，即可在不改动内置受信域名的前提下统一配置站点代理、切换 `GET / POST` 退出方法或停用整站。

---

## 🤖 飞书与 Telegram 双向控制

在 `.env` 中配置飞书自建应用（`FEISHU_APP_ID` + `FEISHU_APP_SECRET`，开启机器人与**长连接接收 `im.message.receive_v1` 事件**）或 `TELEGRAM_BOT_TOKEN` 后重启容器。

### 安全绑定流程（零聊天泄密面）
1. 打开管理台 **Bot 绑定** 页面，填写你的飞书 `open_id` 或 Telegram `user_id`，生成 **10 分钟一次性绑定码**。
2. 在同一管理页面的核销栏填入该绑定码与目标群/私聊 `chat_id`（勾选“授予管理员控制权限”可开启写操作）。
3. 未绑定或已停用的身份发送任何消息均**完全静默忽略**。

### 支持指令一览

| 指令（中英文等价） | 所需权限 | 功能说明 |
| :--- | :---: | :--- |
| `/状态` · `/status` | 已绑定用户 | 查看所有账号启用状态、今日签到结果、上次成功日期与下次计划时间 |
| `/余额` · `/balance` | 已绑定用户 | 查看各账号最新核验余额、最近一次奖励额度与余额变动 |
| `/统计` · `/stats` | 已绑定用户 | 按站点汇总今日成功数、待核验数、失败数、人工暂停数与确认总奖励 |
| `/签到 [站点或账号ID]` · `/checkin` | **管理员** | 立即触发全部可用账号、指定站点（如 `/签到 agentrouter`）或单个账号 ID 签到 |
| `/暂停 <账号ID>` · `/pause <ID>` | **管理员** | 暂停指定账号的定时自动签到 |
| `/恢复 <账号ID>` · `/resume <ID>` | **管理员** | 恢复指定账号的定时自动签到（若处于 `manual_hold` 仍需在网页核查后显式解除） |
| `/帮助` · `/help` | 已绑定用户 | 查看当前身份可用命令提示 |

---

## ⚙️ 环境变量参考

| 变量名 | 必填 | 默认值 | 用途说明 |
| :--- | :---: | :--- | :--- |
| `ADMIN_TOKEN` | **是** | — | ≥32 位高熵随机令牌，须与 Nginx 注入的 `X-Admin-Token` 完全一致 |
| `PUBLIC_BASE_URL` | **是** | — | 外部访问纯 HTTPS Origin（如 `https://checkin.example.com`），用于严格 Origin/CSRF 校验 |
| `DB_URL` | 否 | `sqlite:////app/data/checkin.db` | SQLite WAL 数据库连接串 |
| `SECRET_KEY_PATH` | 否 | `/app/.secrets/credential.key` | Fernet 主密钥文件路径（权限必须为 `0600`，**务必与数据库分开异地备份**） |
| `INSTANCE_LOCK_PATH` | 否 | `/app/data/.web.lock` | 单实例排他 `flock` 锁文件路径 |
| `ENABLE_BACKGROUND_TASKS` | 否 | `true` | 是否启动调度器、Outbox 分发器与 Bot 连接（离线探针/测试时置 `false`） |
| `NOTIFY_STRATEGY` | 否 | `fail_only` | 通知推送策略：`fail_only`（仅异常/待核验告警）、`on_change`、`always` |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 否 | 空 | 飞书自建应用凭证（长连接收指令 + 应用卡片通知，须成对配置） |
| `FEISHU_CHAT_ID` / `FEISHU_OPEN_ID` | 否 | 空 | 飞书应用主动通知接收群 `chat_id`（优先）或个人 `open_id` |
| `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` | 否 | 空 | 飞书群自定义机器人 Webhook 地址及可选签名密钥 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | 否 | 空 | Telegram Bot Token（长轮询收指令 + 主动通知）及通知目标 `chat_id` |
| `SITES_JSON` | 否 | `[]` | 自定义 NewAPI 站点种子 JSON 数组（不可覆盖内置 `agentrouter` / `anyrouter`） |

---

## 🛡️ 备份、验证与深入文档

- **SQLite 在线热备（自动处理 WAL 检查点与完整性校验）**：
  ```bash
  snapshot="agentrouter-checkin-$(date -u +%Y%m%dT%H%M%SZ).db"
  docker compose exec -T checkin python /usr/local/bin/checkin-backup --output "/app/data/backups/$snapshot"
  docker cp "$(docker compose ps -q checkin):/app/data/backups/$snapshot" "./$snapshot"
  chmod 600 "./$snapshot"
  ```
- **上线前零凭据公共连通性探针**：
  ```bash
  docker compose exec -T checkin python /app/scripts/verify_links.py --public-only
  ```
- **本地开发与发布级自检**：
  ```bash
  python3.12 -m venv .venv
  .venv/bin/pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
  .venv/bin/pip install --no-deps --no-build-isolation -e .
  .venv/bin/pytest -q                           # 运行全部 379 项离线回归测试
  .venv/bin/python scripts/check_release.py     # 全新虚拟环境检验 wheel + sdist 构建与安装
  ```

### 📚 文档导航
- **[生产部署与上线验收指南 (`docs/DEPLOYMENT.md`)](docs/DEPLOYMENT.md)**：Nginx 双层鉴权、探针诊断、备份恢复、版本迁移与 7 天验收核对表
- **[技术架构说明 (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)**：分层职责、五态签到状态机、`F01–F07` 并发与崩溃恢复机制解析
- **[版本发布说明 (`docs/RELEASE_NOTES.md`)](docs/RELEASE_NOTES.md)** & **[变更日志 (`CHANGELOG.md`)](CHANGELOG.md)**
- **[安全策略与威胁边界 (`SECURITY.md`)](SECURITY.md)**

---

## 📄 开源许可

- 本项目仅供个人管理少量自有账号学习与自用，请遵守目标站点服务条款，切勿用于批量滥用。
- 原创代码基于 **[MIT License](LICENSE)** 开源（Copyright © 2026 xinchen6666）。
- JSL/acw 挑战算法参考实现、测试夹具与内置前端库 HTMX 2.0.4（0BSD）的完整归属与许可证文本见 **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**。
