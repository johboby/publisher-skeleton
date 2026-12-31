"""审批差异可视化（P2-4）：人工签发前展示「用户批准的是不是模型实际提交的」。

只输出规范化文本与逐字段差异，不回传原始富文本；确认人看到账号显示名、平台、
可见性、预计副作用和封面哈希，而不是可点击的原样正文。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .. import db
from . import policy


def _cover_hash(path: str | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def _clean(md: str, limit: int = 300) -> str:
    s = re.sub(r"```.*?```", "", md or "", flags=re.S)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "[图片]", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"^\s{0,3}#{1,6}\s+", "", s, flags=re.M)
    s = re.sub(r"[*_`>#<]", "", s)
    s = re.sub(r"\s+\n", "\n", s)
    s = re.sub(r"[ \t]{2,}", " ", s).strip()
    return s[:limit]


def payload_digest(content: dict) -> str:
    """覆盖 content_hash 之外的字段（媒体/标签/封面/平台参数）。

    create_content 的 content_hash 只由 title+body+nonce 组成；若不额外绑定这些字段，
    审批确认过的封面、标签、视频、分区参数在入队前被改动时令牌仍有效。
    """
    def arr(v):
        try:
            return json.loads(v or "[]")
        except (ValueError, TypeError):
            return []
    def obj(v):
        try:
            return json.loads(v or "{}")
        except (ValueError, TypeError):
            return {}
    payload = {
        "title": (content.get("title") or "").strip(),
        "body_md": content.get("body_md") or "",
        "media_paths": arr(content.get("media_paths")),
        "tags": arr(content.get("tags")),
        "cover_path": content.get("cover_path"),
        "metadata": obj(content.get("metadata")),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def build_challenge(conn, cfg, content: dict, account_ids: list[str],
                    publish_mode: str, *, prior: dict | None = None) -> dict:
    """构造人工确认挑战；prior 为上一次 challenge 时输出逐字段 diff。"""
    meta = {}
    try:
        meta = json.loads(content.get("metadata") or "{}")
    except (ValueError, TypeError):
        meta = {}
    media = json.loads(content.get("media_paths") or "[]")
    tags = json.loads(content.get("tags") or "[]")
    norm = {
        "title": (content["title"] or "").strip(),
        "summary": _clean(content["body_md"]),
        "body_chars": len(content["body_md"] or ""),
        "tags": [str(t).strip() for t in tags if str(t).strip()],
        "cover_sha256_16": _cover_hash(content.get("cover_path")),
        "media_count": len(media),
        "media_names": [Path(m).name for m in media],
        "platform_options": {k: v for k, v in meta.items()
                             if k in ("tid", "copyright", "is_only_self")},
    }
    accs = []
    for aid in sorted(set(account_ids)):
        a = db.get_account(conn, aid) or {}
        p = policy.effective(a)
        want = policy.requested_visibility(publish_mode, a.get("platform", ""),
                                           meta.get("extra_fields") or {}, meta)
        accs.append({"account_id": aid, "display_name": a.get("display_name", aid),
                     "platform": a.get("platform"), "status": a.get("status"),
                     "max_visibility": p["max_visibility"], "requested_visibility": want,
                     "policy_note": p.get("note", "")})
    challenge = {
        "content_id": content["id"],
        "content_hash": content["content_hash"],
        "payload_digest": payload_digest(content),
        "publish_mode": publish_mode,
        "policy_digest": policy.policy_digest(account_ids, conn),
        "normalized": norm,
        "accounts": accs,
        "expected_effects": [
            (f"在 {a['display_name']}（{a['platform']}）创建"
             f"{'草稿' if a['requested_visibility']=='draft' else ('仅自己可见稿件' if a['requested_visibility']=='only_self' else '公开稿件')}"
             f"，标题「{norm['title'][:40]}」") for a in accs
        ],
        "diff": {},
        "warnings": [],
    }
    for a in accs:
        if a["status"] != "OK":
            challenge["warnings"].append(f"{a['display_name']} 当前状态 {a['status']}，入队时会被跳过")
        if policy.VISIBILITY_RANK[a["requested_visibility"]] > policy.VISIBILITY_RANK[a["max_visibility"]]:
            challenge["warnings"].append(f"{a['display_name']} 策略禁止 {a['requested_visibility']}，将被拒绝")
    if prior:
        fields = ["title", "summary", "tags", "cover_sha256_16", "media_count",
                  "platform_options"]
        challenge["diff"] = {
            f: {"before": (prior.get("normalized") or {}).get(f),
                "after": norm.get(f)}
            for f in fields if (prior.get("normalized") or {}).get(f) != norm.get(f)
        }
        if prior.get("publish_mode") != publish_mode:
            challenge["diff"]["publish_mode"] = {"before": prior.get("publish_mode"),
                                                  "after": publish_mode}
        if prior.get("policy_digest") != challenge["policy_digest"]:
            challenge["diff"]["policy"] = {"before": prior.get("policy_digest"),
                                           "after": challenge["policy_digest"]}
        if prior.get("accounts") != accs:
            challenge["diff"]["accounts"] = {"before": [x["account_id"] for x in prior.get("accounts", [])],
                                              "after": [x["account_id"] for x in accs]}
    return challenge


def prior_challenge(conn, content_hash: str) -> dict | None:
    rows = conn.execute(
        "SELECT challenge FROM approvals WHERE content_hash=? ORDER BY exp DESC LIMIT 1",
        (content_hash,)).fetchall()
    for r in rows:
        try:
            return json.loads(r[0] or "{}")
        except (ValueError, TypeError):
            continue
    return None


def render(ch: dict) -> str:
    """给 CLI 的人看：纯文本清单，不渲染原始富文本为可点击内容。"""
    n = ch["normalized"]
    lines = ["=== 审批确认（请逐项核对，确认后再签发令牌） ===",
             f"内容: {ch['content_id']}  hash={ch['content_hash'][:16]}",
             f"模式: {ch['publish_mode']}   策略摘要: {ch['policy_digest']}",
             f"规范化标题: {n['title']}",
             f"内容摘要: {n['summary'][:160]}",
             f"正文长度: {n['body_chars']}  标签: {','.join(n['tags'])}",
             f"封面 sha256(前16): {n['cover_sha256_16']}  媒体数: {n['media_count']} {n['media_names']}",
             f"平台参数: {json.dumps(n['platform_options'], ensure_ascii=False)}",
             "", "目标账号与可见性:"]
    for a in ch["accounts"]:
        lines.append(f"  - {a['display_name']} [{a['platform']}] "
                     f"请求={a['requested_visibility']} 上限={a['max_visibility']} 状态={a['status']}")
    lines += ["", "预计副作用:"]
    lines += [f"  - {e}" for e in ch["expected_effects"]]
    if ch["diff"]:
        lines += ["", "!! 与上次审批存在差异:"]
        for k, v in ch["diff"].items():
            lines.append(f"  - {k}: {str(v['before'])[:80]} -> {str(v['after'])[:80]}")
    if ch["warnings"]:
        lines += ["", "警告:"]
        lines += [f"  - {w}" for w in ch["warnings"]]
    lines += ["", "确认无误后执行: publisher approve --content <id> --accounts <ids>"]
    return "\n".join(lines)
