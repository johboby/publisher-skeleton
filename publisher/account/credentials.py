"""凭据加密：Fernet + 系统钥匙串主密钥；无钥匙串时回退本地受限文件。

不存账号密码，只存 Playwright storage_state（Cookie/LocalStorage）与可选代理串。
"""
from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

SERVICE = "local-publisher"
KEY_NAME = "master"


class CredentialStore:
    def __init__(self, cfg):
        self.cfg = cfg
        self.source = "keyring"
        self._fernet = Fernet(self._as_fernet_key(self._master_key()))

    def _master_key(self) -> bytes:
        try:
            import keyring  # type: ignore
            raw = keyring.get_password(SERVICE, KEY_NAME)
            if raw:
                return bytes.fromhex(raw) if len(raw) == 64 else base64.urlsafe_b64decode(raw)
            raw = os.urandom(32).hex()
            keyring.set_password(SERVICE, KEY_NAME, raw)
            return bytes.fromhex(raw)
        except Exception:
            pass

        # 回退：本机受限文件，绝不入库（.gitignore 已覆盖 *.key / .data/）
        self.source = "file"
        p = self.cfg.sub("secrets") / "master.key"
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            key = p.read_bytes()
        else:
            key = os.urandom(32)
            p.write_bytes(key)
            os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)  # 0600
        return key

    @staticmethod
    def _as_fernet_key(key: bytes) -> bytes:
        if len(key) == 32:
            return base64.urlsafe_b64encode(key)
        return key  # 已是 Fernet key

    def encrypt(self, text: str) -> str:
        return self._fernet.encrypt(text.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as e:
            raise RuntimeError("凭据解密失败：主密钥可能已更换") from e

    def _path(self, account_id: str, kind: str) -> Path:
        return self.cfg.sub("secrets") / f"{account_id}.{kind}.enc"

    def save_json(self, account_id: str, kind: str, obj) -> Path:
        p = self._path(account_id, kind)
        p.write_text(self.encrypt(json.dumps(obj, ensure_ascii=False)), encoding="ascii")
        os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
        return p

    def load_json(self, account_id: str, kind: str):
        p = self._path(account_id, kind)
        if not p.exists():
            return None
        return json.loads(self.decrypt(p.read_text(encoding="ascii")))

    def has(self, account_id: str, kind: str = "storage_state") -> bool:
        return self._path(account_id, kind).exists()
