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
NOTIFY_STRATEGY=fail_only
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
>   -t agentrouter-checkin:0.1.0a1 .
> docker compose up -d --no-build
> ```

---

## 3. 配置 Nginx HTTPS 反代与双层鉴权

`compose.yaml` 仅将端口绑定在 `127.0.0.1:8000`。公网访问采用 **Nginx HTTP Basic Auth + 服务端注入 `X-Admin-Token` + 应用层签名 CSRF/Origin 校验**：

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

---

## 4. 上线前连通性探针（Stage 0）

在录入正式账号前，先在容器内运行无凭据公共探针，确认目标服务器到 `ps.air-outer.com`、`agentrouter.org` 与 `anyrouter.top` 的网络可达性及 WAF 挑战形态：

```bash
docker compose exec -T checkin python /app/scripts/verify_links.py --public-only
```

- 默认 `--public-only` 仅发送无凭据的公共 `GET` 请求，输出严格白名单脱敏 JSON（不含响应正文与敏感头）。
- 若目标机房直连受阻，可在 Web 管理台 **站点** 页面或 **账号** 页面配置 `http(s)://` 或 `socks5(h)://` 代理（账号级代理优先于站点级代理，所有代理认证信息均由 `SecretBox` 加密存储）。
- 仅在需要单次真实验证时，通过临时环境变量配合 `--live` 显式运行一次，验证通过后立即清理终端环境。

---

## 5. 飞书与 Telegram 双向配置

### 5.1 飞书自建应用（推荐，免公网暴露回调端口）
1. 登录飞书开放平台创建企业自建应用，开启 **机器人** 能力。
2. 在权限管理中开通接收与发送消息权限（如 `im:message`、`im:message.p2p_msg:readonly`、`im:message.group_at_msg:readonly`）。
3. 在 **事件与回调** 中选择 **使用长连接接收事件**，订阅接收消息事件 `im.message.receive_v1`，创建版本并发布应用。
4. 在 `.env` 中填入 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`（如需主动推送通知，同时填写目标 `FEISHU_CHAT_ID` 或 `FEISHU_OPEN_ID`），执行 `docker compose up -d` 重启生效。

### 5.2 身份绑定与权限控制
1. 打开 Web 管理台 **Bot 绑定** 页面，选择平台并填入用户的飞书 `open_id`（或 Telegram `user_id`），点击生成绑定码（10 分钟有效，一次性使用）。
2. 在下方消费表单填入该绑定码与目标会话 `chat_id`；如需允许该身份在聊天里触发 `/签到`、`/暂停`、`/恢复`，勾选 **授予管理员控制权限**。
3. 未绑定或已停用的身份发送任何消息均保持静默不响应；所有账号凭据与身份信息更新只能在 Web 管理台操作，Bot 永不接收凭据。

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

- [ ] `verify_links.py --public-only` 探测主备域名 TLS 与 WAF 状态正常。
- [ ] AnyRouter（导入本站 Session）与 AgentRouter（邮箱密码）各手动触发一次签到，核对当日 `type=4` 流水时间、额度换算与二次重登退出方法（默认 `GET`，`404/405` 自动回退 `POST`）。
- [ ] 飞书 / Telegram 收到预期通知卡片，且管理员 `/状态`、`/余额`、`/签到` 指令及重启后消息去重正常。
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
| 启动报错 `Unable to decrypt` 或拒绝自动创建密钥 | 数据库已有加密凭据，但 `/app/.secrets/credential.key` 丢失或与数据库不匹配 | 恢复与该数据库配对的原始 `credential.key`（权限 `0600`，属主 `10001:10001`）；切勿用无关新密钥强行替换 |
