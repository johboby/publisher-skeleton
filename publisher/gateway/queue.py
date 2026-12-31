"""任务队列：内容登记、草稿登记、幂等键、审批校验、入队、状态查询、取消。

worker 消费 claimable_tasks()；未启动 worker 时任务保持 QUEUED。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .. import db
from ..approval import verify_token
from ..models import Content, PublishTask, TaskStatus


def content_hash(title: str, body_md: str, nonce: str = "") -> str:
    raw = f"{title.strip()}\n---\n{body_md.strip()}\n---\n{nonce}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def idempotency_key(platform: str, account_id: str, chash: str) -> str:
    return f"{platform}|{account_id}|{chash}"


def create_content(conn, title: str, body_md: str, *, media: list[str] | None = None,
                   tags: list[str] | None = None, cover: str | None = None,
                   created_by: str = "cli", nonce: str = "",
                   metadata: dict | None = None) -> dict:
    from .input_contract import check_content_input
    check_content_input(title=title, body_md=body_md, media=media, tags=tags,
                        cover=cover, metadata=metadata)
    c = Content(
        id=db.new_id("content"),
        title=title,
        body_md=body_md,
        content_hash=content_hash(title, body_md, nonce),
        media_paths=json.dumps(media or [], ensure_ascii=False),
        tags=json.dumps(tags or [], ensure_ascii=False),
        cover_path=cover,
        created_by=created_by,
        created_at=db.now(),
        nonce=nonce,
        metadata=json.dumps(metadata or {}, ensure_ascii=False),
    )
    row = c.__dict__
    cols = ",".join(row)
    marks = ",".join("?" for _ in row)
    conn.execute(f"INSERT INTO contents ({cols}) VALUES ({marks})", tuple(row.values()))
    conn.commit()
    db.audit(conn, created_by, "create_content", c.id, {"hash": c.content_hash})
    return row


def get_content(conn, content_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM contents WHERE id=?", (content_id,)).fetchone()
    return dict(r) if r else None


def default_form(platform: str) -> str:
    # 优先从已登记适配器（含声明式插件）推导，避免新平台被硬编码成 article
    try:
        from ..adapters.registry import PLANNED
        for key, (plat, form, _) in PLANNED.items():
            if plat == platform:
                return form
    except Exception:
        pass
    return {"zhihu": "article", "bilibili": "video"}.get(platform, "article")


def normalize_schedule_at(value: str | None) -> str | None:
    """把定时字符串规范化为 UTC aware ISO（与 db.now() 同格式，可直接字符串比较）。

    非法值返回 None，由 enqueue 明确拒绝；不接受"明天下午"这类自然语言，
    否则 next_run_at 与 claimable_tasks 的字符串比较会永远不成立，任务静默卡死。
    返回 "INVALID" 哨兵区别于「未提供」。
    """
    if value is None or value == "":
        return None
    try:
        s = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return "INVALID"


def enqueue(conn, cfg, content_id: str, account_ids: list[str], confirm_token: str,
            schedule_at: str | None = None, publish_mode: str | None = None) -> dict:
    """原子地「消费审批令牌 + 写 effect 意图 + 幂等入队」。

    令牌消费与任务插入在同一事务；任一步失败整体回滚，不留已消费令牌或孤儿任务。
    """
    from .input_contract import InputContractError, check_publish_input
    try:
        check_publish_input(content_id, account_ids, confirm_token, schedule_at)
    except InputContractError as e:
        return {"ok": False, "code": e.code, "message": e.message}
    c = get_content(conn, content_id)
    if not c:
        return {"ok": False, "code": "CONTENT_NOT_FOUND", "message": content_id}
    # P1 只读预检：在事务与令牌消费之前拦截明显无效/高风险任务
    if cfg.g("precheck", "enabled", True):
        from .precheck import run_precheck
        pr = run_precheck(conn, cfg, content_id, sorted(set(account_ids)),
                          mode=publish_mode or cfg.g("publish", "mode", "draft"))
        if not pr["ok"]:
            codes = {x["code"] for x in pr["errors"]}
            # 策略违规沿用既有错误码，避免改变调用方与审计对「账号禁止公开」的判定
            code = "POLICY_REJECTED" if "POLICY_REJECTED" in codes else "PRECHECK_REJECTED"
            first = pr["errors"][0]["message"] if pr["errors"] else ""
            return {"ok": False, "code": code,
                    "message": f"入队前预检未通过（{first}）；审批令牌未被消费，未写入任何任务",
                    "errors": pr["errors"], "checks_total": pr["total_checks"],
                    "hint": "publisher precheck --content <id> --accounts <ids> 查看完整报告"}
    sched = normalize_schedule_at(schedule_at)
    if sched == "INVALID":
        return {"ok": False, "code": "BAD_SCHEDULE_AT",
                "message": f"schedule_at 须为 ISO 8601（如 2026-12-31T10:00:00+08:00），收到 {schedule_at!r}"}
    schedule_at = sched
    ids = sorted(set(account_ids))
    # 账号级策略：禁止草稿/禁止公开的账号，即使拿到令牌也拒稿
    from . import policy
    mode = publish_mode or cfg.g("publish", "mode", "draft")
    try:
        decision = policy.enforce(conn, ids, mode,
                                  metadata=json.loads(c.get("metadata") or "{}"))
    except Exception as e:
        return {"ok": False, "code": "POLICY_REJECTED", "message": str(e),
                "detail": getattr(e, "detail", None) or {}}
    if not decision["ok"]:
        return {"ok": False, "code": "POLICY_REJECTED", "message": "账号策略拒绝"}
    from .approval_view import payload_digest
    pdigest = payload_digest(c)
    # 只读预校验，避免为一个明显无效的令牌开事务
    ok, reason = verify_token(cfg, confirm_token, c["content_hash"], ids,
                              conn=conn, publish_mode=mode, payload_digest=pdigest)
    if not ok:
        return {"ok": False, "code": "APPROVAL_REJECTED", "message": reason}

    from ..adapters.registry import PLANNED  # 避免循环导入
    task_ids, duplicates, skipped, created_tasks = [], [], [], []
    planned = []
    for aid in ids:
        acc = db.get_account(conn, aid)
        if not acc:
            skipped.append({"account_id": aid, "reason": "未注册"}); continue
        if acc["status"] != "OK":
            skipped.append({"account_id": aid, "reason": f"账号状态 {acc['status']}，需先登录"}); continue
        key = f"{acc['platform']}.{default_form(acc['platform'])}"
        if key not in PLANNED:
            skipped.append({"account_id": aid, "reason": f"未登记适配器 {key}"}); continue
        t = PublishTask(
            id=db.new_id("task"),
            idempotency_key=idempotency_key(acc["platform"], aid, c["content_hash"]),
            content_id=content_id, account_id=aid, adapter=key,
            status=TaskStatus.QUEUED.value,
            confirm_token_hash=hashlib.sha256(confirm_token.encode()).hexdigest(),
            publish_mode=mode,
            scheduled_at=schedule_at, next_run_at=schedule_at or db.now(),
            created_at=db.now(), updated_at=db.now(),
        )
        planned.append(t)

    if not planned:
        # 所有账号都被 skip：不要消费掉令牌，也不要返回一个令人误以为已入队的 ok=True。
        # 人工修好账号状态后（10 分钟 TTL 内）仍可用同一令牌重试。
        return {"ok": False, "code": "NO_TASKS_CREATED", "skipped": skipped,
                "message": "没有可入队的账号（全部被跳过）；审批令牌未被消费，修好账号状态后可重试"}

    try:
        if conn.in_transaction:
            conn.commit()      # 不静默回滚调用方可能存在的未提交写
        conn.execute("BEGIN IMMEDIATE")
        ok, reason = verify_token(cfg, confirm_token, c["content_hash"], ids, conn=conn,
                                  publish_mode=mode, consume=True, commit=False,
                                  payload_digest=pdigest)
        if not ok:
            conn.rollback()
            return {"ok": False, "code": "APPROVAL_REJECTED", "message": reason}
        for t in planned:
            tid, created = db.insert_task(conn, t.__dict__, commit=False)
            (task_ids if created else duplicates).append({"task_id": tid, "account_id": t.account_id})
            if created:
                # effect 与任务同业务幂等键：重启后先查 effect 再决定是否重跑
                db.ensure_effect(conn, t.idempotency_key, tid, t.adapter, c["content_hash"],
                                 commit=False)
                created_tasks.append(tid)
        conn.commit()
    except Exception as e:
        conn.rollback()
        return {"ok": False, "code": "ENQUEUE_FAILED", "message": str(e)}
    for tid in created_tasks:
        db.audit(conn, "gateway", "enqueue", tid, {"mode": mode,
                                                  "visibility": decision["visibility"]})
    return {
        "ok": True, "code": "OK", "task_ids": task_ids, "duplicates": duplicates,
        "skipped": skipped, "effects_written": len(created_tasks),
        "message": "令牌已单次消费，effect 意图与任务已原子入队；需运行 publisher worker 才会被消费",
    }


def create_drafts(conn, content_id: str, account_ids: list[str], *, created_by: str = "cli") -> list[dict]:
    """为账号登记平台形态草稿（仅本地记录，不触碰浏览器）。"""
    c = get_content(conn, content_id)
    if not c:
        return []
    from ..adapters.registry import adapter_key  # 避免循环导入
    out = []
    for aid in account_ids:
        acc = db.get_account(conn, aid)
        if not acc:
            continue
        form = default_form(acc["platform"])
        try:
            key = adapter_key(acc["platform"], form)
        except (ValueError, NotImplementedError):
            key = f"{acc['platform']}.{form}"
        # 同一 (content, account) 只登记一条草稿：MCP create_draft 被重复调用时
        # 不应堆积无限本地记录（这些 id 会被传给 preview/审批流程）。
        exist = conn.execute(
            "SELECT id FROM drafts WHERE content_id=? AND account_id=?",
            (content_id, aid)).fetchone()
        if exist:
            out.append({"draft_id": exist[0], "account_id": aid,
                        "adapter": key, "existing": True})
            continue
        did = db.new_id("draft")
        conn.execute(
            "INSERT INTO drafts (id, content_id, account_id, platform_form, rendered, status, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (did, content_id, aid, form, f"adapter={key}; title={c['title'][:60]}", "READY", db.now()),
        )
        out.append({"draft_id": did, "account_id": aid, "adapter": key})
    conn.commit()
    db.audit(conn, created_by, "create_drafts", content_id, {"accounts": account_ids})
    return out


def preview(conn, cfg, content_id: str, account_id: str) -> dict:
    """渲染预览：不启动浏览器，只做内容规范化 + 摘要。"""
    c = get_content(conn, content_id)
    acc = db.get_account(conn, account_id)
    if not c or not acc:
        return {"ok": False, "code": "NOT_FOUND", "message": "内容或账号不存在"}
    from ..adapters.base import Draft as PlatformDraft
    from ..adapters.content_norm import plain_summary
    from ..adapters.registry import get_adapter
    try:
        adapter = get_adapter(acc["platform"], default_form(acc["platform"]))
        d = adapter.prepare(PlatformDraft(
            title=c["title"], body=c["body_md"],
            media=json.loads(c["media_paths"] or "[]"),
            tags=json.loads(c["tags"] or "[]"), cover=c["cover_path"],
            extra=json.loads(c["metadata"] or "{}"),
        ))
    except NotImplementedError as e:
        return {"ok": False, "code": "ADAPTER_NOT_IMPLEMENTED", "message": str(e)}
    except Exception as e:
        from ..errors import classify
        return {"ok": False, "code": classify(e).value, "message": str(e)}
    return {"ok": True, "code": "OK", "content_id": content_id, "account_id": account_id,
            "title": d.title, "summary": plain_summary(d), "tags": d.tags,
            "cover": d.cover, "media_count": len(d.media), "body_chars": len(d.body),
            "platform_options": d.extra}


def cancel_task(conn, task_id: str) -> dict:
    """取消只作用于未越过提交边界的任务。已 SUBMITTED/VERIFYING 的副作用不可承诺撤销。"""
    t = db.get_task(conn, task_id)
    if not t:
        return {"ok": False, "code": "TASK_NOT_FOUND"}
    if t["status"] in ("SUCCESS", "FAILED", "CANCELLED"):
        return {"ok": False, "code": "TASK_TERMINAL", "message": f"已处于终态 {t['status']}"}
    if t["status"] in ("LEASED", "RUNNING", "VERIFYING") or t.get("lease_token"):
        # 取消无法中断一个正在执行的浏览器/上传会话；允许它会让任务显示 CANCELLED
        # 而副作用仍发生，且 worker 后续 release_lease 失败、状态无法收敛。
        return {"ok": False, "code": "TASK_IN_FLIGHT", "task_id": task_id,
                "message": "任务正被 worker 持有，取消不会中止已开始的会话；先 publisher pause，或等其收敛后再操作"}
    if t["status"] == "UNKNOWN" or t["effect_state"] in ("SUBMITTED", "VERIFIED", "UNKNOWN"):
        return {"ok": False, "code": "CANCEL_REQUESTED_VERIFYING",
                "message": "已越过提交边界，只能由回查/人工裁决收敛；用 publisher reconcile 补判",
                "task_id": task_id, "effect_state": t["effect_state"]}
    conn.execute("UPDATE publish_tasks SET status='CANCELLED', lease_token=NULL, lease_until=NULL, "
                 "updated_at=? WHERE id=?", (db.now(), task_id))
    conn.commit()
    # 取消只作用于未提交任务；让 effect 账本同步收敛到 CANCELLED，避免残留 PREPARED 意图
    db.conclude_effect(conn, t["idempotency_key"], "CANCELLED", {"reason": "cancel_task"})
    db.audit(conn, "gateway", "cancel_task", task_id)
    return {"ok": True, "code": "OK", "task_id": task_id, "status": "CANCELLED"}


def reconcile(conn, cfg, task_id: str, *, outcome: str, evidence_url: str | None = None,
              note: str = "", visibility: str = "SUBMITTED") -> dict:
    """人工裁决 UNKNOWN / VERIFYING 任务：只有拿到平台证据才允许收敛。

    outcome: success | failed | requeue
    requeue 仅在 effect 仍为 PREPARED（未提交）时允许，否则必须显式 failed。
    """
    t = db.get_task(conn, task_id)
    if not t:
        return {"ok": False, "code": "TASK_NOT_FOUND"}
    if t["status"] in ("SUCCESS", "FAILED", "CANCELLED"):
        return {"ok": False, "code": "TASK_TERMINAL", "message": t["status"]}
    if t["status"] in ("LEASED", "RUNNING", "VERIFYING") or t.get("lease_token"):
        return {"ok": False, "code": "TASK_IN_FLIGHT", "task_id": task_id,
                "message": "任务仍被 worker 持有，人工裁决会与其并发写；先 publisher pause 并等待租约收敛"}
    e = db.get_effect(conn, t["idempotency_key"])
    if outcome == "success":
        from . import verify as verify_mod
        vis = (visibility or "SUBMITTED").upper()
        if vis not in verify_mod.VISIBILITY_STATES:
            return {"ok": False, "code": "BAD_VISIBILITY",
                    "message": f"visibility 须为 {','.join(verify_mod.VISIBILITY_STATES)}"}
        if not evidence_url and not t.get("result_url"):
            return {"ok": False, "code": "EVIDENCE_REQUIRED",
                    "message": "判成功必须提供 --url（平台稿件/文章 URL），不接受仅凭截图"}
        url = evidence_url or t["result_url"]
        # 证据必须属于目标账号所在平台：别拿 B站稿件 URL 裁决知乎任务（防串号/误判）
        acc = db.get_account(conn, t["account_id"]) or {}
        if not verify_mod.url_matches_platform(url, acc.get("platform", "")):
            return {"ok": False, "code": "EVIDENCE_PLATFORM_MISMATCH",
                    "message": f"URL 不属于 {acc.get('platform')} 平台，拒绝裁决"}
        eff = db.get_effect(conn, t["idempotency_key"]) or {}
        try:
            prior_url = (json.loads(eff.get("evidence") or "{}")).get("url")
        except (ValueError, TypeError):
            prior_url = None
        if prior_url and evidence_url and prior_url != evidence_url:
            return {"ok": False, "code": "EVIDENCE_URL_MISMATCH",
                    "message": "与 effect 已记录的稿件 URL 不一致，拒绝用另一条稿件裁决本任务"}
        # 多强字段匹配器：把本次证据的命中情况写入账本，供对账与审计。
        # 默认后端不产出结构化候选列表，因此此处不据此阻塞人工裁决。
        content_row = get_content(conn, t["content_id"]) or {}
        m = verify_mod.match(
            {"resource_id": verify_mod.resource_id_from_url(url),
             "published_at": eff.get("submitted_at"), "state": vis},
            {"title": content_row.get("title", ""),
             "resource_id": verify_mod.resource_id_from_url(prior_url or ""),
             "window_seconds": int(cfg.g("verify", "match_window_seconds", 86400))},
            min_strong=2)
        conn.execute(
            "UPDATE publish_tasks SET status='SUCCESS', result_url=?, error_code=NULL, "
            "error_message=NULL, effect_state='VERIFIED', visibility=?, lease_token=NULL, "
            "lease_until=NULL, version=version+1, updated_at=? WHERE id=?",
            (url, vis, db.now(), task_id))
        conn.commit()
        db.set_effect_state(conn, t["idempotency_key"], "VERIFIED",
                            {"manual_url": url, "note": note[:300], "visibility": vis,
                             "strong_fields": m["strong_fields"],
                             "strong_field_match": m["matched"],
                             "min_strong": m["min_strong"],
                             # 默认后端不产出结构化稿件候选（标题/发布时间），
                             # 因此人工裁决通常只有 URL 证据，达不到多强字段阈值。
                             # 这是「人工裁决的证据级别」，不是裁决有效性判定。
                             "evidence_level": "url_only_manual" if not m["matched"] else "multi_field"})
    elif outcome == "failed":
        conn.execute(
            "UPDATE publish_tasks SET status='FAILED', error_code='MANUAL_RESOLVED', "
            "error_message=?, lease_token=NULL, lease_until=NULL, version=version+1, "
            "updated_at=? WHERE id=?", (note[:500] or "人工判定失败", db.now(), task_id))
        conn.commit()
        db.set_effect_state(conn, t["idempotency_key"], "FAILED", {"note": note[:300]})
    elif outcome == "requeue":
        if e and e["state"] in ("SUBMITTED", "VERIFIED", "UNKNOWN"):
            return {"ok": False, "code": "SUBMIT_BOUNDARY_CROSSED",
                    "message": "已触发提交，禁止重新排队（防重复发布）；请用 success/failed 裁决"}
        conn.execute(
            "UPDATE publish_tasks SET status='QUEUED', next_run_at=?, lease_token=NULL, "
            "lease_until=NULL, error_code=NULL, error_message=NULL, version=version+1, "
            "updated_at=? WHERE id=?", (db.now(), db.now(), task_id))
        conn.commit()
        db.set_effect_state(conn, t["idempotency_key"], "PREPARED", {"note": note[:300]})
    else:
        return {"ok": False, "code": "BAD_OUTCOME", "message": "outcome 必须是 success/failed/requeue"}
    db.audit(conn, "cli:reconcile", "reconcile", task_id,
             {"outcome": outcome, "url": evidence_url, "note": note[:200]})
    ev_final = db.get_effect(conn, t["idempotency_key"]) or {}
    try:
        ev_meta = json.loads(ev_final.get("evidence") or "{}")
    except (ValueError, TypeError):
        ev_meta = {}
    return {"ok": True, "code": "OK", "task_id": task_id, "outcome": outcome,
            "evidence_url": evidence_url,
            "visibility": db.get_task(conn, task_id).get("visibility"),
            "effect_state": ev_final.get("state"),
            "strong_field_match": ev_meta.get("strong_field_match"),
            "evidence_level": ev_meta.get("evidence_level"),
            "note": ("仅 URL 的人工裁决，未达多强字段阈值；"
                     "如需更强证据，核对平台稿件标题/发布时间后补充到审计"
                     if ev_meta.get("evidence_level") == "url_only_manual" else "")}


def get_evidence(conn, task_id: str) -> dict:
    t = db.get_task(conn, task_id)
    if not t:
        return {"ok": False, "code": "TASK_NOT_FOUND"}
    return {"ok": True, "task_id": task_id, "status": t["status"],
            "effect_state": t["effect_state"], "result_url": t["result_url"],
            "evidence": json.loads(t.get("evidence") or "{}"),
            "effect": db.get_effect(conn, t["idempotency_key"])}


def get_task(conn, task_id: str) -> dict | None:
    return db.get_task(conn, task_id)


def list_tasks(conn, status: str | None = None, limit: int = 20):
    return db.list_tasks(conn, status, limit)
