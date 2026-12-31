"""账号注册表：accounts.yaml（版本化、无凭据）→ SQLite（运行时状态）。"""
from __future__ import annotations

import json

import yaml

from .. import db
from ..config import Config
from ..models import Account, AccountStatus
from ..gateway.policy import normalize as normalize_policy


class Registry:
    def __init__(self, cfg: Config, conn):
        self.cfg, self.conn = cfg, conn

    def sync_from_yaml(self) -> dict:
        if not self.cfg.accounts_yaml.exists():
            return {"synced": [], "error": f"missing {self.cfg.accounts_yaml}"}
        raw = yaml.safe_load(self.cfg.accounts_yaml.read_text(encoding="utf-8")) or {}
        # 全量契约校验后再写：任何一条非法都不入库，避免「同步了一半」的状态
        from ..gateway.input_contract import check_accounts_yaml
        items = check_accounts_yaml(raw)
        seen, synced = set(), []
        for it in items:
            aid = str(it["id"])
            if aid in seen:
                raise ValueError(f"重复账号 id: {aid}")
            seen.add(aid)
            p = self.cfg.root / it.get("profile_dir", f".data/profiles/{aid}")
            acc = Account(
                id=aid,
                platform=str(it["platform"]),
                display_name=str(it.get("display_name", aid)),
                profile_dir=str(p.resolve()),
                timezone=str(it.get("timezone", "Asia/Shanghai")),
                locale=str(it.get("locale", "zh-CN")),
                enabled=1 if it.get("enabled", True) else 0,
                status=AccountStatus.UNKNOWN.value,
                daily_quota=int(it.get("daily_quota", self.cfg.g("limits", "daily_quota", 3))),
                min_interval=int(it.get("min_interval", self.cfg.g("limits", "min_interval_seconds", 1800))),
                policy=json.dumps(normalize_policy(it.get("policy")), ensure_ascii=False),
                created_at=db.now(),
            )
            db.upsert_account(self.conn, acc)  # INSERT OR IGNORE：不覆盖已有 status/凭据
            # 版本化配置随 accounts.yaml 更新；status/凭据/冷却/时间戳仍不覆盖
            db.sync_account_config(self.conn, acc)
            synced.append(aid)
        db.audit(self.conn, "cli:account", "sync_from_yaml", detail={"count": len(synced)})
        return {"synced": synced, "total": len(synced)}

    def list(self, platform: str | None = None) -> list[dict]:
        return [
            {k: a[k] for k in ("id", "platform", "display_name", "status", "enabled",
                               "last_check_at", "last_publish_at", "daily_quota")}
            for a in db.list_accounts(self.conn, platform)
        ]

    def get(self, account_id: str) -> dict | None:
        return db.get_account(self.conn, account_id)

    def set_status(self, account_id: str, status: str) -> None:
        db.set_account_status(self.conn, account_id, status)
        db.audit(self.conn, "registry", "set_status", account_id, {"status": status})

    def touch_check(self, account_id: str) -> None:
        db.touch_check(self.conn, account_id)

    def set_proxy(self, account_id: str, proxy_enc: str) -> None:
        db.set_proxy(self.conn, account_id, proxy_enc)
