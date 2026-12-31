"""publisher CLI：M0 初始化/自检 + M1 账号与登录态 + 最小审批/入队联调。"""
from __future__ import annotations

import argparse
import json
import sys

from . import db
from .account import Registry
from .account.health import action_for, check_account, mark_need_login, probe_idle
from .account.login_cli import login_status, run_login
from .account.session import SessionManager
from .adapters.registry import configure as configure_adapters
from .approval import issue_token
from .config import ensure_dirs, load_config, validate_config
from .gateway import queue
from .gateway.worker import Worker
from .logging_conf import setup_logging
from .models import AccountStatus


def _ctx():
    cfg = load_config()
    conn = db.connect(cfg)
    configure_adapters(cfg, mode=cfg.g("publish", "mode", "draft"))
    return cfg, conn, Registry(cfg, conn)


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_init(cfg, conn, reg, args) -> int:
    made = ensure_dirs(cfg)
    db.init_db(conn)
    from .account.credentials import CredentialStore
    creds = CredentialStore(cfg)
    r = reg.sync_from_yaml()
    _out({
        "ok": True, "code": "OK", "data_dir": str(cfg.data_dir),
        "dirs": [str(p) for p in made], "tables": sorted(db.tables(conn)),
        "master_key_source": creds.source, "accounts_synced": r,
        "next": "publisher doctor && publisher login --status",
    })
    return 0


def cmd_doctor(cfg, conn, reg, args) -> int:
    checks = []

    def add(name, ok, note="", level="ERROR"):
        checks.append({"check": name, "ok": ok, "level": "OK" if ok else level, "note": note})

    add("data_dir", cfg.data_dir.exists(), str(cfg.data_dir))
    cv = validate_config(cfg)
    add("config_valid", cv["ok"],
        "; ".join(cv["errors"]) if cv["errors"] else
        f"配置合法" + (f"；注意: {'; '.join(cv['warnings'])}" if cv["warnings"] else ""))
    missing = sorted(db.EXPECTED_TABLES - db.tables(conn))
    add("sqlite_tables", not missing,
        f"缺少: {','.join(missing)}" if missing else f"{len(db.tables(conn))}/{len(db.EXPECTED_TABLES)}")
    jm = str(db.ACTIVE_JOURNAL_MODE).lower()
    add("journal_mode", jm == "wal", f"模式={jm}" + ("（已降级，崩溃恢复能力变弱）" if jm != "wal" else ""), "WARN")
    try:
        # 真正提交一次再清理：仅测写锁 / 事务内 DDL 不足以发现 virtiofs 上
        # journal 文件创建失败（那类挂载上 executescript 会报 disk I/O error）。
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS _doctor_probe (x TEXT)")
        conn.execute("DROP TABLE IF EXISTS _doctor_probe")
        conn.commit()
        add("db_writable", True, "可完成一次真实提交并清理探针表")
    except Exception as e:
        add("db_writable", False,
            f"{str(e)[:120]}；.data 须在本机文件系统，勿放 NFS/SMB/virtiofs 等网络或虚拟挂载")
    if missing:
        # 后续检查依赖 accounts / publish_tasks 表，缺表时不继续，避免抛裸 OperationalError
        add("doctor_scope", False, "表未建齐，跳过账号/锁/凭据检查")
        bad = [c for c in checks if not c["ok"] and c["level"] == "ERROR"]
        _out({"ok": False, "checks": checks,
              "hint": "先执行 publisher init；若 db_writable 失败，检查 .data 所在文件系统"})
        return 1
    from .account.credentials import CredentialStore
    creds = CredentialStore(cfg)
    add("master_key", True, f"来源={creds.source}")
    accs = reg.list()
    add("accounts_registered", len(accs) > 0, f"{len(accs)} 个账号")
    logged = [a["id"] for a in accs if creds.has(a["id"])]
    add("credentials_present", len(logged) > 0, f"{len(logged)}/{len(accs)} 已登录" if accs else "", "WARN")
    sm = SessionManager(cfg, conn, reg)
    locks = sm.orphan_locks()
    add("orphan_locks", len(locks) == 0, ",".join(locks), "WARN")
    from .account.profile_check import inspect as profile_inspect
    pr = profile_inspect(cfg, conn, reg, degrade=False)
    lock_bad = [x["account_id"] + ":" + x["verdict"] for x in pr["accounts"]
                if x["verdict"] not in ("OK", "ACTIVE")]
    add("profile_locks", not lock_bad,
        ",".join(lock_bad) if lock_bad else "无残留/无孤儿持有者", "WARN")
    add("backups", True, "定期执行 publisher backup（SQLite backup API 一致性快照）", "OK")
    add("paused", not cfg.pause_marker.exists(),
        "全局暂停中：publisher resume --all" if cfg.pause_marker.exists() else "未暂停", "WARN")
    db.expire_login_sessions(conn)
    waiting = conn.execute(
        "SELECT count(*) FROM login_sessions WHERE state='WAITING_HUMAN'").fetchone()[0]
    add("login_sessions", waiting == 0,
        f"{waiting} 个待人工登录会话" if waiting else "无堆积待办会话", "WARN")
    from .adapters.spec_util import load_spec, spec_identity
    from .adapters.zhihu_article import SELECTOR_FILE as ZHIHU_SPEC
    from .adapters.bilibili_video import SELECTOR_FILE as BILI_SPEC
    unverified = []
    for f in (ZHIHU_SPEC, BILI_SPEC):
        ident = spec_identity(load_spec(f))
        if not ident["verified"]:
            unverified.append(f"{f.name}({ident['platform']}.{ident['form']})")
    add("selectors_verified", not unverified,
        "未在本机核对: " + ", ".join(unverified) +
        "；先跑 adapter-test / bili-doctor，核对后填 last_verified 并置 verified: true"
        if unverified else "两份配置均已人工核对", "WARN")
    try:
        import playwright  # noqa: F401
        add("playwright", True, "已安装（浏览器二进制：playwright install chromium）")
    except ImportError:
        add("playwright", False, "uv sync 后安装", "WARN")
    try:
        import fastmcp  # noqa: F401
        add("fastmcp", True, "MCP Server 可启动")
    except ImportError:
        add("fastmcp", False, "uv sync 后安装；仅影响 mcp_server.py", "WARN")
    bad = [c for c in checks if not c["ok"] and c["level"] == "ERROR"]
    _out({"ok": len(bad) == 0, "checks": checks, "hint": "publisher login --status"})
    return 1 if bad else 0


def cmd_account(cfg, conn, reg, args) -> int:
    _out({"ok": True, **reg.sync_from_yaml()})
    return 0


def cmd_login(cfg, conn, reg, args) -> int:
    if args.status:
        _out({"ok": True, "accounts": login_status(cfg, conn, reg)})
        return 0
    if not args.account:
        print("需要 --account <id> 或 --status", file=sys.stderr)
        return 2
    setup_logging(cfg)
    acc = reg.get(args.account)
    if acc and acc["platform"] == "bilibili":
        return cmd_bili_login(cfg, conn, reg, args)
    r = run_login(cfg, conn, reg, args.account, timeout=args.timeout)
    _out(r)
    return 0 if r["ok"] else 1


def _resume_one(cfg, conn, reg, account_id: str) -> dict:
    """人工登录恢复：健康确认 → 账号 OK → 复用原业务幂等键重新入队挂起任务。"""
    acc = reg.get(account_id)
    if acc and acc["status"] == AccountStatus.NEED_PROFILE_RECOVERY.value:
        return {"account_id": account_id, "probe": {"ok": False, "status": "NEED_PROFILE_RECOVERY"},
                "requeued": [], "need_login": True,
                "action": action_for("NEED_PROFILE_RECOVERY", account_id)}
    r = check_account(cfg, conn, reg, account_id, deep=True)
    if not r.get("ok") or r.get("need_login"):
        return {"account_id": account_id, "probe": r, "requeued": []}
    requeued = db.requeue_account_tasks(conn, account_id)
    db.audit(conn, "cli:resume", "resume_account", account_id, {"requeued": requeued})
    return {"account_id": account_id, "probe": r, "requeued": requeued,
            "note": "复用原业务幂等键，不新建任务、不复用旧租约；已提交任务转 UNKNOWN 待 reconcile"}


def cmd_resume(cfg, conn, reg, args) -> int:
    if args.all:
        if cfg.pause_marker.exists():
            cfg.pause_marker.unlink()
        out = []
        for a in reg.list():
            if a["status"] in (AccountStatus.PAUSED.value, AccountStatus.NEED_LOGIN.value,
                               AccountStatus.UNKNOWN.value):
                out.append(_resume_one(cfg, conn, reg, a["id"]))
        _out({"ok": True, "message": "已解除全局暂停并恢复账号", "accounts": out})
        return 0
    if not args.account:
        print("需要 --account <id> 或 --all", file=sys.stderr)
        return 2
    _out({"ok": True, **_resume_one(cfg, conn, reg, args.account)})
    return 0


def cmd_pause(cfg, conn, reg, args) -> int:
    cfg.pause_marker.write_text("paused", encoding="utf-8")
    db.audit(conn, "cli:pause", "pause_all", detail={"reason": "manual"})
    _out({"ok": True, "message": "已全局暂停（worker 上线后会立即停止对外动作）"})
    return 0


def cmd_credential(cfg, conn, reg, args) -> int:
    if not args.account or not args.set_proxy:
        print("用法：publisher credential --account <id> --set-proxy <url>", file=sys.stderr)
        return 2
    sm = SessionManager(cfg, conn, reg)
    enc = sm.creds.encrypt(args.set_proxy)
    reg.set_proxy(args.account, enc)
    db.audit(conn, "cli:credential", "set_proxy", args.account)
    _out({"ok": True, "account_id": args.account, "proxy": "已加密保存（不回显）"})
    return 0


def cmd_content(cfg, conn, reg, args) -> int:
    body = args.body or ""
    if args.file:
        body = open(args.file, encoding="utf-8").read()
    c = queue.create_content(conn, args.title, body, tags=args.tags,
                             media=args.media, cover=args.cover,
                             metadata=json.loads(args.meta) if args.meta else None,
                             nonce=args.nonce or "")
    _out({"ok": True, "content_id": c["id"], "content_hash": c["content_hash"]})
    return 0


def cmd_approve(cfg, conn, reg, args) -> int:
    from .gateway.approval_view import build_challenge, prior_challenge, render
    c = queue.get_content(conn, args.content)
    if not c:
        _out({"ok": False, "code": "CONTENT_NOT_FOUND"})
        return 1
    ids = [x.strip() for x in args.accounts.split(",") if x.strip()] if args.accounts else [
        a["id"] for a in reg.list() if a["status"] == "OK"
    ]
    mode = cfg.g("publish", "mode", "draft")
    prior = prior_challenge(conn, c["content_hash"])
    ch = build_challenge(conn, cfg, c, ids, mode, prior=prior)
    if args.show:
        print(render(ch))
        return 0
    # 有差异/警告时把确认清单打到 stderr（stdout 保持纯 JSON，便于 jq）
    if ch["diff"] or ch["warnings"]:
        print(render(ch), file=sys.stderr)
    token = issue_token(cfg, c["content_hash"], ids, conn=conn,
                        publish_mode=mode, challenge=ch)
    db.audit(conn, "cli:approve", "issue_token", c["id"],
             {"accounts": ids, "mode": mode, "policy_digest": ch["policy_digest"],
              "diff_fields": sorted(ch["diff"])})
    _out({"ok": True, "confirm_token": token, "content_hash": c["content_hash"],
          "account_ids": ids, "mode": mode,
          "challenge": {"policy_digest": ch["policy_digest"],
                        "normalized": ch["normalized"], "accounts": ch["accounts"],
                        "expected_effects": ch["expected_effects"],
                        "diff": ch["diff"], "warnings": ch["warnings"]},
          "note": "短时有效、单次消费；绑定内容哈希、账号列表、发布模式与账号策略，请勿外传"})
    return 0


def cmd_publish(cfg, conn, reg, args) -> int:
    ids = [x.strip() for x in args.accounts.split(",") if x.strip()]
    r = queue.enqueue(conn, cfg, args.content, ids, args.token, schedule_at=args.schedule)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_tasks(cfg, conn, reg, args) -> int:
    _out({"ok": True, "tasks": queue.list_tasks(conn, args.status, args.limit)})
    return 0


def cmd_probe(cfg, conn, reg, args) -> int:
    setup_logging(cfg)
    _out({"ok": True, **probe_idle(cfg, conn, reg, force=args.force)})
    return 0


def cmd_gate_test(cfg, conn, reg, args) -> int:
    """两账号 Gate Test：A → B → A，核对 profile 隔离与残留状态（不发布）。"""
    setup_logging(cfg)
    sm = SessionManager(cfg, conn, reg)
    a, b = reg.get(args.a), reg.get(args.b)
    if not a or not b:
        _out({"ok": False, "code": "ACCOUNT_NOT_FOUND", "a": args.a, "b": args.b})
        return 1
    if a["profile_dir"] == b["profile_dir"]:
        _out({"ok": False, "code": "PROFILE_COLLISION", "message": "两账号共用同一 profile 目录"})
        return 1
    if a["platform"] == "bilibili" or b["platform"] == "bilibili":
        ad = _bili_adapter(cfg)
        _out({"ok": False, "code": "NOT_APPLICABLE",
              "message": "B站账号的登录态由 biliup cookie 文件隔离，不走 Playwright profile Gate Test",
              "cookie_files": {x: str(ad.cookie_file(x)) for x in (args.a, args.b)},
              "hint": "publisher bili-doctor 核对每账号独占 cookie 文件"})
        return 1
    report = []
    try:
        for acid in (args.a, args.b, args.a):
            with sm.acquire(acid, headless=True, check_identity=False) as ctx:
                cookies = {c["name"] for c in ctx.cookies()}
                report.append({"account_id": acid, "profile": str(sm.profile_dir(reg.get(acid))),
                               "cookie_names": sorted(cookies)[:20], "cookie_count": len(cookies),
                               "url": ctx.pages[0].url if ctx.pages else ""})
    except Exception as e:
        _out({"ok": False, "code": "GATE_TEST_ERROR", "message": str(e),
              "hint": "需先完成两账号登录并安装 chromium", "report": report})
        return 1
    _out({"ok": True, "code": "OK", "report": report,
          "note": "人工核对三行 cookie_names 无交叉；通过后才允许接入第 3 个账号"})
    return 0


def cmd_mark_login(cfg, conn, reg, args) -> int:
    mark_need_login(cfg, conn, reg, args.account, reason=args.reason or "manual")
    _out({"ok": True, "status": "NEED_LOGIN", "action": action_for("NEED_LOGIN", args.account)})
    return 0


def cmd_worker(cfg, conn, reg, args) -> int:
    if args.live:
        # 发布模式由审批令牌绑定并写入 publish_tasks.publish_mode，worker 不得覆盖；
        # 否则 draft 审批 + --live 就能未经公开审批直接点「发布」。
        _out({"ok": False, "code": "MODE_OVERRIDE_FORBIDDEN",
              "message": "不允许用 --live 覆盖发布模式；请改 config.yaml 的 publish.mode 后重新 publisher approve 签发令牌"})
        return 2
    setup_logging(cfg)
    w = Worker(cfg, conn, reg)
    if args.once:
        _out({"ok": True, "mode": w.mode, **w.tick()})
        return 0
    print(f"worker 常驻启动（mode={w.mode}, interval={cfg.g('gateway','tick_seconds',2)}s），Ctrl+C 停止", file=sys.stderr)
    try:
        w.run(once=False)
    except KeyboardInterrupt:
        print("\nworker 已停止", file=sys.stderr)
    return 0


def cmd_adapter_test(cfg, conn, reg, args) -> int:
    """M2 契约联调：真实浏览器里填表 + 截图，不点任何提交按钮。"""
    setup_logging(cfg)
    from .adapters.base import Draft
    from .adapters.registry import get_adapter
    from .adapters.content_norm import plain_summary
    from .gateway.queue import default_form
    acc = reg.get(args.account)
    body = args.body or (open(args.file, encoding="utf-8").read() if args.file and not args.media else "")
    try:
        platform = acc["platform"] if acc else "zhihu"
        a = get_adapter(platform, default_form(platform))
        extra = json.loads(args.meta) if args.meta else {}
        d = a.prepare(Draft(title=args.title, body=body, tags=args.tags or [],
                            media=args.media or [], extra=extra))
    except Exception as e:
        from .errors import classify
        _out({"ok": False, "code": classify(e).value, "message": str(e)})
        return 1
    if args.render_only:
        _out({"ok": True, "code": "OK", "title": d.title, "body": d.body,
              "summary": plain_summary(d), "tags": d.tags, "platform_options": d.extra})
        return 0
    sm = SessionManager(cfg, conn, reg)
    try:
        if getattr(a, "needs_browser", True):
            session = sm.acquire(args.account, headless=not args.headed, check_identity=False)
        else:
            from contextlib import nullcontext
            session = nullcontext(None)
            if hasattr(a, "bind_account"):
                a.bind_account(args.account)
        with session as ctx:
            r = a.publish(ctx, d, dry_run=True)  # 不执行任何外部动作
        _out({"ok": True, "code": "OK", "title": d.title, "summary": plain_summary(d),
              "screenshot": r.screenshot, "raw": r.raw,
              "next": f"人工核对截图与字段后执行: publisher verify-check --key "
                      f"{platform}.{default_form(platform)} --confirm",
              "note": "dry_run：未点提交按钮、未执行外部命令，无对外动作；"
                      "核对结果需人工签发记录才会被 worker 放行"})
    except Exception as e:
        from .errors import classify
        _out({"ok": False, "code": classify(e).value, "message": str(e),
              "detail": getattr(e, "detail", {})})
        return 1
    return 0


def cmd_cancel(cfg, conn, reg, args) -> int:
    r = queue.cancel_task(conn, args.task)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_preview(cfg, conn, reg, args) -> int:
    _out(queue.preview(conn, cfg, args.content, args.account))
    return 0


def _bili_adapter(cfg):
    from .adapters.registry import get_adapter
    from .gateway.queue import default_form
    return get_adapter("bilibili", default_form("bilibili"))


def cmd_bili_login(cfg, conn, reg, args) -> int:
    """B站人工登录：调 biliup login，凭据由 biliup 写入账号独占 cookie 文件。"""
    a = _bili_adapter(cfg)
    if args.account:
        acc = reg.get(args.account)
        if not acc or acc["platform"] != "bilibili":
            _out({"ok": False, "code": "NOT_BILI_ACCOUNT", "message": args.account})
            return 1
        ids = [args.account]
    else:
        ids = [x["id"] for x in reg.list("bilibili") if not a.cookie_file(x["id"]).exists()]
    out = []
    for aid in ids:
        f = a.cookie_file(aid)
        try:
            ok = a.backend.login(f)
        except Exception as e:
            ok, err = False, str(e)
        else:
            err = ""
        if ok:
            reg.set_status(aid, "OK")
            db.audit(conn, "cli:bili-login", "login_completed", aid, {"cookie_file": str(f)})
        out.append({"account_id": aid, "ok": ok, "cookie_file": str(f), "error": err})
    _out({"ok": all(x["ok"] for x in out), "accounts": out,
          "note": "凭据内容由 biliup 保存，本网关只登记文件路径；完成后 publisher login --status"})
    return 0 if all(x["ok"] for x in out) else 1


def cmd_bili_renew(cfg, conn, reg, args) -> int:
    a = _bili_adapter(cfg)
    ids = [args.account] if args.account else [x["id"] for x in reg.list("bilibili")]
    out = []
    for aid in ids:
        f = a.cookie_file(aid)
        try:
            ok = a.backend.renew(f)
            if ok:
                reg.touch_check(aid)
        except Exception as e:
            ok, err = False, str(e)
        else:
            err = ""
        db.audit(conn, "cli:bili-renew", "renew", aid, {"ok": ok})
        out.append({"account_id": aid, "ok": ok, "error": err})
    _out({"ok": all(x["ok"] for x in out), "accounts": out,
          "note": "refresh_token 续期由 biliup renew 完成，避免自研签名链路"})
    return 0 if all(x["ok"] for x in out) else 1


def cmd_bili_doctor(cfg, conn, reg, args) -> int:
    a = _bili_adapter(cfg)
    b = a.backend
    checks = [
        {"check": "backend", "ok": True, "note": f"{b.name}"},
        {"check": "binary", "ok": bool(getattr(b, "available", lambda: True)()),
         "note": getattr(b, "binary", "mock")},
        {"check": "selectors_yaml", "ok": bool(a.spec.get("content_rules")), "note": str(a.spec["content_rules"]["tid_default"])},
    ]
    if hasattr(b, "probe_capabilities"):
        cap = b.probe_capabilities()
        checks.append({"check": "capabilities", "ok": True,
                       "note": f"probed={cap.get('probed')} supports_only_self={cap.get('supports_only_self')} "
                               f"version={cap.get('version')}"})
    if b.name != "mock":
        for x in reg.list("bilibili"):
            f = a.cookie_file(x["id"])
            checks.append({"check": f"cookie:{x['id']}", "ok": f.exists(), "note": str(f)})
    else:
        checks.append({"check": "cookie_files", "ok": True, "note": "mock 后端跳过"})
    _out({"ok": all(c["ok"] for c in checks), "checks": checks,
          "hint": "publisher bili-login --account <id> && publisher bili-renew",
          "next": "全部检查通过后由人工执行: publisher verify-check --key bilibili.video --confirm"})
    return 0


def cmd_reconcile(cfg, conn, reg, args) -> int:
    from .gateway import queue
    r = queue.reconcile(conn, cfg, args.task, outcome=args.outcome,
                        evidence_url=args.url, note=args.note or "",
                        visibility=args.visibility)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_reaper(cfg, conn, reg, args) -> int:
    out = db.reap_expired_leases(conn)
    _out({"ok": True, "reaped": out, "count": len(out),
          "note": "VERIFYING/已提交任务只进 UNKNOWN，绝不自动重跑"})
    return 0


def cmd_revoke(cfg, conn, reg, args) -> int:
    from .approval import revoke_token
    r = revoke_token(cfg, token=args.token, conn=conn,
                     content_hash=args.content, all_tokens=args.all)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_evidence(cfg, conn, reg, args) -> int:
    from .gateway import queue
    _out(queue.get_evidence(conn, args.task))
    return 0


def cmd_ledger(cfg, conn, reg, args) -> int:
    """双层账本快照：任务状态与 effect 状态对照，用于人工对账。"""
    from .approval import list_approvals
    tasks = db.list_tasks(conn, args.status, args.limit)
    effs = db.list_effects(conn, args.effect_state, args.limit)
    # 对账必须覆盖全表；旧实现只遍历展示用的最近 limit 条，历史矛盾会被静默漏掉
    mismatches = db.ledger_mismatches(conn)
    total = conn.execute("SELECT count(*) FROM publish_tasks").fetchone()[0]
    _out({"ok": True, "tasks": len(tasks), "total_tasks": total,
          "checked_tasks": total, "effects": effs, "mismatches": mismatches,
          "mismatch_count": len(mismatches),
          "hint": ("存在账本不一致：publisher repair 预览，publisher repair --apply 收敛可自动修复项；"
                   "其余按 blocked.reason 人工处理" if mismatches else "账本一致"),
          "approvals": list_approvals(cfg, conn, args.limit)})
    return 0


def cmd_profile_check(cfg, conn, reg, args) -> int:
    from .account.profile_check import clear_recovery, inspect
    if args.clear:
        if not args.account:
            print("--clear 需要 --account", file=sys.stderr)
            return 2
        _out({"ok": True, **clear_recovery(cfg, conn, reg, args.account)})
        return 0
    r = inspect(cfg, conn, reg, degrade=not args.report_only)
    if args.account:
        r["accounts"] = [x for x in r["accounts"] if x["account_id"] == args.account]
        r["degraded"] = [x for x in r["degraded"] if x == args.account]
    _out(r)
    return 0


def cmd_backup(cfg, conn, reg, args) -> int:
    r = db.backup_db(cfg, conn, target=args.path)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_export_audit(cfg, conn, reg, args) -> int:
    dest = args.path or (cfg.sub("backups") / "audit-export.jsonl")
    r = db.export_audit(conn, dest, limit=args.limit)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_cooldown(cfg, conn, reg, args) -> int:
    if args.clear:
        if not args.account:
            print("--clear 需要 --account", file=sys.stderr)
            return 2
        _out(db.clear_cooldown(conn, args.account))
        return 0
    accs = [a for a in db.list_accounts(conn)
            if not args.account or a["id"] == args.account]
    _out({"ok": True, "accounts": [
        {"account_id": a["id"], "status": a["status"], "risk_score": a.get("risk_score", 0),
         "cooldown_reason": a.get("cooldown_reason"),
         "cooldown_remaining_seconds": db.cooldown_remaining(a),
         "cooldown_until": a.get("cooldown_until")} for a in accs]})
    return 0


def cmd_restore_drill(cfg, conn, reg, args) -> int:
    path = args.path
    if not path:
        baks = sorted(cfg.sub("backups").glob("publisher-*.db"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        if not baks:
            _out({"ok": False, "code": "BACKUP_NOT_FOUND",
                  "message": "先执行 publisher backup"})
            return 1
        path = baks[0]
    r = db.restore_drill(cfg, path, keep=args.keep)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_policy(cfg, conn, reg, args) -> int:
    from .gateway.policy import effective
    rows = [a for a in db.list_accounts(conn)
            if not args.account or a["id"] == args.account]
    _out({"ok": True, "accounts": [
        {"account_id": a["id"], "display_name": a["display_name"],
         "platform": a["platform"], "policy": effective(a)} for a in rows]})
    return 0


def cmd_visibility(cfg, conn, reg, args) -> int:
    t = db.get_task(conn, args.task)
    if not t:
        _out({"ok": False, "code": "TASK_NOT_FOUND"})
        return 1
    if args.set:
        from .gateway.verify import VISIBILITY_STATES
        v = args.set.upper()
        if v not in VISIBILITY_STATES:
            _out({"ok": False, "code": "BAD_VISIBILITY",
                  "message": f"可选 {','.join(VISIBILITY_STATES)}"})
            return 1
        db.set_visibility(conn, args.task, v, {"manual_override": True,
                                               "note": (args.note or "")[:200]})
        t = db.get_task(conn, args.task)
    _out({"ok": True, "task_id": args.task, "status": t["status"],
          "visibility": t.get("visibility"),
          "is_public": (t.get("visibility") or "").upper() == "PUBLIC",
          "evidence": json.loads(t.get("evidence") or "{}"),
          "note": "点击成功/审核中/仅自己可见/已公开分开表达；不把 SUBMITTED 写成 PUBLIC"})
    return 0


def cmd_status(cfg, conn, reg, args) -> int:
    from .gateway.maintenance import build_status
    _out(build_status(cfg, conn, reg))
    return 0


def cmd_prune(cfg, conn, reg, args) -> int:
    from .gateway.maintenance import prune
    r = prune(cfg, conn, apply=args.apply, retention_days=args.days,
              backup_keep=args.keep)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_adapter_register(cfg, conn, reg, args) -> int:
    from .adapters.plugins import register_adapter
    r = register_adapter(cfg, args.key, apply=args.apply,
                         unregister=args.unregister)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_verify_status(cfg, conn, reg, args) -> int:
    from .gateway.verification import overview, status
    if args.key:
        r = status(cfg, args.key)
        _out({"ok": True, "code": "OK", "status": r})
    else:
        _out(overview(cfg))
    return 0


def cmd_verify_check(cfg, conn, reg, args) -> int:
    """人工签发本机核对记录；--confirm 才落盘，MCP 不暴露此能力。"""
    from .gateway.verification import confirm, revoke
    key = args.key or args.item
    if args.revoke:
        r = revoke(cfg, key)
        _out(r)
        return 0 if r.get("ok") else 1
    r = confirm(cfg, key, item=args.item if not args.key else "selector",
                note=args.note or "", apply=args.confirm)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_diagnose(cfg, conn, reg, args) -> int:
    from .gateway.diagnostics import build_diagnostic
    r = build_diagnostic(cfg, conn, reg, apply=args.apply,
                         audit_limit=args.audit_limit)
    _out(r)
    return 0


def cmd_selftest(cfg, conn, reg, args) -> int:
    from .gateway.selftest import run_selftest
    r = run_selftest(cfg, conn, reg)
    _out(r)
    return 0 if r["passed"] else 1


def cmd_precheck(cfg, conn, reg, args) -> int:
    """只读预检报告：不消费令牌、不写任务、不触碰平台。"""
    from .gateway.precheck import run_precheck
    ids = [x.strip() for x in args.accounts.split(",") if x.strip()] if args.accounts else []
    if not ids:
        _out({"ok": False, "code": "BAD_ACCOUNT_IDS", "message": "需要 --accounts 逗号分隔的账号 id"})
        return 1
    r = run_precheck(conn, cfg, args.content, ids)
    _out(r)
    return 0 if r["ok"] else 1


def cmd_notify_test(cfg, conn, reg, args) -> int:
    """人工验证告警通道（不触碰平台、不改任务）。"""
    from .notify import emit, config_check
    if args.config:
        _out(config_check(cfg))
        return 0
    r = emit(cfg, args.level, "manual_notify_test",
             {"note": "人工告警通道验证", "source": "publisher notify-test"},
             force=True)
    _out(r)
    return 0


def cmd_metrics(cfg, conn, reg, args) -> int:
    from .gateway import observability as obs
    _out(obs.query(conn, platform=args.platform, hours=args.hours))
    return 0


def cmd_orphans(cfg, conn, reg, args) -> int:
    from .gateway import observability as obs
    if args.apply:
        _out(obs.orphan_scan(conn, apply=True))
    else:
        items = obs.scan_orphans(conn)
        _out({"ok": True, "code": "OK", "dry_run": True, "count": len(items),
              "items": items,
              "hint": "publisher orphans --apply 标记；publisher repair --purge-orphans --apply 清理"})
    return 0


def cmd_repair(cfg, conn, reg, args) -> int:
    if args.purge_orphans:
        from .gateway.observability import purge_orphans
        r = purge_orphans(conn, apply=args.apply)
        _out(r)
        return 0 if r.get("ok") else 1
    from .gateway.maintenance import repair_ledger
    r = repair_ledger(cfg, conn, apply=args.apply)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_mcp_config(cfg, conn, reg, args) -> int:
    from .onboarding import emit_mcp_config
    r = emit_mcp_config(cfg, apply=args.apply)
    _out(r)
    return 0 if r.get("ok") else 1


def cmd_onboard(cfg, conn, reg, args) -> int:
    from .onboarding import build_onboard
    _out(build_onboard(cfg, conn, reg))
    return 0


def cmd_scaffold_adapter(cfg, conn, reg, args) -> int:
    from .onboarding import scaffold_adapter
    r = scaffold_adapter(cfg, args.platform, args.form,
                         needs_browser=not args.backend, apply=args.apply)
    _out(r)
    return 0 if r.get("ok") else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="publisher", description="本地化多平台发布网关（M0/M1 切片）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    sub.add_parser("account").set_defaults(fn=cmd_account)

    q = sub.add_parser("login")
    q.add_argument("--account")
    q.add_argument("--status", action="store_true")
    q.add_argument("--timeout", type=int)
    q.set_defaults(fn=cmd_login)

    q = sub.add_parser("resume")
    q.add_argument("--account")
    q.add_argument("--all", action="store_true")
    q.set_defaults(fn=cmd_resume)
    q = sub.add_parser("pause")
    q.add_argument("--all", action="store_true")
    q.set_defaults(fn=cmd_pause)

    q = sub.add_parser("credential")
    q.add_argument("--account")
    q.add_argument("--set-proxy")
    q.set_defaults(fn=cmd_credential)

    q = sub.add_parser("content")
    q.add_argument("--title", required=True)
    q.add_argument("--body", default="")
    q.add_argument("--file")
    q.add_argument("--tags", nargs="*")
    q.add_argument("--media", nargs="*", help="本地媒体/视频文件路径")
    q.add_argument("--cover")
    q.add_argument("--meta", help='平台参数覆盖，JSON，如 \'{"tid":171,"copyright":1}\'')
    q.add_argument("--nonce", help="强制重新发布时追加 nonce，生成新 content_hash")
    q.set_defaults(fn=cmd_content)

    q = sub.add_parser("approve")
    q.add_argument("--content", required=True)
    q.add_argument("--accounts", help="逗号分隔；默认所有 OK 账号")
    q.add_argument("--show", action="store_true", help="只展示审批确认清单与差异，不签发令牌")
    q.set_defaults(fn=cmd_approve)

    q = sub.add_parser("publish")
    q.add_argument("--content", required=True)
    q.add_argument("--accounts", required=True)
    q.add_argument("--token", required=True)
    q.add_argument("--schedule")
    q.set_defaults(fn=cmd_publish)

    q = sub.add_parser("tasks")
    q.add_argument("--status")
    q.add_argument("--limit", type=int, default=20)
    q.set_defaults(fn=cmd_tasks)

    q = sub.add_parser("probe")
    q.add_argument("--force", action="store_true")
    q.set_defaults(fn=cmd_probe)

    q = sub.add_parser("gate-test")
    q.add_argument("--a", required=True)
    q.add_argument("--b", required=True)
    q.set_defaults(fn=cmd_gate_test)

    q = sub.add_parser("mark-need-login", help="故障注入：模拟登录态失效")
    q.add_argument("--account", required=True)
    q.add_argument("--reason")
    q.set_defaults(fn=cmd_mark_login)

    q = sub.add_parser("worker", help="消费队列（--once 单轮；默认常驻）")
    q.add_argument("--once", action="store_true")
    q.add_argument("--live", action="store_true", help="覆盖 publish.mode=draft，点真实发布按钮")
    q.set_defaults(fn=cmd_worker)

    q = sub.add_parser("adapter-test", help="M2 契约联调：填表 + 截图，不提交")
    q.add_argument("--account", required=True)
    q.add_argument("--title", default="本地测试标题")
    q.add_argument("--body", default="这是一段 **测试** 正文。")
    q.add_argument("--file")
    q.add_argument("--tags", nargs="*")
    q.add_argument("--media", nargs="*", help="本地视频/图片路径（B站投稿必填）")
    q.add_argument("--meta", help="平台参数覆盖 JSON")
    q.add_argument("--render-only", action="store_true", help="只做内容规范化，不启动后端/浏览器")
    q.add_argument("--headed", action="store_true")
    q.set_defaults(fn=cmd_adapter_test)

    q = sub.add_parser("cancel")
    q.add_argument("--task", required=True)
    q.set_defaults(fn=cmd_cancel)

    q = sub.add_parser("preview")
    q.add_argument("--content", required=True)
    q.add_argument("--account", required=True)
    q.set_defaults(fn=cmd_preview)

    q = sub.add_parser("bili-login", help="调 biliup login 完成 B站人工登录")
    q.add_argument("--account")
    q.set_defaults(fn=cmd_bili_login)

    q = sub.add_parser("bili-renew", help="调 biliup renew 续期 refresh_token")
    q.add_argument("--account")
    q.set_defaults(fn=cmd_bili_renew)

    sub.add_parser("bili-doctor").set_defaults(fn=cmd_bili_doctor)

    q = sub.add_parser("reconcile", help="人工裁决 UNKNOWN/VERIFYING 任务")
    q.add_argument("--task", required=True)
    q.add_argument("--outcome", required=True, choices=["success", "failed", "requeue"])
    q.add_argument("--url", help="判 success 时必须给平台稿件/文章 URL 作为证据")
    q.add_argument("--visibility", default="SUBMITTED",
                   help="裁决后的可见性：SUBMITTED/REVIEWING/ONLY_SELF/PUBLIC/REJECTED；默认 SUBMITTED 不谎称公开")
    q.add_argument("--note")
    q.set_defaults(fn=cmd_reconcile)

    sub.add_parser("reaper", help="接管过期租约（VERIFYING 只进 UNKNOWN）").set_defaults(fn=cmd_reaper)

    q = sub.add_parser("revoke", help="撤销审批令牌")
    q.add_argument("--token")
    q.add_argument("--content", help="按 content_hash 撤销（传 hash，不是 content_id）")
    q.add_argument("--all", action="store_true", help="全局 kill-switch")
    q.set_defaults(fn=cmd_revoke)

    q = sub.add_parser("evidence")
    q.add_argument("--task", required=True)
    q.set_defaults(fn=cmd_evidence)

    q = sub.add_parser("ledger", help="双层账本对账")
    q.add_argument("--status")
    q.add_argument("--effect-state")
    q.add_argument("--limit", type=int, default=20)
    q.set_defaults(fn=cmd_ledger)

    q = sub.add_parser("profile-check", help="profile 锁自检（只报告不删除）")
    q.add_argument("--account")
    q.add_argument("--report-only", action="store_true", help="不降级疑似孤儿账号")
    q.add_argument("--clear", action="store_true", help="人工清理后解除降级")
    q.set_defaults(fn=cmd_profile_check)

    q = sub.add_parser("backup", help="SQLite backup API 一致性快照")
    q.add_argument("--path")
    q.set_defaults(fn=cmd_backup)

    q = sub.add_parser("export-audit", help="脱敏导出审计日志 JSONL")
    q.add_argument("--path")
    q.add_argument("--limit", type=int, default=10000)
    q.set_defaults(fn=cmd_export_audit)

    q = sub.add_parser("cooldown", help="查看/清除账号冷却窗口")
    q.add_argument("--account")
    q.add_argument("--clear", action="store_true")
    q.set_defaults(fn=cmd_cooldown)

    q = sub.add_parser("restore-drill", help="备份恢复演练：只读快照核对账本一致性")
    q.add_argument("--path", help="备份文件路径；默认取最新一份")
    q.add_argument("--keep", action="store_true", help="保留演练用快照副本")
    q.set_defaults(fn=cmd_restore_drill)

    q = sub.add_parser("policy", help="查看账号级发布策略")
    q.add_argument("--account")
    q.set_defaults(fn=cmd_policy)

    q = sub.add_parser("visibility", help="查看/人工修正任务可见性")
    q.add_argument("--task", required=True)
    q.add_argument("--set", help="人工设定可见性")
    q.add_argument("--note")
    q.set_defaults(fn=cmd_visibility)

    q = sub.add_parser("status", help="一屏状态总览：账号/任务/审批/核对项/告警/下一步")
    q.set_defaults(fn=cmd_status)

    q = sub.add_parser("prune", help="按保留期清理截图/尝试记录/旧备份（默认 dry-run）")
    q.add_argument("--apply", action="store_true", help="真正删除；不加则只预览")
    q.add_argument("--days", type=int, help="覆盖 gateway.screenshot_retention_days")
    q.add_argument("--keep", type=int, default=5, help="保留最近几份备份，默认 5")
    q.set_defaults(fn=cmd_prune)

    q = sub.add_parser("selftest", help="一键只读自检：本地代码契约与状态不变量")
    q.set_defaults(fn=cmd_selftest)

    q = sub.add_parser("adapter-register", help="声明式注册本机适配器（无需改 registry.py）")
    q.add_argument("--key", required=True, help="平台 key，如 weibo.dynamic")
    q.add_argument("--apply", action="store_true", help="真正写入声明（默认预览）")
    q.add_argument("--unregister", action="store_true", help="移除声明（配合 --apply）")
    q.set_defaults(fn=cmd_adapter_register)

    q = sub.add_parser("verify-status", help="查看本机平台核对记录状态（只读）")
    q.add_argument("--key", help="平台 key，如 zhihu.article；不填显示全部")
    q.set_defaults(fn=cmd_verify_status)

    q = sub.add_parser("verify-check", help="人工签发/撤销本机核对记录（须 --confirm 才落盘）")
    q.add_argument("--key", help="平台 key，如 zhihu.article（核对选择器/CLI 参数时必填）")
    q.add_argument("--item", default="selector",
                   help="selector | gate_test | worker | doctor；人工确认项用 gate_test/worker")
    q.add_argument("--confirm", action="store_true", help="真正写入记录（默认只预览）")
    q.add_argument("--revoke", action="store_true", help="撤销该记录")
    q.add_argument("--note")
    q.set_defaults(fn=cmd_verify_check)

    q = sub.add_parser("diagnose", help="汇聚脱敏排障包（默认只输出；--apply 落盘可分享文件）")
    q.add_argument("--apply", action="store_true", help="写出 .data/diagnostics/*.json")
    q.add_argument("--audit-limit", type=int, default=200, help="附带最近多少条审计")
    q.set_defaults(fn=cmd_diagnose)

    q = sub.add_parser("precheck", help="入队前只读预检报告（不消费令牌、不写任务）")
    q.add_argument("--content", required=True)
    q.add_argument("--accounts", help="逗号分隔；与 publish 一致")
    q.set_defaults(fn=cmd_precheck)

    q = sub.add_parser("notify-test", help="验证告警通道（只发本地/配置检查，不触碰平台）")
    q.add_argument("--level", default="WARN", help="INFO | WARN | CRITICAL")
    q.add_argument("--config", action="store_true", help="只检查告警配置，不发告警")
    q.set_defaults(fn=cmd_notify_test)

    q = sub.add_parser("metrics", help="运行指标：任务量/错误分布/耗时分位/积压")
    q.add_argument("--platform", help="只统计某平台（如 zhihu / bilibili）")
    q.add_argument("--hours", type=int, default=24, help="统计窗口小时数")
    q.set_defaults(fn=cmd_metrics)

    q = sub.add_parser("orphans", help="巡检孤儿 effect 意图（默认 dry-run 预览）")
    q.add_argument("--apply", action="store_true", help="把超时的 PREPARED 标记为 ORPHANED")
    q.set_defaults(fn=cmd_orphans)

    q = sub.add_parser("repair", help="收敛历史账本残留（默认 dry-run，不产生平台动作）")
    q.add_argument("--apply", action="store_true", help="真正收敛本地账本状态")
    q.add_argument("--purge-orphans", action="store_true",
                   help="清理 ORPHANED effect（需配合 --apply；绝不触碰已提交 effect）")
    q.set_defaults(fn=cmd_repair)

    q = sub.add_parser("onboard", help="上线检查清单：还差哪几步 + 每步命令（只读）")
    q.set_defaults(fn=cmd_onboard)

    q = sub.add_parser("mcp-config", help="生成填好绝对路径的 .trae/mcp.json")
    q.add_argument("--apply", action="store_true", help="写盘；不加则只预览")
    q.set_defaults(fn=cmd_mcp_config)

    q = sub.add_parser("scaffold-adapter", help="生成新平台适配器骨架（默认只预览）")
    q.add_argument("--platform", required=True, help="如 weibo / xiaohongshu")
    q.add_argument("--form", default="article", help="article | video | dynamic")
    q.add_argument("--backend", action="store_true", help="无浏览器、由外部 CLI/API 后端投稿")
    q.add_argument("--apply", action="store_true", help="写盘；不改现有 registry.py")
    q.set_defaults(fn=cmd_scaffold_adapter)

    args = p.parse_args(argv)
    try:
        cfg, conn, reg = _ctx()
    except Exception as e:
        # 启动期 DB/配置不可用时，_ctx() 在 try 之外；不包装会抛裸 traceback，
        # 让调用方（含 IDE / 脚本）拿到一堆栈而不是可判定的错误码。
        _out({"ok": False, "code": "DB_UNAVAILABLE",
              "message": f"无法打开本地账本或加载配置：{str(e)[:300]}",
              "hint": "publisher doctor；确认 .data 位于本机文件系统（非 NFS/SMB/virtiofs）"})
        return 2
    try:
        cv = validate_config(cfg)
        diagnostic = (cmd_init, cmd_doctor, cmd_onboard, cmd_mcp_config,
                      cmd_scaffold_adapter, cmd_selftest)
        if not cv["ok"] and args.fn not in diagnostic:
            _out({"ok": False, "code": "CONFIG_INVALID", "errors": cv["errors"],
                  "warnings": cv["warnings"],
                  "message": "配置校验失败，拒绝执行；修正 config.yaml 后重试（doctor 可查看全部错误）"})
            return 2
        missing = db.EXPECTED_TABLES - db.tables(conn)
        if missing and args.fn not in diagnostic:
            _out({"ok": False, "code": "NOT_INITIALIZED",
                  "missing_tables": sorted(missing),
                  "message": "先执行 publisher init（或 python -m publisher.cli init）"})
            return 2
        try:
            return args.fn(cfg, conn, reg, args)
        except Exception as e:
            from .gateway.input_contract import InputContractError
            if isinstance(e, InputContractError):
                _out({"ok": False, "code": e.code, "message": e.message,
                      "hint": "入口参数不满足契约，未写入任何数据；修正后重试"})
                return 2
            # 未预期异常：stdout 仍只输出一个结构化 envelope，栈进 stderr 便于排查，
            # 不让终端/脚本拿到半截 JSON + 裸 Traceback。
            import traceback
            traceback.print_exc(file=sys.stderr)
            _out({"ok": False, "code": "INTERNAL_ERROR",
                  "message": f"命令执行失败：{type(e).__name__}: {str(e)[:300]}",
                  "hint": "完整调用栈已写入 stderr；可先跑 publisher selftest / publisher doctor"})
            return 3
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
