# 技术架构说明（ARCHITECTURE）

`agentrouter-checkin` 采用单进程分层架构，围绕 **“保守核验、写操作零盲目重放、全密文凭据隔离、运行与通知事务解耦”** 四项核心不变量设计。

---

## 1. 分层结构

```mermaid
flowchart TD
    Web["Web 管理台 (FastAPI + Jinja2 + HTMX)"] --> Services["业务门面 (AccountService / CheckinService / SiteService)"]
    Bot["双向机器人 (Feishu WS / Telegram Poll -> CommandRouter)"] --> Services
    Scheduler["定时调度器 (CheckinScheduler)"] --> Runner["唯一执行入口 (CheckinRunner)"]
    Services --> Runner
    Runner --> Providers["站点协议层 (NewAPIProvider / AgentRouterProvider)"]
    Providers --> Transport["受信传输层 (AsyncSiteClient + WAF Solver)"]
    Runner --> DB[("SQLite WAL + SecretBox")]
    DB --> Dispatcher["异步通知分发 (NotificationDispatcher)"]
```

- **`checkin_app/providers/`（协议与传输层）**
  - `AsyncSiteClient`：封装 `curl_cffi`（Chrome 指纹）与可注入 `httpx` 后端；强制校验证书与站点 `trusted_origins` 白名单，按 Cookie 的 `domain/path/secure/host_only/expiry` 作用域精确发包，拦截任何跨域重定向防凭据外泄。
  - `waf/acw.py`：第一层纯 Python 求解 JSL/acw Cookie；若无结果或提交后仍被挑战拦截，第二层降级到空环境变量、`RLIMIT_FSIZE=0`、`seccomp` 内核禁网的 Node.js 独立 VM 子进程。成功的 Node 可用性探针按可执行文件 realpath/mtime/size 缓存（LRU 上限 32），并发探针合并，失败不缓存；仅被站点实际接受的 Cookie 才按 `(host, proxy)` 分桶缓存（LRU 上限 256、到期清理与副本隔离）。
  - `NewAPIProvider` / `AgentRouterProvider`：严格区分“动作受理（`action_accepted`）”、“当日签到流水确认（`log_confirmed_today`）”与“余额池差值（`balance_delta`）”，绝不把充值或消耗波动误判为签到成功。
- **`checkin_app/infra/`（持久化与加密层）**
  - `SecretBox`：基于独立 `0600` 权限密钥文件的 Fernet 认证加密；当数据库中已存在密文而密钥文件丢失时拒绝自动生成新密钥，防止静默破坏历史数据。
  - `migrations.py`：在单次 `BEGIN IMMEDIATE` 事务中完成幂等列扩展、历史代理认证 URL 加密迁移与遗留租约状态收敛。
- **`checkin_app/core/`（执行、并发与调度层）**
  - `CheckinRunner`：手动、定时、补偿与 Bot 指令的**唯一执行入口**。同站点 `asyncio.Lock` 串行 + 随机 15–60 秒间隔，跨站点全局并发上限为 3。
  - `CheckinScheduler`：按各站点本地时区（默认 `Asia/Shanghai`）计算 Cron + 随机抖动，内置 10:00 / 19:00 高峰窗口避让、重启补签与同日最多 2 次有限退避重试。
- **`checkin_app/notify/` & `checkin_app/bot/`（通知与机器人层）**
  - `NotificationDispatcher`：消费单条 `notification_outbox` 与日报 `daily_digests`，共享按渠道投递和退避重试逻辑（`1m / 5m / 15m / 60m`）。事件仅用于提前唤醒，投递路径不触发 `CheckinRunner`。
  - `BotAdminGate` & `CommandRouter`：白名单强门禁，所有消息在业务执行前写入 `bot_messages` 唯一约束表占位，保证重投或进程重启后不重复执行写操作。
- **`checkin_app/web/`（Web 界面与生命周期层）**
  - 管理员请求通过反代 `X-Admin-Token` 常量时间比对，或通过可选的[签名登录会话](../checkin_app/web/session.py)。会话用户名采用 UTF-8 与 URL 安全的 Base64 编码；先验签再解码。修改管理员密码会更换签名密钥，其他浏览器须重新登录。应用重启不保留会话。
  - 写操作校验签名 CSRF Cookie、`Origin` 与 `Sec-Fetch-Site`。页面使用严格 CSP，登录页只公开必要资源。`InstanceLock`（`flock`）保障单实例独占运行。

---

## 2. 五态签到状态机与写操作安全边界

| 状态 | 判定条件 | 当日后续调度行为 |
| --- | --- | --- |
| `SUCCESS` | 动作受理且站点当日签到流水确认；登录标志与余额上涨不能独立作证 | 更新 `last_success_date`，当日不再自动重跑 |
| `ALREADY` | 已签只读核验，或不确定写操作后确认今日已有签到流水；仍需流水证据 | 更新 `last_success_date`（同日不重复累加奖励），当日不再重跑 |
| `UNVERIFIED` | 写请求超时、`5xx`、连接中断或非预期响应且暂未查到当日流水；或跨日缺少明确业务日期 | **抑制同日一切自动重试**，推送待核验提醒 |
| `FAILED` | 写操作发生前的只读网络错误，或接口明确返回可重试的临时失败 | 当日最多按策略延迟重试，连续失败满 3 次转入 `manual_hold` |
| `MANUAL_REQUIRED` | `401/403` 凭据失效、账号不匹配、强制人机验证码或 WAF 无法求解 | 立即置 `manual_hold = True` 熔断暂停并发送强告警 |

---

## 3. 并发竞争与硬崩溃恢复机制

1. **凭据更新与后台执行零覆盖（`F01`）**
   - 账号修改凭据/代理/auth/站点关联或删除时先执行 `BEGIN IMMEDIATE`，拒绝活跃批次目标与正在执行/待恢复的租约；通过检查后才更新身份并递增 `credential_version`。账号普通启停不被该保护阻止。
   - 站点 Origin、主备域、协议路径、代理、退出方法和时间/额度配置变更在同一写锁下检查本站活跃批次与账号租约；普通启停/显示名变更仍允许。过期且未提交的 owner 同事务失效，已提交但中断的 owner 需先恢复。
   - `CheckinRunner` 领取租约（`_claim`）、进入上游前（`_submitted`）与落库（`_persist`）用 `(claim_token, credential_version)` 限制写回；过期 owner 不能滚动覆盖替换后的凭据。
2. **进程硬崩溃防重放（`F02`）**
   - 租约分为 `claimed`（仅排队，尚未触碰上游）与 `submitted`（即将或正在调用上游 provider）两个持久阶段。
   - 若容器在 `submitted` 阶段遭遇 `SIGKILL` 或断电重启，租约到期后 `recover_expired()` 会在同一数据库事务内生成一条 `UNVERIFIED` 运行日志与通知 Outbox，并将账号置为 `manual_hold`，交由人工核实流水后再恢复，杜绝崩溃重启导致的上游重复提交。
3. **跨午夜业务日期精确归属（`F05`）**
   - `VerificationEvidence.business_date` 取自核验流水的 `created_at`（按站点时区换算），并独立保存 `provider_started_at`。跨午夜归属以业务日期优先，不拿排队时间推断成功日。

## 4. 持久批次与只读进度

- [BatchManager](../checkin_app/core/batches.py)不是补偿/重试队列。提交先在 `BEGIN IMMEDIATE` 下写入 `batch_runs` 与账户快照 `batch_items`，成功受理后才创建本进程拥有的任务。默认最多 16 个活跃批次。
- `request_id` 受限为 16–128 个 ASCII 字母/数字/连字符/下划线，只保存 SHA-256 唯一键；重复 ID 返回同批次，作用域不一致则拒绝，已完成或中断也不创建新执行。
- [指定账号操作](../checkin_app/core/selection.py)要求 1–100 个互不重复的显式目标；选择令牌绑定账号版本、启停/人工暂停状态与站点信息。`accounts.selection_revision` 在 schema v6 的加法迁移中一次性补齐，新建和编辑使用随机版本，避免相同名称、创建时间和复用 ID 指向新身份。该令牌只防陈旧提交，不替代管理员认证、Origin 与 CSRF 校验。
- 选中操作在同一 `BEGIN IMMEDIATE` 内联查目标、验证全部版本并提交；批量启停不改调度时间或人工暂停。选中签到只在作用域中保存排序后选择令牌的摘要，去重优先于检查当前行，旧请求只能观察原批次。已暂停、需要人工处理、站点关闭的项直接记录终态，worker 只领取排队项，运行前仍由 Runner 再检查。全量/站点批次继续只选可执行账号，目标查询不读取凭据。
- 接受快照与敏感变更共享 SQLite 写锁：账号删除/重绑、站点目的地/协议/出口变更不得绕过活跃项检查，防止排队账号 ID 被删除重用、或原凭据随站点配置漂移。只有终态公开快照不受账号外键删除约束；GET 旧批次绝不会执行后来复用同 ID 的新账号。
- 每站点一个顺序 worker，不同站点并发；所有账户仍必须通过 Runner 的共享三槽信号量、同站锁、随机间隔与租约检查。批次不持有可绕过这些限制的 provider 入口。
- Web 的 HTMX POST 受理后返回 `202` 和 `Location`，空批次或已全部跳过的选中批次为 `200`。独立进度节点每 2 秒 GET 查询，终态停止轮询并仅 GET 刷新账户。响应不将进度节点混入 `<tbody>`，避免 HTML 片段解析吞掉进度。
- `wait_batch` 使用 `asyncio.shield`：断连或 Bot 回复等待器取消不取消已受理业务。关机收集任务后标记未完成项中断；启动只收敛持久批次，不续跑排队项。Runner 单独负责潜在上游提交的保守恢复。
- 每项结果按 Runner 回传的准确 `run_id` 取落库奖励，而不是重新使用 provider 原始金额；同日重复核验不会再累计。奖励未知与显式确认零分开，余额合计仅统计有已知快照的账号。

## 5. 时间与统计口径

- 存储保持 UTC；SQLite 无 tzinfo 的时间按 UTC 解释。Web 显示按站点 IANA timezone 转换并附 `UTC±HH:MM`，支持 DST；历史账号迁站后使用历史日志站点时区，不拿新站点时区解释旧日志。
- 今日状态使用当前站点的现有账号、站点业务日内最近的完成/执行记录（时间及 ID 决定顺序），每个账号最多计入一个状态，`SUCCESS/ALREADY` 归成功。
- `run_count/run_counts` 单独保留尝试次数，`total_accounts/not_run` 单独保留账户总数与今日未运行数；后续失败不回滚已确认奖励，重复成功也不放大账户数。
- `reward_known` 源于核验金额是否存在，金额缺失不能显示确认 `$0.00`。`balance_delta` 是额度总池变化，`extra.balance_net_delta` 是可用余额净变化，两者均不是奖励证据。

## 6. 通知管理与 Bot 交互

- [NotificationService](../checkin_app/core/notifications.py)提供安全投影和密文配置 CRUD。新渠道默认 `always`，既有策略保留；Web 写操作要求 revision CAS。空白秘钥保留，清空显式选择，不可读密文不能被普通编辑静默覆盖。
- [日报](../checkin_app/core/digests.py)按渠道设置 `off`（默认）、`extra` 或 `only`。`only` 在单条扇出和重试前都阻止发送。发报时刻和过期日期按 `Asia/Shanghai` 判断，统计日仍按各站点时区计算；当天没有执行记录时也不伪造 RunLog。
- 仅在有未预订的到期渠道时计算一次读快照。文件库在后台线程读取，退出前等待其事务结束。按业务日索引查找记录，按主键回查奖励；异常账号仅保留最多 8 个编号和状态。随后在短写事务内复核每个渠道的启用状态、时间与配置版本。`UNIQUE(report_day, channel_id)` 保证每天每渠道只入队一次，不保证外部平台恰好送达一次；断电前已送达但尚未记账时，重试可能重复。
- 发送前再核对待发记录与渠道关联；删除渠道会解除关联，停用、关闭日报或更换目标时取消待重试日报。失败沿用原快照，跨日报日不再重试。投递健康通过 `UNION ALL` 汇总两张表的状态与时间，不读取负载。
- 测试发送使用独立一次性 sender、关闭自动重试，不写 RunLog/Outbox，不触发签到；结果不明提示用户先确认目标会话。常规 Outbox 继续独立退避，投递故障不影响运行结果。
- 投递健康只查询渠道/Outbox 元数据：成功、策略跳过与失败默认统计近 24 小时，`pending` 为全部在途；记录 `last_attempt_at`、最近安全错误码和下次重试，并单独显示无渠道失败。删除渠道的残留待发项收敛为终态失败，sender 缓存有界，关闭与发送串行，不把策略跳过当实际送达。
- 渠道配置或密文变更会使 sender 指纹缓存失效；飞书可选文本/卡片。Telegram 轮询用环境的独立代理，单个通知可配置自己的代理，两者都不继承账号/站点或 `trust_env` 全局代理。
- 环境渠道用 `app_settings` 的三个固定种子映射持久标识，不能依赖当前名称。Web 保存后配置权威；重命名不会重建，删除同事务写 tombstone，重启也不复活。无敏感字段写进映射。
- Bot 接受严格首词中文与斜杠别名、飞书 @/富文本、Telegram 命令后缀。管理员签到先返回受理，后台等待汇总不阻塞查询；最终回复前复核身份、会话和权限。回复等待器是进程内状态，重启可能丢失回复，但不会因此重做业务。
- ID-free 身份发现邀请码只存哈希：未知用户有效邀请只能静默成为待批准候选。Web 必须核对平台用户/聊天并显式授权，默认只读，管理员另选。普通未知用户继续完全静默。

## 7. AgentRouter 与浏览器准备边界

- AgentRouter 若有旧 Session，先只读实时余额并核对/学习用户 ID，身份不匹配立即停止，再执行明确退出与干净邮箱登录；旧余额不可用只是参考缺失，不能靠余额增长证明奖励。
- 当日 `type=4` 优先。若未确认，`type=0` 仅做有界只读分页：默认最多 3 页、每页 100 条；逐页检查时间倒序、页内/跨页重复、身份与站点本地业务日边界。乱序、缺日期、跨日、重复或触及分页上限但未完成搜索不能制造“未签到”结论，更不能重新提交写请求。只有完整的精确每日签到发奖语义能作证；充值、邀请、昨日/其他用户记录及 `checked_in` 都不能独立证明今日奖励。
- Cookie JSON 导入仅解析数据，保留作用域和到期/HttpOnly/SameSite 元信息；第三方作用域和歧义重复拒绝，过期 Cookie 不发送。挑战保留与缓存都拒绝认证 Cookie；有限期/非根路径 Cookie 不进入无法表达其范围的扁平缓存。
- [浏览器接口](../checkin_app/providers/browser_fallback.py)默认关闭，仅可信代码显式注入，且只在公共 HTTPS 根 GET 准备阶段轻量求解失败后单次调用。账户凭据不进入适配器，写操作/验证码后禁止；候选 Cookie 原子校验，只读验证不跟随重定向，失败关闭。
- 没有安装或运行浏览器。Protocol 不是进程/网络沙箱，实际启用必须按 [WAF 接入与验收契约](WAF_FALLBACK.md)独立隔离、受控出口、严格 TLS、资源限制和清理；离线契约测试不代表真实强 WAF 已可通过。

## 8. 查询、运维与兼容边界

- [公共查询投影与聚合](../checkin_app/core/queries.py)只为账号列表获取元数据、凭据是否存在及最新运行摘要；站点映射和最新记录批量查询，不再逐账号取站点/历史。摘要不返回完整 `evidence` / `traces`；[历史服务](../checkin_app/core/services.py)才是完整详情来源，支持只读状态筛选与每页 1–100 条、`limit+1` 判断下一页。
- 统计使用固定数量 SQL 与站点规模的返回结果，避免把全量历史实例化为 Python 模型。累计奖励仍须扫描奖励账本一次，不能宣称历史增长后查询成本为常数；`reward_inputs AS MATERIALIZED` 每行只解析一次奖励证据。今日查询将索引业务日期分支与 NULL/空日期兼容分支拆开，在同一次聚合中计算尝试次数和每账户最新状态。
- [月度报表](../checkin_app/core/reports.py)与导出共用同一套站点、账号、业务日聚合。优先使用规范的 `business_date`，只有 NULL 或空字符串才按站点时区从 `provider_started_at` / `started_at` 归日；非法日期不参与。日内按结束时间（缺失依次回退到上游开始、运行开始）的 UTC 微秒和 ID 取最后状态，已确认的非负增量则独立累加。账号日的最后结果是成功或已签才计入成功数，分母是有记录的账号日，不是尝试次数。
- 月报和导出各在一次 WAL 读快照中执行站点查询与一条聚合查询。按账号、历史站点或当前分组排行，SQL 只插入白名单分组/排序表达式，值全部绑定。每次只返回一个月的日历、对比指标和最多 20 项排行。累计成功率要扫描截至所选月末的状态列，成本随历史增大，但只对所选月和上月解析奖励证据。报表不随概览轮询。
- [CSV 编码](../checkin_app/core/report_csv.py)仅接受账号日汇总，导出最多 366 天，取 10,001 行探测是否超出 10,000 行上限。会话关闭后才生成 UTF-8 BOM 附件，金额不按界面两位小数逐行取整。名称和分组去除控制字符、引用 CSV 字段并在疑似表格公式前加单引号，状态只使用固定文案。下载与月报不读取账号密文或 Trace。
- [SQLite 查询函数](../checkin_app/infra/query_functions.py)提供 IANA/DST 业务日、奖励已知性与精确 UTC 微秒。引擎连接/池 checkout 的幂等注册覆盖 `init_db` 接入的现有连接；索引仅使用原生列，不依赖外部维护连接安装 UDF。
- 当前 schema 为 v8。迁移在首次写入前拒绝过新或无法识别的版本标识；缺少标识的旧数据库仍按表结构升级。回退须恢复旧库和原密钥，详见[升级说明](DEPLOYMENT.md#63-版本升级与数据库迁移)。
- schema v4 增加 `notification_outbox.last_attempt_at` 与账号最新运行、状态/时间、站点业务日、通知到期/渠道尝试、活跃批次和定时账号复合索引，仍是 `BEGIN IMMEDIATE` 内的加法幂等升级。大历史首次建索引可能耗时，升级前停旧实例并分别备份 DB/密钥。
- schema v5 新增独立的 `daily_digests` 与 `ix_batch_runs_recent(created_at DESC, id DESC)`，保留原单条发件箱的非空 RunLog 外键。新表与索引随 `init_db` 在同一事务内创建，不重写原渠道密文。日报按渠道每天至多新增一条记录，现有离线维护工具不裁剪此表。
- schema v6 为账号添加 `selection_revision`，在迁移事务内为存量账号逐行生成版本，见第 4 节。
- schema v7 为 `accounts` 添加 `group_name` 和 JSON `tags`，旧记录和未提供新列的插入分别使用空字符串和空列表。[标签规则](../checkin_app/core/account_labels.py)统一规范化，批量操作使用带版本的选择协议，单次投影联查至多 100 个目标，不读凭据。只为确实变更的记录刷新选择版本；任一账号超限或版本过期均整组回滚。Web 的编辑表单也传递预期版本，旧客户端省略标签时不清空原数据。计划和站点未变更时不重抽下次调度时间。
- schema v8 增加可空的 `accounts.session_expires_at`（UTC 时间元数据，不是凭据）。[会话期限](../checkin_app/core/session_expiry.py)只对 Session 登录、精确名为 `session` 的非空 Cookie 取明确期限；已核验的嵌套会话优先。新导入或已核验滚动时将合法 `Max-Age` 按一次接收时间转为绝对秒，优先于 `Expires`，避免重载续期；与密文在同一事务中替换或清空。首次加列并持有原密钥时按每批 64 条回填旧 Session 的绝对期限；不为回填改写密文。无时间基准、未提供密钥或凭据不可读时保持未知，不放宽原有代理迁移要求。
- [异常中心](../checkin_app/core/issues.py)按当前站点与账号状态聚合，而非按业务日或历史记录计数。只读事务内按站点计数、按分类分页；非空列表至多 3 条 SELECT（每页 20 个），概览至多 2 条（前 8 个），均不读取凭据、代理、备注和历史。人工暂停、最近待核验或需人工、已到期、运行失败或失败计数大于零、临期依次优先；重叠项在总数里只算一次。未知期限可单独查询。到期窗口为 `expires_at <= now` 和 `now < expires_at <= now + 7 天`，每次读取按同一时刻判断，独立于运行统计缓存。已启用的日报只复用总数查询加两个计数，不订阅新渠道，也不改变重试快照。
- [站点连通性](../checkin_app/core/site_health.py)使用独立的三槽并发限制，手动与自动共享站点在途任务。固定主域公开 GET，不借用登录会话、不跟随跳转、不触发 Runner。后台仅在双开关生效时调度；停机时连同手动探测一并取消、排空数据库工作。列表以一次 JOIN 取回所有当前检测结果，访问页面不会触发外部请求。
- [最新检测表](../checkin_app/infra/site_health.py)以站点 ID 作主键并级联删除。开始检测前在短写事务内预留随机配置标识，HTTP 期间不持有 SQLite 连接；配置更新在同一事务内用触发器删除旧记录，完成时复核标识。因此即使时钟冻结或主键复用也不会将旧结果归给新站点。相同自定义站点种子重复加载不重写代理密文或使结果失效。仅保留最近一次安全状态、耗时、时间、连续异常数和换算差异标记，不保留正文和网络错误详情。
- [批次任务中心](../checkin_app/core/batches.py)使用 `GET /batches`（状态、来源、每页 20 个批次）和 `GET /batches/{job_id}/detail`（每页 50 条明细）。每页在同一只读事务内完成统计和分页，非空页各 3 条 SELECT。结果仅投影状态和已确认奖励，账号编号和站点取自受理快照，不关联可能复用编号的当前账号。包含活动批次时每 5 秒局部轮询，不重放任务；原单批进度接口保留。
- 今日状态排序归一化 UTC，兼容 ISO 偏移与 SQLite 无时区 UTC；账号最新摘要和历史开始时间排序为了使用索引，仍依赖 SQLAlchemy 的规范 UTC 存储。手工 SQL 混入不同文本格式的时间尚未做全库修复，导入前应统一格式；分页是当前数据的只读视图，不是跨页冻结快照。
- [SafeUserError](../checkin_app/core/errors.py)携带固定错误码和白名单公开说明；Web/Bot 不展示异常原文、提交值或代理认证信息。账号凭据更新只解密/加密一次，保留活跃目标和凭据版本保护。
- Web 的单账号 POST 复用持久批次，`202 + Location` 后只读 GET 进度；不直接等待 provider。自定义站点编辑保留未展示协议字段、key 不可变和只写代理；有账号/历史/活跃目标时拒绝删除，内置站点只开放既有安全运行设置。
- [自动快照](../checkin_app/infra/auto_backup.py)只在 Web 单实例锁内且后台任务、自动备份两个开关均开启时启动；独立工作线程使用 SQLite online backup，停止时等待线程收尾。到点按上海日期和目录锁检查当日副本，临时文件通过完整性检查后以不覆盖已有路径的硬链接发布。新副本发布后才清理同目录下通过日期、文件身份、属主、权限、类型与单链接检查的旧副本。不备份密钥、不修改业务表，不能代替异地灾备。
- [保守维护工具](../scripts/maintain_db.py)独立于服务生命周期，不注册自动清理。默认只读，写入需 `--apply --backup-confirmed`；只裁剪旧 Trace 与允许的终态/过期临时行，永久保留运行记录、奖励/证据和消息/任务/配置去重账本。WAL 不完整快照拒绝、时间/行数预算、CAS 与 PASSIVE 边界见[维护指南](MAINTENANCE.md)。
