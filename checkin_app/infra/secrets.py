"""凭据与管理员密码保护；D-03/D-07：密文落库，凭据不进入日志。"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher as Argon2Hasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet


class SecretBox:
    """使用独立 0600 密钥文件加密 JSON；D-07 禁止明文持久化凭据。"""

    def __init__(self, key_path: str | Path = "data/.secret.key", *, create: bool = True) -> None:
        self.key_path = Path(key_path)
        self.key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.key_path, flags)
        except FileNotFoundError:
            if not create:
                raise ValueError("Original SecretBox key is missing; restore it before startup") from None
            # [DECISION] 先写完临时文件再以硬链接原子发布；并发读者不会看到空密钥。
            with tempfile.NamedTemporaryFile(dir=self.key_path.parent, prefix=".key-", delete=True) as temporary:
                os.fchmod(temporary.fileno(), 0o600)
                temporary.write(Fernet.generate_key())
                temporary.flush()
                os.fsync(temporary.fileno())
                try:
                    os.link(temporary.name, self.key_path)
                except FileExistsError:
                    pass
            fd = os.open(self.key_path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                # [DECISION] 拒绝已有不安全权限，不静默改动可能被其他程序使用的文件。
                raise PermissionError("凭据密钥必须是权限为 0600 的普通文件")
            if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
                raise PermissionError("凭据密钥必须属于当前进程用户")
            key = os.read(fd, 4096).strip()
        finally:
            os.close(fd)
        self._fernet = Fernet(key)

    def encrypt(self, credentials: Mapping[str, Any]) -> bytes:
        """加密 JSON 对象；D-07：调用方仅保存返回的密文。"""
        payload = json.dumps(dict(credentials), ensure_ascii=False, separators=(",", ":"))
        return self._fernet.encrypt(payload.encode("utf-8"))

    def decrypt(self, ciphertext: bytes | str) -> dict[str, Any]:
        """认证并解密 JSON 对象；D-07：损坏或错密钥时直接拒绝。"""
        token = ciphertext.encode("ascii") if isinstance(ciphertext, str) else ciphertext
        payload = json.loads(self._fernet.decrypt(token))
        if not isinstance(payload, dict):
            raise ValueError("凭据密文内容必须是 JSON 对象")
        return payload

    encrypt_json = encrypt
    decrypt_json = decrypt


class PasswordHasher:
    """管理员密码使用 Argon2id；D-07：不保存或回显原密码。"""

    def __init__(self, **kwargs: Any) -> None:
        self._hasher = Argon2Hasher(**kwargs)

    def hash(self, password: str) -> str:
        """返回 Argon2id 密码哈希（D-07）。"""
        return self._hasher.hash(password)

    def verify(self, hashed_password: str, password: str) -> bool:
        """按 argon2 的 hash/password 顺序校验；D-07：错误密码返回 False。"""
        try:
            return self._hasher.verify(hashed_password, password)
        except (VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, hashed_password: str) -> bool:
        """参数升级后提示重哈希，关联 D-07 凭据保护。"""
        return self._hasher.check_needs_rehash(hashed_password)
