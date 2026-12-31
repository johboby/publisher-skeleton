"""平台回查器（P1-2 剩余）与可见性状态机。

防「同名旧稿误判为本次成功」：至少两个强字段命中才收敛；
把「已提交/审核中/仅自己可见/已公开」分开表达，不混写成 SUCCESS 一句话。
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

VISIBILITY_STATES = ("SUBMITTED", "REVIEWING", "ONLY_SELF", "PUBLIC", "REJECTED", "UNKNOWN")


PLATFORM_HOST = {
    "zhihu": ("zhihu.com",),
    "bilibili": ("bilibili.com", "b23.tv"),
}


def url_matches_platform(url: str, platform: str) -> bool:
    """URL 证据必须属于目标账号所在平台，防止拿 A 平台稿件裁决 B 平台任务。"""
    hosts = PLATFORM_HOST.get(platform)
    if not hosts:
        return False
    u = (url or "").lower()
    return any(h in u for h in hosts)


def resource_id_from_url(url: str) -> str | None:
    """从知乎文章 URL 或 B站 BV 号 URL 里提取平台资源 ID。"""
    m = re.search(r"(BV[0-9A-Za-z]{10})", url or "")
    if m:
        return m.group(1)
    m = re.search(r"zhuanlan\.zhihu\.com/p/(\d+)", url or "")
    return m.group(1) if m else None


def title_hash(title: str) -> str:
    return hashlib.sha256((title or "").strip().encode()).hexdigest()[:16]


def strong_fields(candidate: dict, expected: dict) -> list[str]:
    """返回命中的强字段。candidate 来自 CLI/接口/稿件列表，expected 来自本地任务。

    强字段：resource_id（BV/文章 ID）、title_hash、time_window（投稿时间落在本轮窗口内）。
    """
    hits = []
    rid = (candidate.get("resource_id") or "").strip()
    erid = (expected.get("resource_id") or "").strip()
    if rid and erid and rid == erid:
        hits.append("resource_id")
    ch = candidate.get("title_hash")
    if ch and ch == title_hash(expected.get("title", "")):
        hits.append("title_hash")
    t = candidate.get("published_at")
    if t:
        try:
            ts = datetime.fromisoformat(t)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - ts).total_seconds()
            window = int(expected.get("window_seconds", 3600))
            if 0 <= age <= window:
                hits.append("time_window")
        except (ValueError, TypeError):
            pass
    return hits


def match(candidate: dict, expected: dict, *, min_strong: int = 2) -> dict:
    """收敛判定：≥min_strong 个强字段命中才认为「确属本次提交」。"""
    hits = strong_fields(candidate, expected)
    ok = len(hits) >= min_strong
    state = (candidate.get("state") or "UNKNOWN").upper()
    if state not in VISIBILITY_STATES:
        state = "UNKNOWN"
    return {"matched": ok, "strong_fields": hits, "min_strong": min_strong,
            "visibility": state if ok else "UNKNOWN",
            "reason": "证据不足，保持 UNKNOWN 待人工裁决" if not ok else ""}


def visibility_from_result(raw: dict, publish_mode: str) -> str:
    """从适配器返回推断可见性：点击成功 ≠ 已公开。

    优先级：仅自己可见（最明确的声明）> 审核中 > 已提交 > live 公开 > 模式兜底。
    """
    state = (raw.get("state") or "").upper()
    if raw.get("is_only_self") or state == "ONLY_SELF":
        return "ONLY_SELF"
    if state in ("REVIEWING", "审核中"):
        return "REVIEWING"
    if state in ("PENDING", "SUBMITTED"):
        return "SUBMITTED"
    if state == "REJECTED":
        return "REJECTED"
    if raw.get("executed") is False:
        return "UNKNOWN"
    if publish_mode == "live":
        return "PUBLIC"       # live 且无 only_self 标记
    return "SUBMITTED"


def is_public(visibility: str | None) -> bool:
    return (visibility or "").upper() == "PUBLIC"
