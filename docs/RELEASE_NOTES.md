# 0.1.0a1 — 开发预览

本版本对外项目名为 **agentrouter-checkin**，Python 模块仍为 `checkin_app`。
配套文档见 [README](../README.md)、[生产部署与验收指南](DEPLOYMENT.md)、[技术架构说明](ARCHITECTURE.md)、[安全策略](../SECURITY.md) 与 [CHANGELOG](../CHANGELOG.md)。
真实站点和连续 7 天运行仍需在部署到目标服务器后按验收清单核实。

## 当前源码补修（未另发版本）

### 界面重构与管理员登录

- 管理台整体重构为「左侧固定导航 + 右侧工作区」仪表台布局：深色曜石为主视觉，浅色日间瓷雾同等精致；窄屏自动切换为紧凑顶栏与侧滑抽屉。金额、余额、时间与统计数字统一等宽对齐；旧版英文大写引导词、emoji 与孤立分隔圆点已清除。
- 运行概览改为非对称 Bento 布局；账号行只直接露出「签到」与历史 / 编辑图标，暂停 / 恢复、解除人工暂停、删除收纳进「更多操作」菜单；站点、通知渠道与绑定身份改为卡片画廊；新增与编辑表单统一使用滑出抽屉。
- 新增专属管理员登录页（本地 SVG 路由脉冲图、密码显隐、失败轻震动、提交加载态）。配置 `ADMIN_USERNAME` + `ADMIN_PASSWORD_HASH` 后启用：Argon2id 校验、签名且带有效期的 `HttpOnly` 会话 Cookie、登录后轮换 CSRF、按来源限速、失败统一模糊提示。
- 鉴权向后兼容：反代 `X-Admin-Token` 通道完整保留，可与登录页并存；未配置登录凭据时行为与此前完全一致（未认证返回 `401`）。未登录页面跳转登录页并严格校验站内回跳地址；HTMX 局部请求返回 `HX-Redirect` 通知整页跳转，绝不把登录页嵌入局部容器。
- 全部图标、样式、动效与脚本本地托管：无 CDN、无外部字体或图标库、无内联脚本与内联样式属性，严格 CSP 保持不变。界面预览见 [docs/screenshots/](screenshots/)。

### 视觉与交互升级

- 统一本地 SVG 图标、浅深色表面层次、指标卡、按钮加载反馈与批次进度动效；图标式配色切换仍支持浅色 / 深色 / 跟随系统，所有资源遵守原有 CSP。
- 账号编辑、凭据更新、运行历史与自定义站点编辑使用抽屉；站点运行设置使用弹窗。弹层隔离背景焦点，支持 Tab 循环和 Esc 关闭；直接打开编辑 URL 同样初始化，保存后焦点回到更新后的入口，校验失败保留输入。
- 成功 / 错误提示通过浮动 Toast 展示；通知策略与平台选择卡片减少竖向堆叠，平台支持方向键、Home、End 切换。手机统计说明与长金额完整可见，折叠入口保留可见焦点，减少动效偏好同时作用于滚动。
- 保留 HTMX 局部刷新、CSRF、请求编号、危险操作确认及轮询勾选状态；没有增加外部前端依赖或修改后端业务接口。禁用 JavaScript 时编辑与新增表单保留原生入口。

### 本轮前端补修

- 后台轮询不再丢弃用户已在区域内做出的选择：「授予管理员」复选框与批量进度展开状态在刷新后保留；勾选按身份匹配，新到达的候选不会继承他人的勾选，避免静默把管理员授权降级为只读。
- 后台刷新失败只把所属区域标记为「自动刷新暂时失败」，不再覆盖用户正在阅读的全局提示；用户自己触发的失败仍正常报错。
- 手动刷新替换自身区域后恢复键盘焦点，不再掉回页面顶部。
- 标签页隐藏时暂停周期轮询，切回前台自动恢复。
- 新增浅色 / 深色 / 跟随系统显示模式、减少动效适配、键盘跳转链接与页面内危险操作确认框（取消与 Esc 不发送请求）；升级内置 HTMX 至 2.0.11 并加入本地 favicon。

- Web 时间按站点 IANA 时区/UTC 偏移显示；今日状态每账户仅计最新结果，执行次数、未运行数与确认奖励单独展示。
- 持久批次立即受理、只读轮询，保留 Runner 全局并发 3 与同站间隔；操作 ID 去重，断连/回复失败/重启不重放。
- 活跃批次目标的账号删除/凭据重绑及站点目的地/协议/代理变更同事务拒绝，防止排队 ID 重用与凭据目标漂移；普通暂停仍允许，Runner 在网络调用前复核。未执行/中断项奖励未知，不显示确认零；Bot 回复停止失败也不跳过业务批次收尾。
- AgentRouter 旧会话余额/身份先读，精确签到流水优先；必要时只读回查最多 3 页 × 100 条全类型流水，严格校验倒序、日期和重复边界。分页穷尽仍不盲目重放写操作；`checked_in`/充值/余额变化不能冒充奖励，未知金额不显示确认零。
- Cookie JSON 数据导入与完整作用域/到期属性保留；通知 Web 密文管理、单次测试、Telegram 独立代理、默认新渠道 `always` 与既有策略保留；环境渠道重命名/删除不在重启时双推或复活。
- 自然中文 Bot、先受理/后汇总、免手填 ID 身份发现及 Web 明确批准权限；未知用户静默保持不变。
- 新增[默认关闭的浏览器安全接入契约](WAF_FALLBACK.md)，无浏览器安装/启用、无真实强 WAF 可用保证。
- schema v3 仅增加 `batch_runs`、`batch_items`、`bot_binding_requests` 表；通知种子映射/tombstone 进入非敏感 `app_settings`，不改变密钥格式或旧凭据。升级先备份，旧未完成批次只标中断、不续跑。

### 本轮性能与运维补修

- 新增只读体检 CLI `python -m checkin_app doctor`（控制台脚本 `checkin doctor`）：核对 `.env`、`ADMIN_TOKEN`/`PUBLIC_BASE_URL`、SQLite 完整性与 schema、`credential.key` 权限/属主/与数据库配对抽样，并用公开 `GET /api/status` 分类站点可达性（网络/TLS/超时/403/WAF/5xx）与 `quota_per_unit` 漂移；`--json` 单行输出、退出码 `0/1/2`，`--skip-network` 离线可用。不登录、不写库、不触发签到。
- 账号列表/单账号摘要统一安全投影与批量最新记录查询；统计改为 SQL 聚合与每行一次奖励证据解析，今日原生列索引查询使用固定三分支 `CROSS JOIN` 避免 SQLite 反向驱动全历史扫描。累计奖励仍有一次历史账本扫描，不宣称常数耗时。
- 单账号手动签到与批量使用同一持久 request-ID 受理链路，HTTP `202 + Location` 后只读轮询，跳过/停用/人工暂停不再包装为成功；保留鉴权、CSRF、并发和租约不变量。
- Web 历史只读筛选/分页（每页最多 100）、最多 8 个异常账号快捷入口、自定义站点编辑与受保护删除。代理只写、未展示协议字段保留；有账号、历史或活跃目标时不允许删除站点。
- 固定 `SafeUserError` 白名单公开说明；凭据更新单次解密/加密，不透传提交值、密文或异常原文。Bot 精确账号/站点筛选、歧义拒绝与转义后 UTF-16 限长，长列表保留总数和明确截断提示。
- 成功 Node 探针按可执行文件指纹缓存并合并并发，失败不缓存；接受的挑战 Cookie 缓存有界且到期清理，原有独立子进程/禁网约束不变。
- 通知健康仅查询投递元数据：近 24 小时成功/失败/策略跳过与全部在途、最近安全错误和下次重试；记录真实尝试时间，删除渠道残留终态化，sender 缓存有界且关闭与发送串行。
- schema v4：新增 `notification_outbox.last_attempt_at` 与 8 个原生列复合索引，重复升级幂等，不要求外部 SQLite 写入连接安装 UDF。大历史首次创建索引可能耗时，仍须先停旧实例并分别备份 DB/密钥。
- 新增[显式保守维护指南](MAINTENANCE.md)与脚本：默认只读，写入需 `--apply --backup-confirmed`，只裁剪旧 Trace/清理终态与过期临时行，永久保留运行行/奖励证据及去重账本。不完整 WAL 副本拒绝，时间预算为软预算；无自动清理、VACUUM 或阻塞式 checkpoint。
- 账号最新摘要/历史开始时间索引排序仍依赖规范 UTC 存储，手工 SQL 混入异构时间文本尚未全库修复；今日状态排序已按精确 UTC 微秒归一化。分页是只读当前视图而非冻结快照。

下面的 379 项/容器验证记录属于 2026-11-29 的历史版本验收；当前源码补修的验证结果单独记录于下文，不据此宣称已经重新完成真实站点/容器验收。

## 修复内容

| 项目 | 行为与回归证据 |
|---|---|
| F01 凭据竞争 | 身份更新、删除与 claim 先取得 SQLite 写锁；凭据版本与 claim token 共同限制结果写回。真实 WAL 线程屏障回归覆盖三种修改，以及过期持有者写回失败。 |
| F02 硬崩溃 | 持久保存 claimed / submitted；provider 前提交执行意图。`os._exit` 子进程测试证明排队可回收、可能已提交的任务只生成一次 UNVERIFIED + manual_hold，结果与 Outbox 同事务。 |
| F03 模糊写入 | 5xx、ReadError、RemoteProtocolError、无法解析的写响应进入 write_uncertain；只读查当日流水，确认后 ALREADY，未确认保持 UNVERIFIED。明确凭据拒绝为 MANUAL_REQUIRED，业务拒绝不会被余额或流水覆盖。OAuth GET 也不自动重放。 |
| F04 代理加密 | 账号真实代理进入 secret_cipher；站点新增 proxy_cipher。公开列只保存无 userinfo 地址，runtime 解密恢复真实出口。凭据替换保留代理；编辑空白保留、显式清空。内置种子只插入，不覆盖已有设置。 |
| F05 业务日期 | 证据携带核验流水的站点业务日期，落入 RunLog / Outbox / stats / last_success_date。provider 实际开始另存，排队跨午夜用实际开始日；无日期跨日结果为 UNVERIFIED。 |
| F06 Bot 去重 | DB 唯一平台/会话/消息 ID，在执行前占用。重建 Router、不同线程并发和 processing 残留不重复执行；回复失败不重做业务。Telegram offset 也持久保存。 |
| F07 WAF 降级 | canonical 候选被拒后强制一次 Node；有限轮次，只有接受响应才标 solved/cache。真实 Node wrong-canonical→accepted 与拒绝不缓存回归。seccomp、空环境、资源限制保留。 |
| AgentRouter logout | SiteSpec/DB/Service/Web/probe 统一默认 GET；仅明确 404/405 才兼容 POST。持有旧 Session 的二次运行、405、超时、协议中断、401 和失败后不清 cookie / 不登录都有回归。默认方法仍需真实站点验证。 |

生产等价测试保留了原 PoC 17 项有价值行为，包括 canonical/literal/置换/XOR、登录与 Session、业务失败不误报、WAF GET 准备、禁止 write 重放、自定义换算和 AgentRouter 不调用 sign_in。旧 PoC 的“余额增长即成功”和自动第三方 OAuth 假设已由安全的生产模块测试替代。测试不导入 `poc/` 或 `reference/`。

## 数据库升级

启动使用 `BEGIN IMMEDIATE` 完成结构、代理数据和种子事务，失败整体回滚。旧 schema 新增：

- accounts：credential_version、execution_phase、execution_trigger、execution_started_at、execution_version。
- sites：proxy_cipher、logout_method（默认 GET）。
- run_logs：business_date、provider_started_at。
- bot_messages：唯一消息占用与处理状态；Telegram offset 进入 app_settings。
- v3：持久批次/项与绑定发现请求表。
- v4：notification_outbox.last_attempt_at 和 8 个原生列复合索引；不修改 SecretBox 格式，不为外部连接建立依赖 Python UDF 的表达式索引。

升级前停止旧实例，并分别备份一致性 DB 与原 SecretBox 密钥。生产启动在迁移前取得原密钥；已有密文但密钥缺失时拒绝创建替代密钥。迁移代理时任何缺密钥、错密钥、解密错误和写入中断都拒绝启动并保留原数据。无代理旧库可仅执行结构升级。

旧 active lease 没有 provider 阶段证据，按可能已提交处理；过期后人工暂停。旧执行日期优先使用 evidence.business_date / evidence.date，缺少则按旧 started_at 和站点时区回填，标记 legacy_started_at。这只能兼容旧数据，不能证明历史跨午夜归日全部正确。

代理迁移的安全范围为逻辑数据。SQLite 旧页、WAL、旧备份和磁盘快照可能仍含旧明文。需要清理时先停机、校验迁移，创建受保护的新紧凑 DB 副本并验证恢复，再按存储策略处理旧 DB/WAL/SHM/快照；必要时轮换代理密码。不要宣称覆盖写即可擦除所有历史字节。

## 发布与部署

- MIT 版权 xinchen6666；保留 qizhuxu MIT、millylee BSD-2-Clause 与 HTMX 0BSD 完整声明，并纳入 wheel/sdist。
- 项目、README、镜像统一 agentrouter-checkin；版本 0.1.0a1。
- Linux x86_64 / CPython 3.12 为本次支持范围。运行、开发、构建锁文件使用实际可下载的版本与 SHA-256，Docker/CI 使用相同运行闭包。
- 研究、PoC、旧设计/验收草稿、环境文件、密钥和私有备份忽略；本地文件保留，不进入 wheel/sdist。
- 公开配置统一示例域名 checkin.example.com，Compose 要求用户填写 PUBLIC_BASE_URL。
- PR/push CI 只有 contents:read，执行离线 pytest、干净包安装验证、Docker health 和离线 Node fixture；无真实账号/Bot secrets。
- 公共探针默认忽略环境中的账号凭据；仅显式 --live 才会单次登录/签到，并复用生产 provider 判定。

## 验证记录

界面重构与管理员登录验证（2026-12-06 Asia/Shanghai）：

- 全量回归 **1190 passed, 1 warning**，无失败或跳过；其中真实 Chromium 场景 **37 项**、新增登录鉴权测试 **15 项**、离线 JavaScript 行为回归 **33 项**。唯一警告仍是 Starlette TestClient 的 httpx 迁移提示。
- 登录鉴权覆盖：未登录页面跳转、HTMX 局部请求返回 `HX-Redirect` 且响应体为空、错误凭据统一模糊提示、登录成功签发 `HttpOnly` + `SameSite=Strict` 会话并轮换 CSRF、登出清除会话、开放重定向拦截、限速期间即使密码正确也拒绝、反代令牌通道继续可用、未配置凭据时保持 `401` 旧行为、会话签名防篡改与过期、未知账号同样执行 Argon2、限速器内存有界。
- 修复均在真实浏览器中确认后完成，未凭推测改动：320px 横向溢出、无 JavaScript 无法添加账号、菜单取消后焦点丢失、登录页密码显隐失效、超长金额溢出卡片、站点运行设置弹窗撑开卡片。
- 静态约束复核：无内联样式属性、无内联脚本、无 CDN / 外部字体 / 图标库、脚本无 `eval` / `new Function`，全部静态资源带内容哈希版本。
- 所有浏览器写入被测试夹具拦截，未触发真实签到、通知或删除；截图使用隔离演示数据。本轮未进行生产部署。

视觉与交互升级验证（2026-12-05 Asia/Shanghai）：

- 全量回归（启用 Chromium）**1175 passed, 1 warning**，没有失败或跳过；最后的筛选隐藏行焦点补修后，前端与资产专项复验 **81 passed**，包含 **37 个真实浏览器场景**及 **33 项离线 JavaScript 行为回归**。
- 覆盖抽屉键盘隔离与恢复、直接编辑 URL、保存成功 / 失败、站点 OOB 清空、隐藏行焦点兜底、平台键盘切换、无 JavaScript 表单回退、CSP、CSRF、请求编号与轮询状态。所有浏览器写入被测试夹具拦截。
- 浅深色、多屏宽统计说明和长奖励数字布局通过，减少动画偏好与折叠入口焦点可见；脚本语法、依赖检查与 `git diff --check` 通过。重新构建 wheel/sdist 并核对源码、模板、静态资源与测试内容。
- 唯一警告是现有 Starlette TestClient 的 httpx 迁移提示。本轮未进行生产部署或真实签到 / 通知投递；源码推送不会自动更新已安装应用或旧镜像。

本轮前端补修验证（2026-12-04 UTC，现有 CPython 3.12 开发环境）：

- 全量离线回归 `.venv/bin/pytest -q` 为 **1175 passed, 1 warning**，无失败或跳过。唯一警告仍是 Starlette TestClient 的 httpx 迁移提示，未为消除警告更改依赖。
- 前端离线行为回归 **33 项**、真实 Chromium 冒烟 **25 项**全部通过。浏览器检查使用真实 SSR 夹具并拦截全部写请求，未触发真实签到、通知或删除。
- 新增回归经反向验证：临时移除修复后，对应的 4 项测试确实失败；无鉴别力的用例已删除而非保留。
- 修复前先用真实浏览器探测确认问题存在，未凭推测改动；实测确认无关的怀疑点（轮询并发、删除后焦点归属）未做修改。
- `git diff --check` 通过；合并远端提交时解决了 3 处冲突，两侧意图（余额与已用金额展示、异步批次测试）均保留，合并后重跑全量回归通过。

本轮性能与运维补修验证（2026-12-03 UTC，现有 CPython 3.12 开发环境）：

- 修复前完整离线基线 **937 项通过**。完成查询/Web/Bot/WAF/协议/通知/维护及回归后，最终 `.venv/bin/pytest -q --tb=short` 为 **1081 passed, 1 warning in 131.93s**，增加 144 项回归；没有失败或跳过。唯一警告仍是 Starlette TestClient 的 httpx 迁移提示，未为消除警告更改依赖。
- 100 账号 × 30 天 / 3000 行历史的专项验证：账号列表（10 与 100 账号）及单账号摘要固定 **3 次 SQL**，统计固定 **4 次 SQL**；奖励已知性 UDF 精确调用 3000 次，每行 1 次。今日常规日期、NULL 日期与空日期三个分支均 `SEARCH ix_runs_site_day_account`，无 `SCAN run_logs`；schema v3 → v4 和重复初始化幂等、外部无 UDF 写入正常。固定 SQL 数不代表累计奖励扫描耗时不随历史增长。
- 最后审查补齐维护候选的 NULL-safe CAS：日期、通知尝试/发送/创建时间、审批解决时间和占位绑定码均复核原值；6 个同状态并发更新时间/绑定码的用例修复前全部失败，修复后及最终全套均通过。不完整 WAL 副本在 SQLite 连接前拒绝，维护前后奖励统计与永久去重账本保持一致。
- `.venv/bin/pip check`、两个前端脚本的 `node --check`、`git diff --check` 均通过。以保存的会话前工作区快照审查本轮 diff，既有源码文件无删除；没有重置或提交 Git。
- 使用现有环境 `python -m build --no-isolation` 离线构建 wheel 与 sdist，并逐文件核对生产源码/模板/静态资源、sdist 测试/脚本/维护文档和三类许可证；未安装依赖或创建新虚拟环境，私密数据库/密钥、研究目录及旧草稿未入包。
- 本轮只运行离线模拟和临时测试数据库；未运行真实账号签到、实际通知、业务数据库维护 apply、Docker 重建或生产服务重启。单进程与原有并发/防重放边界保留，真实站点、强 WAF 与连续运行仍需独立验收。

上一阶段源码补修验证（2026-12-02 UTC，现有 CPython 3.12 开发环境）：

- 修复前完整基线 **381 项通过**；补充回归并完成修复后，运行 `.venv/bin/pytest -q`，最终 **775 passed, 1 warning in 91.27s**。原有测试集继续纳入完整执行。
- 唯一警告为 Starlette TestClient 的 httpx 迁移提示；没有失败或跳过测试。
- `node --check checkin_app/web/static/app.js`、`.venv/bin/pip check` 与 `git diff --check` 均通过。
- 使用现有锁定环境执行 `python -m build --no-isolation`，离线构建 wheel 与 sdist；没有安装依赖或重建虚拟环境。归档逐文件校验新增模块/模板与测试，sdist 文档及三类许可证齐全，私密文件、研究目录与旧草稿未入包。
- 本次未重新执行 Docker 构建、干净虚拟环境安装、真实账号签到或真实 Bot/通知投递；默认关闭的浏览器接入契约不等同于已实现浏览器隔离或通过强 WAF。

历史版本基线：335 个离线测试全部通过，其中 17 项来自旧 PoC。生产目录原有 318 项，语义更新保留了原测试价值；发布测试仅收集 tests。

最终验证（2026-11-29，Linux x86_64 / CPython 3.12）：

- 发布配置下全量生产目录先通过 373 项；补充坏密文显式恢复、内置站点运行参数路由与包版本元数据断言后，最终包内测试为 **379 项**。
- 真正的新虚拟环境使用 63 项开发哈希锁（含 `editables==0.6`）安装，`pip check` 通过；确认应用从该虚拟环境的 site-packages 导入，并通过 `tests/conftest.py` 彻底隔离宿主环境变量干扰。
- wheel 安装与 sdist 重建安装均通过独立测试树验证，临时测试树不包含生产源码、poc 或 reference。
- 锁文件全部 wheel 已从官方 PyPI / 镜像校验通过，运行依赖 49 项，开发闭包 63 项，构建闭包 8 项。
- Docker 最终镜像构建成功；临时容器只使用假令牌、后台任务关闭、只读根文件系统，以 UID 10001 通过 `/healthz` 和真实 Node challenge fixture 核验。
- 构建归档检查确认 wheel/sdist 带 LICENSE、THIRD_PARTY_NOTICES 和 HTMX 许可，sdist 含 fixture；旧研究与过程文档没有入包。

警告仅来自 Starlette 的 httpx TestClient 迁移提示，以及独立测试环境中飞书 SDK 的 Python datetime 弃用提示。没有失败或跳过测试。

## 尚需真实验收

在使用者明确授权的环境中，验证 AgentRouter 默认 GET logout / 405 fallback、退出后的重新登录发奖语义、同日再次登录是否幂等；核对 AnyRouter 的本站 Session、当日 type=4 created_at 时区与 quota 字段；验证主备域和 WAF/代理出口，配置真实飞书权限与收发。连续观察至少 7 天的调度、异常通知、重启和备份恢复。离线测试与健康检查不能代替这些验收。
