"""Bounded, explicit targets for account operations. No implicit 'all' scope."""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.queries import account_site_join
from checkin_app.core.scheduler import as_utc
from checkin_app.infra.models import AccountModel, SiteModel

MAX_SELECTED = 100


def selection_token(account, site: SiteModel) -> str:
    """Optimistic concurrency token, not authorization. No credential data."""
    # SQLite can reuse an ID even with the same name and creation clock.
    # Account edits rotate the nonce; routine scheduler ticks do not. Old
    # external writers can omit the nonce so retain creation time as fallback.
    fields = (account.id, account.selection_revision or as_utc(account.created_at).isoformat(),
              account.name, account.enabled, account.manual_hold, site.id, site.key,
              site.enabled, as_utc(site.updated_at).isoformat())
    revision = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
    return f"{account.id}:{revision}"


def parse_selection(values: list[str]) -> dict[int, str]:
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_SELECTED:
        raise SafeUserError("invalid_selection")
    selected = {}
    for token in values:
        if not isinstance(token, str) or not re.fullmatch(r"[1-9][0-9]{0,18}:[0-9a-f]{64}", token):
            raise SafeUserError("invalid_selection")
        identifier = int(token.partition(":")[0])
        if identifier > 2**63 - 1 or identifier in selected:
            raise SafeUserError("invalid_selection")
        selected[identifier] = token
    return selected


def selected_accounts(session: Session, selected: dict[int, str], *, labels: bool = False) -> list[tuple[AccountModel, SiteModel]]:
    """Validate the entire selection under the caller's BEGIN IMMEDIATE."""
    a, s = AccountModel, SiteModel
    extra = (a.group_name, a.tags) if labels else ()
    query = (select(a, s).join(s, account_site_join()).where(a.id.in_(selected.keys())).order_by(a.id)
             .options(load_only(a.id, a.created_at, a.selection_revision, a.name, a.enabled, a.manual_hold, *extra),
                      load_only(s.id, s.key, s.enabled, s.updated_at)))
    rows = session.exec(query).all()
    if len(rows) != len(selected) or any(selection_token(account, site) != selected[account.id]
                                         for account, site in rows):
        raise SafeUserError("selection_changed")
    return rows
