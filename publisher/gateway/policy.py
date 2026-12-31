"""账号级发布策略（P2-4）：把「只能草稿 / 禁止公开」变成服务端硬约束。

策略来自 accounts.yaml 的 `policy` 段，同步到 accounts.policy 列；
审批令牌绑定策略摘要，入队与 worker 各校验一次，模型无法通过参数绕过。
"""
from __future__ import annotations

import hashlib
import json

from .. import db
from ..errors import ContentRejected

VISIBILITY_RANK = {"draft": 0, "only_self": 1, "public": 2}
ALLOWED_POLICY_KEYS = {"max_visibility", "allow_public", "require_approval", "note"}


def normalize(raw: dict | None) -> dict:
    """规范化并校验策略，拒绝未知键与非法可见性（防止配置被注入成任意 JSON）。"""
    p = {k: v for k, v in (raw or {}).items() if k in ALLOWED_POLICY_KEYS}
    v = str(p.get("max_visibility", "public")).lower()
    if v not in VISIBILITY_RANK:
        raise ValueError(f"policy.max_visibility 非法: {v}（可选 draft/only_self/public）")
    p["max_visibility"] = v
    p["allow_public"] = bool(p.get("allow_public", v == "public"))
    p["require_approval"] = bool(p.get("require_approval", True))
    return p


def effective(acc: dict) -> dict:
    try:
        return normalize(json.loads(acc.get("policy") or "{}"))
    except (ValueError, TypeError):
        return normalize({})


def policy_digest(account_ids: list[str], conn) -> str:
    """令牌绑定的策略摘要：任一账号策略变更都会让旧令牌失效。"""
    parts = []
    for aid in sorted(set(account_ids)):
        parts.append(f"{aid}:{json.dumps(effective(db.get_account(conn, aid) or {}), sort_keys=True)}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def requested_visibility(publish_mode: str, platform: str, extra_fields: dict | None = None,
                         metadata: dict | None = None) -> str:
    """把「本次调用意图」映射成可见性等级，供策略比较。

    B站没有网页「存草稿」：draft 模式下 biliup 仍会提交仅自己可见稿件
    （适配器默认带 is_only_self=1），因此不能把它记成 draft 而绕过 only_self 策略。
    """
    meta = metadata or {}
    only_self = bool((extra_fields or {}).get("is_only_self"))
    if publish_mode == "live":
        if platform == "bilibili" and only_self:
            return "only_self"
        return "public"
    if platform == "bilibili":
        return "only_self" if meta.get("is_only_self", True) else "public"
    return "draft"


def enforce(conn, account_ids: list[str], publish_mode: str,
            *, metadata: dict | None = None) -> dict:
    """校验每个账号策略；返回本次可见性决策。违规一律拒稿终态，不降级执行。"""
    meta = metadata or {}
    decisions = {}
    for aid in sorted(set(account_ids)):
        acc = db.get_account(conn, aid)
        if not acc:
            raise ContentRejected(f"账号未注册: {aid}")
        p = effective(acc)
        want = requested_visibility(publish_mode, acc["platform"],
                                    meta.get("extra_fields") or {}, meta)
        if VISIBILITY_RANK[want] > VISIBILITY_RANK[p["max_visibility"]]:
            raise ContentRejected(
                f"账号 {aid}（{acc['display_name']}）策略禁止 {want}：max_visibility={p['max_visibility']}",
                detail={"account_id": aid, "wanted": want, "policy": p})
        if p["require_approval"] is False:
            # 目前所有写操作都必须过审批；该开关仅作未来扩展占位，不接受关闭
            raise ContentRejected(f"账号 {aid} 策略 require_approval=false 不受支持")
        decisions[aid] = {"wanted": want, "policy": p, "display_name": acc["display_name"]}
    return {"ok": True, "visibility": min(
                (d["wanted"] for d in decisions.values()),
                key=lambda v: VISIBILITY_RANK[v], default="draft"),
            "decisions": decisions}