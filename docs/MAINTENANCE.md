# 数据库保守维护指南（MAINTENANCE）

`agentrouter-checkin` 提供显式、只读干跑（dry-run）优先的离线维护工具 [scripts/maintain_db.py](../scripts/maintain_db.py)（核心实现见 [checkin_app/core/maintenance.py](../checkin_app/core/maintenance.py)），用于在长期运行后有界裁剪老旧请求 Trace 与清理过期临时记录，**绝不破坏历史核验证据、累计奖励或幂等去重账本**。

---

## 1. 设计边界与硬性约束

- **无自动 Cron、无后台任务**：维护脚本不会注册定时任务，也不会启动 Web、Bot 或调度器；所有清理均由管理员按需显式执行。
- **默认只读干跑（dry-run）**：不传 `--apply` 时严格以只读模式打开数据库，不写入任何数据，也不产生 `.db-wal` / `.db-shm` 等副作用文件。
- **不调用 `init_db()`、不自动迁移**：维护工具只校验目标是否为已识别的 `agentrouter-checkin` 数据库；数据库文件不存在时绝不新建空库，未知 SQLite 文件直接拒绝退出。
- **不执行 `VACUUM`、不执行阻塞式 `TRUNCATE`**：避免长时间独占锁阻塞业务或造成意外空间峰值。
- **固定脱敏错误**：所有错误输出均收敛为固定说明，不回显敏感凭据、行内容或触发器原始文本。

---

## 2. 维护前备份（SQLite DB + WAL 正确方式）

在执行 `--apply` 前，**必须先完成并校验当前备份**。`--backup-confirmed` 只是管理员的显式确认，不会代为创建备份，也无法验证备份或主密钥是否可恢复；这些检查仍由管理员负责。

> **切勿直接 `cp checkin.db` 复制运行中的 WAL 数据库。**
> SQLite 在 WAL 模式下，已提交事务可能仍位于同目录的 `checkin.db-wal` 中；仅复制主 `.db` 文件会丢失最近提交或得到不一致快照。

每日自动快照的保留份数由备份任务单独控制；维护脚本不轮换快照，也不检查异地备份。详见[备份与恢复指南](DEPLOYMENT.md#61-在线一致性备份)。

### 推荐方式 A：使用内置在线热备工具（支持运行中 WAL 一致性快照）

内置 [deploy/backup.py](../deploy/backup.py)（容器内路径 `/usr/local/bin/checkin-backup`）使用 SQLite Online Backup API 合并 WAL 并执行 `PRAGMA integrity_check`：

```bash
# 容器部署环境
snapshot="agentrouter-checkin-$(date -u +%Y%m%dT%H%M%SZ).db"
docker compose exec -T checkin python /usr/local/bin/checkin-backup --output "/app/data/backups/$snapshot"
docker cp "$(docker compose ps -q checkin):/app/data/backups/$snapshot" "./$snapshot"
chmod 600 "./$snapshot"

# 本地源码环境
.venv/bin/python deploy/backup.py --database ./data/checkin.db --output "./checkin-backup-$(date -u +%Y%m%dT%H%M%SZ).db"
```

### 推荐方式 B：维护窗口停服务后备份与维护（强烈推荐）

执行 `--apply` 维护时，**建议先优雅停止服务（`docker compose stop checkin`）**：
1. 停服务可确保调度器、Bot 与 Web 不再并发写入，既避免 `BEGIN IMMEDIATE` 写锁竞争，也消除只读 dry-run 的 WAL 竞态中止；
2. 确认服务完全停止且 `-wal` 已安全合并后，仍建议用 `deploy/backup.py` 生成带完整性校验的快照；
3. 主密钥文件（`SECRET_KEY_PATH`，默认 `/app/.secrets/credential.key`）须与数据库备份**分开妥善保管**，本维护工具不会读取或改动主密钥。

---

## 3. 清理范围与永久保留红线

### 允许维护的四类数据（均按 UTC 比较）

| 目标表 | 默认保留期 | 维护动作 | 严格保护边界 |
| :--- | :---: | :--- | :--- |
| `run_logs` | `--trace-retention-days 90` | 仅将旧记录非空 `traces` 裁剪为 `[]`，并在原 `evidence` 中标记 `traces_pruned: true` | **绝不删除任何行**；完整保留 `reward`、`balance_*`、`business_date`、原有 `evidence` 与历史记录，累计确认奖励与统计口径 100% 不变。损坏或非标准 JSON（含超深嵌套 `RecursionError`、`NaN`/`Infinity`、空串 `evidence`）跳过并计入 `skipped.malformed_run_logs` |
| `notification_outbox` | `--outbox-retention-days 30` | 仅删除超期的终态记录（`status IN ('sent', 'failed')`，优先按 `last_attempt_at`，旧库无该列回退 `sent_at` / `created_at`） | **绝不删除 `pending` 在途记录**（即使超过 30 天） |
| `bot_binding_requests` | `--binding-request-retention-days 7` | 删除已过期且超期的 `issued` / `rejected` / `approved` 及已过期超期的 `pending` | **绝不删除有效未过期的 `pending` 审批**或未过期的 `issued` 邀请 |
| `bot_bindings` | `--binding-placeholder-retention-days 1` | 仅删除 `enabled = 0` 且 `binding_code IS NOT NULL` 且已过期超期的未消费占位行 | **绝不删除已启用绑定、已停用真实绑定（`binding_code IS NULL`）或未过期占位行** |

### 维护工具不删除的记录

下列记录**不由本维护工具删除**，以守住系统核心防重放与配置权威不变量：

- **`bot_messages`**：永久保留消息去重账本，防止飞书/Telegram 重投导致重复执行写指令。
- **`batch_runs` / `batch_items`**：永久保留批次 `request_key` 去重与公开批次快照，防止旧操作 ID 被重放。
- **`daily_digests` / `site_health`**：维护工具不清理日报快照或站点检测结果。日报与单条通知分表保存；站点仅保留最新检测，修改配置会使旧结果失效。
- **`app_settings`**：保留管理员改密记录、`schema_version`、Telegram 轮询 offset、通知环境种子映射与删除 tombstone，防止重启复活已删渠道或重复消费消息。
- **`sites` / `accounts` / `notify_channels` 及 `run_logs` 全部行**：完整保留。

---

## 4. 真实 CLI 用法

> 说明：当前 [Dockerfile](../Dockerfile) 未将 `scripts/maintain_db.py` 复制进运行镜像，请在宿主机源码目录（或通过临时挂载源码/停服务挂载数据卷）运行以下命令。

### 第 1 步：默认只读干跑（dry-run，不修改数据库）

```bash
.venv/bin/python scripts/maintain_db.py --database ./data/checkin.db
```

可自定义保留期与有界预算参数预览计划（仍为只读）：

```bash
.venv/bin/python scripts/maintain_db.py \
  --database ./data/checkin.db \
  --trace-retention-days 90 \
  --outbox-retention-days 30 \
  --binding-request-retention-days 7 \
  --binding-placeholder-retention-days 1 \
  --batch-size 200 \
  --max-rows 20000 \
  --max-seconds 30
```

### 第 2 步：确认备份后执行写入（`--apply --backup-confirmed`）

单独传 `--apply` 会被直接拒绝（退出码 `1`），必须同时显式传入 `--backup-confirmed`：

```bash
.venv/bin/python scripts/maintain_db.py \
  --database ./data/checkin.db \
  --apply \
  --backup-confirmed
```

如需在写入完成后执行一次非阻塞 `PASSIVE` WAL 检查点，可追加 `--checkpoint`：

```bash
.venv/bin/python scripts/maintain_db.py \
  --database ./data/checkin.db \
  --apply \
  --backup-confirmed \
  --checkpoint
```

### 全部命令行参数一览

| 参数 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `--database` | `/app/data/checkin.db` | 已存在的 SQLite 数据库路径（缺库直接报错，绝不创建） |
| `--apply` | 关闭（dry-run） | 开启有界写入（必须配合 `--backup-confirmed`） |
| `--backup-confirmed` | 关闭 | 显式确认已完成并校验当前备份 |
| `--checkpoint` | 关闭 | 仅在 `--apply` 时执行非阻塞 `PRAGMA wal_checkpoint(PASSIVE)`；dry-run 下不会执行 |
| `--trace-retention-days` | `90` | `run_logs.traces` 保留天数（正整数） |
| `--outbox-retention-days` | `30` | 终态 `notification_outbox` 保留天数（正整数） |
| `--binding-request-retention-days` | `7` | 过期/已解决 `bot_binding_requests` 保留天数（正整数） |
| `--binding-placeholder-retention-days` | `1` | 过期未消费 `bot_bindings` 占位行保留天数（正整数） |
| `--batch-size` | `200` | 单次 `BEGIN IMMEDIATE` 写入批大小，严格限制在 `100–1000` |
| `--max-rows` | `20000` | 单次运行最多处理的总行数预算（含并发冲突跳过计数） |
| `--max-seconds` | `30.0` | 单次软时间预算（秒；不强制打断正在执行的小批事务或 I/O） |

---

## 5. 批次、时间/总预算与 `truncated` 行为

- **小批事务与 CAS 防竞争**：每个写入批次都在独立 `BEGIN IMMEDIATE ... COMMIT` 中执行；批内任一异常立即原子 `ROLLBACK`。更新/删除以 NULL-safe 条件复核候选原值，包括保留期使用的时间、审批解决时间及占位绑定码；即使状态未变，只要这些字段在先读后写期间发生变化，也跳过并计入 `skipped.concurrent_changes`。Trace 详情回查再次核对保留期，不覆盖已更新的证据或裁剪刚变为新近的记录。
- **三重有界控制**：
  - `--batch-size`（`100–1000`）控制单事务持锁粒度；
  - `--max-rows` 控制总预算（并发冲突亦计入预算，防止极端并发下无界重试）；
  - `--max-seconds` 在各阶段扫描与回查循环中逐行检查墙钟截止时间，是软时间预算：不会中断正在进行的 SQLite I/O、最多 10 秒的写锁等待、单行 JSON 解析或已开启的小批事务，实际返回时间可能略超出预算。需要更小的写锁粒度时降低 `--batch-size`，并优先在停服务窗口维护。
- **`truncated` 与幂等续跑**：行数预算确认仍有候选项时返回 `"truncated": true` / `"truncation_reason": "max_total_rows"`；时间预算耗尽则返回 `"max_duration_seconds"`，此时未完成扫描，不能据此判断精确剩余量。此前已提交的小批保持有效；再次执行同一命令会重新扫描并跳过已维护项，最终 `"truncated": false` 且 `counts` 为零表示本次没有可处理项。干跑不会消耗候选，重复干跑仍会显示相同计划。

---

## 6. dry-run 的 WAL 竞态 fail-closed 机制

干跑使用只读连接，并尽量避免生成 `-wal`/`-shm`；对于必须使用 `immutable=1` 的无伴生文件 WAL，额外检测并发修改并在检测到变化时拒绝输出计划。活跃 WAL 路径使用 SQLite 正常读事务，但多阶段预览不构成全程冻结快照，执行时仍逐条 CAS 复核：

1. 非 WAL 数据库与已同时存在 `-wal`/`-shm` 的活跃 WAL 数据库以 `?mode=ro` 打开，保留正常共享读锁与 WAL 帧可见性。若只有 `-wal` 或只有 `-shm`，工具会在连接前直接拒绝：普通只读连接可能创建缺失伴生文件，而 `immutable=1` 又可能遗漏 WAL 中的提交，不能拿其中任一路径掩盖不完整快照。请使用校验过的在线备份，或等服务完全停止后重新预览。
2. 仅当目标确认为 WAL 文件头且当前无 `-wal`/`-shm` 伴生文件时，dry-run 以 `?mode=ro&immutable=1` 打开以防 SQLite 遗留只读 `-wal`/`-shm` 文件。
3. 在 `immutable=1` 路径下，工具会在连接打开后、schema 校验后、每轮扫描后以及关闭连接后反复比对主库 `(st_dev, st_ino, st_size, st_mtime_ns)` 与 `-wal`/`-shm` 是否出现；**一旦检测到任何并发修改，立即 fail-closed 报错中止（退出码 `1`）**，绝不静默输出过时或可能撕裂的干跑结果。遇到该提示时，请等待写入完成或停服务后重新执行。

---

## 7. `PASSIVE` Checkpoint 与磁盘瘦身说明

- `--checkpoint` 仅在 `--apply --backup-confirmed` 下执行非阻塞 `PRAGMA wal_checkpoint(PASSIVE)`，绝不使用会阻塞读写连接的 `TRUNCATE` / `FULL` / `RESTART`。
- 报告中的 `checkpoint` 字段会如实返回 `busy`、`log_frames`、`checkpointed_frames`、`completed` 与 `note`（`"ok"` / `"busy_or_partial"` / `"not_wal_mode"`）：若存在并发读事务阻挡帧合并，会诚实报告 `"completed": false`，绝不伪造成功。
- **关于磁盘文件体积**：裁剪 `traces`、删除旧记录以及执行 `PASSIVE` checkpoint **不保证主 `.db` 文件大小立刻变小**。SQLite 会将释放的页面留在内部 freelist 供后续写入复用，防止数据库继续快速膨胀，而不会执行阻塞整库的 `VACUUM`。若确实需要回收主文件物理空间，请先完整停服务并做好经 `integrity_check` 验证的备份，再由管理员在离线维护窗口自行评估执行压缩。
