"""人工审批句柄：CSPRNG 生成、服务端只存哈希、单次消费、可撤销。

绑定 content_hash + account_ids + publish_mode + policy_version；
消费与任务入队在同一事务内提交，模型无法自行签发或重放。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from . import db

POLICY_VERSION = 1


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(cfg, content_hash: str, account_ids: list[str], *, conn=None,
                publish_mode: str | None = None, ttl: int | None = None,
                challenge: dict | None = None) -> str:
    own = conn is None
    conn = conn or db.connect(cfg)
    if own:
        db.init_db(conn)
    token = "appr_" + secrets.token_urlsafe(32)   # 256-bit
    mode = publish_mode or cfg.g("publish", "mode", "draft")
    exp = time.time() + int(ttl or cfg.g("approval", "token_ttl_seconds", 600))
    try:
        conn.execute(
            """INSERT INTO approvals (token_hash, content_hash, account_ids, publish_mode,
                                      policy_version, exp, challenge, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (_token_hash(token), content_hash,
             json.dumps(sorted(set(account_ids)), ensure_ascii=False),
             mode, POLICY_VERSION, exp,
             json.dumps(challenge or {}, ensure_ascii=False), db.now()))
        conn.commit()
        db.audit(conn, "approval", "issue_token", None,
                 {"content_hash": content_hash, "accounts": sorted(set(account_ids)),
                  "publish_mode": mode, "ttl": int(exp - time.time())})
    finally:
        if own:
            conn.close()
    return token


def verify_token(cfg, token: str, content_hash: str, account_ids: list[str], *, conn=None,
                 publish_mode: str | None = None, consume: bool = False,
                 commit: bool = True, payload_digest: str | None = None) -> tuple[bool, str]:
    """校验（可选原子消费）审批句柄。

    consume=True 时用条件 UPDATE 原子标记 CONSUMED，避免并发重放。
    """
    own = conn is None
    conn = conn or db.connect(cfg)
    if own:
        db.init_db(conn)
    try:
        if not token:
            return False, "缺少 confirm_token：请先执行 publisher approve"
        h = _token_hash(token)
        r = conn.execute("SELECT * FROM approvals WHERE token_hash=?", (h,)).fetchone()
        if not r:
            return False, "confirm_token 无效"
        o = dict(r)
        if o["revoked_at"]:
            return False, "confirm_token 已撤销"
        if o["consumed_at"] and consume:
            return False, "confirm_token 已消费（单次有效）"
        if o["exp"] < time.time():
            return False, "confirm_token 已过期，请重新签发"
        if o["content_hash"] != content_hash:
            return False, "内容已变更，审批令牌不再适用"
        if json.loads(o["account_ids"]) != sorted(set(account_ids)):
            return False, "账号列表与审批时不一致"
        mode = publish_mode or cfg.g("publish", "mode", "draft")
        if o["publish_mode"] != mode:
            return False, f"发布模式与审批时不一致（审批={o['publish_mode']}，当前={mode}），请重新审批"
        if int(o["policy_version"]) != POLICY_VERSION:
            return False, "审批策略版本已更新，请重新签发"
        # 账号策略在签发后变更 → 旧令牌失效（策略摘要绑定）
        try:
            prior = json.loads(o.get("challenge") or "{}")
        except (ValueError, TypeError):
            prior = {}
        if prior.get("policy_digest"):
            from .gateway.policy import policy_digest
            if policy_digest(account_ids, conn) != prior["policy_digest"]:
                return False, "账号发布策略已变更，请重新确认并签发令牌"
        # 审批确认的封面/标签/媒体/平台参数，与实际入队内容必须逐字一致
        if prior.get("payload_digest") and payload_digest is not None:
            if payload_digest != prior["payload_digest"]:
                return False, "内容（媒体/标签/封面/平台参数）在审批后发生变更，请重新确认并签发令牌"
        elif prior.get("payload_digest") and payload_digest is None:
            return False, "审批令牌绑定了内容摘要，但入队调用未提供，拒绝执行"
        if consume:
            cur = conn.execute(
                "UPDATE approvals SET consumed_at=? WHERE token_hash=? AND consumed_at IS NULL AND revoked_at IS NULL",
                (db.now(), h))
            if commit:
                conn.commit()
            if cur.rowcount != 1:
                return False, "confirm_token 已被并发消费"
            if commit:
                db.audit(conn, "approval", "consume_token", None,
                         {"content_hash": content_hash, "publish_mode": mode})
        return True, "OK"
    finally:
        if own:
            conn.close()


def revoke_token(cfg, token: str | None = None, *, conn=None, content_hash: str | None = None,
                 all_tokens: bool = False) -> dict:
    """撤销：按 token / 内容哈希 / 全局 kill-switch 三层。"""
    own = conn is None
    conn = conn or db.connect(cfg)
    if own:
        db.init_db(conn)
    try:
        if all_tokens:
            cur = conn.execute("UPDATE approvals SET revoked_at=? WHERE revoked_at IS NULL", (db.now(),))
        elif content_hash:
            cur = conn.execute("UPDATE approvals SET revoked_at=? WHERE content_hash=? AND revoked_at IS NULL",
                               (db.now(), content_hash))
        elif token:
            cur = conn.execute("UPDATE approvals SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                               (db.now(), _token_hash(token)))
        else:
            return {"ok": False, "code": "NO_TARGET"}
        conn.commit()
        db.audit(conn, "approval", "revoke_token", None,
                 {"scope": "all" if all_tokens else ("content" if content_hash else "token"),
                  "count": cur.rowcount})
        return {"ok": True, "code": "OK", "revoked": cur.rowcount}
    finally:
        if own:
            conn.close()


def list_approvals(cfg, conn, limit: int = 20) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM approvals ORDER BY exp DESC LIMIT ?", (limit,))]
