<div align="center">

# agentrouter-checkin

**自托管的多站点签到管理台，适用于个人的 AgentRouter、AnyRouter 和兼容 NewAPI 账号。**

按站点时区安排签到，在异常中心排查失败与即将过期的会话，用月度报表核对奖励。系统只把站点流水能确认的金额计入收益；提交结果不明确时先查证，不盲目重试。

单实例 Docker Compose 部署 · FastAPI + SQLite WAL · 本地 HTMX · 可选飞书与 Telegram 通知

[![CI Status](https://github.com/xinchen6666/agentrouter-checkin/actions/workflows/ci.yml/badge.svg)](https://github.com/xinchen6666/agentrouter-checkin/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/xinchen6666/agentrouter-checkin?include_prereleases&label=Release&color=0d9488)](https://github.com/xinchen6666/agentrouter-checkin/releases)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Docker](https://img.shields.io/badge/Docker-Compose_v2-2496ED?logo=docker&logoColor=white)](compose.yaml)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](LICENSE)

[**界面预览**](#-界面预览) · [**5 分钟快速部署**](#-5-分钟快速部署docker-compose) · [**账号与代理接入**](#-账号接入指南) · [**飞书 / TG 机器人**](#-飞书与-telegram-双向控制) · [**生产部署手册**](docs/DEPLOYMENT.md) · [**技术架构**](docs/ARCHITECTURE.md) · [**安全边界**](SECURITY.md)

</div>

---

## 从这里开始

**稳定版：[v0.3.0](https://github.com/xinchen6666/agentrouter-checkin/releases/tag/v0.3.0) · SQLite v8**　[发布说明](docs/RELEASE_NOTES.md) · [更新日志](CHANGELOG.md) · [全部版本](https://github.com/xinchen6666/agentrouter-checkin/releases)

`main` 在稳定版基础上改进了矮屏导航、移动端筛选和定时任务状态提示。下方截图对应主分支；原有发布包不包含这些改动。升级前请核对提交号并备份。

| 使用场景 | 建议入口 |
| --- | --- |
| 第一次部署 | [Docker Compose 快速部署](#-5-分钟快速部署docker-compose) → [选择管理员登录方式](#第-3-步配置-https-反代鉴权nginx-或-caddy) → [接入账号](#-账号接入指南) |
| 已经在用旧版本 | [备份与升级](docs/DEPLOYMENT.md#63-版本升级与数据库迁移) · **保留原配置和主密钥，不要重新初始化** |
| 日常使用 | [批量整理](#5-分组标签和批量整理) · [任务与历史](#6-手动任务与历史核查) · [异常中心](#7-异常中心与-session-到期提醒) · [月报与导出](#8-收益报表签到日历与-csv) |
| 运维与通知 | [每日汇总](#-每日汇总通知) · [站点检测](docs/DEPLOYMENT.md#41-可选站点连通性监测) · [每日自动热备](docs/DEPLOYMENT.md#可选每日自动快照) · [备份与恢复](docs/DEPLOYMENT.md#61-在线一致性备份) · [Bot 配置](docs/BOT_SETUP.md) |

> [!IMPORTANT]
> 从 v0.2.0 升级会将数据库从 v4 迁移到 v8。先验证数据库快照，再单独保存原密钥。自动备份、定时检测及日报默认关闭；已有 `ENABLE_BACKGROUND_TASKS=false` 的部署请检查总开关。

## 🖥 界面预览

下图来自同一套隔离演示数据。桌面侧栏有 8 个入口，窄屏从顶栏打开导航。截图中的账号、流水、站点地址和检测结果均为示例。

| 运行概览 | 账号管理 |
| :---: | :---: |
| ![运行概览与确认奖励趋势](docs/screenshots/dashboard.png) | ![账号列表与签到计划](docs/screenshots/accounts.png) |
| **异常中心** | **收益报表** |
| ![异常分类与 Session 到期提醒](docs/screenshots/issues.png) | ![月度收益与签到日历](docs/screenshots/reports.png) |
| **批次任务** | **站点配置** |
| ![批次任务与执行进度](docs/screenshots/batches.png) | ![站点配置与检测状态](docs/screenshots/sites.png) |
| **通知设置** | **管理员登录** |
| ![推送策略与定时日报](docs/screenshots/notifications.png) | ![管理员登录与主题切换](docs/screenshots/login-dark.png) |

<details>
<summary>批量操作、连通性检测与 Bot 绑定</summary>

| 多选账号 | 分组与标签 |
| :---: | :---: |
| ![选择部分账号](docs/screenshots/selected-accounts.png) | ![批量整理分组与标签](docs/screenshots/account-labels.png) |
| **站点检测结果** | **Bot 绑定** |
| ![站点可达与异常示例](docs/screenshots/site-health.png) | ![确认 Bot 绑定身份](docs/screenshots/binding.png) |

</details>

<details>
<summary>浅色模式：运行概览与登录页</summary>

| 运行概览 | 管理员登录 |
| :---: | :---: |
| ![浅色运行概览](docs/screenshots/dashboard-light.png) | ![浅色管理员登录](docs/screenshots/login-light.png) |

</details>

<details>
<summary>移动端：侧栏、主要页面与批次详情</summary>

| 导航 | 运行概览 | 账号管理 | 管理员登录 |
| :---: | :---: | :---: | :---: |
| ![移动端导航](docs/screenshots/navigation-mobile.png) | ![移动端运行概览](docs/screenshots/dashboard-mobile.png) | ![移动端账号管理](docs/screenshots/mobile-accounts.png) | ![移动端登录](docs/screenshots/login-mobile.png) |

| 异常筛选 | 分组排行 | 批次详情 |
| :---: | :---: | :---: |
| ![移动端异常中心](docs/screenshots/issues-mobile.png) | ![移动端收益报表](docs/screenshots/reports-mobile.png) | ![移动端批次详情](docs/screenshots/batch-detail-mobile.png) |

</details>

---

## ✨ 为什么选择这个设计？

**一次请求超时，不代表签到失败；余额上涨，也不一定来自签到。** 管理台把提交结果、当日流水和确认奖励分开记录。结果不明确时先查证据，不重复提交。仅用于符合站点规则的本人账号。

| 核心能力 | 工程实现亮点 |
| :--- | :--- |
| **双站点保守核验协议** | 区分「动作受理」与「流水落账」：按站点本地当日签到流水核验；AnyRouter 使用 `type=4`，AgentRouter 先查 `type=4`，必要时最多回查 3 页、每页 100 条全类型流水，严格核对倒序、站点本地日期和精确每日签到发奖语义。余额变化和登录 `checked_in` 不能单独证明奖励，金额缺失明确未知。 |
| **写操作零盲目重放** | 登录、退出或签到遇到超时、`5xx`、连接中断时先只读回查流水；未确认则标记 `UNVERIFIED` 并抑制同日自动重试。批次 GET、重启与回复失败都不重新派发签到。 |
| **受控 WAF 准备** | 纯 Python → 空环境、`RLIMIT_FSIZE=0` 与 Linux `seccomp` 禁网的独立 Node 求解；只缓存站点接受的挑战 Cookie。另有默认禁用的[浏览器接入契约](docs/WAF_FALLBACK.md)，没有安装/启用浏览器或自动解 CAPTCHA。 |
| **全密文保险箱与代理隔离** | 密码、Session、Bot/通知密钥与含认证的账号/站点/Telegram 代理均由独立 `0600` Fernet 密钥加密；Telegram 不继承账号、站点或全局代理，页面与日志脱敏。 |
| **事务级防竞争与崩溃恢复** | `BEGIN IMMEDIATE` + `credential_version` / `claim_token` 保护凭据与租约；提交中断按待核验 + 人工暂停收敛，未完成批次不自动续跑。 |
| **非阻塞批次与清晰统计** | 先受理、后进度；不同站点并发，同站点随机间隔，全局最多 3 个 Runner。时间展示带站点 IANA 时区与 UTC 偏移；今日状态按账户去重，尝试次数与确认奖励单独统计。 |
| **从概览定位账号** | 今日执行进度 = 有结果的账号数 / 全部账号数（含暂停），成功率 = 成功或已签账号数 / 有结果的账号数。每个账号只取当前站点今日最后一次结果。点击状态卡、未运行数量或站点表中的数字查看对应账号。筛选只影响列表，不改变「全部立即签到」的执行范围。 |
| **7 / 30 天奖励趋势** | 以各站点的本地今天为终点，按相对天数合并已确认的奖励。悬停、点按或用键盘聚焦查看每日明细。未确认与确认零元、没有记录分开标记；后续补确认后更新相应业务日。 |
| **[异常中心与 Session 预警](#7-异常中心与-session-到期提醒)** | 按站点查找失败、待核验、人工暂停及已到期、7 天内到期的会话。缺少明确期限时单列为未知，不推测有效期，不自动补签。 |
| **[批次任务](#6-手动任务与历史核查)与[月度报表](#8-收益报表签到日历与-csv)** | 按来源与状态查看受理回执和每个账号的结果。用签到日历对比已确认收益，按账号、站点或分组排行，按需导出 CSV。 |
| **[站点连通性监测](#4-站点连通性检测)** | 可手动检查公开状态接口，定时检测默认关闭。查看最近一次耗时、连续异常和额度换算差异，无需登录或签到。 |
| **[每日自动热备](docs/DEPLOYMENT.md#可选每日自动快照)** | 默认关闭。启用后在线备份 SQLite，校验成功后才轮换旧快照。快照不含主密钥，不能代替异地备份。 |
| **可配置通知 + 中文 Bot** | Web 管理飞书文本/卡片与 Telegram 通知（默认 `always`，既有策略保留）、单次测试和显式清空。可按渠道开启[定时日报](#-每日汇总通知)，默认关闭。Bot 支持自然中文、立即受理/最终汇总、持久消息去重及 Web 明确批准的免手填 ID 绑定。 |
| **可访问的本地前端** | 左侧导航 + 通透工作区的仪表台布局，深色 / 浅色 / 跟随系统三态（无闪烁、跨标签页同步），窄屏切换为顶栏与侧滑抽屉。减少动效适配、键盘跳转链接、页面内危险操作确认框（取消与 Esc 绝不发送请求）。后台轮询只刷新数据：不覆盖用户已勾选的授权、不重置已展开的进度列表、不打断正在阅读的提示；标签页隐藏时自动暂停轮询。全部图标、样式与动效本地托管，无 CDN、无内联脚本或样式。 |
| **[管理员登录与在线改密](#第-4-步可选启用管理员登录页)** | 配置 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD_HASH` 后启用专属登录页：Argon2id 校验、签名且带有效期的 `HttpOnly` 会话 Cookie、登录后轮换 CSRF、失败限速与统一模糊提示。管理员可在侧栏验证当前密码后修改登录名与密码，其他设备的旧会话随即失效。反代 `X-Admin-Token` 通道保持不变，可与登录页并存。 |

---

## 🧭 支持站点矩阵

| 站点 (`site_key`) | 默认主备受信域名 | 推荐认证方式 | 签到与核验链路 |
| :--- | :--- | :--- | :--- |
| **AgentRouter** (`agentrouter`) | 主：`https://ps.air-outer.com`<br>备：`https://agentrouter.org` | 邮箱 + 密码（默认推荐） | 旧会话先读真实余额/身份 → 退出（`GET`，仅 `404/405` 兼容 `POST`）→ 干净登录 → 今日流水核验；必要时只读分页回查最多 3 页 × 100 条全类型精确签到记录。Cookie/Token 只读模式不会重登发奖 |
| **AnyRouter** (`anyrouter`) | 主：`https://anyrouter.top` | 导入本站 `session` Cookie<br>（兼容 LinuxDO 授权账号） | 预过 JSL/acw 挑战 → `POST /api/user/sign_in` → 核验当日 `type=4` 流水与 `quota` 奖励 |
| **自定义 NewAPI** (`SITES_JSON` / Web) | 自定义纯 `https://` 域名 | Session Cookie / 密码 / Token | 按所选协议（`newapi` / `anyrouter` / `agentrouter`）复用完整传输白名单、加密代理与流水核验 |

---

## 🏗️ 系统运行拓扑

```mermaid
flowchart LR
    Admin(["管理员浏览器"]) == "HTTPS" ==> Nginx["Nginx / Caddy 反代<br/>前置鉴权并注入令牌，或剥离令牌使用内置登录"]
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
│   └── web/                   # FastAPI 路由、X-Admin-Token / Argon2id 登录会话、签名 CSRF、Jinja2 模板与内置 HTMX 2.0.11
├── deploy/                    # Nginx (nginx.conf) / Caddy (Caddyfile.example) 反代模板与 SQLite 在线热备工具 (backup.py)
├── scripts/                   # 连通性探针 (verify_links.py)、干净包验证 (check_release.py)、容器冒烟 (docker_smoke.py)
├── docs/                      # 生产部署手册 (DEPLOYMENT.md)、架构设计 (ARCHITECTURE.md)、版本记录 (RELEASE_NOTES.md)
├── tests/                     # 全离线单元、协议、WAL 并发、崩溃恢复与 Web/Bot/通知回归套件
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

# 仅限全新部署；已有实例请保留原配置、数据卷和密钥。
umask 077
cp -n .env.example .env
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
NOTIFY_STRATEGY=always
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
  -t agentrouter-checkin:0.3.0 .
docker compose up -d --no-build
```

</details>

### 第 3 步：配置 HTTPS 反代鉴权（Nginx 或 Caddy）

Compose 默认只在本机回环地址发布应用端口。使用 [Nginx](deploy/nginx.conf) 或 [Caddy](deploy/Caddyfile.example) 提供 HTTPS，选一种登录方式：

- **前置鉴权**：反代校验 Basic Auth 后覆盖注入管理令牌。按[部署手册第 3 节](docs/DEPLOYMENT.md#3-配置-https-反代与鉴权)创建受限配置，不要把真实令牌写进仓库。
- **内置登录页**：按下一步配置管理员，在反代中去掉自动令牌注入并清除客户端同名请求头。确认未登录访问管理页时会跳转到登录页。

### 第 4 步（可选）：启用管理员登录页

若希望使用管理台登录页而非浏览器 Basic Auth 弹窗，请在交互式终端中生成密码哈希（不要使用 `-T`），然后在 `.env` 中同时配置 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD_HASH`：

```bash
# 使用 getpass 交互式生成 Argon2id 哈希，避免明文密码留存 shell 历史；切勿提交进版本库
docker compose exec checkin python -c \
  "import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass('Admin password: ')))"
```

```dotenv
ADMIN_USERNAME=admin
# 务必用单引号包裹，避免 Docker Compose 将 $argon2id 误解析为环境变量
ADMIN_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$...'
SESSION_TTL_SECONDS=43200
```

配置后执行 `docker compose up -d --force-recreate checkin` 生效。登录成功签发签名且带有效期的 `HttpOnly` 会话 Cookie 并轮换 CSRF；连续失败按来源限速，错误提示统一模糊。`X-Admin-Token` 通道继续有效，两者可并存；若完全切换至登录页，请按 [deploy/Caddyfile.example](deploy/Caddyfile.example) 或 [部署手册 3.3](docs/DEPLOYMENT.md#33-可选启用管理员账号登录页) 移除反代 `basic_auth` 与令牌注入并剥离客户端 `X-Admin-Token`。

启用后可从侧栏管理员卡片修改账号名和密码，其他设备的管理台会话会失效。变更会保存在数据库中；如需恢复，重新生成哈希、更新 `.env` 并**重新创建容器**，仅重启旧容器不会加载新配置。

---

## 🔐 账号接入指南

### 1. AgentRouter（邮箱 + 密码）
1. 进入管理台 **账号管理** 页面 → 点击右上角 **添加账号**（在滑出抽屉中填写）。
2. 站点选择 `AgentRouter`，认证方式选择 **密码**，填写注册邮箱与登录密码。
3. 在 **定时签到** 中选择每天几点几分（默认 `01:00`，按站点时区 `Asia/Shanghai`），设置随机延迟上限（默认 `30` 分钟，设为 `0` 可关闭），点击 **加密保存账号**。账号列表显示“每天 01:00”和“下次预计”；点击 **修改时间** 可直接调整。复杂计划可切换 **高级 Cron**，已有表达式与秒数保持兼容。避峰和同站排队可能顺延，以实际下次计划为准。

### 2. AnyRouter（LinuxDO 授权后导入本站 Session）
1. 在你自己的浏览器打开 `https://anyrouter.top`，点击使用 **LinuxDO** 完成登录授权。
2. 按 `F12` 打开开发者工具 → **Network（网络）**，刷新页面，选中发往 `anyrouter.top` 的请求复制 `Cookie` 值或 **Copy as cURL**；也可用浏览器 Cookie 导出器导出本站 JSON。
3. 回管理台 **账号管理** 页面 → 站点选 `AnyRouter` → 推荐认证自动为 **Session Cookie** → 粘贴 Cookie / cURL / Cookie JSON。JSON 支持数组、`cookies` 包装对象与字符串键值映射；保留 domain/path/secure/hostOnly/到期属性，拒绝第三方和歧义重复数据。cURL 可提取 Cookie 与 `new-api-user`；**纯数据解析，绝不执行命令、脚本或导入 localStorage**。

> [!WARNING]
> 请务必复制发往 **`anyrouter.top` 本站** 的请求 Cookie，**切勿粘贴 `linux.do` 或 `github.com` 域名的第三方登录 Cookie**。当上游 Session 过期返回 `401/403` 时，账号会自动转入 `人工暂停（manual_hold）`，通知按渠道策略发送。在网页更新凭据后点击 **解除人工暂停** 即可恢复。

### 3. 代理与内置站点运行设置
- **优先级**：`账号独立代理 (proxy_override)` ＞ `站点默认代理 (proxy_url)` ＞ `服务器直连`。
- **支持协议**：`http://`、`https://`、`socks5://`、`socks5h://`（含用户名密码的完整 URL 由 `SecretBox` 密文存储，界面仅显示无密码主机名）。
- **站点级调整**：进入 **站点配置** 页面，在站点卡片的 **运行设置** 中即可在不改动内置受信域名的前提下统一配置站点代理、切换 `GET / POST` 退出方法或停用整站。
- **自定义站点**：点击右上角 **添加自定义站点**（抽屉表单），或用卡片上的 **编辑自定义站点** 修改已保存的主备域、时区、协议与退出方法；未展示的高级协议字段保持原值，代理始终只写。内置站点不能改主备域或删除；自定义站点有关联账号、历史记录或活跃任务时拒绝删除，保留历史归日与核验证据，需要停用时使用启停控制。
- **活跃目标保护**：排队/执行中的批次目标不能删除或更换凭据、auth、站点关联/地址、协议与代理；须等任务完成或完成中断恢复。普通账号/站点暂停仍可阻止尚未开始的请求，不会撤回已提交动作。

### 4. 站点连通性检测
- 在 **站点配置** 中点击已启用站点的「立即检测」，查看公开接口是否可达、耗时、HTTP 状态、连续异常次数、最近成功时间和额度换算差异。检查时间按北京时间展示；打开或刷新页面只读取上次结果，不发送检测请求。
- 只对该站点的主域名发送一次 `GET /api/status`，使用站点代理或直连，不使用账号代理、Cookie 或令牌，不跟随跳转、不重试、不登录、不签到。30 秒内复用同一站点的结果。**可达不代表账号有效；检测失败也不会自动停站或暂停账号。**
- 自动检测默认关闭。按需设置 `SITE_HEALTH_ENABLED=true` 并保持 `ENABLE_BACKGROUND_TASKS=true`，重建容器后默认每 30 分钟检测一次。超过设置间隔的结果会标记为过期，修改站点配置后重新检测。站点页会区分「未启用」与因后台任务关闭而「已暂停」。

### 5. 分组、标签和批量整理
- 新增或编辑账号时可指定一个分组（最多 32 个字符），添加最多 8 个标签（每个最多 24 个字符），用中英文逗号或顿号分隔。标签不区分大小写，重复时保留首次写法。**这些是明文管理信息，请勿填写密码、令牌或代理凭据。**
- 例：先选「日常」分组和「月付」标签，再选「正常启用」，点击「全选当前可见」。此时可点「选中签到」，也可用「分组与标签」移入、移出分组，添加、移除指定标签或清空标签。未分组和无标签账号可单独筛选。
- 批量整理只改变分组或标签，不改下次计划时间、启停状态和人工暂停。若任何一项已过期或添加后超出标签上限，整批都不会写入。移动最后一个匹配的账号后，筛选保持不变，请切换到新分组或「全部分组」查看。

### 6. 手动任务与历史核查
- **只操作部分账号**：在账号管理页筛选后逐个勾选，或点「全选当前可见」，再选「选中签到」「批量暂停」或「批量恢复」。确认框会列出账号编号、名称和站点。单次最多选 100 个，超过时请缩小筛选范围或逐个勾选。筛选掉的账号不会暗中保留勾选。页首「全部立即签到」仍面向**全部可执行账号**，不受勾选或筛选影响。
- 批量启停只改变普通启用状态，不解除人工暂停，不撤回已提交的请求。若所选账号已被修改、删除或重新创建，整组操作会被拒绝，请刷新后重新选择。选中签到中，已暂停、人工暂停和站点已停用的账号仍会列入回执，但不会发送签到请求。
- 单账号与批量签到均先持久受理并返回进度；请求 ID 去重，响应不明时先查询已有任务，不连续新建提交。暂停、停站、人工暂停、已在运行和已签到分别显示真实结果，不把跳过当成功。
- 从侧栏或账号页进入 **批次任务**（`/batches`），按批次状态和来源组合筛选，每页 20 条。点击受理时间查看当时的账号编号、站点、结果、确认奖励和时间，每页 50 个账号。批次时间统一标为 UTC，账号历史按站点当地时间展示。
- 当前页有排队或执行中的批次时，每 5 秒更新一次结果，结束后停止。刷新和翻页只读，不会重新签到。**批次已完成不代表全员成功**；如果显示“已中断”，请先核验运行历史。这里只列出已受理的批次，不是所有定时签到流水。
- [多选账号截图](docs/screenshots/selected-accounts.png) · [批次任务截图](docs/screenshots/batches.png) · [手机端详情](docs/screenshots/batch-detail-mobile.png)（模拟数据）
- 账号行只直接露出 **签到** 与历史 / 编辑图标；**暂停 / 恢复**、**解除人工暂停**、**删除** 收纳在 **更多操作** 菜单中。
- 账号历史提供只读状态筛选及分页（每页最多 100 条），保留逐次核验证据和请求 Trace；账号列表仅返回最新运行摘要。概览提供最多 8 个异常账号的历史/编辑入口。

### 7. 异常中心与 Session 到期提醒

- 在侧栏或概览中打开 **异常中心**（`/issues`），点击分类，再选择站点筛选。每页 20 个账号，含已暂停账号。人工暂停、待核验或需人工、运行失败、已到期和 7 天内到期可以重叠，同一账号只计一次。普通暂停本身不是异常。
- 提醒只针对使用本站 `session` Cookie 登录的账号。可导入带到期时间的浏览器 JSON（Unix **秒**）或含 `Expires` / `Max-Age` 的 `Set-Cookie`。按站点时区显示截止时间。请求头、cURL 或无固定期限的会话可能只显示「有效期未知」；点击该入口单独查看。**不根据签发时间推算，不使用挑战 Cookie 的时间，也不判断密码或访问令牌的寿命。**
- Cookie 期限不是登录成功的保证。先查看历史和站点流水，再更新凭据；如有人工暂停，核查后在账号「更多操作」中显式解除。页面不会自动登录、补签或恢复账号。旧编辑窗口提交凭据时如遇账号已变更，请刷新后再操作。
- [桌面端示例](docs/screenshots/issues.png) · [手机端筛选示例](docs/screenshots/issues-mobile.png)（模拟数据）

### 8. 收益报表、签到日历与 CSV

从概览或侧栏打开 **收益报表**（`/reports`），选择月份与站点。全部站点默认打开北京时间所在月，单站点的「本月」按本站时区确定。不同站点的同一业务日期合并到同一个日历格，不重新按 UTC 切日。

- **月度对比**：只累计已确认奖励。环比 =（所选月 − 上月）÷ 上月；任一月没有确认金额或上月为零时显示 `—`。进行中的月份用已有记录与上月整月对比，不预测月底收入。
- **签到日历**：点击日期或用方向键切换，查看尝试次数、成功、失败、待核验及奖励。一个账号日指一个账号在一个站点有记录的一天。例如先确认 $5，随后重跑失败：尝试 2 次，成功率分母计 1、分子计 0，已确认奖励仍为 $5。没有记录的日期不算失败。
- **找出长期不稳定的账号**：选「按账号」和「累计成功率从低到高」，再看每项的成功数与样本数。累计统计截至所选月末，排行只列当月有记录的项目。也可按站点或当前分组汇总；改分组后，历史数据随当前分组展示。账号迁站前后的记录分别归到原站和新站。
- **下载明细**：在「导出 CSV」里单独设置起止日期和站点，点击「下载明细」。默认导出所选整月，不受排行页码或排序限制。每个账号日一行，最多 366 个自然日（含首尾）、10,000 个账号日。未确认金额留空，确认零元记为 `0`。CSV 包含账号名和当前分组，请勿公开分享。

[桌面月报](docs/screenshots/reports.png) · [手机端分组排行](docs/screenshots/reports-mobile.png)（模拟数据）

---

## 🤖 飞书与 Telegram 双向控制

在 `.env` 中配置飞书自建应用（`FEISHU_APP_ID` + `FEISHU_APP_SECRET`，开启机器人与**长连接接收 `im.message.receive_v1` 事件**）或 `TELEGRAM_BOT_TOKEN` 后重启容器。

### 安全绑定流程（无需手填 ID，默认只读）
1. 在管理台 **Bot 绑定** 页面选择平台，生成 **10 分钟一次性身份发现码**。
2. 在本人的预期私聊/群发送 `绑定 <发现码>`；飞书群可 @机器人。此时只静默记录候选身份，不回复、不授予权限。
3. 回 Web 刷新候选列表，核对平台用户与会话后明确批准；默认只读，需要聊天签到/暂停/恢复时另选管理员。旧手填 ID 与绑定码核销保留为高级入口。
4. 未绑定、已停用或错误会话发送普通消息均**完全静默忽略**；凭据录入与替换只在 Web 完成。

### 支持指令一览

中文无需斜杠；原斜杠命令继续兼容，飞书 @/富文本和 Telegram `/status@BotName` 后缀也可识别。

| 指令（中英文等价） | 所需权限 | 功能说明 |
| :--- | :---: | :--- |
| `状态 [站点或账号ID]` · `/status` | 已绑定用户 | 查看账号启用状态、今日签到结果、上次成功日期与下次计划时间；站点使用精确 key 或唯一名称 |
| `余额 [站点或账号ID]` · `/balance` | 已绑定用户 | 查看最新核验余额、确认奖励与余额池变化；未知金额不显示为零，长列表保留合计并提示截断 |
| `统计` · `/stats` | 已绑定用户 | 查看账户日最新状态数、执行次数、未运行数和确认奖励 |
| `签到 [站点或账号ID]` · `/checkin` | **管理员** | 先返回受理、后台完成后汇总；跨站点并发、同站点按间隔排队，期间可查询状态 |
| `暂停 <账号ID>` · `/pause <ID>` | **管理员** | 暂停自动签到，并阻止尚未调用 provider 的排队项 |
| `恢复 <账号ID>` · `/resume <ID>` | **管理员** | 恢复定时签到；`manual_hold` 仍需 Web 核查后显式解除 |
| `帮助` · `/help` | 已绑定用户 | 查看当前身份可用命令 |

最终回复前复核身份/会话/权限。回复等待器重启可能丢失，但业务不会重放；Web 批次与历史仍可查询。

### 通知设置与独立 Telegram 出口
- Web **通知设置** 支持飞书文本/卡片、Telegram 渠道，增删启停、策略选择、只写密钥和单次测试。新渠道默认 `always`，既有策略保留；秘钥空白保留，清空需显式选择，并发编辑受 revision 检查保护。
- 测试发送仅一次，不签到、不自动重试。结果未确认时先查目标会话，勿连续点击测试。
- `TELEGRAM_PROXY_URL` 单独控制轮询与环境通知出口；Web 单个 Telegram 通知可另设代理。两者都不继承账号/站点或 `HTTP_PROXY` 等全局代理，通知设置不改变 Bot 登录身份。
- 概览与渠道页显示近 24 小时成功/失败、策略跳过、最近安全错误码与下次重试；待重试数量包含全部在途通知，不受 24 小时窗口限制。这里只读取投递元数据，不展示消息负载或密钥，通知重试不会重新签到。
- 环境种子由不可变渠道 ID 识别：Web 保存后配置权威，重命名不双推、删除不在重启后复活；重新需要时在 Web 新建渠道。

---

## 📊 每日汇总通知

在 **通知设置 → 修改配置 / 策略 → 每日汇总** 中按渠道设置。新渠道默认不发日报，已有渠道保留原设置。页面显示日报的启用渠道数或暂停原因，不代表已经送达；自动投递需要 `ENABLE_BACKGROUND_TASKS=true`，不需要再配置定时器。

| 发送方式 | 单条通知 | 日报 |
| :--- | :--- | :--- |
| 关闭（默认） | 沿用原推送策略 | 不发 |
| 单条通知 + 日报 | 沿用原推送策略 | 每天一份，不受单条策略限制 |
| 仅发日报 | **连异常告警也不单独发送** | 每天一份 |

如果希望失败时马上知道，正常时只看一条汇总，选择 **仅异常 / 待核验** 和 **单条通知 + 日报**。手动测试通知不受日报模式限制。

- **时间**：默认北京时间 `21:00`，可以修改。如果启用、重新启用或改时的时候已过目标分钟，从次日开始。服务重启后只补当天到点但未生成的日报，不补前几天；已生成的日报不会因改时再生成一次。
- **内容**：截至生成时，按各站点的当地日期统计执行进度、成功率、尝试次数、已确认奖励和最多 8 个异常账号编号。如有 Session 已到期或将在 7 天内到期，附上两项账号数量，不单独发送到期推送。没有运行记录也会发日报；无记录、金额待确认和确认零奖励分别展示，不带账号名、凭据和原始错误。
- **重试**：失败时重试原快照，不重新签到。北京时间跨日即停止投递旧日报。停用渠道、关闭日报或更换接收目标会取消尚未发出的日报重试；已交给平台的请求无法撤回。

---

## ⚙️ 环境变量参考

| 变量名 | 必填 | 默认值 | 用途说明 |
| :--- | :---: | :--- | :--- |
| `ADMIN_TOKEN` | **是** | — | 始终必填，建议至少 32 位随机令牌。使用前置鉴权时须与反代注入的 `X-Admin-Token` 一致 |
| `ADMIN_USERNAME` | 否 | 空 | 管理员登录账号；与 `ADMIN_PASSWORD_HASH` 同时配置才启用登录页 |
| `ADMIN_PASSWORD_HASH` | 否 | 空 | 管理员密码的 Argon2id 哈希（本地生成，勿提交明文或哈希入库） |
| `SESSION_TTL_SECONDS` | 否 | `43200` | 登录会话有效期（秒），范围 `300`–`604800` |
| `PUBLIC_BASE_URL` | **是** | — | 外部访问纯 HTTPS Origin（如 `https://checkin.example.com`），用于严格 Origin/CSRF 校验 |
| `DB_URL` | 否 | `sqlite:////app/data/checkin.db` | SQLite WAL 数据库连接串 |
| `SECRET_KEY_PATH` | 否 | `/app/.secrets/credential.key` | Fernet 主密钥文件路径（权限必须为 `0600`，**务必与数据库分开异地备份**） |
| `INSTANCE_LOCK_PATH` | 否 | `/app/data/.web.lock` | 单实例排他 `flock` 锁文件路径 |
| `ENABLE_BACKGROUND_TASKS` | 否 | `true` | 调度器、Outbox 分发器、Bot 连接、定时站点检测和自动备份的总开关；手动操作不受此开关限制 |
| `SITE_HEALTH_ENABLED` | 否 | `false` | 自动检查已启用站点的主域名公开状态接口；需同时开启后台任务 |
| `SITE_HEALTH_INTERVAL_MINUTES` | 否 | `30` | 检测间隔及结果过期时间，5–1440 分钟 |
| `AUTO_BACKUP_ENABLED` | 否 | `false` | 启用每日 SQLite 在线快照，需同时打开后台任务；只支持普通本地 SQLite 文件 |
| `AUTO_BACKUP_TIME` | 否 | `03:00` | 北京时间，24 小时制 `HH:MM` |
| `AUTO_BACKUP_KEEP` | 否 | `7` | 保留最近 1–365 份自动快照；新快照成功发布后才轮换旧文件 |
| `NOTIFY_STRATEGY` | 否 | `always` | 新环境渠道默认每次推送；支持 `fail_only` / `on_change`。未显式配置时保留既有渠道策略，Web 管理后配置权威 |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 否 | 空 | 飞书自建应用凭证（长连接收指令 + 应用卡片通知，须成对配置） |
| `FEISHU_CHAT_ID` / `FEISHU_OPEN_ID` | 否 | 空 | 飞书应用主动通知接收群 `chat_id`（优先）或个人 `open_id` |
| `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` | 否 | 空 | 飞书群自定义机器人 Webhook 地址及可选签名密钥 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | 否 | 空 | Telegram Bot Token（长轮询收指令 + 主动通知）及通知目标 `chat_id` |
| `TELEGRAM_PROXY_URL` | 否 | 空（直连） | Telegram Bot 轮询与环境通知的独立代理；Web 通知渠道可单独配置，均不继承账号、站点或全局代理 |
| `SITES_JSON` | 否 | `[]` | 自定义 NewAPI 站点种子 JSON 数组（不可覆盖内置 `agentrouter` / `anyrouter`） |

---

## 🛡️ 备份、验证与深入文档

- **升级至 schema v8**：先手工备份 SQLite 数据库并单独备份原主密钥，确认旧实例退出后再启动新版本。首次新增到期时间列时，使用原密钥分批读取旧 Session，回填可确定的绝对到期时间；未知条目保留为空，不为回填改写密文。从 v6 或更早升级还会新增账号分组、标签和站点最新检测表；已有账号默认未分组、无标签。从 v5 或更早升级还会补齐账号选择版本，从 v4 或更早升级还会新增日报投递表和批次时间索引。不会自动开启定时检测、日报或备份。Compose 现在遵循 `ENABLE_BACKGROUND_TASKS`，如曾设置为 `false`，请在升级前确认是否仍要关闭后台任务。
- **可选每日自动备份**：设置 `AUTO_BACKUP_ENABLED=true` 并保持 `ENABLE_BACKGROUND_TASKS=true`，重新创建容器后生效。默认北京时间 03:00 生成快照、保留最近 7 份。概览只显示备份计划，实际备份结果仍需核查快照。晚启动只补当天，复制或校验失败不清理旧快照。默认容器目录 `/app/data/checkin.db.auto-backups/` 与数据库同卷，**不包含主密钥，不能替代异地备份和升级前手工备份**。详见[部署与恢复说明](docs/DEPLOYMENT.md#61-在线一致性备份)。
- **手工 SQLite 在线热备（包含已提交的 WAL 数据并校验完整性）**：
  ```bash
  snapshot="agentrouter-checkin-$(date -u +%Y%m%dT%H%M%SZ).db"
  docker compose exec -T checkin python /usr/local/bin/checkin-backup --output "/app/data/backups/$snapshot"
  docker cp "$(docker compose ps -q checkin):/app/data/backups/$snapshot" "./$snapshot"
  chmod 600 "./$snapshot"
  ```
- **只读一体体检（部署/升级后建议执行）**：
  ```bash
  docker compose exec -T checkin python -m checkin_app doctor          # 人读结论
  docker compose exec -T checkin python -m checkin_app doctor --json   # 单行 JSON，可接监控
  ```
  体检固定只读：**不登录、不写库、不触发签到**。它核对 `.env` 可解析性、`ADMIN_TOKEN` / `PUBLIC_BASE_URL`、SQLite 完整性、schema 版本、Fernet 主密钥权限，并在数据库已有账号时抽样解密确认**密钥与数据库配对**；站点侧只用公开 `GET /api/status`，把"连不上"拆成**网络不可达 / TLS / 超时 / 403 出口风控 / WAF 挑战（可自动求解或需人工）/ 上游 5xx**，同时比对站点实际 `quota_per_unit` 与本地配置，提前发现余额换算漂移。退出码 `0=正常、1=告警、2=需处理`；离线环境可加 `--skip-network`，只查本地配置与密钥。
- **上线前零凭据公共连通性探针**：
  ```bash
  docker compose exec -T checkin python /app/scripts/verify_links.py --public-only
  ```
- **本地开发与发布级自检**：
  ```bash
  python3.12 -m venv .venv
  .venv/bin/pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
  .venv/bin/pip install --no-deps --no-build-isolation -e .
  .venv/bin/pytest -q                           # 运行当前完整离线回归套件；可选浏览器测试见部署手册 3.4
  .venv/bin/python scripts/check_release.py     # 全新虚拟环境检验 wheel + sdist 构建与安装
  ```

### 📚 文档导航
- **[生产部署与上线验收指南 (`docs/DEPLOYMENT.md`)](docs/DEPLOYMENT.md)**：Nginx 双层鉴权、可选管理员登录页、探针诊断、备份恢复、版本迁移与 7 天验收核对表
- **[技术架构说明 (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)**：分层职责、五态签到状态机、`F01–F07` 并发与崩溃恢复机制解析
- **[飞书与 Telegram 机器人配置教程](docs/BOT_SETUP.md)**：当前部署的通知推送、聊天指令、发现码绑定、群聊与常见问题
- **[数据库保守维护指南](docs/MAINTENANCE.md)**：只读预览、经备份确认的有界 Trace/临时记录清理、永久去重账本保留及 WAL/PASSIVE 边界
- **[界面截图 (`docs/screenshots/`)](docs/screenshots/)**：概览、批次、报表、异常中心、站点及移动端预览
- **[版本发布说明 (`docs/RELEASE_NOTES.md`)](docs/RELEASE_NOTES.md)** & **[变更日志 (`CHANGELOG.md`)](CHANGELOG.md)**
- **[安全策略与威胁边界 (`SECURITY.md`)](SECURITY.md)**

---

## 📄 开源许可

- 本项目仅供个人管理少量自有账号学习与自用，请遵守目标站点服务条款，切勿用于批量滥用。
- 原创代码基于 **[MIT License](LICENSE)** 开源（Copyright © 2026 xinchen6666）。
- JSL/acw 挑战算法参考实现、测试夹具与内置前端库 HTMX 2.0.11（0BSD）的完整归属与许可证文本见 **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**。
