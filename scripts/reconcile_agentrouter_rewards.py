"""Repair missing AgentRouter reward amounts from bounded, read-only ledger reads.

Default is a dry run. --apply requires the operator to have a current backup.
This command never logs in, logs out, triggers check-in, or sends notifications.
It only repairs successful account-day rows for an unchanged original identity.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import fields
from datetime import UTC, datetime
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import urlencode, urlsplit

from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import SiteSpec


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = float(value)
    except (OverflowError, ValueError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def site_fingerprint(row):
    values = {key: hashlib.sha256(value).hexdigest() if isinstance(value, bytes) else value for key, value in dict(row).items()}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def group_fingerprint(rows):
    encoded = json.dumps([dict(row) for row in rows], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def group_rows(con, account_id, site_key, day):
    return con.execute("SELECT id, account_id, site_key, business_date, status, reward, evidence FROM run_logs WHERE account_id=? AND site_key=? AND business_date=? ORDER BY id", (account_id, site_key, day)).fetchall()


class ReadOnlyLedgerClient(AsyncSiteClient):
    async def request(self, method, path, **kwargs):
        if method != "GET" or urlsplit(path).path not in {self.site.user_info_path, self.site.checkin_log_path}:
            raise ValueError("Only identity and ledger GET are permitted")
        # Do not follow a redirect to login/logout/OAuth, even on a trusted
        # origin. These reads must stop on challenges or expired sessions.
        kwargs.update(handle_waf=False, idempotent=False, retries=0)
        return await super().request(method, path, **kwargs)


async def collect_plan(database: Path, key: Path) -> dict:
    box = SecretBox(key, create=False)
    con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    plan = {"schema": 1, "created_at": datetime.now(UTC).isoformat(), "repairs": [], "accounts": []}
    try:
        accounts = con.execute("SELECT * FROM accounts WHERE site_key='agentrouter' ORDER BY id").fetchall()
        for account in accounts:
            summary = {"account_id": account["id"]}
            # Historical rows did not persist credential versions. Never assign
            # the current identity's money to records from a replaced identity.
            if account["credential_version"] != 1 or account["claim_token"] is not None:
                summary["result"] = "identity_changed_or_busy"
                plan["accounts"].append(summary)
                continue
            site = con.execute("SELECT * FROM sites WHERE key=?", (account["site_key"],)).fetchone()
            if site is None or site["kind"] != "agentrouter" or account["site_id"] not in {None, site["id"]}:
                summary["result"] = "site_mismatch"
                plan["accounts"].append(summary)
                continue
            candidate_days = []
            for (day,) in con.execute("SELECT DISTINCT business_date FROM run_logs WHERE account_id=? AND site_key=? AND status IN ('success','already') AND business_date IS NOT NULL ORDER BY business_date", (account["id"], site["key"])):
                rows = group_rows(con, account["id"], site["key"], day)
                if any(number(row["reward"]) not in {None, 0} for row in rows):
                    continue
                candidate_days.append((day, rows))
            if not candidate_days:
                summary["result"] = "nothing_to_repair"
                plan["accounts"].append(summary)
                continue
            client = None
            try:
                raw = box.decrypt(account["secret_cipher"])
                saved = raw.get("session") or {}
                cookies = saved.get("cookies") or raw.get("cookies") or {}
                attributes = saved.get("cookie_attributes") or raw.get("cookie_attributes") or {}
                api_user = saved.get("api_user") or raw.get("api_user") or account["api_user"]
                if not cookies or not api_user:
                    raise ValueError("Existing session and expected identity required")
                values = {field.name: site[field.name] for field in fields(SiteSpec)}
                for field in ["backup_urls", "waf_cookie_names"]:
                    values[field] = tuple(json.loads(values[field]))
                if site["proxy_cipher"]:
                    values["proxy_url"] = box.decrypt(site["proxy_cipher"])["proxy_url"]
                spec = SiteSpec(**values)
                proxy = raw.get("proxy_override") or account["proxy_override"] or spec.proxy_url
                client = ReadOnlyLedgerClient(spec, cookies=cookies, cookie_attributes=attributes, proxy=proxy, retries=0, timeout=15)
                body = await client.get_json(spec.user_info_path, api_user=str(api_user))
                if body.get("_http_status") != 200 or body.get("success") is not True or str((body.get("data") or {}).get("id")) != str(api_user):
                    raise ValueError("Existing session identity not confirmed")
                provider = AgentRouterProvider(spec)
                pages = {}
                for kind in [4, 0]:
                    path = spec.checkin_log_path + ("&" if "?" in spec.checkin_log_path else "?") + urlencode({"type": kind, "p": 1, "page_size": 100})
                    body = await client.get_json(path, api_user=str(api_user))
                    pages[kind] = provider._ledger_items(body)
                repaired = 0
                for day, rows in candidate_days:
                    parsed_day = datetime.strptime(day, "%Y-%m-%d").date()
                    for kind in [4, 0]:
                        if pages[kind] is None:
                            continue
                        confirmed, amount = provider._ledger_evidence(pages[kind], today=parsed_day, filtered=kind == 4, api_user=str(api_user))
                        if confirmed is not True or number(amount) is None or amount <= 0:
                            continue
                        successful = [row for row in rows if row["status"] in {"success", "already"}]
                        target = successful[-1]
                        plan["repairs"].append({"account_id": account["id"], "credential_version": account["credential_version"], "credential_fingerprint": hashlib.sha256(account["secret_cipher"]).hexdigest(), "site_fingerprint": site_fingerprint(site), "site_key": spec.key, "business_date": day, "target_run_id": target["id"], "reward": amount, "reward_source": provider.last_reward_source, "ledger_source": provider.last_log_source, "group_fingerprint": group_fingerprint(rows)})
                        repaired += 1
                        break
                summary.update(result="read_only_verified", repair_days=repaired)
            except Exception as error:
                summary.update(result="not_repaired", error_type=type(error).__name__)
            finally:
                if client is not None:
                    await client.close()
            plan["accounts"].append(summary)
    finally:
        con.close()
    return plan


def apply_plan(database: Path, plan: dict) -> dict:
    """Apply validated evidence atomically; fail closed after any concurrent change."""
    if plan.get("schema") != 1:
        raise ValueError("Unknown repair plan")
    con = sqlite3.connect(database, timeout=10)
    con.row_factory = sqlite3.Row
    changes = []
    try:
        con.execute("BEGIN IMMEDIATE")
        for repair in plan["repairs"]:
            amount = number(repair["reward"])
            if amount is None or amount <= 0:
                raise ValueError("A positive ledger-confirmed amount is required")
            account = con.execute("SELECT site_key,credential_version,claim_token,secret_cipher FROM accounts WHERE id=?", (repair["account_id"],)).fetchone()
            if account is None or account["site_key"] != repair["site_key"] or account["credential_version"] != repair["credential_version"] or account["claim_token"] is not None:
                raise ValueError("Account identity or execution changed")
            site = con.execute("SELECT * FROM sites WHERE key=?", (repair["site_key"],)).fetchone()
            if hashlib.sha256(account["secret_cipher"]).hexdigest() != repair["credential_fingerprint"] or site is None or site_fingerprint(site) != repair["site_fingerprint"]:
                raise ValueError("Session or site configuration changed")
            rows = group_rows(con, repair["account_id"], repair["site_key"], repair["business_date"])
            if group_fingerprint(rows) != repair["group_fingerprint"]:
                raise ValueError("Run evidence changed; collect a new plan")
            if any(number(row["reward"]) != 0 for row in rows):
                raise ValueError("The account-day already has a credited amount")
            target = next(row for row in rows if row["id"] == repair["target_run_id"])
            if target["status"] not in {"success", "already"}:
                raise ValueError("Target is not an existing successful result")
            evidence = json.loads(target["evidence"] or "{}")
            previous = evidence.get("reward_confirmed")
            evidence["reward_confirmed"] = amount
            evidence.setdefault("extra", {})["reward_reconciliation"] = {
                "verified_at": plan["created_at"], "method": "existing_session_read_only_ledger",
                "previous_reward": target["reward"], "previous_reward_confirmed": previous,
                "reward_source": repair["reward_source"], "ledger_source": repair["ledger_source"],
            }
            con.execute("UPDATE run_logs SET reward=?,evidence=? WHERE id=?", (amount, json.dumps(evidence, ensure_ascii=False), target["id"]))
            changes.append({key: repair[key] for key in ["account_id", "business_date", "target_run_id", "reward"]})
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Database integrity check failed")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return {"updated_days": len(changes), "credited_reward": round(sum(item["reward"] for item in changes), 6), "changes": changes, "new_runs": 0, "notifications_queued": 0}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("/app/data/checkin.db"))
    parser.add_argument("--key", type=Path, default=Path("/app/.secrets/credential.key"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    plan = await collect_plan(args.database, args.key)
    print(json.dumps(apply_plan(args.database, plan) if args.apply else plan, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
