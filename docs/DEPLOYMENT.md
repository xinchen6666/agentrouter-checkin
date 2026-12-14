# 生产部署与上线验收指南（DEPLOYMENT）

本文档说明如何将 `agentrouter-checkin` 部署到 Linux 生产服务器，并完成 HTTPS 反代认证、链路探测、飞书/Telegram 联调、备份恢复与版本升级。

---

## 1. 环境前置要求

- **操作系统与架构**：Linux `x86_64`（如 Ubuntu 22.04 / 24.04、Debian 12）
- **容器运行时**：Docker Engine 24+ 与 Docker Compose v2 插件
- **反向代理**：Nginx 或 Caddy，已为你的管理域名签发有效 HTTPS 证书（如 Let's Encrypt）
- **运行约束**：应用采用 SQLite WAL + 进程级 `flock` 互斥锁，**必须且只能运行单容器实例、`--workers 1`**，禁止多进程或多副本水平扩容。

---

## 2. 首次初始化与容器启动

### 2.1 准备配置与随机管理员令牌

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

编辑 `.env`，至少填写 `PUBLIC_BASE_URL`（必须为纯 HTTPS Origin，不带路径、查询参数或用户信息）：

```dotenv
PUBLIC_BASE_URL=https://checkin.example.com
NOTIFY_STRATEGY=always
```

### 2.2 构建与启动服务

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
```

正常启动后 `/healthz` 返回 `{"status":"ok"}`。容器默认开启：
- 只读根文件系统（`read_only: true`），临时目录使用内存 `tmpfs`
- 非特权用户 `10001:10001`（`cap_drop: [ALL]`、`no-new-privileges:true`）
- 两个独立命名卷：`checkin-data`（存放 SQLite 数据库与实例锁）和 `checkin-secrets`（存放 `0600` 权限的 `credential.key`）

> **镜像源加速（可选）**：若宿主机拉取 Docker Hub / Debian / PyPI 较慢，可显式指定构建参数（切勿传入任何私有凭据）：
> ```bash
> docker build \
>   --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
>   --build-arg DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn \
>   --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
>   -t agentrouter-checkin:0.3.0 .
> docker compose up -d --no-build
> ```

---

## 3. 配置 HTTPS 反代与鉴权

`compose.yaml` 仅将端口绑定在 `127.0.0.1:8000`。支持 **Nginx** 或 **Caddy** 终止 HTTPS，并可选使用「反代 Basic Auth + `X-Admin-Token`」或「应用内置管理员登录页 `/login`」。

### 3.1 Nginx 反代（默认双层鉴权）

默认模式下，由 Nginx 负责 HTTPS 与浏览器 Basic 登录，并在服务端覆盖注入私密 `X-Admin-Token`（配合应用层签名 CSRF/Origin 校验）：

1. **生成管理员密码文件**（Debian/Ubuntu 可安装 `apache2-utils`）：
   ```bash
   sudo htpasswd -c /etc/nginx/checkin.htpasswd admin
   sudo chmod 0640 /etc/nginx/checkin.htpasswd
   sudo chown root:www-data /etc/nginx/checkin.htpasswd
   ```
2. **写入仅 root 可读的令牌片段**（值必须与 `.env` 中的 `ADMIN_TOKEN` 一致）：
   ```bash
   sudo install -d -m 0755 /etc/nginx/snippets
   sudo python3 - <<'PY'
   from pathlib import Path
   import os, re, tempfile
   dest = Path('/etc/nginx/snippets/checkin-admin-token.conf')
   tokens = [line.split('=', 1)[1].strip() for line in Path('.env').read_text().splitlines()
             if line.startswith('ADMIN_TOKEN=')]
   if len(tokens) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{32,}', tokens[0]):
       raise SystemExit('此示例仅支持自动生成的 URL-safe 令牌；其他格式请手动配置。')
   with tempfile.NamedTemporaryFile(mode='w', dir=dest.parent, delete=False) as tmp:
       os.fchmod(tmp.fileno(), 0o600)
       tmp.write(f'proxy_set_header X-Admin-Token "{tokens[0]}";\n')
   os.replace(tmp.name, dest)
   PY
   ```
3. **启用站点配置**：
   - 将 `deploy/nginx.conf` 复制到 `/etc/nginx/sites-available/checkin.conf`（先检查宿主机已有虚拟主机，避免覆盖现有站点）。
   - 将其中的 `checkin.example.com` 及证书路径替换为你的实际域名和证书文件。
   - 校验并重载：
     ```bash
     sudo ln -s /etc/nginx/sites-available/checkin.conf /etc/nginx/sites-enabled/checkin.conf
     sudo nginx -t && sudo systemctl reload nginx
     ```

### 3.2 Caddy v2 反代（自动 HTTPS）

若使用 Caddy，可参考 [deploy/Caddyfile.example](../deploy/Caddyfile.example)：

- **模式 A（默认 Basic Auth）**：启用 `basic_auth` 并在 `reverse_proxy` 中注入 `header_up X-Admin-Token "<与 .env 一致>"`、`header_up -Authorization`。
- **模式 B（应用内置 `/login`）**：配置好 `.env` 中的 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD_HASH` 后，移除 `basic_auth` 与令牌注入，并显式添加 `header_up -X-Admin-Token` 剥离客户端伪造头。
- **压缩边界**：将 `encode zstd gzip` 限制在 `@static path /static/*` 块内，避免对包含 CSRF 令牌或绑定码的 HTML 响应启用压缩（BREACH 防护）。
- 包含 `ADMIN_TOKEN` 的 Caddy 配置文件务必设为 `chmod 600`（`root:root`）。

### 3.3 可选：启用管理员账号登录页

默认只使用上面的反代令牌通道。若希望管理台自带登录页（无需反代 Basic Auth），在 `.env` 中**同时**配置 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD_HASH`：

```bash
# 使用 getpass 交互式生成 Argon2id 哈希，避免明文密码进入 shell 历史；
# 可直接通过已启动容器运行（容器内已预装 argon2-cffi），切勿将明文或哈希提交进版本库
docker compose exec checkin python -c \
  "import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass('Admin password: ')))"
```

```dotenv
ADMIN_USERNAME=admin
# 务必用单引号包裹，避免 Docker Compose 将 $argon2id 误解析为环境变量
ADMIN_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$...'
SESSION_TTL_SECONDS=43200
```

> **提示**：请在交互式终端执行上面的命令，保留 TTY，以免输入的密码回显。Docker Compose v2 会对 `.env` 中未加单引号的 `$` 做变量插值，因此 `ADMIN_PASSWORD_HASH` **必须使用单引号包裹**。配置后执行 `docker compose up -d --force-recreate checkin` 生效。登录后在侧栏管理员卡片中修改账号名与密码（Argon2id 哈希加密落库，重启保留）。如需应急恢复，重新生成并替换 `.env` 中哈希后执行相同的重新创建命令。`docker compose restart` 不会重读 `.env`。

两者都非空时登录页生效；留空则沿用令牌模式（无令牌访问 `/login` 返回 `401`，已有令牌访问未启用的登录页返回 `404`）。要点：

- 登录成功签发签名、带有效期、`HttpOnly` + `SameSite=Strict`（HTTPS 下 `Secure`）的会话 Cookie，并轮换 CSRF 令牌。
- 连续失败按来源限速，限速期间即使密码正确也拒绝；错误提示统一模糊，不区分账号或密码错误。
- `X-Admin-Token` 通道**继续有效**，可与登录页并存；若要完全切换到登录页认证，请在 Nginx/Caddy 中移除 `basic_auth` 与 `X-Admin-Token` 注入，并显式清除客户端传入的 `X-Admin-Token` 请求头。
- 登录页仅放行必要的公开静态资源（`theme.js`、`login.js`、`app.css`、`favicon.svg`），业务控制台脚本（`htmx.min.js`、`app.js`、`schedules.js`）继续保持在鉴权边界内；未认证页面请求跳转 `/login`，HTMX 局部请求返回 `HX-Redirect` 整页跳转。

### 3.4 前端资源与升级验收

- 随应用打包的 [模板](../checkin_app/web/templates/) 与 [静态资源](../checkin_app/web/static/) 没有独立前端构建步骤；修改工作树不会更新已安装的 wheel 或正在运行的旧镜像。升级须重新构建/安装应用并在允许的维护窗口重启，本文步骤不会代替备份与单实例约束。
- CSS、JavaScript 与 favicon URL 使用内容 SHA256 前 20 位作为 `?v=`。通过访问策略检查（含登录页公开白名单）、真实静态文件且版本唯一匹配的 `GET/HEAD` 成功响应可使用 `private, max-age=31536000, immutable`；无版本、错误版本、重复版本、HTML 与错误响应均保持 `no-store`。不要改成公共 CDN 缓存，也不要给 `/static` 配独立的免鉴权 alias/location。
- 应用仅对 CSS/JavaScript 静态响应启用 gzip；[Nginx 示例](../deploy/nginx.conf) 将 gzip 限制在 `/static/` 位置，保留 `Vary: Accept-Encoding`。包含 CSRF、绑定码与业务数据的 HTML/JSON 明确关闭压缩。静态响应不刷新 CSRF Cookie；页面与操作仍沿用原有鉴权、CSRF、Origin 与 CSP 校验。
- 管理台提供“跟随系统 / 浅色 / 深色”配色；只在浏览器本地保存配色选项。存储受限时仍可切换，无 JavaScript 时默认跟随系统；减少动态效果的系统偏好也会生效。
- 升级后在浏览器网络面板核对资源版本、缓存策略、CSS/JS gzip 与无 CSP 报错；用键盘检查跳到主要内容、认证方式切换、编辑/历史片段焦点及危险操作确认。取消或 Esc 不应发送操作，确认仅发送原操作一次；批次自动轮询不应抢走正在使用的焦点。

开发验收可使用 [浏览器测试入口](../tests/test_web_frontend.py) 与 [Chromium 检查脚本](../tests/frontend/browser-smoke.cjs)。Playwright/Chromium 使用项目外的独立安装，不新增生产依赖；所有页面来自临时数据库的真实 SSR 渲染，所有浏览器写请求均被拦截，不执行真实签到、通知或删除：

```bash
CHECKIN_PLAYWRIGHT_MODULE=/absolute/path/to/external/node_modules/playwright \
  .venv/bin/python -m pytest -q -s tests/test_web_frontend.py::test_frontend_browser_smoke
```

必要时可通过 `CHECKIN_CHROMIUM_EXECUTABLE` 指定可执行文件。未设置 Playwright 路径时只跳过这项可选浏览器检查；离线 [JavaScript 行为测试](../tests/frontend/behaviour.test.cjs) 仍由常规测试执行。

更新 README 截图时，先准备中文字体，将 `CHECKIN_BROWSER_OUTPUT_DIR` 设为仓库外的空临时目录，再执行上述检查。[预览脚本](../tests/frontend/preview.cjs) 会用同一份模拟数据生成 `preview/` 子目录，并在深浅两种主题下检查 8 个导航入口、低高度视口和管理员按钮。只在测试通过、人工核对图中没有真实信息后，将 `preview/` 中的 PNG 整组更新到 `docs/screenshots/`；不要复制其他调试输出或夹具。

---

## 4. 上线前连通性探针（Stage 0）

在录入正式账号前，先在容器内运行无凭据公共探针，确认目标服务器到 `ps.air-outer.com`、`agentrouter.org` 与 `anyrouter.top` 的网络可达性及 WAF 挑战形态：

```bash
docker compose exec -T checkin python /app/scripts/verify_links.py --public-only
```

- 默认 `--public-only` 仅发送无凭据的公共 `GET` 请求，输出严格白名单脱敏 JSON（不含响应正文与敏感头）。
- 若目标机房直连受阻，可在 Web 管理台 **站点** 页面或 **账号** 页面配置 `http(s)://` 或 `socks5(h)://` 代理（账号级代理优先于站点级代理，所有代理认证信息均由 `SecretBox` 加密存储）。
- 仅在需要单次真实验证时，通过临时环境变量配合 `--live` 显式运行一次，验证通过后立即清理终端环境。

部署或升级完成后，再运行一次只读一体体检（离线环境可加 `--skip-network`）：

```bash
docker compose exec -T checkin python -m checkin_app doctor --json
```

它固定只读（不登录、不写库、不触发签到），覆盖 `.env` 可解析性、SQLite 完整性与 schema 版本、`credential.key` 权限/属主/与数据库的配对抽样、站点公开可达性分类（网络 / TLS / 超时 / 403 / WAF / 5xx）以及站点 `quota_per_unit` 与本地配置的漂移；退出码 `0/1/2` 分别表示正常、告警、需处理。

### 4.1 可选：站点连通性监测

管理台「站点配置」展示每个站点最近一次公开接口检测结果。打开页面不探测，点击「立即检测」才发起检查。手动检测独立于后台总开关；如需定时检查，在部署环境设置以下选项，重建容器使其生效：

```dotenv
ENABLE_BACKGROUND_TASKS=true
SITE_HEALTH_ENABLED=true
SITE_HEALTH_INTERVAL_MINUTES=30
```

- 自动检查默认关闭，配置间隔为 5–1440 分钟。启用时启动即检查到期项，此后每 30 秒扫描一次。每站从最近一次完成计时，手动检测后自动检测也会相应推迟。手动操作在 30 秒内复用已有结果；同一站点的并发操作共用在途请求。停用站点不会被检测。刷新页面可查看后台最新结果。
- 上游固定为**站点主域**的 `GET /api/status`，不接收临时地址、不跟随跳转、不切换备用域、不携带账号身份、不尝试登录或处理挑战。沿用站点代理或直连，不使用账号独立代理和系统代理。站点代理无法解密时不会回退直连。业务超时预算 10 秒，仅接受未压缩、最大 1 MiB 的响应；代理层还要给排队留出时间。
- 看到「请求受限」时可延长间隔；「响应异常」也可能来自重定向、非 JSON、压缩或超大响应。检测仅判断公开接口连通性，不代表全部登录或签到路径正常。站点配置修改会清除旧结果。在页面上标为过期的结果只供参考，检测不会自动暂停账号、改换算值或发送通知。
- 与 `doctor` 不同，Web 检测会在本地 `site_health` 表保存每站一份最新状态和时间信息，不存上游正文、响应头或站点代理。离线环境不要为单独启用检测而打开包含调度、通知和 Bot 的总开关。

### 4.2 Session 到期提醒与异常处理

- **升级到 schema v8 之前**，停止旧实例，分别备份并验证 SQLite 数据库与原主密钥。首次启动在同一升级事务中增加 `accounts.session_expires_at`，有原密钥时分批解密旧 Session 提取绝对期限。大库请预留迁移时间。回填不改写凭据；无明确期限、无法解密或旧数据仅含相对 `Max-Age` 时保留未知，不在每次启动重试。修复密钥问题后可重新导入带期限的会话。原有启动密钥检查和必要的代理迁移仍然生效。
- 登录管理台打开「异常中心」（`/issues`），按站点或分类筛选。即使关闭后台任务，也可离线查看现有状态。提醒以当前 UTC 时刻为准，按站点时区显示；请确保主机时钟准确。浏览器 JSON 的时间应为 Unix **秒**，不要传毫秒。普通请求头、cURL 常不含期限，未知不等于未过期。
- 对待核验或人工暂停的账号，先核对站点流水与运行历史。必要时更新凭据，再手动解除人工暂停。普通停用不算故障，重新启用不解除人工暂停。替换凭据不会删除上次运行结果；下次核验成功后相关失败才会消失。打开页面、刷新或收到提示均不会发起登录、签到或重试。
- 仅已启用的飞书 / Telegram 日报会在有到期风险时附加两项数量，不发送凭据、到期时间或额外即时消息。此提醒针对站点 Session，不是管理台的 `SESSION_TTL_SECONDS`。

### 4.3 只读收益报表和数据导出

- 无需额外环境变量、后台任务或 v8 之后的新迁移。报表查询与下载都走原有管理员鉴权；反向代理须同样保护 `/reports` 和 `/reports/export.csv`，保留附件响应头与 `Cache-Control: no-store`，不要把 CSV 作为公共静态资源缓存。
- 打开管理台「收益报表」，按月份、站点检查汇总。导出时请再次确认日期和站点，尤其在多人使用的电脑上。CSV 使用带 BOM 的 UTF-8，包含账号编号、名称和当前分组，不含凭据、代理、备注或请求日志。应用不在服务器保存导出副本。请按内部敏感资料管理下载文件。
- 每次最多导出 366 天、10,000 个账号日。超限时整次拒绝，不返回截断文件；请分站点或按不重叠日期分批下载。无数据时仅含标题行。月报和下载是两次独立读取，期间若有运行完成、补确认或分组调整，请刷新报表后再核对。删除账号也会删除其运行历史，导出不能代替数据库备份。

---

## 5. 飞书与 Telegram 双向配置

逐步操作、当前域名入口、免查 ID 的绑定、Telegram 群隐私模式与排错见[飞书与 Telegram 机器人配置教程](BOT_SETUP.md)。

### 5.1 飞书自建应用（推荐，免公网暴露回调端口）
1. 登录飞书开放平台创建企业自建应用，开启 **机器人** 能力。
2. 在权限管理中开通接收与发送消息权限（如 `im:message`、`im:message.p2p_msg:readonly`、`im:message.group_at_msg:readonly`）。
3. 在 **事件与回调** 中选择 **使用长连接接收事件**，订阅接收消息事件 `im.message.receive_v1`，创建版本并发布应用。
4. 在 `.env` 中填入 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`（如需主动推送通知，同时填写目标 `FEISHU_CHAT_ID` 或 `FEISHU_OPEN_ID`），执行 `docker compose up -d` 重启生效。

### 5.2 身份绑定与权限控制
1. 打开 Web **Bot 绑定** 页面，选择平台生成 10 分钟一次性身份发现码，不必预先查找用户 ID。
2. 在本人的预期私聊/群发送 `绑定 <发现码>`（飞书群可 @机器人）。Bot 只静默记录候选身份，不回复、不授予权限。
3. 回 Web 刷新候选列表，核对平台用户与会话后明确批准，默认只读；需要聊天签到/暂停/恢复时另选管理员。旧手填 ID 流程保留为高级入口。
4. 未绑定、已停用或错误会话均静默；凭据只能在 Web 操作。中文命令无需斜杠，例如 `状态`、`余额`、`统计`、`签到 agentrouter`；斜杠命令仍兼容。签到先回复受理，后台完成后汇总，期间查询不被阻塞。最终回复是进程内等待器，重启可能丢失回复，但不会因此重放签到，Web 批次/历史仍可查询。

### 5.3 通知渠道与 Telegram 独立代理
- Web **通知设置** 可增删、启停渠道，选 `always` / `fail_only` / `on_change`；飞书支持文本与卡片。新渠道与环境默认 `always`，升级不把已有 `fail_only` 渠道改掉。
- 密钥与代理认证字段只写不读。更新留空保留，清除需要显式选择；并发编辑检测 revision，不用旧表单覆盖新配置。
- **每日汇总默认关闭**。在「修改配置 / 策略」中按渠道开启，自动投递须保持 `ENABLE_BACKGROUND_TASKS=true`。选择「仅发日报」后，异常也不发单条通知。详见[通知策略](BOT_SETUP.md#71-通知策略)。
- **测试发送只发一次**，不触发签到、不写伪运行记录、不自动重试；若提示结果未确认，请先查目标会话，勿连续点击测试。
- `TELEGRAM_PROXY_URL=http(s)://...` 或 `socks5(h)://...` 单独配置轮询与环境通知出口，含认证 URL 密文保存。Web 单个 Telegram 通知渠道也可单独设置代理；通知配置不改 Bot 登录身份/轮询代理。Telegram 均不继承账号/站点代理和 `HTTP_PROXY` 等全局变量。
- 修改账号凭据、站点关联、代理或站点地址/协议时，如该目标还属于活跃批次或执行租约，服务会拒绝修改/删除。先查看批次与运行历史，等待完成或完成中断恢复后再改；不能通过删账号再建同 ID 偷换已受理任务。普通暂停仍可立即阻止未开始的排队项，但不能撤回已提交请求。
- 环境种子初次创建后，Web 保存即成为权威配置；移除环境变量只禁用仍由环境管理的行。种子以持久渠道 ID 识别，重命名不会双推；Web 删除会写 tombstone，环境变量仍在或恢复后也不会重建。需要再次启用时在 Web 新建渠道。Bot 连接仍按环境凭证单独配置。

---

## 6. 备份、恢复与平滑升级

### 6.1 在线一致性备份
SQLite 运行在 WAL 模式下，**切勿直接复制 `.db` 文件而忽略 `-wal`**。请使用内置在线备份命令生成经过 `PRAGMA integrity_check` 校验的一致性快照：

```bash
snapshot="agentrouter-checkin-$(date -u +%Y%m%dT%H%M%SZ).db"
docker compose exec -T checkin python /usr/local/bin/checkin-backup --output "/app/data/backups/$snapshot"
docker cp "$(docker compose ps -q checkin):/app/data/backups/$snapshot" "./$snapshot"
chmod 600 "./$snapshot"
```

**密钥必须独立备份**：将 `checkin-secrets` 卷中的 `/app/.secrets/credential.key` 单独加密保存在安全位置，不要与数据库快照打包在同一个公开归档中。

#### 可选：每日自动快照

默认不开启。确认数据卷可写、支持文件锁和硬链接，并留出至少「保留份数 + 1」份完整快照的额外空间。按需在 `.env` 中配置后，按升级流程重建容器使配置生效：

```dotenv
ENABLE_BACKGROUND_TASKS=true
AUTO_BACKUP_ENABLED=true
AUTO_BACKUP_TIME=03:00
AUTO_BACKUP_KEEP=7
```

- 总开关也控制调度器、通知分发与 Bot。如果原环境为离线模式，不要为备份直接打开所有后台服务，请改用上面的手工命令。Compose 现在会读取总开关，升级前检查是否曾显式设置 `false`。
- 按北京时间每天执行一次，时间必须是 `HH:MM`，保留份数为 1–365。启动时已过当日时刻只补当天；有当日快照则跳过。通常每 30 秒检查一次，遇复制或校验失败约 5 分钟后再检查。SQLite 复制和校验共用约 30 秒的进度预算；大库持续超时请采用独立手工备份，不要仅凭服务健康状态判断备份成功。
- 仅支持普通本地 SQLite 文件，自动快照位于数据库同级 `<数据库文件名>.auto-backups/`，默认容器路径 `/app/data/checkin.db.auto-backups/`。目录 `0700`，文件 `0600`，名称 `checkin-auto-YYYY-MM-DD-<文件身份标记>.db`。首次运行后检查快照日期与服务日志，定期取出副本做恢复演练。不要修改原快照、放入手工文件或把目录链接到其他位置。迁移卷或替换文件后，身份标记不匹配的副本不再自动清理，请检查磁盘占用。
- 仅在新快照通过完整性检查并成功发布后才按份数清理。关闭自动备份不会删除已有快照。快照包含敏感业务数据，不含主密钥；同卷副本不能防止卷丢失。请另行加密转存到异地，并独立保管原密钥。自动备份运行于启动迁移之后，不能代替升级前的手工备份。

### 6.2 灾难恢复步骤
1. `docker compose down` 停止现有容器。
2. 将备份的数据库恢复为 `/app/data/checkin.db`（确保清理旧残留的 `-wal` / `-shm`），将匹配的 `credential.key` 恢复至 `/app/.secrets/credential.key`。
3. 确认文件属主为 `10001:10001`，目录权限 `0700`，密钥文件权限精确为 `0600`（权限过宽会被 `SecretBox` 拒绝启动）。
4. `docker compose up -d` 启动并检查 `/healthz` 与账号列表。

### 6.3 版本升级与数据库迁移

`v0.2.0` 标签使用 schema v4，`0.3.0` 使用 v8。早期主分支预览代码仍标为 `0.2.0`，部分数据库已经升级到 v8。请用提交号和 `doctor --skip-network` 核对实际版本，**不要只看镜像名**。本节假定使用 Git 克隆的 `main` 分支，且没有未提交改动。

1. 记录 `git rev-parse HEAD`、当前镜像 ID 和配置。先等待正在执行的批次结束，按 6.1 生成并验证在线快照，转存到卷外，单独备份原主密钥和 `.env`。不要重新生成密钥或复制示例配置覆盖现有配置。
2. 执行 `git pull --ff-only origin main`，核对[版本说明](RELEASE_NOTES.md)和配置差异。若不能快进，先解决本地差异再继续。确认 `ENABLE_BACKGROUND_TASKS` 的取值；新版本不再忽略显式的 `false`。
3. 先执行 `docker compose config --quiet` 校验配置，再执行 `docker compose build checkin`，构建成功后再 `docker compose stop checkin` 停止旧实例，最后执行 `docker compose up -d --no-build checkin`。不要使用 `down -v`，也不要让新旧进程同时使用同一个数据库。
4. 启动时在一次写事务内补齐 v5–v8 结构、索引和账号元数据。旧 Session 到期时间只回填可确定的值，详见[4.2](#42-session-到期提醒与异常处理)。程序拒绝覆盖高于自身版本或无法识别的版本标识。启动失败时先核查日志、原密钥和备份，不要手改版本号。
5. 检查 `docker compose ps`、`curl -fsS http://127.0.0.1:8000/healthz` 和 `docker compose exec -T checkin python -m checkin_app doctor --skip-network`，确认 schema 为 8，登录后核对账号、批次、站点与报表。后台功能按需单独验收。

**回退**：先停止新实例并保留故障现场，恢复旧提交或旧镜像、对应配置，以及升级前配对的数据库和密钥（见 6.2）。不要直接用旧程序打开新库。快照之后的操作可能不在恢复库中，请先查站点流水，再决定是否恢复调度或手动执行。

---

## 7. 生产 7 天验收清单（晋升正式版前核对）

- [ ] `verify_links.py --public-only` 与 `python -m checkin_app doctor` 均无失败项；`doctor` 的密钥抽样解密、schema 版本与站点 `quota_per_unit` 漂移检查正常。
- [ ] AnyRouter（本站 Session）与 AgentRouter（邮箱密码）各显式手动执行一次，核对站点时区今日流水、金额证据、旧会话余额基线与退出方法。AgentRouter 的单次 `type=0` 回查只能认可精确每日签到文案，充值/余额上涨不能作证；不要为验收自动反复登录。
- [ ] Web 批次立即显示受理与进度，关闭页面后业务仍完成，刷新/相同操作 ID 不重跑；重启中断任务只做记录，不恢复提交。Web 时间明确显示站点时区/偏移，统计账户数不会因重复尝试膨胀。
- [ ] Web 通知测试只点击一次并确认目标会话；检查默认 `always` 与原有策略、飞书文本/卡片、Telegram 独立代理及环境渠道重命名/删除后无双推。
- [ ] 飞书 / Telegram 自然中文查询/签到、先受理/后汇总、正确聊天范围、撤权静默和重启持久消息去重正常；身份发现码必须回 Web 明确批准。
- [ ] 连续观察 7 天定时调度（随机抖动、同站串行间隔、避峰窗口），无误重放、无未预期 `manual_hold` 熔断，并完成一次备份演练。

---

## 8. 常见问题排障（Troubleshooting）

| 现象 | 常见原因 | 排查与解决方式 |
| :--- | :--- | :--- |
| 访问页面返回 `503 {"detail":"ADMIN_TOKEN is not configured"}` | `.env` 中 `ADMIN_TOKEN` 为空或未挂载进容器 | 检查 `.env` 中 `ADMIN_TOKEN` 是否已生成随机值，执行 `docker compose up -d` 重新加载环境变量 |
| 访问页面返回 `401 Administrator authentication required` | Nginx 未注入 `X-Admin-Token` 或与容器 `.env` 不一致 | 核对 `/etc/nginx/snippets/checkin-admin-token.conf` 与 `.env` 中的 `ADMIN_TOKEN` 是否完全一致，重载 Nginx |
| 点击保存/签到报 `403 请求来源无效，请刷新页面后重试` | `.env` 的 `PUBLIC_BASE_URL` 与浏览器地址栏域名/协议不一致，或 Nginx 漏传 `Host` / `X-Forwarded-Proto` | 确认 `PUBLIC_BASE_URL=https://你的真实域名`（无尾部 `/`），并核对 `deploy/nginx.conf` 中的反代请求头 |
| 账号状态显示 `人工暂停（manual_hold）` | 上游返回 `401/403`（如 Session 过期、密码变更）、连续 3 次失败，或容器在上游调用途中遭遇硬重启 | 点击账号行的“运行历史”查看诊断详情并核对上游当日流水；在网页更新凭据后点击 **解除人工暂停** |
| 状态显示 `待核验（unverified）` 且当天不再自动重试 | 签到/登录写请求遇到超时或 `5xx`，且紧随其后的流水查询暂未见到今日 `type=4` 记录 | 这是防重复提交保护；可登录目标站点查看是否已签，若确认未签可在 Web 点击 **立即签到** 手动触发一次 |
| `doctor` 报 `vault`：密钥与数据库不匹配 | `credential.key` 与数据库不是同一套备份，或误用了新密钥 | 用配对备份同时还原数据库与 `credential.key`；**切勿新建密钥覆盖**，否则历史凭据永久不可读 |
| 启动报错 `Unable to decrypt` 或拒绝自动创建密钥 | 数据库已有加密凭据，但 `/app/.secrets/credential.key` 丢失或与数据库不匹配 | 恢复与该数据库配对的原始 `credential.key`（权限 `0600`，属主 `10001:10001`）；切勿用无关新密钥强行替换 |
