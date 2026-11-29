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
  - `AsyncSiteClient`：封装 `curl_cffi`（Chrome 指纹）与可注入 `httpx` 后端；强制校验证书与站点 `trusted_origins` 白名单，按 Cookie 的 `domain/path/secure/host_only` 作用域精确发包，拦截任何跨域重定向防凭据外泄。
  - `waf/acw.py`：第一层纯 Python 0ms 计算 JSL/acw Cookie；若纯 Python 无结果或提交后仍被挑战拦截，第二层降级到空环境变量、`RLIMIT_FSIZE=0`、`seccomp` 内核禁网的 Node.js 独立 VM 子进程求解，仅被站点实际接受的 Cookie 才按 `(host, proxy)` 分桶缓存。
  - `NewAPIProvider` / `AgentRouterProvider`：严格区分“动作受理（`action_accepted`）”、“当日签到流水确认（`log_confirmed_today`）”与“余额池差值（`balance_delta`）”，绝不把充值或消耗波动误判为签到成功。
- **`checkin_app/infra/`（持久化与加密层）**
  - `SecretBox`：基于独立 `0600` 权限密钥文件的 Fernet 认证加密；当数据库中已存在密文而密钥文件丢失时拒绝自动生成新密钥，防止静默破坏历史数据。
  - `migrations.py`：在单次 `BEGIN IMMEDIATE` 事务中完成幂等列扩展、历史代理认证 URL 加密迁移与遗留租约状态收敛。
- **`checkin_app/core/`（执行、并发与调度层）**
  - `CheckinRunner`：手动、定时、补偿与 Bot 指令的**唯一执行入口**。同站点 `asyncio.Lock` 串行 + 随机 15–60 秒间隔，跨站点全局并发上限为 3。
  - `CheckinScheduler`：按各站点本地时区（默认 `Asia/Shanghai`）计算 Cron + 随机抖动，内置 10:00 / 19:00 高峰窗口避让、重启补签与同日最多 2 次有限退避重试。
- **`checkin_app/notify/` & `checkin_app/bot/`（通知与机器人层）**
  - `NotificationDispatcher`：消费 `notification_outbox` 表，按渠道独立扇出与指数退避重试（`1m / 5m / 15m / 60m`），绝不反向触发 `CheckinRunner`。
  - `BotAdminGate` & `CommandRouter`：白名单强门禁，所有消息在业务执行前写入 `bot_messages` 唯一约束表占位，保证重投或进程重启后不重复执行写操作。
- **`checkin_app/web/`（Web 界面与生命周期层）**
  - 反代 `X-Admin-Token` 常量时间比对 + `HttpOnly` `SameSite=Strict` 签名 CSRF Cookie + `Origin` / `Sec-Fetch-Site` 校验 + 严格 CSP 响应头；通过 `InstanceLock`（`flock`）保障单实例独占运行。

---

## 2. 五态签到状态机与写操作安全边界

| 状态 | 判定条件 | 当日后续调度行为 |
| --- | --- | --- |
| `SUCCESS` | 登录/签到接口明确受理，且当日 `type=4` 签到流水核验存在 | 更新 `last_success_date`，当日不再重跑 |
| `ALREADY` | 接口返回今日已签提示，或不确定写操作后核验确认今日已有 `type=4` 流水 | 更新 `last_success_date`（同日不重复累加奖励），当日不再重跑 |
| `UNVERIFIED` | 写请求超时、`5xx`、连接中断或非预期响应且暂未查到当日流水；或跨日缺少明确业务日期 | **抑制同日一切自动重试**，推送待核验提醒 |
| `FAILED` | 写操作发生前的只读网络错误，或接口明确返回可重试的临时失败 | 当日最多按策略延迟重试，连续失败满 3 次转入 `manual_hold` |
| `MANUAL_REQUIRED` | `401/403` 凭据失效、账号不匹配、强制人机验证码或 WAF 无法求解 | 立即置 `manual_hold = True` 熔断暂停并发送强告警 |

---

## 3. 并发竞争与硬崩溃恢复机制

1. **凭据更新与后台执行零覆盖（`F01`）**
   - 账号修改凭据/代理/站点或删除时先执行 `BEGIN IMMEDIATE` 获取 SQLite 写锁，并递增 `credential_version`。
   - `CheckinRunner` 在领取租约（`_claim`）、进入上游调用前（`_submitted`）与最终落库（`_persist`）三处均核对 `(claim_token, credential_version)`；若运行期间管理员更新了凭据，旧任务的滚动 Session 会被安全丢弃，绝不覆盖新凭据。
2. **进程硬崩溃防重放（`F02`）**
   - 租约分为 `claimed`（仅排队，尚未触碰上游）与 `submitted`（即将或正在调用上游 provider）两个持久阶段。
   - 若容器在 `submitted` 阶段遭遇 `SIGKILL` 或断电重启，租约到期后 `recover_expired()` 会在同一数据库事务内生成一条 `UNVERIFIED` 运行日志与通知 Outbox，并将账号置为 `manual_hold`，交由人工核实流水后再恢复，杜绝崩溃重启导致的上游重复提交。
3. **跨午夜业务日期精确归属（`F05`）**
   - `VerificationEvidence.business_date` 直接取自上游 `type=4` 流水的 `created_at`（按站点时区换算），并独立存储 `provider_started_at`。即使 23:59:59 核验通过、00:00:01 落库，成功日与统计仍准确归属前一日，不会误跳过新一日签到。
