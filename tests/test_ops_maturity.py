"""v0.9 完善项回归：配置校验、静默窗、账号调度、保留期清理、状态总览。"""
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from _util import make_sandbox
from publisher import db
from publisher.config import load_config, validate_config
from publisher.gateway import queue
from publisher.gateway.maintenance import build_status, prune
from publisher.gateway.worker import _in_quiet_hours
from publisher.approval import issue_token


class MaturityBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.cfg.bilibili = {"type": "mock", "enabled": True}

    def tearDown(self): self.conn.close()

    def content(self, title="完善用例", **kw):
        p = self.root / "c.mp4"
        p.write_bytes(b"x" * 32)
        return queue.create_content(self.conn, title, "简介",
                                    media=kw.get("media", [str(p)]),
                                    nonce=kw.get("nonce", ""))

    def enqueue(self, c, aid):
        tok = issue_token(self.cfg, c["content_hash"], [aid], conn=self.conn)
        return queue.enqueue(self.conn, self.cfg, c["id"], [aid], tok)


class TestC01ConfigValidation(MaturityBase):
    def test_default_config_valid(self):
        v = validate_config(self.cfg)
        self.assertTrue(v["ok"], v["errors"])

    def test_invalid_publish_mode(self):
        self.cfg.publish["mode"] = "auto_publish"
        v = validate_config(self.cfg)
        self.assertFalse(v["ok"])
        self.assertTrue(any("publish.mode" in e for e in v["errors"]))

    def test_quiet_hours_bad_format_and_equal(self):
        for q, expect in ((["bad", "07:00"], "格式非法"),
                          (["02:00", "02:00"], "全天静默"),
                          (["02:00"], None)):
            self.cfg.limits["quiet_hours"] = q
            v = validate_config(self.cfg)
            self.assertFalse(v["ok"])
            if expect:
                self.assertTrue(any(expect in e for e in v["errors"]), v["errors"])

    def test_numeric_and_enum_validation(self):
        checks = [("limits", "daily_quota", 0), ("gateway", "lease_seconds", -1),
                  ("gateway", "max_attempts", True), ("limits", "jitter_ratio", 1.5),
                  ("limits", "rate_limit_backoff", ["以后再说"]),
                  ("approval", "token_ttl_seconds", "abc")]
        for group, key, bad in checks:
            cfg = load_config()
            getattr(cfg, group)[key] = bad
            self.assertFalse(validate_config(cfg)["ok"], f"{group}.{key}={bad!r} 应被拒")

    def test_warnings_not_errors(self):
        self.cfg.publish["mode"] = "live"
        self.cfg.notify["channel"] = "webhook"
        self.cfg.gateway["heartbeat_enabled"] = False
        v = validate_config(self.cfg)
        self.assertTrue(v["ok"])
        self.assertEqual(v["errors"], [])
        text = " ".join(v["warnings"])
        for keyword in ("publish.mode=live", "notify.channel", "heartbeat_enabled"):
            self.assertIn(keyword, text)
        # 夹具显式关闭了真实平台核对门禁，校验器应如实给出第 4 条 warning
        self.assertIn("verify.require_local_check=false", text)

    def test_cli_refuses_invalid_config(self):
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["publish"]["mode"] = "auto_publish"
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["tasks"])
        out = json.loads(buf.getvalue())
        self.assertEqual(rc, 2)
        self.assertEqual(out["code"], "CONFIG_INVALID")
        self.assertTrue(out["errors"])
        # doctor 仍可运行并明确报告
        with redirect_stdout(io.StringIO()) as buf2:
            main(["doctor"])
        d2 = json.loads(buf2.getvalue())
        self.assertFalse(d2["ok"])
        self.assertIn("config_valid", [c["check"] for c in d2["checks"]])


class TestC02QuietHours(MaturityBase):
    def test_equal_start_end_disables(self):
        self.cfg.limits["quiet_hours"] = ["02:00", "02:00"]
        self.assertFalse(_in_quiet_hours(self.cfg))

    def test_bad_format_does_not_raise(self):
        self.cfg.limits["quiet_hours"] = ["bad", "07:00"]
        self.assertFalse(_in_quiet_hours(self.cfg))

    def test_cross_midnight_window(self):
        # 构造落在窗口内的当前时间不可控，至少验证不抛异常且返回 bool
        self.cfg.limits["quiet_hours"] = ["23:00", "01:00"]
        self.assertIsInstance(_in_quiet_hours(self.cfg), bool)


class TestC03AccountFairness(MaturityBase):
    def test_limit_means_accounts_not_rows(self):
        for aid in ("acct_zhihu_001", "acct_bili_001"):
            self.reg.set_status(aid, "OK")
        # 账号 A 三条最老任务，账号 B 一条较新任务
        for i in range(3):
            c = self.content(title=f"饥饿{i}", nonce=str(i))
            self.enqueue(c, "acct_zhihu_001")
        c = self.content(title="另一账号", nonce="x")
        self.enqueue(c, "acct_bili_001")
        rows = db.claimable_tasks(self.conn, limit=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["account_id"] for r in rows},
                         {"acct_zhihu_001", "acct_bili_001"})
        self.assertTrue(all("_rn" not in r for r in rows))
        # 每账号取的是自己最早的一条
        a = next(r for r in rows if r["account_id"] == "acct_zhihu_001")
        self.assertIn("饥饿0", queue.get_content(self.conn, a["content_id"])["title"])

    def test_disabled_account_excluded(self):
        self.reg.set_status("acct_bili_001", "OK")
        self.conn.execute("UPDATE accounts SET enabled=0 WHERE id='acct_bili_001'")
        self.conn.commit()
        self.enqueue(self.content(), "acct_bili_001")
        self.assertEqual(db.claimable_tasks(self.conn, limit=5), [])


class TestC04Prune(MaturityBase):
    def _old_shot(self, name):
        p = self.cfg.sub("screenshots") / name
        p.write_bytes(b"png")
        old = time.time() - 30 * 86400
        import os
        os.utime(p, (old, old))
        return p

    def test_dry_run_does_not_delete(self):
        p = self._old_shot("old.png")
        r = prune(self.cfg, self.conn)
        self.assertTrue(r["dry_run"])
        self.assertIn(str(p), r["screenshots_to_delete"])
        self.assertTrue(p.exists())

    def test_apply_deletes_and_reports(self):
        p = self._old_shot("old.png")
        dom = self._old_shot("old.dom.json")
        r = prune(self.cfg, self.conn, apply=True)
        self.assertFalse(r["dry_run"])
        self.assertEqual(r["deleted_count"], 2)
        self.assertFalse(p.exists())
        self.assertFalse(dom.exists())
        self.assertIn("audit", str(db.tables(self.conn)))

    def test_unresolved_task_evidence_protected(self):
        self.reg.set_status("acct_bili_001", "OK")
        c = self.content()
        r = self.enqueue(c, "acct_bili_001")
        tid = r["task_ids"][0]["task_id"]
        shot = self._old_shot("evidence.png")
        self.conn.execute("UPDATE publish_tasks SET evidence=?, status='UNKNOWN' WHERE id=?",
                          (json.dumps({"screenshot": str(shot)}), tid))
        self.conn.commit()
        rep = prune(self.cfg, self.conn)
        self.assertNotIn(str(shot), rep["screenshots_to_delete"])
        self.assertGreaterEqual(rep["protected_references"], 1)
        prune(self.cfg, self.conn, apply=True)
        self.assertTrue(shot.exists())

    def test_backup_retention(self):
        d = self.cfg.sub("backups")
        for i in range(7):
            p = d / f"publisher-{i}.db"
            p.write_bytes(b"x")
            old = time.time() - (10 - i) * 86400
            import os
            os.utime(p, (old, old))
        r = prune(self.cfg, self.conn, backup_keep=3)
        self.assertEqual(r["backups_kept"], 3)
        self.assertEqual(len(r["backups_to_delete"]), 4)
        prune(self.cfg, self.conn, apply=True, backup_keep=3)
        self.assertEqual(len(list(d.glob("publisher-*.db"))), 3)

    def test_bad_retention_rejected(self):
        self.assertEqual(prune(self.cfg, self.conn, retention_days=0)["code"], "BAD_RETENTION")


class TestC05Status(MaturityBase):
    def test_status_shape_and_hints(self):
        s = build_status(self.cfg, self.conn, self.reg)
        self.assertTrue(s["ok"])
        for k in ("accounts", "tasks", "approvals_active", "login_sessions",
                  "selectors_unverified", "backups", "recent_high_notifications",
                  "hints", "config", "journal_mode", "paused"):
            self.assertIn(k, s)
        self.assertEqual(s["accounts"]["total"], 4)
        self.assertEqual(len(s["selectors_unverified"]), 2)
        self.assertTrue(s["hints"])

    def test_status_is_readonly(self):
        before = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        build_status(self.cfg, self.conn, self.reg)
        after = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        self.assertEqual(before, after)

    def test_hints_follow_state(self):
        self.reg.set_status("acct_bili_001", "OK")
        c = self.content()
        r = self.enqueue(c, "acct_bili_001")
        tid = r["task_ids"][0]["task_id"]
        t = db.claim_task(self.conn, tid, owner="d", lease_seconds=60)
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        db.release_lease(self.conn, tid, t["lease_token"], "UNKNOWN", effect_state="SUBMITTED")
        self.reg.set_status("acct_zhihu_001", "NEED_LOGIN")
        s = build_status(self.cfg, self.conn, self.reg)
        text = " ".join(s["hints"])
        self.assertIn("reconcile", text)
        self.assertIn("NEED_LOGIN", text)
        self.assertIn(tid, s["tasks"]["unknown_ids"])

    def test_cli_status(self):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["status"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
