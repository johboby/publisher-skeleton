"""运维完善：一屏状态总览（status）+ 保留期清理（prune）。

两者都坚持「只读默认、危险动作显式」：status 不写任何行；
prune 默认 dry_run，只有 --apply 才真正删除，且绝不删除未收敛任务引用的证据。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import db
from ..adapters.bilibili_video import SELECTOR_FILE as BILI_SPEC
from ..adapters.spec_util import load_spec, spec_identity
from ..adapters.zhihu_article import SELECTOR_FILE as ZHIHU_SPEC
from ..config import validate_config

TERMINAL = ("SUCCESS", "FAILED", "CANCELLED")


def _tail_jsonl(path: Path, n: int = 5) -> list[dict]:
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-n:]
        return [json.loads(x) for x in lines if x.strip()]
    except (OSError, ValueError):
        return []


def build_status(cfg, conn, reg) -> dict:
    """只读聚合：账号、任务、审批、会话、核对项、备份、近期告警与下一步建议。"""
    accs = db.list_accounts(conn)
    by_acc = {}
    for a in accs:
        by_acc[a["status"]] = by_acc.get(a["status"], 0) + 1
    cooling = [
        {"account_id": a["id"], "seconds": db.cooldown_remaining(a),
         "reason": a.get("cooldown_reason")}
        for a in accs if db.cooldown_remaining(a) > 0
    ]
    tasks = conn.execute("SELECT status, count(*) c FROM publish_tasks GROUP BY status").fetchall()
    by_task = {r[0]: r[1] for r in tasks}
    unknown = [r[0] for r in conn.execute(
        "SELECT id FROM publish_tasks WHERE status='UNKNOWN' ORDER BY updated_at LIMIT 20")]
    in_flight = [r[0] for r in conn.execute(
        "SELECT id FROM publish_tasks WHERE status IN ('LEASED','RUNNING','VERIFYING') LIMIT 20")]
    pending_login = conn.execute(
        "SELECT count(*) FROM login_sessions WHERE state='WAITING_HUMAN' AND expires_at > ?",
        (db.now(),)).fetchone()[0]
    expired_login = conn.execute(
        "SELECT count(*) FROM login_sessions WHERE state='WAITING_HUMAN' AND expires_at <= ?",
        (db.now(),)).fetchone()[0]
    # approvals.exp 是 REAL（epoch 秒，见 approval.issue_token）；旧实现拿 db.now()
    # 的 ISO 字符串去比，SQLite 跨类型比较永远不成立，计数恒为 0。
    active_approvals = conn.execute(
        "SELECT count(*) FROM approvals WHERE consumed_at IS NULL AND revoked_at IS NULL AND exp > ?",
        (time.time(),)).fetchone()[0]
    unverified = []
    for f in (ZHIHU_SPEC, BILI_SPEC):
        ident = spec_identity(load_spec(f))
        if not ident["verified"]:
            unverified.append(f.name)
    baks = sorted(cfg.sub("backups").glob("publisher-*.db"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    notifies = [x for x in _tail_jsonl(cfg.sub("logs") / "notifications.jsonl", 20)
                if x.get("level") == "HIGH"][-5:]

    # 运行指标摘要（轻量，24h 窗口；status 仍是只读聚合）
    try:
        from . import observability as obs
        mq = obs.query(conn, hours=24)
        metrics_summary = {k: mq[k] for k in ("tasks_total", "results", "latency_ms", "backlog")}
        orphans_pending = len(obs.scan_orphans(conn))
    except Exception:
        metrics_summary, orphans_pending = {}, 0

    hints = []
    if orphans_pending:
        hints.append(f"{orphans_pending} 个超时未提交 effect 待巡检：publisher orphans --apply")
    mm = db.ledger_mismatches(conn)
    if mm:
        hints.append(f"账本存在 {len(mm)} 处不一致：publisher ledger 查看，publisher repair --apply 收敛可自动修复项")
    if unknown:
        hints.append(f"{len(unknown)} 个 UNKNOWN 任务待人工裁决："
                     f"publisher reconcile --task {unknown[0]} --outcome success --url <稿件URL>")
    if by_acc.get("NEED_LOGIN"):
        hints.append("存在 NEED_LOGIN 账号：publisher login --status，登录后再 publisher resume --account <id>")
    if by_acc.get("NEED_PROFILE_RECOVERY"):
        hints.append("profile 锁待人工清理：publisher profile-check，清理后 --clear 再 resume")
    if expired_login:
        hints.append(f"{expired_login} 个过期登录待办会话：publisher doctor 会自动收敛")
    if unverified:
        hints.append("选择器/CLI 参数未在本机核对：publisher adapter-test / publisher bili-doctor")
    if cfg.pause_marker.exists():
        hints.append("全局暂停中：publisher resume --all")
    if by_task.get("QUEUED") and not in_flight:
        hints.append("有 QUEUED 任务但未在途：确认 publisher worker 已常驻")
    if not hints:
        hints.append("无待办异常；保持 publisher worker 常驻，定期 publisher backup / restore-drill")

    return {
        "ok": True,
        "code": "OK",
        "data_dir": str(cfg.data_dir),
        "journal_mode": str(db.ACTIVE_JOURNAL_MODE),
        "paused": cfg.pause_marker.exists(),
        "config": validate_config(cfg),
        "accounts": {"total": len(accs), "by_status": by_acc, "cooling": cooling},
        "tasks": {"by_status": by_task, "unknown_ids": unknown, "in_flight": in_flight},
        "approvals_active": active_approvals,
        "login_sessions": {"waiting": pending_login, "expired_waiting": expired_login},
        "selectors_unverified": unverified,
        "backups": {"count": len(baks), "latest": str(baks[0]) if baks else None},
        "recent_high_notifications": notifies,
        "metrics_summary": metrics_summary, "orphans_pending": orphans_pending,
        "hints": hints,
    }


def _collect_evidence_paths(blob: str, out: set[str]) -> None:
    """递归收集 evidence JSON 里的截图/诊断文件路径（只认本地路径形态）。"""
    try:
        ev = json.loads(blob or "{}")
    except (ValueError, TypeError):
        return
    def walk(v):
        if isinstance(v, str):
            if v.endswith(".png") or v.endswith(".dom.json"):
                out.add(str(Path(v).resolve()))
        elif isinstance(v, dict):
            for x in v.values(): walk(x)
        elif isinstance(v, list):
            for x in v: walk(x)
    walk(ev)


def _protected_paths(conn) -> set[str]:
    """未收敛任务 + effects 账本引用的证据文件：prune 绝不删除这些。"""
    out: set[str] = set()
    # 双层账本都要看：崩溃/人工裁决后任务可能已收敛，但 effects.evidence 里
    # 仍存着 manual_url、screenshot、diagnose 摘要，删掉就无法复盘/裁决。
    for r in conn.execute("SELECT evidence FROM effects WHERE state NOT IN ('VERIFIED','FAILED')"):
        _collect_evidence_paths(r["evidence"], out)
    rows = conn.execute(
        "SELECT id, evidence FROM publish_tasks WHERE status NOT IN ('SUCCESS','FAILED','CANCELLED')"
    ).fetchall()
    for r in rows:
        _collect_evidence_paths(r["evidence"], out)
        for a in conn.execute(
            "SELECT screenshot FROM task_attempts WHERE task_id=? AND screenshot IS NOT NULL",
            (r["id"],)).fetchall():
            if a[0]:
                out.add(str(Path(a[0]).resolve()))
    return out


def repair_ledger(cfg, conn, *, apply: bool = False) -> dict:
    """修复「终态任务 + 未收敛 PREPARED effect」这类历史账本残留。

    只做本地账本状态收敛，**绝不触发任何平台动作、绝不改动已提交的 effect**：
      - 可自动收敛：FAILED/CANCELLED 且 effect=PREPARED → effect 同步到终态
      - 只报告不自动改：终态 + SUBMITTED/VERIFIED（外部副作用可能真实发生）、
        缺 effect、孤儿 effect、未知态 + PREPARED（需 reconcile 人工裁决）
    """
    from .. import db
    rows = conn.execute(
        """SELECT t.id, t.status, t.idempotency_key, e.state AS e_state
           FROM publish_tasks t
           LEFT JOIN effects e ON e.idempotency_key = t.idempotency_key""").fetchall()
    fixable, blocked = [], []
    for r in rows:
        st, es = r["status"], r["e_state"]
        item = {"task_id": r["id"], "status": st, "effect_state": es,
                "idempotency_key": r["idempotency_key"]}
        if st in ("FAILED", "CANCELLED") and es == "PREPARED":
            fixable.append({**item, "action": f"effect PREPARED → {st}"})
        elif st in ("FAILED", "CANCELLED") and es in ("SUBMITTED", "VERIFIED"):
            blocked.append({**item, "reason": "外部副作用可能已发生，需人工 reconcile 裁决，不自动改写"})
        elif es is None:
            blocked.append({**item, "reason": "缺少 effect 记录，不凭空补造意图"})
        elif st in ("VERIFYING", "UNKNOWN") and es == "PREPARED":
            blocked.append({**item, "reason": "未知态，用 publisher reconcile 人工裁决"})
        elif st == "SUCCESS" and es != "VERIFIED":
            blocked.append({**item, "reason": "SUCCESS 但 effect 未验证，需人工核对"})
    orphan = conn.execute(
        """SELECT e.idempotency_key FROM effects e
           LEFT JOIN publish_tasks t ON t.idempotency_key = e.idempotency_key
           WHERE t.id IS NULL""").fetchall()
    for r in orphan:
        blocked.append({"task_id": None, "idempotency_key": r["idempotency_key"],
                        "reason": "孤儿 effect 意图，不自动删除"})
    out = {"ok": True, "code": "OK", "apply": apply, "dry_run": not apply,
           "fixable": fixable, "blocked": blocked,
           "fixed": [], "note": "只收敛本地账本状态，不产生任何平台动作"}
    if apply and fixable:
        for f in fixable:
            if db.conclude_effect(conn, f["idempotency_key"], f["status"],
                                  {"reason": "repair_ledger"}):
                out["fixed"].append(f["task_id"])
                db.audit(conn, "cli:repair", "repair_ledger", f["task_id"],
                         {"status": f["status"]})
    out["remaining_mismatches"] = len(db.ledger_mismatches(conn)) if apply else None
    return out


def prune(cfg, conn, *, apply: bool = False, retention_days: int | None = None,
          backup_keep: int = 5) -> dict:
    """按保留期清理截图/尝试记录/旧备份；默认 dry_run，只列出将删除的内容。

    config.yaml 的 gateway.screenshot_retention_days 此前只有配置没有实现，
    本函数把它落地为真正可执行的运维动作。
    """
    # 不能用 `retention_days or 默认值`：显式传 0 会被吞掉，静默按默认天数执行
    days = int(retention_days if retention_days is not None
               else cfg.g("gateway", "screenshot_retention_days", 7))
    if days <= 0:
        return {"ok": False, "code": "BAD_RETENTION", "message": "retention_days 须为正数"}
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_ts = cutoff.timestamp()
    protected = _protected_paths(conn)

    shot_dir = cfg.sub("screenshots")
    shot_candidates, shot_kept = [], 0
    if shot_dir.exists():
        for p in sorted(shot_dir.iterdir()):
            if not p.is_file() or p.suffix not in (".png", ".json"):
                continue
            if p.stat().st_mtime > cutoff_ts:
                continue
            if str(p.resolve()) in protected:
                shot_kept += 1
                continue
            shot_candidates.append(p)

    attempt_rows = conn.execute(
        """SELECT a.rowid FROM task_attempts a
           JOIN publish_tasks t ON t.id = a.task_id
           WHERE a.ended_at < ? AND t.status IN ('SUCCESS','FAILED','CANCELLED')""",
        (cutoff.isoformat(),)).fetchall()
    attempt_ids = [r[0] for r in attempt_rows]

    baks = sorted(cfg.sub("backups").glob("publisher-*.db"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    bak_candidates = baks[max(0, int(backup_keep)):]

    report = {
        "ok": True, "code": "OK", "apply": apply, "dry_run": not apply,
        "retention_days": days, "cutoff": cutoff.isoformat(),
        "protected_references": len(protected), "screenshots_protected": shot_kept,
        "screenshots_to_delete": [str(p) for p in shot_candidates],
        "attempts_to_delete": len(attempt_ids),
        "backups_kept": min(len(baks), int(backup_keep)),
        "backups_to_delete": [str(p) for p in bak_candidates],
        "note": "未收敛任务引用的证据一律保留；审计日志不在此命令清理范围内",
    }
    if not apply:
        return report

    deleted = []
    for p in shot_candidates + bak_candidates:
        try:
            p.unlink()
            deleted.append(str(p))
        except OSError as e:
            report.setdefault("errors", []).append(f"{p}: {e}")
    if attempt_ids:
        conn.executemany("DELETE FROM task_attempts WHERE rowid=?", [(i,) for i in attempt_ids])
        conn.commit()
    report["deleted"] = deleted
    report["deleted_count"] = len(deleted)
    db.audit(conn, "cli:prune", "prune", detail={
        "days": days, "screenshots": len(shot_candidates),
        "attempts": len(attempt_ids), "backups": len(bak_candidates)})
    return report
