# Changelog

All notable changes to **agentrouter-checkin** are documented in this file.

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
