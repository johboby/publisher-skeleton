"""v1.1 审查改进回归：终态账本收敛、全表对账、并发写入边界、浏览器探测。"""
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from _util import make_sandbox
from publisher import db
from publisher.adapters.base import AdapterRegistry, Draft, PublishResult
from publisher.adapters.registry import configure
from publisher.approval import issue_token
from publisher.config import load_config
from publisher.gateway import queue
from publisher.gateway.worker import Worker
from publisher.onboarding import build_onboard, chromium_probe
from test_worker import FakeSM


class AuditBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.cfg.bilibili = {"type": "mock", "enabled": True}
        self.cfg.gateway["max_attempts"] = 1

    def tearDown(self): self.conn.close()

    def video(self):
        p = self.root / "c.mp4"
        p.write_bytes(b"x" * 32)
        return str(p)

    def content(self, title="审查用例"):
        return queue.create_content(self.conn, title, "简介", media=[self.video()])

    def enqueue(self, c=None, aid="acct_bili_001"):
        c = c or self.content()
        self.reg.set_status(aid, "OK")
        tok = issue_token(self.cfg, c["content_hash"], [aid], conn=self.conn)
        r = queue.enqueue(self.conn, self.cfg, c["id"], [aid], tok)
        return c, r["task_ids"][0]["task_id"]


class TestF01TerminalEffectConvergence(AuditBase):
    """F-01 任务 FAILED/CANCELLED 时 effect 必须同步收敛。"""
    def _worker(self, adapter_cls):
        from publisher.account import Registry
        ar = AdapterRegistry(); ar.register(adapter_cls)
        return Worker(self.cfg, self.conn, Registry(self.cfg, self.conn),
                      session_manager=FakeSM(), adapters=ar)

    def test_failed_converges_effect(self):
        from publisher.errors import SelectorChanged
        class A:
            key, platform, form = "bilibili.video", "bilibili", "video"
            needs_browser = False
            def __init__(self, cfg=None, mode="draft"): self.mode = mode
            def check_auth(self, ctx): return True
            def prepare(self, raw): return Draft(title=raw.title, body="简介", media=raw.media)
            def publish(self, ctx, d, dry_run=False, on_commit=None):
                raise SelectorChanged("页面改版")
            def verify(self, ctx, r): return True
            def bind_account(self, x): pass
        configure(self.cfg)
        _, tid = self.enqueue()
        out = self._worker(A).tick()["processed"][0]
        t = db.get_task(self.conn, tid)
        e = db.get_effect(self.conn, t["idempotency_key"])
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual(t["status"], "FAILED")
        self.assertEqual(e["state"], "FAILED")   # 修复前是 PREPARED
        self.assertEqual(db.ledger_mismatches(self.conn), [])

    def test_cancel_converges_effect(self):
        _, tid = self.enqueue()
        r = queue.cancel_task(self.conn, tid)
        self.assertTrue(r["ok"])
        t = db.get_task(self.conn, tid)
        self.assertEqual(db.get_effect(self.conn, t["idempotency_key"])["state"], "CANCELLED")
        self.assertEqual(db.ledger_mismatches(self.conn), [])

    def test_conclude_effect_never_overwrites_submitted(self):
        _, tid = self.enqueue()
        t = db.get_task(self.conn, tid)
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        self.assertFalse(db.conclude_effect(self.conn, t["idempotency_key"], "FAILED"))
        self.assertEqual(db.get_effect(self.conn, t["idempotency_key"])["state"], "SUBMITTED")

    def test_reconcile_failed_still_converges(self):
        _, tid = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="d", lease_seconds=60)
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        db.release_lease(self.conn, tid, t["lease_token"], "UNKNOWN", effect_state="SUBMITTED")
        r = queue.reconcile(self.conn, self.cfg, tid, outcome="failed", note="平台未收录")
        self.assertTrue(r["ok"])
        self.assertEqual(db.ledger_mismatches(self.conn), [])


class TestF02LedgerFullScan(AuditBase):
    """F-02/F-06 对账不受展示 limit 限制，判据双向且含孤儿 effect。"""
    def _fake_task(self, i, status="SUCCESS"):
        tid = f"task_fake_{i}"
        key = f"idem_{i}"
        conn = self.conn
        conn.execute(
            "INSERT INTO contents (id,title,body_md,content_hash,created_at) VALUES (?,?,?,?,?)",
            (f"cnt_{i}", f"t{i}", "b", f"h{i}", db.now()))
        conn.execute(
            """INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,
               status,created_at,updated_at,effect_state) VALUES (?,?,?,?,?,?,?,?,?)""",
            (tid, key, f"cnt_{i}", "acct_zhihu_001", "zhihu.article",
             status, db.now(), db.now(), "PREPARED"))
        return tid, key

    def test_detects_old_mismatch_beyond_limit(self):
        # 25 条正常记录 + 1 条「最早」的故意错配（FAILED 但 effect 仍 PREPARED）
        for i in range(25):
            tid, key = self._fake_task(i)
            db.ensure_effect(self.conn, key, tid, "zhihu.article", "h", commit=False)
            db.set_effect_state(self.conn, key, "VERIFIED")
        bad_tid, bad_key = self._fake_task(99, status="FAILED")
        db.ensure_effect(self.conn, bad_key, bad_tid, "zhihu.article", "h", commit=False)
        self.conn.commit()
        mm = db.ledger_mismatches(self.conn)
        self.assertEqual(len(mm), 1)
        self.assertEqual(mm[0]["task_id"], bad_tid)
        # CLI 也用全表对账
        from publisher.cli import cmd_ledger
        class Args: status = None; limit = 20; effect_state = None
        with redirect_stdout(io.StringIO()) as buf:
            cmd_ledger(self.cfg, self.conn, self.reg, Args())
        d = json.loads(buf.getvalue())
        self.assertEqual(d["mismatch_count"], 1)
        self.assertEqual(d["checked_tasks"], 26)

    def test_detects_contradictory_terminal_and_orphan(self):
        tid, key = self._fake_task(1, status="FAILED")
        db.ensure_effect(self.conn, key, tid, "zhihu.article", "h", commit=False)
        db.set_effect_state(self.conn, key, "SUBMITTED")
        db.ensure_effect(self.conn, "orphan_key", "no_task", "zhihu.article", "h", commit=False)
        self.conn.commit()
        issues = [m["issue"] for m in db.ledger_mismatches(self.conn)]
        self.assertTrue(any("外部副作用已发生" in x for x in issues))
        self.assertTrue(any("孤儿 effect" in x for x in issues))

    def test_missing_effect_detected(self):
        self._fake_task(1, status="QUEUED")
        self.conn.commit()
        self.assertEqual(len(db.ledger_mismatches(self.conn)), 1)


class TestF03CrossedLeaseLost(AuditBase):
    """F-03 提交后租约被接管时，不并发改写 effect 权威事实源。"""
    def test_no_effect_write_when_release_fails(self):
        configure(self.cfg)
        _, tid = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="d", lease_seconds=60)
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        db.transition(self.conn, tid, t["lease_token"], t["version"], "VERIFYING",
                      effect_state="SUBMITTED")
        fresh = db.get_task(self.conn, tid)
        import publisher.gateway.worker as wmod
        from publisher.account import Registry
        w = Worker(self.cfg, self.conn, Registry(self.cfg, self.conn),
                   session_manager=FakeSM())
        with patch.object(wmod.db, "release_lease", return_value=False):
            out = w._on_error(fresh, fresh["attempt"], "RATE_LIMIT",
                              RuntimeError("风控"), "VERIFYING")
        self.assertEqual(out["result"], "LOST_LEASE")
        self.assertEqual(out["code"], "LEASE_FENCED")
        self.assertEqual(db.get_effect(self.conn, fresh["idempotency_key"])["state"],
                         "SUBMITTED")  # 未被改成 UNKNOWN


class TestF04RetryWaitPromoteAudited(AuditBase):
    """F-04 RETRY_WAIT 提升为 QUEUED 时有审计且不与终态竞争。"""
    def test_promote_is_conditional_and_audited(self):
        configure(self.cfg)
        _, tid = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="d", lease_seconds=60)
        db.release_lease(self.conn, tid, t["lease_token"], "RETRY_WAIT",
                         next_run_at="2020-01-01T00:00:00+00:00")
        from publisher.account import Registry
        w = Worker(self.cfg, self.conn, Registry(self.cfg, self.conn),
                   session_manager=FakeSM())
        w.tick()   # promote 后同轮被认领执行，最终应收敛到 SUCCESS
        self.assertEqual(db.get_task(self.conn, tid)["status"], "SUCCESS")
        rows = self.conn.execute(
            "SELECT count(*) FROM audit_log WHERE action='promote_retry_wait' AND target=?",
            (tid,)).fetchone()[0]
        self.assertEqual(rows, 1)  # 修复前 promote 无审计，状态变化不可追溯
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM publish_tasks WHERE status='RETRY_WAIT'").fetchone()[0], 0)

    def test_promote_does_not_resurrect_cancelled(self):
        _, tid = self.enqueue()
        self.conn.execute(
            "UPDATE publish_tasks SET status='RETRY_WAIT', next_run_at=? WHERE id=?",
            ("2020-01-01T00:00:00+00:00", tid))
        self.conn.commit()
        queue.cancel_task(self.conn, tid)  # 会拒绝？ status=RETRY_WAIT 且无 lease -> 允许
        self.assertEqual(db.get_task(self.conn, tid)["status"], "CANCELLED")
        from publisher.account import Registry
        Worker(self.cfg, self.conn, Registry(self.cfg, self.conn),
               session_manager=FakeSM()).tick()
        self.assertEqual(db.get_task(self.conn, tid)["status"], "CANCELLED")


class TestF08Repair(AuditBase):
    """F-08 新对账判据暴露的历史残留必须有修复路径，且不碰已提交 effect。"""
    def _legacy(self, status="FAILED", effect_state="PREPARED"):
        conn = self.conn
        conn.execute("INSERT INTO contents (id,title,body_md,content_hash,created_at) "
                     "VALUES ('crep','t','b','hrep',?)", (db.now(),))
        conn.execute(
            """INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,
               status,created_at,updated_at,effect_state) VALUES (?,?,?,?,?,?,?,?,?)""",
            ("trep", "krep", "crep", "acct_zhihu_001", "zhihu.article",
             status, db.now(), db.now(), effect_state))
        db.ensure_effect(conn, "krep", "trep", "zhihu.article", "hrep", commit=False)
        conn.commit()

    def test_dry_run_lists_fixable(self):
        from publisher.gateway.maintenance import repair_ledger
        self._legacy()
        r = repair_ledger(self.cfg, self.conn)
        self.assertTrue(r["dry_run"])
        self.assertEqual(len(r["fixable"]), 1)
        self.assertEqual(r["fixed"], [])
        self.assertEqual(db.get_effect(self.conn, "krep")["state"], "PREPARED")

    def test_apply_converges_and_ledger_clean(self):
        from publisher.gateway.maintenance import repair_ledger
        self._legacy()
        r = repair_ledger(self.cfg, self.conn, apply=True)
        self.assertEqual(r["fixed"], ["trep"])
        self.assertEqual(db.get_effect(self.conn, "krep")["state"], "FAILED")
        self.assertEqual(r["remaining_mismatches"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM audit_log WHERE action='repair_ledger'").fetchone()[0], 1)

    def test_never_touches_submitted_effect(self):
        from publisher.gateway.maintenance import repair_ledger
        self._legacy()
        db.set_effect_state(self.conn, "krep", "SUBMITTED")
        r = repair_ledger(self.cfg, self.conn, apply=True)
        self.assertEqual(r["fixed"], [])
        self.assertEqual(db.get_effect(self.conn, "krep")["state"], "SUBMITTED")
        self.assertTrue(any("reconcile" in b["reason"] for b in r["blocked"]))

    def test_cli_and_hint(self):
        from publisher.cli import main
        self._legacy()
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["ledger"])
        d = json.loads(buf.getvalue())
        self.assertEqual(d["mismatch_count"], 1)
        self.assertIn("repair", d["hint"])
        with redirect_stdout(io.StringIO()) as buf2:
            rc2 = main(["repair", "--apply"])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf2.getvalue())["remaining_mismatches"], 0)
        with redirect_stdout(io.StringIO()) as buf3:
            main(["status"])
        s = json.loads(buf3.getvalue())
        self.assertFalse(any("账本" in h for h in s["hints"]))


class TestF07ChromiumProbe(AuditBase):
    """F-07 浏览器探测尊重 PLAYWRIGHT_BROWSERS_PATH 与 headless shell。"""
    def test_probe_returns_diagnostics(self):
        r = chromium_probe()
        for k in ("ok", "chromium", "headless_shell", "note"):
            self.assertIn(k, r)
        self.assertIsInstance(r["ok"], bool)
        self.assertTrue(r["note"])

    def test_probe_used_by_onboard(self):
        r = build_onboard(self.cfg, self.conn, self.reg)
        ch = next(s for s in r["steps"] if s["key"] == "chromium")
        self.assertIn("playwright install chromium", ch["command"])
        # note 来自真实探测，不再是无条件「本环境无法代装」
        self.assertNotIn("本环境无法代装", ch["note"])


class TestEndToEnd(AuditBase):
    """回归：改进后主链路与运维命令仍全通。"""
    def test_full_chain(self):
        configure(self.cfg, mode="draft")
        _, tid = self.enqueue()
        from publisher.account import Registry
        out = Worker(self.cfg, self.conn, Registry(self.cfg, self.conn)).tick()["processed"][0]
        self.assertEqual(out["result"], "SUCCESS")
        self.assertEqual(out["visibility"], "ONLY_SELF")
        self.assertEqual(db.ledger_mismatches(self.conn), [])
        # 运维命令不抛异常
        from publisher.cli import main
        for args in (["doctor"], ["status"], ["onboard"], ["ledger"], ["prune"]):
            with redirect_stdout(io.StringIO()) as buf:
                rc = main(args)
            self.assertEqual(rc, 0, f"{args}: {buf.getvalue()[:200]}")


if __name__ == "__main__":
    unittest.main()
