"""v1.5 P0 回归：指标采集、wall-clock 超时熔断、孤儿 effect 巡检。"""
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

import yaml

from _util import ROOT, make_sandbox
from publisher import db
from publisher.adapters.base import AdapterRegistry
from publisher.gateway import observability as obs
from publisher.gateway.diagnostics import build_diagnostic
from publisher.gateway.selftest import run_selftest
from publisher.gateway.worker import Worker
from test_worker import FakeAdapter, FakeSM


class ObsBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None

    def tearDown(self): self.conn.close()

    def cli(self, *args):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(list(args))
        return rc, json.loads(buf.getvalue())

    def task_row(self, tid="task_j", key="key_j", adapter="zhihu.article",
                 status="RUNNING", token="tok_j"):
        self.conn.execute(
            "INSERT OR IGNORE INTO contents (id,title,body_md,content_hash,created_at) "
            "VALUES ('c_j','t','b','h_j',?)", (db.now(),))
        self.conn.execute(
            """INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,
               status,created_at,updated_at,effect_state,lease_token)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (tid, key, "c_j", "acct_zhihu_001", adapter, status,
             db.now(), db.now(), "PREPARED", token))
        db.ensure_effect(self.conn, key, tid, adapter, "h_j", commit=False)
        self.conn.commit()
        return db.get_task(self.conn, tid)

    def stale_effect(self, key="key_orph", tid="task_orph", with_task=True,
                     state="PREPARED"):
        conn = self.conn
        if with_task:
            conn.execute(
                "INSERT INTO contents (id,title,body_md,content_hash,created_at) VALUES ('co','t','b','ho',?)",
                (db.now(),))
            conn.execute(
                "INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,status,created_at,updated_at,effect_state) "
                "VALUES (?,?,?,?,?,'FAILED',?,?,'PREPARED')",
                (tid, key, "co", "acct_zhihu_001", "zhihu.article", db.now(), db.now()))
        db.ensure_effect(conn, key, tid, "zhihu.article", "ho", commit=False)
        if state != "PREPARED":
            conn.execute("UPDATE effects SET state=? WHERE idempotency_key=?", (state, key))
        old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")
        conn.execute("UPDATE effects SET updated_at=? WHERE idempotency_key=?", (old, key))
        conn.commit()

    def worker(self, adapter=None):
        ar = AdapterRegistry()
        ar.register(adapter or FakeAdapter())
        return Worker(self.cfg, self.conn, self.reg,
                      session_manager=FakeSM(), adapters=ar)


class TestJ01Metrics(ObsBase):
    """J-01 小时聚合与任务样本：不多写、不漏算、可查询、会过期。"""
    def test_tables_and_ddl(self):
        self.assertIn("metrics_hourly", db.tables(self.conn))
        self.assertIn("task_metrics", db.tables(self.conn))
        self.assertIn("started_at", {r[1] for r in self.conn.execute("PRAGMA table_info(publish_tasks)")})
        self.assertIn("timeout_seconds", {r[1] for r in self.conn.execute("PRAGMA table_info(publish_tasks)")})

    def test_incr_upserts_single_row(self):
        obs.incr(self.conn, "task_success", "zhihu")
        obs.incr(self.conn, "task_success", "zhihu", n=4)
        rows = self.conn.execute("SELECT * FROM metrics_hourly").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 5)

    def test_record_task_and_query(self):
        t = self.task_row()
        for ms in (100, 200, 300, 4000):
            obs.record_task(self.conn, t, "SUCCESS", None, ms, t["created_at"])
        obs.record_task(self.conn, t, "FAILED", "RATE_LIMIT", 50, t["created_at"])
        q = obs.query(self.conn, hours=24)
        self.assertEqual(q["tasks_total"], 5)
        self.assertEqual(q["results"], {"SUCCESS": 4, "FAILED": 1})
        self.assertEqual(q["error_codes"], {"RATE_LIMIT": 1})
        p = q["latency_ms"]
        self.assertEqual(p["samples"], 5)
        self.assertEqual(p["p50"], 200)
        self.assertEqual(p["p99"], 4000)
        self.assertEqual(q["slowest"][0]["latency_ms"], 4000)
        self.assertIn("task_success", q["counters"])

    def test_platform_and_window_filter(self):
        t = self.task_row()
        obs.record_task(self.conn, t, "SUCCESS", None, 10, t["created_at"])
        old = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat(timespec="seconds")
        self.conn.execute("UPDATE task_metrics SET started_at=?", (old,))
        self.conn.commit()
        self.assertEqual(obs.query(self.conn, hours=24)["tasks_total"], 0)
        self.assertEqual(obs.query(self.conn, hours=168)["tasks_total"], 1)
        self.assertEqual(obs.query(self.conn, platform="bilibili", hours=168)["tasks_total"], 0)

    def test_cleanup_respects_retention(self):
        t = self.task_row()
        obs.record_task(self.conn, t, "SUCCESS", None, 10, t["created_at"])
        self.conn.execute("UPDATE task_metrics SET started_at=?", ("2000-01-01T00:00:00+00:00",))
        self.conn.commit()
        r = obs.cleanup(self.conn, retention_days=30)
        self.assertEqual(r["task_metric_rows"], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM task_metrics").fetchone()[0], 0)

    def test_backlog_snapshot(self):
        self.task_row(status="RUNNING")
        self.task_row(tid="task_j2", key="key_j2", status="QUEUED", token=None)
        q = obs.queue_backlog(self.conn)
        self.assertEqual(q.get("RUNNING"), 1)
        self.assertEqual(q.get("QUEUED"), 1)
        obs.record_backlog(self.conn)
        c = self.conn.execute(
            "SELECT metric,value FROM metrics_hourly WHERE metric LIKE 'backlog_%'").fetchall()
        self.assertTrue(c)

    def test_cli_metrics(self):
        t = self.task_row()
        obs.record_task(self.conn, t, "SUCCESS", None, 123, t["created_at"])
        rc, d = self.cli("metrics", "--platform", "zhihu", "--hours", "24")
        self.assertEqual(rc, 0)
        self.assertEqual(d["tasks_total"], 1)
        self.assertEqual(d["latency_ms"]["p50"], 123)


class TestJ02Timeout(ObsBase):
    """J-02 超时熔断：未提交可终态化、已提交只进 UNKNOWN、未超时绝不动。"""
    def test_not_yet_timed_out(self):
        t = self.task_row()
        self.assertIsNone(obs.enforce_timeout(self.conn, t["id"], "tok_j",
                                              time.time(), 3600))
        self.assertEqual(db.get_task(self.conn, t["id"])["status"], "RUNNING")

    def test_plain_timeout_fails_task_and_converges_effect(self):
        t = self.task_row()
        r = obs.enforce_timeout(self.conn, t["id"], "tok_j",
                                time.time() - 10, 5)
        self.assertEqual(r["code"], "TIMEOUT")
        self.assertEqual(r["to"], "FAILED")
        self.assertFalse(r["crossed"])
        row = db.get_task(self.conn, t["id"])
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(row["error_code"], "TIMEOUT")
        self.assertIsNone(row["lease_token"])
        self.assertEqual(db.get_effect(self.conn, "key_j")["state"], "FAILED")
        self.assertEqual(db.ledger_mismatches(self.conn), [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM task_metrics").fetchone()[0], 1)

    def test_crossed_timeout_only_unknown_never_requeues(self):
        t = self.task_row(status="VERIFYING")
        db.set_effect_state(self.conn, "key_j", "SUBMITTED")
        r = obs.enforce_timeout(self.conn, t["id"], "tok_j",
                                time.time() - 10, 5)
        self.assertTrue(r["crossed"])
        self.assertEqual(r["to"], "UNKNOWN")
        row = db.get_task(self.conn, t["id"])
        self.assertEqual(row["status"], "UNKNOWN")
        self.assertNotEqual(row["status"], "QUEUED")
        self.assertEqual(db.get_effect(self.conn, "key_j")["state"], "UNKNOWN")

    def test_wrong_token_does_nothing(self):
        t = self.task_row()
        self.assertIsNone(obs.enforce_timeout(self.conn, t["id"], "other",
                                              time.time() - 10, 5))
        self.assertEqual(db.get_task(self.conn, t["id"])["status"], "RUNNING")

    def test_timeout_seconds_per_adapter(self):
        self.assertEqual(obs.timeout_seconds("bilibili.video"), 3600)
        self.assertEqual(obs.timeout_seconds("zhihu.article"), 300)
        self.cfg.gateway["task_timeout_seconds"] = 7
        self.assertEqual(obs.timeout_seconds("bilibili.video", self.cfg), 7)

    def test_watchdog_end_to_end_fencing(self):
        """慢适配器 + 极短超时：看门狗先熔断，主线程后续写入被 fencing。"""
        class SlowAdapter(FakeAdapter):
            def publish(self, ctx, d, dry_run=False, on_commit=None):
                time.sleep(1.6)
                return super().publish(ctx, d, dry_run=dry_run, on_commit=on_commit)

        self.cfg.gateway["task_timeout_seconds"] = 1
        from publisher.gateway import queue as c
        from publisher.approval import issue_token
        self.reg.set_status("acct_zhihu_001", "OK")
        content = c.create_content(self.conn, "慢任务", "正文")
        tok = issue_token(self.cfg, content["content_hash"], ["acct_zhihu_001"], conn=self.conn)
        enq = c.enqueue(self.conn, self.cfg, content["id"], ["acct_zhihu_001"], tok)
        tid = enq["task_ids"][0]["task_id"]
        claimed = db.claim_task(self.conn, tid, owner="test", lease_seconds=1800)
        out = self.worker(SlowAdapter()).process(claimed)
        row = db.get_task(self.conn, tid)
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(row["error_code"], "TIMEOUT")
        self.assertIsNone(row["lease_token"])
        self.assertEqual(db.get_effect(self.conn, row["idempotency_key"])["state"], "FAILED")
        self.assertEqual(db.ledger_mismatches(self.conn), [])
        self.assertIn("result", out)


class TestJ03Orphans(ObsBase):
    """J-03 孤儿巡检：只碰 PREPARED，已提交绝不动，清理需显式 apply。"""
    def test_scan_detects_stale_and_no_task(self):
        self.stale_effect()
        self.stale_effect(key="key_orph2", tid="task_orph2", with_task=False)
        items = obs.scan_orphans(self.conn)
        keys = {x["idempotency_key"] for x in items}
        self.assertIn("key_orph", keys)
        self.assertIn("key_orph2", keys)

    def test_fresh_prepared_not_orphan(self):
        self.task_row()   # 刚创建的 PREPARED
        self.assertEqual(obs.scan_orphans(self.conn), [])

    def test_mark_and_purge(self):
        self.stale_effect()
        r = obs.orphan_scan(self.conn, apply=True)
        self.assertEqual(r["marked"], 1)
        self.assertEqual(db.get_effect(self.conn, "key_orph")["state"], "ORPHANED")
        d = obs.purge_orphans(self.conn, apply=False)
        self.assertEqual(d["count"], 0)          # 有任务引用，不允许删除
        self.assertEqual(d["kept_with_task"], 1)
        self.assertIsNotNone(db.get_effect(self.conn, "key_orph"))
        obs.purge_orphans(self.conn, apply=True)
        self.assertEqual(db.get_effect(self.conn, "key_orph")["state"], "ORPHANED")
        self.assertEqual(db.ledger_mismatches(self.conn), [])

    def test_purge_only_taskless(self):
        self.stale_effect(with_task=False)
        obs.orphan_scan(self.conn, apply=True)
        d = obs.purge_orphans(self.conn, apply=True)
        self.assertEqual(d["count"], 1)
        self.assertIsNone(db.get_effect(self.conn, "key_orph"))

    def test_never_touches_submitted(self):
        self.stale_effect(state="SUBMITTED")
        r = obs.orphan_scan(self.conn, apply=True)
        self.assertEqual(r["marked"], 0)
        self.assertEqual(db.get_effect(self.conn, "key_orph")["state"], "SUBMITTED")
        self.assertEqual(obs.purge_orphans(self.conn, apply=True)["count"], 0)

    def test_selftest_reports_orphans(self):
        self.stale_effect()
        r = run_selftest(self.cfg, self.conn, self.reg)
        self.assertIn("orphan_effects", [c["check"] for c in r["errors"]])

    def test_cli_flow(self):
        self.stale_effect()
        rc, d = self.cli("orphans")
        self.assertTrue(d["dry_run"])
        self.assertEqual(d["count"], 1)
        rc, d = self.cli("orphans", "--apply")
        self.assertEqual(d["marked"], 1)
        rc, d = self.cli("repair", "--purge-orphans")
        self.assertFalse(d["apply"])
        rc, d = self.cli("repair", "--purge-orphans", "--apply")
        self.assertEqual(d["count"], 0)   # 有任务引用，保留以维持账本一致
        self.assertEqual(d["kept_with_task"], 1)
        rc, d = self.cli("ledger")
        self.assertEqual(d["mismatch_count"], 0)


class TestJ04Integration(ObsBase):
    """J-04 与既有自检/排障/状态总览的衔接。"""
    def test_diagnose_has_metrics(self):
        d = build_diagnostic(self.cfg, self.conn, self.reg)
        self.assertIn("metrics", d["report"])
        self.assertIn("latency_ms", d["report"]["metrics"])

    def test_selftest_new_checks(self):
        r = run_selftest(self.cfg, self.conn, self.reg)
        names = [c["check"] for c in r["checks"]]
        self.assertIn("metrics_tables", names)
        self.assertIn("orphan_effects", names)
        self.assertTrue(r["passed"], r["errors"])

    def test_hot_reload_whitelist(self):
        w = self.worker()
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["gateway"]["metrics_retention_days"] = 14
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        t = p.stat().st_mtime + 5
        import os
        os.utime(p, (t, t))
        r = w._maybe_reload_config()
        self.assertIn("gateway.metrics_retention_days", r["hot_fields"])
        self.assertFalse(any("metrics_retention_days" in x for x in r["requires_restart"]))

    def test_worker_tick_marks_orphans(self):
        self.stale_effect()
        w = self.worker()
        w._last_orphan_scan = time.monotonic()
        self.cfg.gateway["orphan_scan_interval_seconds"] = 0
        w.tick()
        self.assertEqual(db.get_effect(self.conn, "key_orph")["state"], "ORPHANED")


if __name__ == "__main__":
    unittest.main()
