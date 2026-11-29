# agentrouter-checkin

[![CI](https://github.com/xinchen6666/agentrouter-checkin/actions/workflows/ci.yml/badge.svg)](https://github.com/xinchen6666/agentrouter-checkin/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-teal.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](pyproject.toml)

面向个人自用的 **AgentRouter / AnyRouter（及 NewAPI 系站点）** 轻量签到管理平台。基于 FastAPI + SQLite WAL + 本地 HTMX，内置保守核验引擎、加密凭据保险箱、飞书长连接与 Telegram 双向控制（Python 模块名为 `checkin_app`）。

> **当前版本：`v0.1.0a1`（开发预览版）**<br>
> 已通过 **378 项离线协议、并发竞争、崩溃恢复、全新虚拟环境打包安装及只读容器沙箱验证**。真实站点上线验收、飞书线上联调与 7 天连续运行观察步骤详见 [生产部署与验收手册](docs/DEPLOYMENT.md) 及 [发布说明](docs/RELEASE_NOTES.md)。

---

## 核心特性

- **双引擎保守核验协议**
  - **AgentRouter**（主域 `https://ps.air-outer.com`，备域 `https://agentrouter.org`）：支持邮箱密码“先退出旧会话 → 干净上下文重登”领奖链路；默认 `GET /api/user/logout` 并在路由明确返回 `404/405` 时单次兼容 `POST`；针对零额度展示偶发延迟内置单次复读保护。
  - **AnyRouter**（`https://anyrouter.top`）：支持导入浏览器授权后的 **AnyRouter 本站 Session Cookie**（兼容 LinuxDO 授权账号）调用 `/api/user/sign_in`；内置纯 Python JSL/acw 极速求解与 `seccomp` 禁网隔离的 Node VM 沙箱兜底。
  - **绝不盲目重放写操作**：签到或登录遇到超时、`5xx`、连接中断时自动转入只读流水核验（`GET /api/log/self?type=4`），确认当日流水后即止，未确认则标记 `UNVERIFIED` 并抑制同日自动重试。
- **全密文凭据与代理隔离**
  - 账号密码、Session Cookie、Bot 密钥、**账号级代理（`proxy_override`）与站点级代理（`proxy_url`）** 均由独立 `0600` 密钥文件（Fernet `SecretBox`）加密落库；前端与日志仅显示脱敏地址，绝不回显认证信息。
  - 支持在 Web“站点”页面直接调整内置站点（`agentrouter` / `anyrouter`）的代理、退出方法（`GET`/`POST`）与启停状态，同时保护内置受信域名契约不被篡改。
- **单实例事务级可靠性**
  - SQLite `BEGIN IMMEDIATE` + `credential_version` 原子串行化凭据更新与任务抢占，杜绝后台旧任务滚动覆盖新保存凭据。
  - 持久化 `claimed` / `submitted` 执行阶段；若进程遭遇 `SIGKILL`/OOM 硬崩溃，重启回收已提交任务时在同一事务写入 `UNVERIFIED` + 通知 `Outbox` 并开启人工暂停（`manual_hold`）。
  - 独立记录核验流水的站点业务日期（`business_date`），跨午夜执行或同站串行排队跨日均不会错记日期或漏签。
- **飞书优先 + Telegram 双向控制**
  - 出站通知通过数据库 `NotificationOutbox` 独立退避重试，通知失败绝不重跑签到。
  - 入站支持飞书长连接（无需公网 Webhook 暴露应用端口）与 Telegram 长轮询；一次性绑定码仅在 Web 管理台生成与消费，支持管理员授权/撤权与跨重启持久消息去重。

---

## 架构与目录概览

```text
agentrouter-checkin/
├── checkin_app/
│   ├── providers/     # 异步传输层 (curl_cffi/httpx)、受信 Origin 白名单、WAF 沙箱、NewAPI/AgentRouter 适配器
│   ├── infra/         # SQLite WAL 引擎、SecretBox 加密盒、ORM 模型、事务性 Schema/代理升级迁移
│   ├── core/          # 单入口 CheckinRunner、防洪峰随机抖动调度器 CheckinScheduler、业务 Facade
│   ├── notify/        # Outbox 分发器、飞书卡片/文本发送器、Telegram 发送器、脱敏格式化
│   ├── bot/           # Web 绑定门禁 BotAdminGate、持久去重 CommandRouter、飞书 WS / TG 轮询服务
│   └── web/           # FastAPI 路由、X-Admin-Token + 签名 CSRF 防护、Jinja2 + 本地 HTMX 2.0.4 界面
├── deploy/            # Nginx HTTPS 反代示例 (nginx.conf) 与 SQLite 在线一致性备份工具 (backup.py)
├── scripts/           # 生产前链路探针 (verify_links.py)、干净包验证 (check_release.py)、容器冒烟 (docker_smoke.py)
├── docs/              # 部署验收指南 (DEPLOYMENT.md)、架构说明 (ARCHITECTURE.md)、发布记录 (RELEASE_NOTES.md)
└── tests/             # 378 项全离线单元、协议、并发、崩溃恢复与 Web 路由回归测试
```

---

## 5 分钟快速部署（Docker Compose）

运行环境要求：**Linux x86_64**、Docker Engine + Compose v2，以及前置 HTTPS 反向代理（如 Nginx / Caddy）。应用固定以 **单容器实例、`--workers 1`、只读根文件系统、非特权 UID `10001`** 运行。

### 1. 初始化环境变量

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
PY
```

编辑 `.env`，填写你的实际访问域名（必须是无路径的 HTTPS Origin）及可选的飞书/Telegram 配置：

```dotenv
PUBLIC_BASE_URL=https://checkin.example.com
NOTIFY_STRATEGY=fail_only
```

### 2. 构建并启动容器

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz   # 预期输出: {"status":"ok"}
```

> 若服务器访问官方源较慢，可使用镜像构建参数（切勿将真实密码或代理认证传入 `--build-arg`）：
> ```bash
> docker build \
>   --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
>   --build-arg DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn \
>   --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
>   -t agentrouter-checkin:0.1.0a1 .
> docker compose up -d --no-build
> ```

### 3. 配置 HTTPS 反代与管理员鉴权

容器仅监听宿主机回环 `127.0.0.1:8000`。外部访问由 Nginx 终止 TLS 并校验 HTTP Basic 密码，验证通过后在服务端注入私密请求头 `X-Admin-Token`（完整步骤见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)）：

```bash
sudo htpasswd -c /etc/nginx/checkin.htpasswd admin
sudo install -m 0600 /dev/null /etc/nginx/snippets/checkin-admin-token.conf
# 将 proxy_set_header X-Admin-Token "<与 .env 相同的 ADMIN_TOKEN>"; 写入 checkin-admin-token.conf
# 参考 deploy/nginx.conf 配置站点域名与证书路径后重载：
sudo nginx -t && sudo systemctl reload nginx
```

---

## 账号接入与日常使用

登录 Web 管理台后：

1. **接入 AgentRouter（邮箱密码）**
   - 进入 **账号** 页面 → 选择站点 `AgentRouter` → 认证方式选 **密码** → 填入邮箱与密码。
   - 每次执行时若存在上次保存的已验证会话，系统会先退出旧会话，再用干净上下文重新登录并核验当日 `type=4` 签到流水。
2. **接入 AnyRouter（LinuxDO 授权后导入本站 Session）**
   - 在自己浏览器打开 `https://anyrouter.top`，使用 LinuxDO 完成登录。
   - 打开浏览器开发者工具（F12 → Network），复制任意发往 `anyrouter.top` 请求的 `Cookie` 请求头或完整 `Copy as cURL` 文本。
   - 在 **账号** 页面选择 `AnyRouter` → 认证方式选 **Session Cookie** → 粘贴内容并填写或自动解析 `new-api-user` ID（系统仅做离线文本提取，绝不执行外部命令；**切勿粘贴 LinuxDO 自身 Cookie**）。
3. **配置代理与站点运行参数**
   - **账号级代理优先于站点级代理**（支持 `http://`、`https://`、`socks5://`、`socks5h://`）。
   - 如需为整个内置站点统一挂代理或调整退出接口方法（`GET`/`POST`），可在 **站点** 页面点击对应行的 **“配置代理 / 退出 / 启停”** 直接保存。
4. **绑定飞书 / Telegram 机器人**
   - 在 `.env` 配置好 `FEISHU_APP_ID` + `FEISHU_APP_SECRET`（或 `TELEGRAM_BOT_TOKEN`）并重启容器。
   - 在 **Bot 绑定** 页面输入飞书 `open_id`（或 Telegram `user_id`）生成 10 分钟一次性绑定码，并在**同一管理页面**填入会话 `chat_id` 完成消费与管理员授权（严禁通过聊天窗口发送凭据）。
   - 已绑定用户可发送 `/状态`、`/余额`、`/统计`、`/帮助`；授予管理员权限后可使用 `/签到 [站点或账号]`、`/暂停 <ID>`、`/恢复 <ID>`。

---

## 环境变量速查

| 变量 | 必填 | 默认值 | 说明 |
| --- | :---: | --- | --- |
| `ADMIN_TOKEN` | 是 | — | 至少 32 位高熵随机串，须与反代注入的 `X-Admin-Token` 完全一致 |
| `PUBLIC_BASE_URL` | 是（生产） | — | 外部访问 HTTPS Origin（如 `https://checkin.example.com`），用于严格 Origin/CSRF 校验 |
| `DB_URL` | 否 | `sqlite:////app/data/checkin.db` | SQLite 数据库路径（自动开启 WAL 与外键约束） |
| `SECRET_KEY_PATH` | 否 | `/app/.secrets/credential.key` | Fernet 主密钥路径（权限必须为 `0600`，须与数据库分开备份） |
| `INSTANCE_LOCK_PATH` | 否 | `/app/data/.web.lock` | `flock` 单实例互斥锁文件路径 |
| `ENABLE_BACKGROUND_TASKS` | 否 | `true` | 是否启动定时调度、通知分发与 Bot 连接（离线探针/测试时设为 `false`） |
| `NOTIFY_STRATEGY` | 否 | `fail_only` | 通知策略：`fail_only`（仅失败/待核验/人工告警）、`on_change`、`always` |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 否 | 空 | 飞书自建应用凭证（长连接收指令 + 应用消息通知，须成对配置） |
| `FEISHU_CHAT_ID` / `FEISHU_OPEN_ID` | 否 | 空 | 飞书应用主动通知接收会话或个人 `open_id` |
| `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` | 否 | 空 | 飞书群自定义机器人 Webhook 及可选签名密钥 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | 否 | 空 | Telegram Bot Token（长轮询指令 + 主动通知）与目标 `chat_id` |
| `SITES_JSON` | 否 | `[]` | 自定义 NewAPI 站点种子 JSON 数组（不可覆盖内置站点 `key`） |

---

## 备份、升级与本地验证

- **在线一致性备份**（切勿直接裸拷正在写入的 `.db` 忽略 `-wal`）：
  ```bash
  snapshot="agentrouter-checkin-$(date -u +%Y%m%dT%H%M%SZ).db"
  docker compose exec -T checkin python /usr/local/bin/checkin-backup --output "/app/data/backups/$snapshot"
  docker cp "$(docker compose ps -q checkin):/app/data/backups/$snapshot" "./$snapshot"
  chmod 600 "./$snapshot"
  ```
  同时将 `/app/.secrets/credential.key` 单独加密备份在异地；缺少原密钥将无法解密历史凭据（启动器会自动拒绝生成新密钥覆盖旧密文）。
- **本地开发与全套发布自检**：
  ```bash
  python3.12 -m venv .venv
  .venv/bin/pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
  .venv/bin/pip install --no-deps --no-build-isolation -e .
  .venv/bin/pytest -q                           # 378 项离线回归测试
  .venv/bin/python scripts/check_release.py     # 全新虚拟环境 wheel + sdist 安装回归
  ```
- **上线前连通性探针**：
  ```bash
  # 默认仅发无凭据公共 GET 探测可达性与 WAF 状态：
  docker compose exec -T checkin python /app/scripts/verify_links.py --public-only
  ```

更多生产排障、数据库升级说明与 7 天上线验收清单请参阅 **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**。

---

## 安全边界与开源许可

- 本项目仅供个人管理少量自有账号，**严禁用于批量代签、多开滥用或违反目标站点服务条款的行为**。
- 单实例架构依赖共享数据卷上的 `flock` 文件锁，**不支持多副本或独立数据卷水平扩容**。
- 原创代码采用 [MIT License](LICENSE)（Copyright (c) 2026 xinchen6666）。JSL/acw 求解器移植来源、测试夹具及内置 HTMX 2.0.4 的许可证声明完整保留于 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
