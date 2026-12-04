"""Explicit, transactional SQLite upgrades; safe to rerun after interruption."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, text
from sqlmodel import SQLModel

from checkin_app.providers.session_codec import redact_url


#: Current additive schema version recorded in ``app_settings.schema_version``.
#: Diagnostics compare against it; any future migration must bump it here.
SCHEMA_VERSION = 4


class MigrationError(RuntimeError):
    """Stable diagnostics: never include the failed secret or database row."""


_ADDITIONS = {
    "sites": {"logout_method": "TEXT NOT NULL DEFAULT 'GET'", "proxy_cipher": "BLOB"},
    "accounts": {
        "credential_version": "INTEGER NOT NULL DEFAULT 1",
        "execution_phase": "TEXT", "execution_trigger": "TEXT",
        "execution_started_at": "DATETIME", "execution_version": "INTEGER",
    },
    "run_logs": {"business_date": "TEXT", "provider_started_at": "DATETIME"},
    "notification_outbox": {"last_attempt_at": "DATETIME"},
}

# Query-specific indexes also cover existing databases; metadata.create_all
# alone does not add indexes to tables that were present before this version.
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_runs_account_latest ON run_logs(account_id, started_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_runs_account_status_latest ON run_logs(account_id, status, started_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_runs_site_day_account ON run_logs(site_key, business_date, account_id)",
    "CREATE INDEX IF NOT EXISTS ix_outbox_due ON notification_outbox(status, next_retry_at, id)",
    "CREATE INDEX IF NOT EXISTS ix_outbox_channel_attempt ON notification_outbox(channel_id, last_attempt_at)",
    "CREATE INDEX IF NOT EXISTS ix_batch_items_account_active ON batch_items(account_id, status, batch_id)",
    "CREATE INDEX IF NOT EXISTS ix_batch_items_site_active ON batch_items(site_key, status, batch_id)",
    "CREATE INDEX IF NOT EXISTS ix_accounts_enabled_due ON accounts(enabled, manual_hold, next_run_at)",
)


def migrate(connection, secret_box=None) -> None:
    """Caller owns BEGIN IMMEDIATE, including schema, data and seed commits.

    Legacy dates are best-effort: prefer explicit evidence dates; otherwise the
    historical start timestamp is the only available attribution, not proof.
    """
    existing = set(inspect(connection).get_table_names())
    legacy_dates = "run_logs" in existing and "business_date" not in {c["name"] for c in inspect(connection).get_columns("run_logs")}
    for table, fields in _ADDITIONS.items():
        if table not in existing:
            continue
        columns = {column["name"] for column in inspect(connection).get_columns(table)}
        for field, ddl in fields.items():
            if field not in columns:
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN "{field}" {ddl}')
        if table == "accounts" and "execution_phase" not in columns:
            # A legacy active lease has no proof that a provider was never called.
            connection.exec_driver_sql("UPDATE accounts SET execution_phase='submitted', execution_trigger='catchup', execution_started_at=claimed_at, execution_version=credential_version WHERE claim_token IS NOT NULL")
    SQLModel.metadata.create_all(connection)
    for ddl in _INDEXES:
        connection.exec_driver_sql(ddl)
    try:
        for row in connection.execute(text("SELECT id, proxy_override, secret_cipher FROM accounts WHERE proxy_override IS NOT NULL")).mappings():
            proxy = row["proxy_override"]
            # Display-only values produced by a previous upgrade have no userinfo.
            if "@" not in proxy:
                continue
            if secret_box is None:
                raise MigrationError("Original SecretBox key is required for proxy migration")
            payload = secret_box.decrypt(row["secret_cipher"])
            payload["proxy_override"] = proxy
            connection.execute(text("UPDATE accounts SET secret_cipher=:cipher, proxy_override=:display, credential_version=1 + credential_version WHERE id=:id"),
                               {"cipher": secret_box.encrypt(payload), "display": redact_url(proxy), "id": row["id"]})
        for row in connection.execute(text("SELECT id, proxy_url FROM sites WHERE proxy_url IS NOT NULL AND proxy_cipher IS NULL")).mappings():
            if secret_box is None:
                if "@" in row["proxy_url"]:
                    raise MigrationError("Original SecretBox key is required for proxy migration")
                continue
            connection.execute(text("UPDATE sites SET proxy_cipher=:cipher, proxy_url=:display WHERE id=:id"),
                               {"cipher": secret_box.encrypt({"proxy_url": row["proxy_url"]}), "display": redact_url(row["proxy_url"]), "id": row["id"]})
        for row in connection.execute(text("SELECT r.id, r.evidence, r.started_at, s.timezone FROM run_logs r LEFT JOIN sites s ON s.key=r.site_key WHERE r.business_date IS NULL AND :legacy_dates"), {"legacy_dates": legacy_dates}).mappings():
            evidence = json.loads(row["evidence"] or "{}")
            day = evidence.get("business_date") or evidence.get("date")
            try:
                if day:
                    day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
                else:
                    started = datetime.fromisoformat(str(row["started_at"]))
                    day = started.replace(tzinfo=UTC).astimezone(ZoneInfo(row["timezone"] or "Asia/Shanghai")).date().isoformat()
                    evidence["date_source"] = "legacy_started_at"
            except (ValueError, TypeError, KeyError):
                day = None
            connection.execute(text("UPDATE run_logs SET business_date=:day, evidence=:evidence WHERE id=:id"),
                               {"day": day, "evidence": json.dumps(evidence), "id": row["id"]})
    except MigrationError:
        raise
    except Exception:
        raise MigrationError("Database upgrade failed; original key and backup are required") from None
    connection.execute(
        text("INSERT INTO app_settings (key, value, updated_at) VALUES ('schema_version', :version, CURRENT_TIMESTAMP) "
             "ON CONFLICT(key) DO UPDATE SET value=:version, updated_at=CURRENT_TIMESTAMP"),
        {"version": str(SCHEMA_VERSION)},
    )
