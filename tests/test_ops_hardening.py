"""v0.5 测试：心跳续租、账号冷却、一致性备份、选择器版本化、profile 自检、优雅关闭。"""
import json
import time
import unittest
from pathlib import Path

from _util import make_sandbox
from publisher import db
from publisher.account.health import apply_cooldown
from publisher.account.profile_check import (SINGLETON_FILES, clear_owner, clear_recovery,
                                              inspect, owner_path, write_owner)
from publisher.adapters.spec_util import SpecError, assert_css_selector, load_spec, spec_identity
from publisher.adapters.bilibili_video import SELECTOR_FILE as BILI_SPEC
from publisher.adapters.zhihu_article import SELECTOR_FILE as ZHIHU_SPEC
from publisher.gateway.worker import Heartbeat, Worker
from test_worker import FakeAdapter, FakeSM


class OpsBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.acc = "acct_zhihu_001"
        self.reg.set_status(self.acc, "OK")

    def tearDown(self): self.conn.close()


class TestHeartbeat(OpsBase):
    def test_renews_lease_with_independent_connection(self):
        from publisher.gateway import queue
        from publisher.approval import issue_token
        c = queue.create_content(self.conn, "心跳标题", "正文")
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn)
        tid = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)["task_ids"][0]["task_id"]
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=2)
        hb = Heartbeat(self.cfg, tid, t["lease_token"], 3).start()  # interval=1s
        try:
            time.sleep(1.35)
        finally:
            hb.stop()
        self.assertGreaterEqual(hb.renewals, 1)
        self.assertIsNone(hb.last_error)
        self.assertIsNotNone(db.get_task(self.conn, tid)["heartbeat_at"])

    def test_stop_terminates_thread(self):
        hb = Heartbeat(self.cfg, "fake", "tok", 300).start()
        hb.stop()
        self.assertFalse(hb._thread.is_alive())

    def test_worker_process_starts_and_stops_heartbeat(self):
        from publisher.gateway import queue
        from publisher.approval import issue_token
        from publisher.adapters.base import AdapterRegistry
        c = queue.create_content(self.conn, "标题", "正文")
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn)
        queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)
        r = AdapterRegistry(); r.register(FakeAdapter())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=r)
        self.assertEqual(w.tick()["processed"][0]["result"], "SUCCESS")
        self.assertFalse(any(t.name == "lease-heartbeat" and t.is_alive()
                             for t in __import__("threading").enumerate()))
        self.assertTrue(w.stop()["stopping"])
        self.assertTrue(w.tick().get("stopping"))


class TestCooldown(OpsBase):
    def test_exponential_account_level(self):
        d1 = apply_cooldown(self.cfg, self.conn, self.acc, kind="RATE_LIMIT", base_seconds=100)
        self.assertEqual(d1["seconds"], 100)
        d2 = apply_cooldown(self.cfg, self.conn, self.acc, kind="RATE_LIMIT", base_seconds=100)
        self.assertEqual(d2["seconds"], 200)
        a = db.get_account(self.conn, self.acc)
        self.assertEqual(a["risk_score"], 2)
        self.assertGreater(db.cooldown_remaining(a), 0)
        # 时钟回拨 / 非法值按已过处理
        self.assertEqual(db.cooldown_remaining({"cooldown_until": "garbage"}), 0)

    def test_limits_check_blocks_cooled_account(self):
        from publisher.adapters.base import AdapterRegistry
        db.set_cooldown(self.conn, self.acc, 3600, reason="风控")
        r = AdapterRegistry(); r.register(FakeAdapter())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=r)
        ok, reason = w.limits_check(db.get_account(self.conn, self.acc))
        self.assertFalse(ok)
        self.assertIn("冷却", reason)
        db.clear_cooldown(self.conn, self.acc)
        self.assertTrue(w.limits_check(db.get_account(self.conn, self.acc))[0])

    def test_mark_need_login_sets_short_cooldown(self):
        from publisher.account.health import mark_need_login
        mark_need_login(self.cfg, self.conn, self.reg, self.acc, "302 登录页")
        a = db.get_account(self.conn, self.acc)
        self.assertEqual(a["status"], "NEED_LOGIN")
        self.assertGreater(db.cooldown_remaining(a), 0)


class TestBackupAndExport(OpsBase):
    def test_backup_api_snapshot_is_readable(self):
        db.audit(self.conn, "tester", "unit", None, {"cookie": "SECRET", "safe": "ok"})
        r = db.backup_db(self.cfg, self.conn)
        self.assertTrue(r["ok"])
        p = Path(r["path"])
        self.assertTrue(p.exists())
        import sqlite3
        c = sqlite3.connect(str(p))
        names = {x[0] for x in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("publish_tasks", names)
        self.assertIn("effects", names)
        self.assertGreaterEqual(c.execute("SELECT count(*) FROM audit_log").fetchone()[0], 2)
        c.close()
        self.assertFalse(db.backup_db(self.cfg, self.conn, target=p)["ok"])  # 不覆盖

    def test_export_audit_redacts(self):
        db.audit(self.conn, "tester", "unit", None,
                 {"SESSDATA": "should_not_appear", "safe": "visible"})
        dest = self.root / "audit.jsonl"
        r = db.export_audit(self.conn, dest)
        self.assertTrue(r["ok"])
        lines = [json.loads(x) for x in dest.read_text(encoding="utf-8").splitlines()]
        self.assertGreaterEqual(len(lines), 1)
        text = dest.read_text(encoding="utf-8")
        self.assertNotIn("should_not_appear", text)
        self.assertIn("visible", text)
        self.assertIn("[REDACTED]", text)


class TestSelectorVersioning(OpsBase):
    def test_specs_have_identity(self):
        for p in (ZHIHU_SPEC, BILI_SPEC):
            s = load_spec(p)
            ident = spec_identity(s)
            self.assertEqual(ident["schema_version"], 1)
            self.assertEqual(ident["selector_policy"], "css_only")
            # 未在本环境核对过真实页面/CLI，必须显式标注未验证，不伪造日期
            self.assertFalse(ident["verified"])
            self.assertIsNone(ident["last_verified"])
            self.assertTrue(ident["platform"])
            self.assertTrue(ident["form"])

    def test_rejects_bad_schema_and_js_selector(self):
        tmp = self.root / "bad.yaml"
        tmp.write_text("schema_version: 9\nlast_verified: '2026'\nselector_policy: css_only\n"
                       "platform: zhihu\nform: article\n", encoding="utf-8")
        with self.assertRaises(SpecError):
            load_spec(tmp)
        tmp.write_text(tmp.read_text(encoding="utf-8").replace("schema_version: 9", "schema_version: 1")
                       .replace("css_only", "js_any"), encoding="utf-8")
        with self.assertRaises(SpecError):
            load_spec(tmp)
        with self.assertRaises(SpecError):
            assert_css_selector("javascript:alert(1)")
        self.assertEqual(assert_css_selector("[contenteditable='true']"), "[contenteditable='true']")

    def test_diagnosis_carries_spec_identity(self):
        from publisher.adapters.base import Draft
        from publisher.adapters.zhihu_article import ZhihuArticleAdapter
        from publisher.errors import SelectorChanged
        from test_adapter_contract import FakeCtx, FakePage
        a = ZhihuArticleAdapter(cfg=self.cfg)
        page = FakePage()
        page.wait_for_selector = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("x"))
        with self.assertRaises(SelectorChanged) as cm:
            a.publish(FakeCtx(page), a.prepare(Draft(title="标题", body="正文")), dry_run=True)
        info = json.loads(Path(cm.exception.detail["dom_summary"]).read_text(encoding="utf-8"))
        self.assertEqual(info["spec"]["schema_version"], 1)
        self.assertEqual(info["selector_file"], "zhihu.article.yaml")
        self.assertIn("hint", cm.exception.detail)


class TestProfileCheck(OpsBase):
    def _profile(self):
        a = db.get_account(self.conn, self.acc)
        p = Path(a["profile_dir"]); p.mkdir(parents=True, exist_ok=True)
        return p

    def test_ok_without_singleton_files(self):
        r = inspect(self.cfg, self.conn, self.reg, degrade=False)
        self.assertEqual(len(r["accounts"]), 4)
        self.assertEqual([x for x in r["accounts"] if x["verdict"] != "OK"], [])
        self.assertEqual(r["degraded"], [])

    def test_owner_write_and_clear(self):
        p = self._profile()
        f = write_owner(self.cfg, self.acc, str(p))
        self.assertTrue(f.exists())
        owner = json.loads(f.read_text(encoding="utf-8"))
        self.assertEqual(owner["pid"], __import__("os").getpid())
        clear_owner(self.cfg, self.acc)
        self.assertFalse(owner_path(self.cfg, self.acc).exists())

    def test_orphan_degrades_but_never_deletes(self):
        p = self._profile()
        lock = p / "SingletonLock"
        lock.write_text("stale", encoding="utf-8")
        own = owner_path(self.cfg, self.acc)
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text(json.dumps({"pid": 99999999, "profile_dir": str(p),
                                  "started_at": 0}), encoding="utf-8")
        r = inspect(self.cfg, self.conn, self.reg)
        item = [x for x in r["accounts"] if x["account_id"] == self.acc][0]
        self.assertEqual(item["verdict"], "ORPHAN_OWNER")
        self.assertIn(self.acc, r["degraded"])
        self.assertEqual(db.get_account(self.conn, self.acc)["status"], "NEED_PROFILE_RECOVERY")
        # 铁律：只报告，不删除任何 Singleton* 文件
        self.assertTrue(lock.exists())
        self.assertEqual(item["singleton_files"], ["SingletonLock"])
        # 降级账号不会被 worker 取走
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)
        out = clear_recovery(self.cfg, self.conn, self.reg, self.acc)
        self.assertTrue(out["ok"])
        self.assertEqual(db.get_account(self.conn, self.acc)["status"], "OK")
        self.assertFalse(own.exists())
        self.assertTrue(lock.exists())  # 仍需人工清理

    def test_active_owner_is_conservative(self):
        p = self._profile()
        (p / "SingletonLock").write_text("active", encoding="utf-8")
        write_owner(self.cfg, self.acc, str(p))  # 自己进程，cmdline 不含该 profile
        r = inspect(self.cfg, self.conn, self.reg)
        item = [x for x in r["accounts"] if x["account_id"] == self.acc][0]
        self.assertIn(item["verdict"], ("HOLDER_UNCERTAIN", "ACTIVE"))
        self.assertEqual(r["degraded"], [])


if __name__ == "__main__":
    unittest.main()
