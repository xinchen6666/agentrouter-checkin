# 安全策略与威胁边界（Security Policy）

`agentrouter-checkin` 会存储加密后的上游站点登录凭据、Session Cookie、代理认证 URL 与机器人通信密钥。请在使用和报告问题时遵循以下安全准则。

---

## 1. 支持版本（Supported Versions）

| 版本 | 支持状态 | 运行时基线 |
| --- | :---: | --- |
| `0.1.x`（当前 `0.1.0a1`） | 支持 | Linux `x86_64` · CPython `3.12` · Docker Compose v2 |

---

## 2. 安全设计边界（Security Model & Boundaries）

### 已内置的纵深防御控制
- **认证加密隔离（`SecretBox`）**：账号密码、Session Cookie、Bot 密钥、账号级代理（`proxy_override`）与站点级代理（`proxy_url`）均使用独立 `0600` 权限密钥文件（Fernet AES-128-CBC + HMAC-SHA256）加密存储；数据库公开列、Web 模板与日志全部强制脱敏，绝不回显明文或用户认证段。
- **双层管理台鉴权**：生产环境要求前置 HTTPS 反向代理校验身份后覆盖注入 `X-Admin-Token`（服务端使用 `hmac.compare_digest` 常量时间比对）；所有状态变更路由强制校验签名 `SameSite=Strict` + `HttpOnly` CSRF Cookie、`Origin` 与 `Sec-Fetch-Site`，并附带严格 `Content-Security-Policy`（禁止内联脚本与外部资源加载）。
- **严格受信 Origin 与防重定向泄密**：`AsyncSiteClient` 强制验证 TLS 证书，仅允许向站点配置的 `trusted_origins` 发送请求，按 RFC 作用域精确匹配 Cookie，并拒绝跨域重定向以防止 `session` 或 `Authorization` 外泄。
- **WAF 求解子进程沙箱**：当纯 Python 求解器无法覆盖新型挑战时，Node.js 兜底求解运行在空环境变量、独立 `vm` 上下文、禁用文件写入（`RLIMIT_FSIZE=0`）、内存/CPU 限额及 **Linux `seccomp` 内核级禁网** 子进程中；缺少 `seccomp` 支持的运行环境将直接拒绝启动 Node 求解。
- **Bot 零凭据面与白名单静默**：未在 Web 管理台完成一次性绑定码核销的身份发送任何消息均保持完全静默；所有凭据录入与替换仅限 Web 管理台操作，Bot 通道永不接收密码或 Cookie。

### 部署者需自行保障的边界
- **宿主机 root 与备份隔离**：同时持有 SQLite 数据库文件（`/app/data/checkin.db`）和主密钥文件（`/app/.secrets/credential.key`）即可解密凭据。请务必将密钥与数据库备份分置在不同安全位置，并限制宿主机 `root` 及 Docker Socket 权限。
- **单实例排他运行**：系统依赖同一数据卷上的 `flock` 文件锁与 SQLite WAL `BEGIN IMMEDIATE` 写锁，不支持多容器副本或跨节点共享数据库。
- **合规自用边界**：本软件仅面向个人管理少量自有账号设计，禁止用于批量商业代签、绕过付费配额或违反目标站点服务条款的行为。

---

## 3. 漏洞报告（Reporting a Vulnerability）

如发现凭据泄露风险、认证绕过、CSRF/SSRF、沙箱逃逸或日志脱敏遗漏等安全问题：

1. **请勿在公开 Issue 中直接贴出可利用 PoC、真实域名或任何真实凭据**。
2. 请优先通过 GitHub 仓库的 **Security Advisories（Report a vulnerability）** 私密提交，或在脱敏后联系仓库维护者（`@xinchen6666`）。
3. 提交时建议附上：复现条件、受影响模块路径（如 `checkin_app/web/app.py` 或 `checkin_app/providers/transport.py`）、最小离线复现用例及修复建议。
