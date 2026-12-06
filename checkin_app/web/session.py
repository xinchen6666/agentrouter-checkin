"""Signed console sessions; the reverse-proxy token channel stays authoritative."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass

from checkin_app.infra.secrets import PasswordHasher

SESSION_COOKIE = "checkin_session"


@dataclass(frozen=True)
class SessionIdentity:
    username: str
    issued_at: int
    expires_at: int


class LoginRateLimiter:
    """Bounded per-client attempt window; keys are never logged or persisted."""

    def __init__(self, *, attempts: int = 5, window_seconds: int = 300, max_keys: int = 1024) -> None:
        self._attempts, self._window, self._max_keys = attempts, window_seconds, max_keys
        self._seen: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        bucket = self._seen.setdefault(key, deque())
        while bucket and now - bucket[0] > self._window:
            bucket.popleft()
        return bucket

    def blocked(self, key: str, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        return len(self._prune(key, moment)) >= self._attempts

    def record(self, key: str, now: float | None = None) -> None:
        moment = time.monotonic() if now is None else now
        self._prune(key, moment).append(moment)
        if len(self._seen) > self._max_keys:
            # Evict the oldest insertion; an attacker cannot grow memory unbounded.
            self._seen.pop(next(iter(self._seen)))

    def reset(self, key: str) -> None:
        self._seen.pop(key, None)


class SessionSigner:
    """Stateless HMAC-signed cookie: tamper-evident, expiring, no server store."""

    def __init__(self, secret: bytes, *, ttl_seconds: int) -> None:
        self._secret, self._ttl = secret, ttl_seconds

    def issue(self, username: str, *, now: int | None = None) -> str:
        if not username or "~" in username or any(ord(ch) < 0x20 for ch in username):
            raise ValueError("Invalid session subject")
        moment = int(time.time()) if now is None else now
        nonce = secrets.token_urlsafe(16)
        # Cookie-safe field separator: base64url alphabet excludes "." and "~".
        payload = f"{username}~{moment}~{moment + self._ttl}~{nonce}"
        return payload + "." + self._sign(payload)

    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def verify(self, token: str, *, now: int | None = None) -> SessionIdentity | None:
        if not token or len(token) > 512 or token.count(".") != 1:
            return None
        payload, signature = token.rsplit(".", 1)
        if not hmac.compare_digest(signature, self._sign(payload)):
            return None
        parts = payload.split("~")
        if len(parts) != 4 or not parts[0] or "~" in parts[0]:
            return None
        try:
            issued_at, expires_at = int(parts[1]), int(parts[2])
        except ValueError:
            return None
        moment = int(time.time()) if now is None else now
        if expires_at <= moment or issued_at > moment + 60:
            return None
        return SessionIdentity(username=parts[0], issued_at=issued_at, expires_at=expires_at)


class AdminCredentials:
    """Argon2id verification with a constant-time path for unknown usernames."""

    def __init__(self, username: str, password_hash: str) -> None:
        self._username, self._hash = username, password_hash
        self._hasher = PasswordHasher()

    def verify(self, username: str, password: str) -> bool:
        # Always run Argon2 so a missing username is not distinguishable by timing.
        candidate = self._hash if hmac.compare_digest(username.encode("utf-8"), self._username.encode("utf-8")) else _DUMMY_HASH
        matched = self._hasher.verify(candidate, password)
        return matched and candidate is self._hash


# A real Argon2id hash of an unguessable value, so unknown users cost the same work.
_DUMMY_HASH = PasswordHasher().hash(secrets.token_urlsafe(32))
