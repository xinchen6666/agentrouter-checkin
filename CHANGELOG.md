# Changelog

All notable changes to **agentrouter-checkin** are documented in this file.

## [Unreleased]

### Fixed
- Keep all eight navigation entries reachable on short screens. Prevent background scrolling while the mobile menu is open and restore focus when the password drawer closes.
- Align account filters on small screens and increase the touch targets for theme and administrator controls.

### Changed
- Show read-only schedule configuration for daily SQLite backups, site health checks and per-channel digests. No new settings, background jobs, database migrations or changes to reward verification.
- Refresh all interface previews from isolated SSR fixtures. Exercise dark and light themes at four viewport sizes in the optional Chromium suite.

## [0.3.0] - 2026-12-12

### Upgrade notes
- Back up the SQLite database and the original encryption key separately before the first start. Schema v4 migrates to v8. To roll back, restore the previous code, database and matching key together.
- Scheduled health probes, daily digests and local backups are opt-in. Compose now respects `ENABLE_BACKGROUND_TASKS=false`.
- Exclude private deployment files, keys, snapshots and downloaded account reports from source distributions.

### Added
- **In-Console Admin Password & Username Update**: When console login is enabled, administrators can now update their password (and optionally username) directly from the sidebar's `#admin-password-drawer` (`POST /admin/password`). Verifies the current password with Argon2id, encrypts the new Argon2id hash into `app_settings["web:admin_auth"]` via `SecretBox` (surviving restarts while preserving `.env` emergency-recovery override), immediately invalidates all other device sessions, and rotates CSRF seamlessly.
- Add a read-only monthly reward report, month-over-month comparison, interactive site-local calendar, and paginated account/site/current-group rankings by reward or cumulative success rate. Separate final daily status, attempts and confirmed credits.
- Export scoped account-day CSV files with explicit date bounds, spreadsheet formula protection, no credentials or raw logs, and a hard limit of 366 days and 10,000 rows. No additional schema changes or background jobs.
- Add a read-only issue center and dashboard shortcuts for holds, pending verification, failures and expiring Sessions. Deduplicate accounts, filter by site/reason and keep unknown expiry separate. Opted-in daily reports include expiry counts only; no automatic retries or extra notifications.
- Schema v8 adds a nullable UTC deadline for explicit main Session cookies. Backfill absolute expiries once when the original key is available, resolve new Max-Age imports once, and update metadata atomically on replacement or verified rotation. Reject stale Web credential forms and invalid browser expiry ranges.
- Add administrator-triggered and opt-in scheduled public site checks with bounded, credential-free GETs, per-site coalescing and a latest-only health snapshot. Configuration changes invalidate completed and in-flight observations. No check-in, login or notification is triggered.
- Add optional account groups, deduplicated tags, combined filters and atomic bulk organization. Guard edits against stale forms and keep the next scheduled run unchanged on metadata-only edits. Schema v7 adds both label columns and `site_health`.
- Select up to 100 visible accounts for check-in or atomic pause/resume. Confirm the exact targets, preserve manual holds, record skipped outcomes and reject stale selections, including reused SQLite IDs. Schema v6 adds per-account selection revisions. Global and site batch planning no longer loads credentials or looks up each site separately.
- Add opt-in, daily Shanghai-time SQLite online backups with verified private snapshots, same-day restart deduplication and bounded retention after successful publication. Compose now honors `ENABLE_BACKGROUND_TASKS` (still on by default); `AUTO_BACKUP_ENABLED` defaults to off. Keep the original key and off-site backups separately.
- Add a read-only batch history and detail view with state/source filters, bounded pagination, accepted target snapshots and progress polling for active pages only. No refresh or history action resubmits a check-in.
- Add opt-in daily Feishu and Telegram reports, either alongside normal notifications or instead of them. Generate one immutable snapshot per Shanghai day and channel, expire previous-day retries and count delivery health separately from account runs. Existing channels stay unchanged.
- Upgrade SQLite to schema v5 with a dedicated `daily_digests` table and a recent-batch index. No rewrite of existing run logs, notification credentials or per-run outbox rows is required.
- Split dashboard coverage (accounts with a result / all accounts) from success rate (successful / accounts with a result). Link counts to the same site-local latest-outcome filter in the accounts view, including paused accounts and those with no result today.
- Add switchable 7/30-day reward charts based on the existing deduplicated account-day ledger. Keep confirmed zero, unknown amounts, and empty days distinct without an extra history scan or external assets.

### Fixed
- Encode administrator names safely in signed session cookies so dots and non-ASCII characters work after a rename, login and restart.
- Refuse unknown or newer SQLite schema markers before migration. Report them as incompatible in `doctor` rather than suggesting an automatic upgrade.
- Keep accurate gzip lengths for bundled styles and scripts up to 256 KiB, including the 64 KiB file-stream boundary. Larger assets continue streaming. Avoid rescanning the entire account table for every inserted row after a bulk refresh.
- Leave unassigned outbox rows pending for the next fan-out pass when policy suppression frees delivery slots. A full page of suppressed notifications no longer drops the next alert as a deleted channel.
- Recalculate linked accounts’ UTC schedules atomically on custom site timezone changes. Account edits, pause/resume and hold removal now keep the same public latest-run summary as the account list.
- Batch scheduler reads by site and business day, skip active leases and drain file-backed SQLite planning workers on shutdown. Preserve same-day retry suppression, including undated legacy rows.
- Load only the newest batch on the accounts page, fetch recent batch snapshots in two queries, and avoid duplicate refreshes on first paint. Cache one statistics snapshot per SQLite connection for up to two minutes, invalidated by database changes or site-local day rollover.
- Accept native same-origin login submissions with a null Origin only when Fetch Metadata confirms same-origin and the signed CSRF token is valid. Keep unauthenticated errors on the public login page.
- **Drawer Padding & Card Wrapping**: Unified `.drawer-card` / `.drawer-card.panel` inner padding (`24px` desktop, `16px` mobile) with full-bleed sticky `.drawer-card-head` so add/edit/history drawers never crowd viewport edges; enabled text wrapping on `.auth-tab` and `.platform-card` buttons so credential-mode subtitles never overlap adjacent cards.
- **Static Drawer Re-open Bug**: Marked pre-rendered drawers (`#add-account-drawer`, `#add-site-drawer`, `#add-channel-drawer`, `#admin-password-drawer`) with `data-drawer-static` so closing them no longer clears their DOM children.

## [0.2.0] - 2026-12-06

### Highlights
- **Console Redesign & Dedicated Admin Login**: Fixed-sidebar obsidian-dark / porcelain-light dashboard with asymmetric bento overview, card galleries, slide-over drawers, and an optional Argon2id-protected `/login` page with locally drawn animated route-pulse SVG and strict public-asset isolation.
- **Operations & Observability**: Read-only `checkin doctor` CLI, visual daily time-picker scheduler, notification delivery health dashboard, bounded history filters/pagination, and conservative dry-run-first database maintenance tooling.
- **Reliability & Performance (Schema v3 & v4)**: Persistent non-blocking async batches, active-target write fencing, SQL-aggregated dashboard stats with 8 native composite indexes, Web-managed encrypted notification channels, natural Chinese Bot commands, and ID-free discovery binding.

### Added
- **Dashboard Redesign & Optional Login**:
  - Redesigned the console as a fixed-sidebar dashboard with obsidian dark and porcelain light themes (plus system sync), asymmetric bento overview (`1.55fr : 1fr` desktop split), card galleries for sites/notification channels/bindings, slide-over drawers for add/edit/history, runtime settings modal, and an overflow menu for secondary account actions.
  - Added optional administrator login via `ADMIN_USERNAME` and `ADMIN_PASSWORD_HASH`: Argon2id verification (with constant-work timing for unknown usernames), signed expiring `HttpOnly` + `SameSite=Strict` session cookie, CSRF rotation on login, bounded per-source rate limiting, vague failure messaging, and `HX-Redirect` handling for HTMX partial requests. Reverse-proxy `X-Admin-Token` remains fully backward-compatible.
  - Added standalone minimal `login.js` and public-asset whitelist (`theme.js`, `login.js`, `app.css`, `favicon.svg`) so `/login` never requests authenticated console scripts while preserving password reveal, error shake, submit busy state, theme switcher, and labeled route-pulse SVG nodes.
  - Upgraded bundled, integrity-checked HTMX to `2.0.11`; added local SVG icon sprite, local favicon, floating toast feedback, reduced-motion transitions, skip navigation, and keyboard-accessible in-app confirmation dialogs without any external CDN or frontend build toolchain.
- **Diagnostics, Scheduling & Operations**:
  - Added read-only `doctor` CLI (`python -m checkin_app doctor` / `checkin doctor`) validating `.env`, `ADMIN_TOKEN`/`PUBLIC_BASE_URL`, SQLite integrity and schema version, `credential.key` permissions and sampled decryption pairing, plus public `GET /api/status` reachability classification and `quota_per_unit` drift detection (`--json`, `--skip-network`, `--site`, exit codes `0/1/2`).
  - Added daily check-in time picker with minute-based random delay and live window preview while retaining full compatibility with advanced Cron expressions and legacy second-level jitter.
  - Added read-only account history status filters and bounded pagination (up to 100 rows/page), exceptional-account dashboard shortcuts, dashboard/channel notification health metrics, and custom-site edit/protected-delete controls.
  - Added explicit dry-run-first [database maintenance guide](docs/MAINTENANCE.md) and tooling for backup-confirmed bounded trace/outbox pruning without removing run evidence or deduplication ledgers.
  - Added generic Caddy v2 reverse-proxy template (`deploy/Caddyfile.example`) covering both Basic Auth + `X-Admin-Token` mode and `/login` session mode with `/static/*`-scoped compression.
  - Added default-disabled [browser WAF preparation contract](docs/WAF_FALLBACK.md) limited to public trusted HTTPS GET without credentials or CAPTCHA solving.
- **Schema v3 & v4 (Additive)**:
  - Schema v3: durable `batch_runs`, `batch_items`, and `bot_binding_requests` tables, plus non-sensitive `app_settings` mappings/tombstones for environment notification seeds.
  - Schema v4: `notification_outbox.last_attempt_at` and 8 native-column composite indexes (no expression indexes requiring custom SQLite UDFs in external maintenance connections).

### Fixed
- **Login & Frontend Reliability**:
  - Isolated `/login` page scripts/styles into dedicated template blocks so unauthenticated visits never trigger `303` redirects on `htmx.min.js`/`app.js`/`schedules.js`/`schedules.css`.
  - Fixed horizontal overflow on 320px viewports and wide dashboard site summary truncation (`1.55fr : 1fr`), kept no-JS forms reachable, trapped keyboard focus inside drawers/modals, restored focus to visible/replaced triggers, preserved in-progress checkbox/details states across background polls, marked failed background refreshes locally instead of clobbering user toasts, and paused recurring polls while tabs are hidden.
  - Enabled content-versioned (`?v=<sha256>`) browser-private caching and CSS/JS-only gzip for authenticated static assets while keeping HTML/errors `no-store` and uncompressed.
- **Core Protocol, Concurrency & Storage**:
  - Moved single-account Web triggers onto the same durable, request-ID-deduplicated `202` async batch pipeline with cross-site concurrency and per-site spacing under the 3-slot Runner cap.
  - Fenced account deletion/sensitive rebinding and site origin/protocol/proxy changes against active accepted targets under the SQLite `BEGIN IMMEDIATE` write lock.
  - Improved AgentRouter ledger reconciliation: read old session balance/identity before logout, prioritize daily ledger evidence with bounded read-only all-types fallback (up to 3 pages × 100 rows), distinguish unknown amounts from confirmed zero, and credit late reward confirmation by account/site/business date.
  - Preserved full Cookie attributes (`domain`/`path`/`secure`/`hostOnly`/expiry) across browser Cookie JSON imports and rolling sessions; defaulted AgentRouter to email/password mode.
  - Replaced account-list N+1 queries with safe metadata projections, indexed latest-run lookups, and SQL-aggregated statistics rendered in site-local IANA timezones with explicit UTC offsets.
  - Standardized whitelisted `SafeUserError` codes across services/Web/Bot; cached only successful fingerprinted Node probes and bounded accepted challenge-cookie caches without relaxing sandbox isolation.
- **Notifications & Bot Control**:
  - Added encrypted Web-managed Feishu (text/card/webhook) and Telegram notification channels (default `always` for new channels, existing policies preserved), one-shot test delivery, explicit secret clearing, revision CAS, independent Telegram proxy isolation, and tombstone-backed environment seeds.
  - Added strict natural Chinese Bot commands alongside slash aliases, non-blocking accept-then-summarize execution, durable message deduplication, UTF-16-bounded HTML replies, and Web-approved ID-free identity discovery invitations.

## [0.1.0a1] - 2026-11-29

### Added
- **Dual-Engine Conservative Check-in Providers**:
  - `AgentRouterProvider` (`https://ps.air-outer.com`, backup `https://agentrouter.org`) supporting clean-context email login after explicit session logout (`GET /api/user/logout` by default with single `404/405` fallback to `POST`) and delayed re-read protection for transient zero-quota responses.
  - `NewAPIProvider` / `AnyRouterProvider` (`https://anyrouter.top`) supporting imported site `session` cookies / cURL headers, `POST /api/user/sign_in`, and independent `GET /api/log/self?type=4` verification.
  - Two-tier JSL/acw WAF solver: fast pure-Python canonical solver with automatic fallback to a `seccomp`-isolated, network-disabled Node.js VM sandbox when canonical candidates are rejected.
- **Encrypted Storage & Transactional Reliability**:
  - `SecretBox` (`0600` Fernet key file) encrypting account credentials, notification secrets, account `proxy_override`, and site `proxy_url`.
  - Transactional SQLite WAL schema & data migration (`BEGIN IMMEDIATE`) with automatic rollback on missing/mismatched keys.
  - Atomic `credential_version` + `claim_token` CAS protection (`F01`), persistent `claimed` / `submitted` crash-recovery fencing (`F02`), `WriteUncertain` ledger reconciliation (`F03`), and explicit `business_date` attribution across midnight boundaries (`F05`).
- **Web Console & Bidirectional Bot Control**:
  - Single-instance FastAPI + Jinja2 + bundled HTMX 2.0.4 management UI protected by proxy `X-Admin-Token`, signed `SameSite=Strict` CSRF cookies, and strict CSP headers.
  - Builtin & custom site runtime management (encrypted proxy configuration, `GET`/`POST` logout method selection, enable/disable toggle) and batch manual trigger.
  - Transactional `NotificationOutbox` fan-out dispatcher for Feishu (App interactive cards & group webhooks) and Telegram.
  - Feishu WebSocket long-connection and Telegram long-polling bot services with Web-only binding codes, admin grant/revoke controls, persistent `bot_messages` deduplication (`F06`), and persisted Telegram update offsets.
- **Deployment, Verification & Release Tooling**:
  - Hardened multi-stage `Dockerfile` (non-root UID `10001`, read-only rootfs, hash-locked wheels), `compose.yaml`, `deploy/nginx.conf`, and `deploy/backup.py` online SQLite backup tool.
  - Stage 0 connectivity probe (`scripts/verify_links.py`), isolated wheel/sdist verifier (`scripts/check_release.py`), container smoke test (`scripts/docker_smoke.py`), security policy (`SECURITY.md`), GitHub Actions CI workflow, and 379 offline regression tests.
