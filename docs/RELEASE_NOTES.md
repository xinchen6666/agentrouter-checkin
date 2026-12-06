# v0.2.0 — 发布说明（2026-12-06）

`agentrouter-checkin` `v0.2.0` 是一次面向日常自用体验、安全边界与运维可观测性的重大升级版本。它在保持单实例、全密文凭据隔离与保守核验核心原则的前提下，全面重构了前端管理台与专属登录页，完善了异步批次、通知管理、中文 Bot 双向控制、只读体检与数据库索引性能。

> 配套文档：[README](../README.md) · [生产部署手册](DEPLOYMENT.md) · [Bot 配置教程](BOT_SETUP.md) · [技术架构](ARCHITECTURE.md) · [数据库维护](MAINTENANCE.md) · [安全策略](../SECURITY.md) · [CHANGELOG](../CHANGELOG.md)

---

## 核心亮点

### 1. 管理台全面重构（曜石深色 / 日间瓷雾）
- **左侧固定导航 + 右侧通透工作区**：窄屏自动切换为紧凑顶栏与侧滑抽屉，全量数字采用等宽对齐，清除多余装饰与 320px 横向溢出。
- **精细排版与局部动效**：
  - **运行概览**：非对称 Bento 布局与 `1.55fr : 1fr` 宽屏站况双栏，避免奖励列截断；内置近 24 小时通知投递健康看板。
  - **账号管理**：每日可视化签到时间选择器（分钟级随机延迟 + 实时窗口预览，兼容高级 Cron）；账号行直接露出「签到 / 历史 / 编辑」，次级操作收纳进溢出菜单。
  - **站点 / 通知 / Bot 绑定**：卡片画廊展示；新增、编辑与运行历史统一使用带焦点隔离的滑出抽屉，站点运行设置改为不撑开卡片的弹窗。
- **轮询不打断操作**：后台自动刷新保留已勾选的管理员授权与展开的批次进度，局部刷新失败仅标记对应区域而不覆盖当前提示，标签页隐藏时自动暂停轮询。
- **100% 本地托管 + 严格 CSP**：内置升级至 HTMX `2.0.11`，本地 SVG 图标与动效，无外部 CDN、无外部字体、无内联脚本或内联样式属性；静态资源按内容 SHA256 版本化并仅对 CSS/JS 启用压缩。

### 2. 可选专属管理员登录页（向后兼容）
- 在 `.env` 中同时配置 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD_HASH`（Argon2id 哈希）即可启用 `/login` 专属登录页，内置本地绘制的动态节点脉冲图（含业务节点标签）、右上角浅/深/跟随系统主题切换、密码显隐、失败轻震动与提交态反馈。
- **安全边界**：Argon2id 校验（未知账号同样耗时避免时序探测）、签名且带有效期的 `HttpOnly` + `SameSite=Strict` 会话 Cookie、登录后轮换 CSRF、按来源限速、统一模糊错误提示与站内回跳校验；HTMX 局部请求未认证返回 `HX-Redirect` 整页跳转。
- **静态资源隔离**：`/login` 仅加载轻量公开脚本 `login.js`、`theme.js`、`app.css` 与 `favicon.svg`，主控制台脚本（`htmx.min.js`、`app.js`、`schedules.js`）继续保持在鉴权边界内，未认证访问登录页无 303 资源重定向。
- **零破坏升级**：未配置登录凭据时行为与旧版完全一致（继续使用反代 Basic Auth + `X-Admin-Token`，`/login` 返回 `404`）；配置后反代令牌通道仍可并存。新增 [deploy/Caddyfile.example](../deploy/Caddyfile.example) 演示两种反代模式。

### 3. 运维诊断与性能增强
- **只读一体体检 CLI（`checkin doctor`）**：运行 `docker compose exec -T checkin python -m checkin_app doctor --json`，不登录、不写库、不触发签到，自动核对 `.env`、SQLite 完整性与 schema 版本、`credential.key` 权限与抽样解密配对，并通过公开 `GET /api/status` 诊断站点可达性（网络 / TLS / 超时 / 403 / WAF / 5xx）与 `quota_per_unit` 漂移。
- **数据库 Schema v3 → v4 性能升级**：新增持久批次与绑定候选表（v3）及 `notification_outbox.last_attempt_at` 与 8 个原生列复合索引（v4），消除账号列表 N+1 查询，统一 SQL 聚合统计与站点本地 IANA 时区展示。
- **显式保守维护工具**：提供默认只读、需备份确认的有界 Trace / 终态 Outbox 清理工具，永久保留运行证据与去重账本（详见 [docs/MAINTENANCE.md](MAINTENANCE.md)）。

### 4. 保守核验、通知与中文 Bot 体验
- **异步持久批次 + 活跃目标保护**：单账号与批量手动签到统一走 `202` 持久请求去重链路；跨站点并发、同站点串行间隔，全局最多 3 路并发。排队/执行期间拒绝删除账号或篡改凭据/站点目标，防止任务漂移。
- **更稳健的流水核验与 Cookie 导入**：AgentRouter 优先按站点当日精确签到流水核验（必要时只读分页回查最多 3 页 × 100 条），区分未知金额与确认零；支持完整作用域与到期属性的浏览器 Cookie JSON 导入。
- **Web 密文通知管理 + 独立 Telegram 代理**：支持在网页直接管理飞书文本/卡片/Webhook 与 Telegram 通知渠道、单次测试发送与显式清空密钥；Telegram 代理与账号/站点/全局代理完全隔离。
- **自然中文 Bot 与免查 ID 绑定**：支持无斜杠中文指令（`状态`、`余额`、`统计`、`签到`、`暂停`、`恢复`）与原斜杠别名；通过 10 分钟一次性发现码 + Web 人工批准完成绑定，未知身份全程静默。

---

## 从 v0.1.0a1 升级指南

1. **备份数据与密钥（务必分开放置）**：
   ```bash
   snapshot="agentrouter-checkin-$(date -u +%Y%m%dT%H%M%SZ).db"
   docker compose exec -T checkin python /usr/local/bin/checkin-backup --output "/app/data/backups/$snapshot"
   docker cp "$(docker compose ps -q checkin):/app/data/backups/$snapshot" "./$snapshot"
   chmod 600 "./$snapshot"
   ```
   同时确认 `.env` 与 `checkin-secrets` 卷内的 `credential.key` 已有独立加密备份。
2. **拉取新代码并重建启动**：
   ```bash
   docker compose down
   git pull origin main
   docker compose up -d --build
   ```
3. **升级后只读验证**：
   ```bash
   curl -fsS http://127.0.0.1:8000/healthz
   docker compose exec -T checkin python -m checkin_app doctor --json
   ```
- **数据迁移兼容性**：启动时在单个 `BEGIN IMMEDIATE` 事务内自动完成 schema v3/v4 增量建表与复合索引创建，不修改已有凭据密文与通知策略；若密钥缺失或校验失败，事务完整回滚并拒绝启动。
- **反代兼容性**：原有 Nginx / Caddy Basic Auth + `X-Admin-Token` 配置无需改动即可直接升级；建议确认反代压缩仅作用于 `/static/*`（参考 [deploy/nginx.conf](../deploy/nginx.conf) 与 [deploy/Caddyfile.example](../deploy/Caddyfile.example)）。

---

## 验证摘要

- **离线全量回归**：Python 3.12 锁定依赖环境下运行完整 `pytest` 回归套件（含协议核验、WAL 并发、硬崩溃恢复、登录鉴权、公开资源隔离、Web/Bot/通知与维护工具）与离线 Node.js 前端行为回归（35 项），以及隔离虚拟环境 wheel/sdist 打包构建测试（`scripts/check_release.py`）和容器冒烟测试（`scripts/docker_smoke.py`）。
- **静态安全约束**：零外部 CDN/字体/图标库，零内联脚本/样式属性，零明文凭据/私有服务器信息入库。
- **说明**：浏览器 WAF 兜底仍保持默认关闭的接口契约（无内建浏览器与 CAPTCHA 破解）；首次部署或大版本升级后仍建议按 [部署手册第 7 节](DEPLOYMENT.md) 进行真实账号与连续运行观察。

---

<details>
<summary>历史版本：v0.1.0a1（2026-11-29 开发预览）</summary>

- 双引擎保守核验 Provider（`AgentRouterProvider`、`NewAPIProvider` / `AnyRouterProvider`）与双层 JSL/acw WAF 求解器（纯 Python + Linux `seccomp` 禁网 Node 沙箱）。
- `SecretBox` 独立 `0600` Fernet 主密钥加密、SQLite WAL 事务迁移、`F01–F07` 并发竞争与崩溃恢复防护。
- FastAPI + 本地 HTMX 管理台、飞书长连接与 Telegram 长轮询 Bot、事务型 `NotificationOutbox`、多阶段非特权 Docker 镜像与 379 项初始离线回归测试。

</details>
