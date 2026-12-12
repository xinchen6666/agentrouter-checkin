"""Signed console sessions; the reverse-proxy token channel stays authoritative."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass

from checkin_app.infra.db import begin_immediate
from checkin_app.infra.models import AppSettingModel, utcnow
from checkin_app.infra.secrets import PasswordHasher, SecretBox

SESSION_COOKIE = "checkin_session"
ADMIN_AUTH_SETTING_KEY = "web:admin_auth"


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
        self._lock = threading.Lock()

    def rotate_secret(self) -> None:
        """Invalidate all previously issued sessions immediately."""
        with self._lock:
            self._secret = secrets.token_bytes(32)

    def issue(self, username: str, *, now: int | None = None) -> str:
        if not username or "~" in username or any(ord(ch) < 0x20 for ch in username):
            raise ValueError("Invalid session subject")
        moment = int(time.time()) if now is None else now
        nonce = secrets.token_urlsafe(16)
        # Encode the subject too: literal dots conflict with the signature
        # separator, and raw Unicode cannot be written to an HTTP cookie.
        subject = base64.urlsafe_b64encode(username.encode('utf-8')).decode('ascii')
        payload = f"{subject}~{moment}~{moment + self._ttl}~{nonce}"
        return payload + "." + self._sign(payload)

    def _sign(self, payload: str) -> str:
        with self._lock:
            secret = self._secret
        return hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def verify(self, token: str, *, now: int | None = None) -> SessionIdentity | None:
        # Allow 256 UTF-8 code points from the login form, plus signature and timestamps.
        if not token or len(token) > 1536 or not token.isascii() or token.count(".") != 1:
            return None
        payload, signature = token.rsplit(".", 1)
        if not hmac.compare_digest(signature, self._sign(payload)):
            return None
        parts = payload.split("~")
        if len(parts) != 4 or not parts[0]:
            return None
        try:
            username = base64.b64decode(parts[0], altchars=b'-_', validate=True).decode('utf-8')
            issued_at, expires_at = int(parts[1]), int(parts[2])
        except (ValueError, binascii.Error):
            return None
        moment = int(time.time()) if now is None else now
        if expires_at <= moment or issued_at > moment + 60:
            return None
        return SessionIdentity(username=username, issued_at=issued_at, expires_at=expires_at)


class AdminCredentials:
    """Argon2id verification with a constant-time path for unknown usernames."""

    def __init__(self, username: str, password_hash: str) -> None:
        self._username, self._hash = username, password_hash
        self._hasher = PasswordHasher()
        self._lock = threading.Lock()

    @property
    def username(self) -> str:
        with self._lock:
            return self._username

    def update(self, username: str, password_hash: str) -> None:
        with self._lock:
            self._username = username
            self._hash = password_hash

    def hash_password(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, username: str, password: str) -> bool:
        with self._lock:
            current_user, current_hash = self._username, self._hash
        # Always run Argon2 so a missing username is not distinguishable by timing.
        candidate = current_hash if hmac.compare_digest(username.encode("utf-8"), current_user.encode("utf-8")) else _DUMMY_HASH
        matched = self._hasher.verify(candidate, password)
        return matched and candidate is current_hash


def _env_fingerprint(username: str, password_hash: str) -> str:
    return hashlib.sha256(f"{username}\0{password_hash}".encode("utf-8")).hexdigest()


class AdminAuthStore:
    """Encrypted persistence for Web-updated admin credentials.

    Stores the Argon2id hash inside AppSettingModel.secret_cipher so password
    changes survive restarts while staying invisible to plain SQL inspection.
    Recording the .env seed fingerprint preserves emergency recovery: if the
    operator later replaces ADMIN_USERNAME / ADMIN_PASSWORD_HASH in .env, the
    new .env value automatically takes precedence over stale DB state.
    """

    def __init__(self, session_factory, box: SecretBox) -> None:
        self._session_factory = session_factory
        self._box = box

    def load(self, env_username: str, env_password_hash: str) -> tuple[str, str]:
        expected_fp = _env_fingerprint(env_username, env_password_hash)
        with self._session_factory() as session:
            row = session.get(AppSettingModel, ADMIN_AUTH_SETTING_KEY)
            if row is None or not isinstance(row.value, dict) or not row.secret_cipher:
                return env_username, env_password_hash
            if row.value.get("env_fingerprint") != expected_fp:
                return env_username, env_password_hash
            stored_user = row.value.get("username")
            if not isinstance(stored_user, str) or not stored_user.strip():
                return env_username, env_password_hash
            secret = self._box.decrypt(row.secret_cipher)
            stored_hash = secret.get("password_hash") if isinstance(secret, dict) else None
            if not isinstance(stored_hash, str) or not stored_hash.strip():
                return env_username, env_password_hash
            return stored_user.strip(), stored_hash.strip()

    def save(self, username: str, password_hash: str, env_username: str, env_password_hash: str) -> None:
        expected_fp = _env_fingerprint(env_username, env_password_hash)
        with self._session_factory() as session:
            begin_immediate(session)
            row = session.get(AppSettingModel, ADMIN_AUTH_SETTING_KEY)
            if row is None:
                row = AppSettingModel(key=ADMIN_AUTH_SETTING_KEY)
            row.value = {
                "username": username,
                "env_fingerprint": expected_fp,
                "updated_at": utcnow().isoformat(),
            }
            row.secret_cipher = self._box.encrypt({"password_hash": password_hash})
            row.updated_at = utcnow()
            session.add(row)
            session.commit()


# A real Argon2id hash of an unguessable value, so unknown users cost the same work.
_DUMMY_HASH = PasswordHasher().hash(secrets.token_urlsafe(32))
