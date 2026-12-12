"""Explicit Cookie lifetimes only. Never infer a TTL from the session value."""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

# Bound the permissive email date parser to HTTP dates, including obsolete
# formats and the common hyphenated Netscape Cookie date. asctime is UTC.
_DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_TIME = r"[0-9]{2}:[0-9]{2}:[0-9]{2}"
_HTTP_DATE = re.compile(
    rf"{_DAY}, [0-9]{{2}} {_MONTH} [0-9]{{4}} {_TIME} GMT|"
    rf"(?:{_DAY}|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    rf"[0-9]{{2}}-{_MONTH}-(?:[0-9]{{2}}|[0-9]{{4}}) {_TIME} GMT|"
    rf"{_DAY} {_MONTH} [ 0-9][0-9] {_TIME} [0-9]{{4}}", re.ASCII | re.IGNORECASE,
)


def _absolute(value: object) -> datetime | None:
    try:
        if isinstance(value, str):
            value = value.strip()
            if _HTTP_DATE.fullmatch(value):
                return parsedate_to_datetime(value).replace(tzinfo=UTC)
            if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,9})?", value):
                return None
            value = float(value)
        # -1 is a browser session-only sentinel, not an expiry. Zero is
        # an explicit deletion. Comparisons also reject infinities and NaN.
        if type(value) in (int, float) and 0 <= value < 253402300800:
            return datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def freeze_cookie_lifetimes(payload: dict, received_at: datetime) -> dict:
    """Resolve Max-Age once on import/verified rotation, never on load or migration.

    Return a copy; do not change the caller's Cookie scope, values or attributes.
    The transport consumes numeric Expires, and gives Max-Age priority over it.
    """
    attrs = payload.get("cookie_attributes")
    if not attrs:
        return payload
    frozen = dict(attrs)
    for name in payload.get("cookies", {}):
        item = attrs.get(name, {})
        age = item.get("max-age")
        if age is not None:
            if isinstance(age, str) and re.fullmatch(r"-?[0-9]{1,12}", age.strip()):
                age = int(age)
            if type(age) is not int:
                continue
            try:
                # Non-positive Max-Age deletes the Cookie immediately.
                expiry = received_at + timedelta(seconds=max(0, age))
            except OverflowError:
                continue
        elif isinstance(item.get("expires"), str):
            expiry = _absolute(item["expires"])
            if expiry is None or expiry.year < 1970:
                # Never turn 1969-12-31 23:59:59 GMT into the transport's -1
                # sentinel for a non-expiring browser session Cookie.
                continue
        else:
            continue
        frozen[name] = {**item, "expires": expiry.timestamp()}
        frozen[name].pop("max-age", None)
    return {**payload, "cookie_attributes": frozen}


def session_expiry(auth_type: str, payload: Mapping) -> datetime | None:
    """Use the same verified session precedence as CheckinRunner._credentials."""
    if auth_type != "session" or payload.get("auth_type", auth_type) != "session":
        return None
    saved = payload.get("session")
    source = saved if isinstance(saved, Mapping) and saved.get("verified") is True else payload
    cookies, attrs = source.get("cookies"), source.get("cookie_attributes")
    if not isinstance(cookies, Mapping) or not isinstance(attrs, Mapping):
        return None
    value, item = cookies.get("session"), attrs.get("session")
    if not isinstance(value, str) or not value.strip() or not isinstance(item, Mapping):
        return None
    # A legacy Max-Age supersedes Expires, but its receipt time is unknown.
    if item.get("max-age") is not None:
        return None
    return _absolute(item.get("expires"))
