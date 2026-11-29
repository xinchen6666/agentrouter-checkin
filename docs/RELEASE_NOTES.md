# 0.1.0a1 — 开发预览

本版本对外项目名为 **agentrouter-checkin**，Python 模块仍为 `checkin_app`。
配套文档见 [README](../README.md)、[生产部署与验收指南](DEPLOYMENT.md)、[技术架构说明](ARCHITECTURE.md)、[安全策略](../SECURITY.md) 与 [CHANGELOG](../CHANGELOG.md)。
真实站点和连续 7 天运行仍需在部署到目标服务器后按验收清单核实。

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

基线：335 个离线测试全部通过，其中 17 项来自旧 PoC。生产目录原有 318 项，语义更新保留了原测试价值；发布测试仅收集 tests。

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
