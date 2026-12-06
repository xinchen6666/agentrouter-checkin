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
- **可选管理员账号登录**：配置 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD_HASH` 后，管理台额外提供专属登录页。密码仅以 **Argon2id** 哈希保存（复用 `PasswordHasher`），明文永不落库或回显；登录成功签发 **HMAC 签名、带有效期、`HttpOnly` + `SameSite=Strict`**（HTTPS 下强制 `Secure`）的会话 Cookie，并**轮换 CSRF 令牌**，旧令牌随会话失效。登录失败统一返回模糊提示（不区分账号或密码错误），未知账号同样执行 Argon2 校验以避免时序区分；连续失败按来源限速，限速期间即使密码正确也拒绝。未登录的页面请求跳转登录页（回跳地址严格限制为站内路径，防止开放重定向）；HTMX 局部请求返回 `HX-Redirect` 通知整页跳转，**绝不把登录页嵌入局部容器**；业务接口严格拒绝未认证请求，仅登录页所需静态资源放行。
- **鉴权通道向后兼容**：`X-Admin-Token` 请求头通道完整保留，既有的反代部署与自动化回归无需改动即可继续工作；未配置登录凭据时行为与此前完全一致（未认证返回 `401`）。
- **严格受信 Origin 与防重定向泄密**：`AsyncSiteClient` 强制验证 TLS 证书，仅允许向站点配置的 `trusted_origins` 发送请求，按 RFC 作用域精确匹配 Cookie，并拒绝跨域重定向以防止 `session` 或 `Authorization` 外泄。
- **WAF 求解子进程沙箱**：当纯 Python 求解器无法覆盖新型挑战时，Node.js 兜底求解运行在空环境变量、独立 `vm` 上下文、禁用文件写入（`RLIMIT_FSIZE=0`）、内存/CPU 限额及 **Linux `seccomp` 内核级禁网** 子进程中；缺少 `seccomp` 支持的运行环境将直接拒绝启动 Node 求解。
- **Bot 零凭据面与白名单静默**：未知或已停用身份发送普通消息完全静默。有效的 Web 身份发现码只能静默采集平台用户与会话 ID，不授予查询/执行权限；必须回 Web 明确批准（默认只读，管理员另行选择），新邀请只存哈希并一次性消费。所有凭据录入与替换仅限 Web 管理台，Bot 永不接收密码或 Cookie。
- **批次接受与查询分离**：Web/Bot 受理先落持久批次，再由受控任务调用唯一 Runner。操作 ID 持久去重；断连或取消回复等待器不取消已受理业务，GET/重启/重复请求仅查状态。批次中断不自动续跑，上游提交是否发生仍以 Runner 租约/流水核验为准。
- **活跃目标不可偷换**：账号删除/凭据/auth/站点关联/代理重绑，以及本站 Origin/协议/出口/时间额度变更，都在与批次接受、Runner claim 相同的 `BEGIN IMMEDIATE` 写锁内拒绝活跃目标。防止排队数字 ID 被 SQLite 重用后执行另一身份，也防止站点修改将旧凭据发送到新目的地。普通账号/站点暂停仍允许，Runner 在实际调用前复核暂停；已发出的请求不能被撤回。仅已完成的公开批次快照可跨账号删除保留。
- **通知凭据与代理隔离**：渠道测试只发一次消息，结果不明不自动补发，绝不调用 Runner 或伪造运行记录。敏感输入只写不读，空白保留、清空显式选择；Web 更新/删除强制 revision CAS。Telegram 轮询与通知独立显式代理，不读取账号/站点代理或进程全局代理。环境种子用不可变 ID 映射与删除 tombstone，重命名/删除不会在重启时偷偷恢复推送。
- **Cookie JSON 不执行代码**：只解析 Cookie 数据，不执行 cURL/脚本，不导入 localStorage 或第三方 OAuth 凭据；第三方 domain、歧义重复 Cookie、非法属性拒绝保存。domain/path/secure/host_only 与到期属性保留，过期 Session/挑战 Cookie 不发送。

### 部署者需自行保障的边界
- **宿主机 root 与备份隔离**：同时持有 SQLite 数据库文件（`/app/data/checkin.db`）和主密钥文件（`/app/.secrets/credential.key`）即可解密凭据。请务必将密钥与数据库备份分置在不同安全位置，并限制宿主机 `root` 及 Docker Socket 权限。
- **单实例排他运行**：系统依赖同一数据卷上的 `flock` 文件锁与 SQLite WAL `BEGIN IMMEDIATE` 写锁，不支持多容器副本或跨节点共享数据库。
- **合规自用边界**：本软件仅面向个人管理少量自有账号设计，禁止用于批量商业代签、绕过付费配额或违反目标站点服务条款的行为。
- **浏览器兜底尚未启用**：新增接口仅允许受信应用显式注入公开 HTTPS GET 准备适配器；不传账号凭据、不登录、不解 CAPTCHA，写操作或验证码后禁止调用。Protocol 不是安全沙箱；真正适配器需隔离进程/临时 profile、受控出口、TLS 验证及超时清理，详见 [WAF 安全接入契约](docs/WAF_FALLBACK.md)。本次没有安装浏览器或验证真实强 WAF。
- **网络投递无法撤回**：已受理的签到和已发出的通知不能因关闭网页/撤权自动撤销；管理权限撤销会阻止后续 Bot 回复，但已进入网络投递的消息无法召回。通知 Outbox 独立重试可能因上游响应丢失产生重复消息，却不会重复签到；测试发送则从不自动重试。

---

## 3. 漏洞报告（Reporting a Vulnerability）

如发现凭据泄露风险、认证绕过、CSRF/SSRF、沙箱逃逸或日志脱敏遗漏等安全问题：

1. **请勿在公开 Issue 中直接贴出可利用 PoC、真实域名或任何真实凭据**。
2. 请优先通过 GitHub 仓库的 **Security Advisories（Report a vulnerability）** 私密提交，或在脱敏后联系仓库维护者（`@xinchen6666`）。
3. 提交时建议附上：复现条件、受影响模块路径（如 `checkin_app/web/app.py` 或 `checkin_app/providers/transport.py`）、最小离线复现用例及修复建议。
