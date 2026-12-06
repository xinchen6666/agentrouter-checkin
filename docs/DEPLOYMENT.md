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
>   -t agentrouter-checkin:0.2.0 .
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
   python3 - <<'PY' | sudo tee /etc/nginx/snippets/checkin-admin-token.conf >/dev/null
   from pathlib import Path
   for line in Path(".env").read_text().splitlines():
       if line.startswith("ADMIN_TOKEN="):
           token = line.split("=", 1)[1].strip()
           print(f'proxy_set_header X-Admin-Token "{token}";')
           break
   PY
   sudo chmod 0600 /etc/nginx/snippets/checkin-admin-token.conf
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
docker compose exec -T checkin python -c \
  "import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass('Admin password: ')))"
```

```dotenv
ADMIN_USERNAME=admin
# 务必用单引号包裹，避免 Docker Compose 将 $argon2id 误解析为环境变量
ADMIN_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$...'
SESSION_TTL_SECONDS=43200
```

> **提示**：Docker Compose v2 会对 `.env` 中未加单引号的 `$` 做变量插值，因此 `ADMIN_PASSWORD_HASH` **必须使用单引号包裹**。配置后执行 `docker compose up -d --force-recreate checkin` 生效；登录管理台后可直接在左下角管理员卡片中在线修改账号名与密码（Argon2id 密文落库，重启保留；如需应急恢复，替换 `.env` 中哈希并重启即可覆盖）。

两者都非空时登录页生效；留空则行为与此前完全一致（未认证返回 `401`，`/login` 返回 `404`）。要点：

- 登录成功签发签名、带有效期、`HttpOnly` + `SameSite=Strict`（HTTPS 下 `Secure`）的会话 Cookie，并轮换 CSRF 令牌。
- 连续失败按来源限速，限速期间即使密码正确也拒绝；错误提示统一模糊，不区分账号或密码错误。
- `X-Admin-Token` 通道**继续有效**，可与登录页并存；若要完全切换到登录页认证，请在 Nginx/Caddy 中移除 `basic_auth` 与 `X-Admin-Token` 注入，并显式清除客户端传入的 `X-Admin-Token` 请求头。
- 登录页仅放行必要的公开静态资源（`theme.js`、`login.js`、`app.css`、`favicon.svg`），业务控制台脚本（`htmx.min.js`、`app.js`、`schedules.js`）继续保持在鉴权边界内；未认证页面请求跳转 `/login`，HTMX 局部请求返回 `HX-Redirect` 整页跳转。

### 3.4 前端资源与升级验收

- 随应用打包的 [模板](../checkin_app/web/templates/) 与 [静态资源](../checkin_app/web/static/) 没有独立前端构建步骤；修改工作树不会更新已安装的 wheel 或正在运行的旧镜像。升级须重新构建/安装应用并在允许的维护窗口重启，本文步骤不会代替备份与单实例约束。
- CSS、JavaScript 与 favicon URL 使用内容 SHA256 前 20 位作为 `?v=`。仅鉴权成功、真实静态文件且版本唯一匹配的 `GET/HEAD` 成功响应可使用 `private, max-age=31536000, immutable`；无版本、错误版本、重复版本、HTML 与错误响应均保持 `no-store`。不要改成公共 CDN 缓存，也不要给 `/static` 配独立的免鉴权 alias/location。
- 应用仅对 CSS/JavaScript 静态响应启用 gzip；[Nginx 示例](../deploy/nginx.conf) 将 gzip 限制在 `/static/` 位置，保留 `Vary: Accept-Encoding`。包含 CSRF、绑定码与业务数据的 HTML/JSON 明确关闭压缩。静态响应不刷新 CSRF Cookie；页面与操作仍沿用原有鉴权、CSRF、Origin 与 CSP 校验。
- 管理台提供“跟随系统 / 浅色 / 深色”配色；只在浏览器本地保存配色选项。存储受限时仍可切换，无 JavaScript 时默认跟随系统；减少动态效果的系统偏好也会生效。
- 升级后在浏览器网络面板核对资源版本、缓存策略、CSS/JS gzip 与无 CSP 报错；用键盘检查跳到主要内容、认证方式切换、编辑/历史片段焦点及危险操作确认。取消或 Esc 不应发送操作，确认仅发送原操作一次；批次自动轮询不应抢走正在使用的焦点。

开发验收可使用 [浏览器测试入口](../tests/test_web_frontend.py) 与 [Chromium 检查脚本](../tests/frontend/browser-smoke.cjs)。Playwright/Chromium 使用项目外的独立安装，不新增生产依赖；所有页面来自临时数据库的真实 SSR 渲染，所有浏览器写请求均被拦截，不执行真实签到、通知或删除：

```bash
CHECKIN_PLAYWRIGHT_MODULE=/absolute/path/to/external/node_modules/playwright \
  .venv/bin/python -m pytest -q -s tests/test_web_frontend.py::test_frontend_browser_smoke
```

必要时可通过 `CHECKIN_CHROMIUM_EXECUTABLE` 指定可执行文件，通过 `CHECKIN_BROWSER_OUTPUT_DIR` 指定截图目录。未设置 Playwright 路径时只跳过这项可选浏览器检查；离线 [JavaScript 行为测试](../tests/frontend/behaviour.test.cjs) 仍由常规测试执行。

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

### 6.2 灾难恢复步骤
1. `docker compose down` 停止现有容器。
2. 将备份的数据库恢复为 `/app/data/checkin.db`（确保清理旧残留的 `-wal` / `-shm`），将匹配的 `credential.key` 恢复至 `/app/.secrets/credential.key`。
3. 确认文件属主为 `10001:10001`，目录权限 `0700`，密钥文件权限精确为 `0600`（权限过宽会被 `SecretBox` 拒绝启动）。
4. `docker compose up -d` 启动并检查 `/healthz` 与账号列表。

### 6.3 版本升级与数据库迁移
1. 按 6.1 完成数据库与密钥双备份。
2. `docker compose down` 停止旧实例。
3. 拉取新代码并执行 `docker compose up -d --build`。
4. 启动时 `init_db` 会在单个 `BEGIN IMMEDIATE` 事务内自动完成表结构升级与历史明文代理加密迁移；若缺少原密钥或解密失败，事务将完整回滚并拒绝启动，绝不损坏原数据。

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
