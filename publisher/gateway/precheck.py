"""P1 发布前预检：把「到 worker 才炸/触发风控」提前成入队前明确拒绝。

规则单一事实源：平台业务规则直接读 selectors/<key>.yaml 的 content_rules，
不复制一份常量，避免预检与适配器两处规则漂移。预检全程只读，
不触碰浏览器、不执行投稿后端、不消费审批令牌、不写任何任务行。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from .. import db
from . import policy


def spec_for(cfg, key: str) -> dict:
    """规则优先读项目根（允许本机改规则），不存在时回退包内自带的同一份 YAML。

    回退很重要：CLI/MCP 的 cfg.root 未必含 selectors 目录（或从别处启动），
    若静默返回 {} 会退化成宽松默认规则，预检等于没跑，且两处规则漂移。
    """
    p = cfg.root / "publisher" / "adapters" / "selectors" / f"{key}.yaml"
    if not p.is_file():
        p = Path(__file__).resolve().parents[1] / "adapters" / "selectors" / f"{key}.yaml"
    if not p.is_file():
        return {}
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _check(out, name, ok, code, message, *, account_id=None):
    out.append({"check": name, "ok": bool(ok), "code": "OK" if ok else code,
                "message": message, **({"account_id": account_id} if account_id else {})})


def check_account(conn, cfg, acc, out) -> None:
    aid = acc["id"]
    _check(out, "account.enabled", bool(acc["enabled"]), "ACCOUNT_DISABLED",
           "账号被禁用" if not acc["enabled"] else "账号已启用", account_id=aid)
    cool = db.cooldown_remaining(acc)
    _check(out, "account.cooldown", cool <= 0, "ACCOUNT_COOLING",
           f"账号冷却中，剩余 {cool}s" if cool > 0 else "无冷却", account_id=aid)
    if cool <= 0 and acc.get("last_publish_at"):
        try:
            last = datetime.fromisoformat(acc["last_publish_at"])
            gap = (datetime.now(timezone.utc) - last).total_seconds()
            need = int(acc["min_interval"])
            _check(out, "account.min_interval", gap >= need, "INTERVAL_TOO_SHORT",
                   f"距上次发布 {int(gap)}s，需 {need}s" if gap < need else "间隔充足",
                   account_id=aid)
        except (ValueError, TypeError):
            pass
    # 日配额按账号时区日界（与 worker.limits_check 一致）
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        tz = ZoneInfo(acc.get("timezone") or "Asia/Shanghai")
        start = datetime.now(timezone.utc).astimezone(tz).replace(
            hour=0, minute=0, second=0, microsecond=0)
        a = start.astimezone(timezone.utc).isoformat(timespec="seconds")
        b = (start + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ZoneInfoNotFoundError, ValueError):
        a = b = None
    if a:
        n = conn.execute(
            "SELECT count(*) FROM publish_tasks WHERE account_id=? AND status='SUCCESS' "
            "AND updated_at>=? AND updated_at<?", (aid, a, b)).fetchone()[0]
    else:
        n = conn.execute(
            "SELECT count(*) FROM publish_tasks WHERE account_id=? AND status='SUCCESS' "
            "AND substr(updated_at,1,10)=?",
            (aid, datetime.now(timezone.utc).date().isoformat())).fetchone()[0]
    quota = int(acc["daily_quota"])
    _check(out, "account.daily_quota", n < quota, "DAILY_QUOTA_EXCEEDED",
           f"日配额已满 {n}/{quota}" if n >= quota else f"日配额 {n}/{quota}",
           account_id=aid)
    # profile 锁状态：degrade=False 确保预检全程只读（不改账号状态、不写 audit、不删文件）
    from ..account.profile_check import inspect as inspect_profile
    from ..account import Registry
    try:
        pr = inspect_profile(cfg, conn, Registry(cfg, conn), degrade=False)
        item = next((x for x in pr["accounts"] if x["account_id"] == aid), {})
        state = item.get("verdict", "OK")
        # ACTIVE 是同账号已有会话在跑（账号串行由 claimable_tasks 保证），不拦入队
        bad = state in ("ORPHAN_OWNER", "STALE_UNKNOWN_OWNER", "HOLDER_UNCERTAIN")
        _check(out, "account.profile_lock", not bad, "PROFILE_LOCK_CONFLICT",
               f"profile 锁状态 {state}，需 publisher profile-check" if bad else f"锁状态 {state}",
               account_id=aid)
    except Exception as e:
        _check(out, "account.profile_lock", True, "OK",
               f"锁状态探测跳过（{type(e).__name__}）", account_id=aid)


def check_content(conn, cfg, c, key, out) -> None:
    rules = spec_for(cfg, key).get("content_rules") or {}
    title = (c["title"] or "").strip()
    body = c["body_md"] or ""
    max_title = int(rules.get("title_max_chars", 100))
    _check(out, "content.title_length", 0 < len(title) <= max_title, "TITLE_LENGTH_INVALID",
           f"标题 {len(title)} 字，上限 {max_title}" if len(title) > max_title else "标题长度合规")
    min_body = int(rules.get("body_min_chars", 0))
    _check(out, "content.body", len(body.strip()) >= min_body, "BODY_TOO_SHORT",
           f"正文 {len(body.strip())} 字，下限 {min_body}" if len(body.strip()) < min_body
           else "正文长度合规")
    ctrl = any(ord(ch) < 32 and ch not in "\n\r\t" for ch in title + body)
    _check(out, "content.control_chars", not ctrl, "BAD_CONTENT_CHARS",
           "标题/正文含控制字符" if ctrl else "无异常控制字符")
    try:
        tags = json.loads(c["tags"] or "[]")
    except (ValueError, TypeError):
        tags = []
    tag_max_count = int(rules.get("tag_max_count", 10))
    _check(out, "content.tags", len(tags) <= tag_max_count, "TAGS_TOO_MANY",
           f"标签 {len(tags)} 个，上限 {tag_max_count}" if len(tags) > tag_max_count else "标签数量合规")
    if "tag_max_chars" in rules:
        sep = rules.get("tag_separator", ",") or ","
        tag_str = sep.join(str(t).strip() for t in tags)
        mx = int(rules["tag_max_chars"])
        _check(out, "content.tag_length", len(tag_str) <= mx, "TAGS_TOO_LONG",
               f"标签总长 {len(tag_str)}，上限 {mx}" if len(tag_str) > mx else "标签长度合规")
    if "desc_max_chars" in rules:
        mx = int(rules["desc_max_chars"])
        _check(out, "content.desc_length", len(body) <= mx, "DESC_TOO_LONG",
               f"简介 {len(body)} 字，上限 {mx}" if len(body) > mx else "简介长度合规")


def check_media(conn, cfg, c, key, out) -> None:
    rules = spec_for(cfg, key).get("content_rules") or {}
    try:
        media = json.loads(c["media_paths"] or "[]")
    except (ValueError, TypeError):
        media = []
    min_media = int(rules.get("min_media", 0))
    _check(out, "media.count", len(media) >= min_media, "MEDIA_REQUIRED",
           f"需要至少 {min_media} 个媒体文件，实际 {len(media)}" if len(media) < min_media
           else "媒体数量合规")
    max_bytes = int(rules.get("max_file_bytes", 4294967296))
    exts = tuple(str(x).lower() for x in (rules.get("video_ext") or []))
    problems = []
    for p in media:
        f = Path(p)
        if not f.is_file():
            problems.append(f"文件不存在: {f.name}")
            continue
        try:
            if f.stat().st_size <= 0:
                problems.append(f"空文件: {f.name}")
            elif f.stat().st_size > max_bytes:
                problems.append(f"超过大小上限: {f.name}")
        except OSError:
            problems.append(f"无法读取: {f.name}")
        if exts and not f.name.lower().endswith(exts):
            problems.append(f"格式不在白名单 {list(exts)}: {f.name}")
    cover = c.get("cover_path")
    if rules.get("cover_required") and not cover:
        problems.append("封面必填")
    _check(out, "media.files", not problems, "MEDIA_INVALID",
           "; ".join(problems[:5]) if problems else "媒体文件合规")


def check_platform(conn, cfg, c, key, out) -> None:
    rules = spec_for(cfg, key).get("content_rules") or {}
    try:
        meta = json.loads(c.get("metadata") or "{}")
    except (ValueError, TypeError):
        meta = {}
    allowed = rules.get("tid_allowed")
    if allowed:
        try:
            tid = int(meta.get("tid", rules.get("tid_default", 171)))
        except (ValueError, TypeError):
            tid = -1
        _check(out, "platform.tid", tid in allowed, "BAD_TID",
               f"分区 tid={tid} 不在允许列表" if tid not in allowed else f"分区 tid={tid} 合法")
    if "copyright_default" in rules:
        try:
            cp = int(meta.get("copyright", rules["copyright_default"]))
        except (ValueError, TypeError):
            cp = -1
        source = meta.get("source")
        ok = cp in (1, 2) and not (cp == 2 and not source)
        _check(out, "platform.copyright", ok, "BAD_COPYRIGHT_OR_SOURCE",
               "copyright 须为 1/2；转载必须填 source" if not ok else "版权声明合规")


def check_risk(conn, cfg, account_ids, out) -> None:
    window = int(cfg.g("precheck", "risk_window_seconds", 3600))
    limit = int(cfg.g("precheck", "risk_max_failures", 5))
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window)).isoformat(timespec="seconds")
    for aid in account_ids:
        n = conn.execute(
            """SELECT count(*) FROM publish_tasks
               WHERE account_id=? AND status='FAILED' AND updated_at>=?""",
            (aid, cutoff)).fetchone()[0]
        _check(out, "risk.recent_failures", n < limit, "RISK_LIMIT_EXCEEDED",
               f"近 {window}s 内失败 {n} 次（阈值 {limit}），暂停入队" if n >= limit
               else f"近 {window}s 失败 {n} 次，未超阈值",
               account_id=aid)


def run_precheck(conn, cfg, content_id: str, account_ids: list[str],
                 *, mode: str | None = None) -> dict:
    """只读预检。返回结构化报告；ok=False 时调用方必须拒绝入队且不消费令牌。"""
    checks: list[dict] = []
    c = conn.execute("SELECT * FROM contents WHERE id=?", (content_id,)).fetchone()
    if not c:
        return {"ok": False, "code": "CONTENT_NOT_FOUND", "checks": checks,
                "errors": [{"check": "content.exists", "code": "CONTENT_NOT_FOUND",
                            "message": content_id}], "content_id": content_id}
    c = dict(c)
    ids = sorted(set(account_ids))
    keys = set()
    for aid in ids:
        acc = db.get_account(conn, aid)
        if not acc:
            _check(checks, "account.exists", False, "ACCOUNT_NOT_FOUND",
                   f"账号未注册: {aid}", account_id=aid)
            continue
        check_account(conn, cfg, acc, checks)
        from .queue import default_form
        keys.add(f"{acc['platform']}.{default_form(acc['platform'])}")
        try:
            p = policy.effective(acc)
            want = policy.requested_visibility(mode or cfg.g("publish", "mode", "draft"),
                                               acc["platform"],
                                               json.loads(c.get("metadata") or "{}").get("extra_fields") or {},
                                               json.loads(c.get("metadata") or "{}"))
            vis_ok = policy.VISIBILITY_RANK[want] <= policy.VISIBILITY_RANK[p["max_visibility"]]
        except Exception:
            vis_ok = False
        _check(checks, "account.policy", vis_ok, "POLICY_REJECTED",
               "账号策略禁止本次可见性" if not vis_ok else "账号策略允许", account_id=aid)
    for key in sorted(keys):
        check_content(conn, cfg, c, key, checks)
        check_media(conn, cfg, c, key, checks)
        check_platform(conn, cfg, c, key, checks)
    check_risk(conn, cfg, ids, checks)
    errors = [x for x in checks if not x["ok"]]
    return {"ok": not errors, "code": "OK" if not errors else "PRECHECK_REJECTED",
            "content_id": content_id, "account_ids": ids, "adapters": sorted(keys),
            "checks": checks, "errors": errors, "total_checks": len(checks),
            "note": "只读预检，未消费审批令牌、未写入任务；规则来自各平台 selectors YAML"}
