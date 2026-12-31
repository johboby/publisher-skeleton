"""v0.8 完善项回归测试：每项对应一次可复现的缺陷或不变量。"""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from _util import make_sandbox
from publisher import db
from publisher.adapters.base import AdapterRegistry, Draft, PublishResult
from publisher.adapters.registry import configure
from publisher.approval import issue_token, verify_token
from publisher.errors import AuthExpired
from publisher.gateway import queue
from publisher.gateway.worker import Worker
from test_worker import FakeSM


class RefineBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.cfg.bilibili = {"type": "mock", "enabled": True}
        self.acc = "acct_bili_001"
        self.reg.set_status(self.acc, "OK")

    def tearDown(self): self.conn.close()

    def video(self):
        p = self.root / "c.mp4"
        p.write_bytes(b"x" * 32)
        return str(p)

    def content(self, title="完善用例", **kw):
        return queue.create_content(self.conn, title, "简介",
                                    media=kw.get("media", [self.video()]),
                                    tags=kw.get("tags", ["A"]),
                                    metadata=kw.get("metadata", {}))

    def token(self, c, ids=None):
        return issue_token(self.cfg, c["content_hash"], ids or [self.acc], conn=self.conn)


class TestB01CrossedAuthExpired(RefineBase):
    """B-01 提交后登录失效：任务 UNKNOWN，账号 NEED_LOGIN，不可重新排队。"""
    def test_task_unknown_account_need_login(self):
        class A:
            key, platform, form = "bilibili.video", "bilibili", "video"
            needs_browser = False
            def __init__(self, cfg=None, mode="draft"): self.mode = mode
            def check_auth(self, ctx): return True
            def prepare(self, raw): return Draft(title=raw.title, body="简介", media=raw.media)
            def publish(self, ctx, d, dry_run=False, on_commit=None):
                if on_commit: on_commit()
                raise AuthExpired("verify 时登录态失效")
            def verify(self, ctx, r): return True
            def bind_account(self, x): pass
        c = self.content()
        tok = self.token(c)
        tid = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)["task_ids"][0]["task_id"]
        ar = AdapterRegistry(); ar.register(A())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=ar)
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "UNKNOWN")
        t = db.get_task(self.conn, tid)
        self.assertEqual(t["status"], "UNKNOWN")
        self.assertEqual(t["effect_state"], "SUBMITTED")
        self.assertEqual(db.get_effect(self.conn, t["idempotency_key"])["state"], "UNKNOWN")
        self.assertEqual(self.reg.get(self.acc)["status"], "NEED_LOGIN")
        # resume 后不得变成可执行任务
        from publisher.cli import _resume_one
        self.conn.execute("UPDATE accounts SET status='OK' WHERE id=?", (self.acc,))
        self.conn.commit()
        _resume_one(self.cfg, self.conn, self.reg, self.acc)
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)


class TestB02AccountConfigSync(RefineBase):
    """B-02 accounts.yaml 的版本化配置改了必须生效，且不覆盖运行时状态。"""
    def test_quota_and_enabled_updated(self):
        self.reg.sync_from_yaml()
        p = self.cfg.accounts_yaml
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        a = next(x for x in d["accounts"] if x["id"] == "acct_zhihu_001")
        a["daily_quota"] = 99
        a["min_interval"] = 777
        a["enabled"] = False
        a["display_name"] = "改名后的主号"
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        self.reg.set_status("acct_zhihu_001", "OK")
        db.set_cooldown(self.conn, "acct_zhihu_001", 600)
        self.reg.sync_from_yaml()
        x = db.get_account(self.conn, "acct_zhihu_001")
        self.assertEqual(x["daily_quota"], 99)
        self.assertEqual(x["min_interval"], 777)
        self.assertEqual(x["enabled"], 0)
        self.assertEqual(x["display_name"], "改名后的主号")
        self.assertEqual(x["status"], "OK")            # 运行时状态不被覆盖
        self.assertGreater(db.cooldown_remaining(x), 0)  # 冷却不被覆盖

    def test_status_preserved_by_init_repeat(self):
        self.reg.set_status("acct_zhihu_001", "NEED_LOGIN")
        self.reg.sync_from_yaml()
        self.assertEqual(db.get_account(self.conn, "acct_zhihu_001")["status"], "NEED_LOGIN")


class TestB03NoTasksCreated(RefineBase):
    """B-03 全部 skipped 时不消费令牌、不返回 ok=True。"""
    def test_token_survives_skips(self):
        c = self.content()
        tok = self.token(c, ["acct_zhihu_002"])   # 状态 UNKNOWN
        r = queue.enqueue(self.conn, self.cfg, c["id"], ["acct_zhihu_002"], tok)
        self.assertEqual(r["code"], "NO_TASKS_CREATED")
        self.assertFalse(r["ok"])
        self.assertEqual(len(r["skipped"]), 1)
        self.assertEqual(len(db.list_tasks(self.conn)), 0)
        self.assertTrue(verify_token(self.cfg, tok, c["content_hash"],
                                     ["acct_zhihu_002"], conn=self.conn)[0])
        # 账号修好后同一令牌仍可入队
        self.reg.set_status("acct_zhihu_002", "OK")
        self.assertEqual(queue.enqueue(self.conn, self.cfg, c["id"],
                                       ["acct_zhihu_002"], tok)["code"], "OK")


class TestB04ScheduleValidation(RefineBase):
    """B-04 定时值必须规范化为可比较的 UTC ISO，非法值明确拒绝。"""
    def test_normalize_variants(self):
        self.assertIsNone(queue.normalize_schedule_at(None))
        self.assertIsNone(queue.normalize_schedule_at(""))
        self.assertEqual(queue.normalize_schedule_at("2026-12-31T10:00:00Z"),
                         "2026-12-31T10:00:00+00:00")
        self.assertEqual(queue.normalize_schedule_at("2026-12-31T10:00:00+08:00"),
                         "2026-12-31T02:00:00+00:00")
        self.assertEqual(queue.normalize_schedule_at("2026-12-31T10:00:00"),
                         "2026-12-31T10:00:00+00:00")
        self.assertEqual(queue.normalize_schedule_at("明天下午"), "INVALID")

    def test_bad_schedule_rejected(self):
        c = self.content()
        tok = self.token(c)
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok,
                          schedule_at="明天下午")
        self.assertEqual(r["code"], "BAD_SCHEDULE_AT")
        self.assertEqual(len(db.list_tasks(self.conn)), 0)
        self.assertTrue(verify_token(self.cfg, tok, c["content_hash"], [self.acc],
                                    conn=self.conn)[0])

    def test_valid_schedule_is_comparable(self):
        c = self.content()
        tok = self.token(c)
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok,
                          schedule_at=future)
        tid = r["task_ids"][0]["task_id"]
        t = db.get_task(self.conn, tid)
        self.assertTrue(t["next_run_at"].endswith("+00:00"))
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)   # 未来时间不被认领
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.conn.execute("UPDATE publish_tasks SET next_run_at=? WHERE id=?", (past, tid))
        self.conn.commit()
        self.assertEqual(len(db.claimable_tasks(self.conn)), 1)


class TestB05LoginSessions(RefineBase):
    """B-05 登录会话不堆积、完成后收敛。"""
    def test_expire_and_supersede(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        conn = self.conn
        conn.execute("INSERT INTO login_sessions (id,account_id,state,created_at,expires_at) VALUES (?,?,?,?,?)",
                     ("s_old", "acct_zhihu_001", "WAITING_HUMAN", db.now(), past))
        conn.execute("INSERT INTO login_sessions (id,account_id,state,created_at,expires_at) VALUES (?,?,?,?,?)",
                     ("s_future", "acct_zhihu_001", "WAITING_HUMAN", db.now(),
                      (datetime.now(timezone.utc) + timedelta(seconds=600)).isoformat()))
        conn.commit()
        n = db.expire_login_sessions(conn, "acct_zhihu_001")
        self.assertEqual(n, 1)
        states = dict(conn.execute("SELECT id,state FROM login_sessions").fetchall())
        self.assertEqual(states["s_old"], "EXPIRED")
        self.assertEqual(states["s_future"], "WAITING_HUMAN")

    def test_mcp_request_login_supersedes(self):
        import io
        import sys
        import types
        from contextlib import redirect_stdout
        from unittest.mock import patch
        # 本环境无 fastmcp 实装：注入最小桩，验证的是 MCP 工具的业务逻辑
        stub = types.ModuleType("fastmcp")
        class _MCP:
            def __init__(self, name): self.name, self.tools = name, {}
            def tool(self, fn): self.tools[fn.__name__] = fn; return fn
            def run(self): pass
        stub.FastMCP = _MCP
        with patch.dict(sys.modules, {"fastmcp": stub}):
            import mcp_server
        with redirect_stdout(io.StringIO()):
            r1 = mcp_server.request_login("acct_zhihu_001")
            r2 = mcp_server.request_login("acct_zhihu_001")
        rows = self.conn.execute(
            "SELECT state,count(*) FROM login_sessions GROUP BY state").fetchall()
        d = {r[0]: r[1] for r in rows}
        self.assertEqual(d.get("WAITING_HUMAN"), 1)
        self.assertEqual(d.get("SUPERSEDED"), 1)
        self.assertNotEqual(r1["data"]["session_id"], r2["data"]["session_id"])
        # B站必须给 bili-login 命令
        self.assertIn("bili-login", mcp_server.request_login("acct_bili_001")["data"]["command"])


class TestB06DoctorAndEvidence(RefineBase):
    """B-06 doctor 显式暴露未核对项；裁决证据级别表述诚实。"""
    def test_doctor_reports_unverified_selectors(self):
        import io
        from contextlib import redirect_stdout
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["doctor"])
        d = json.loads(buf.getvalue())
        names = [c["check"] for c in d["checks"]]
        self.assertIn("selectors_verified", names)
        self.assertIn("login_sessions", names)
        self.assertIn("db_writable", names)
        sv = next(c for c in d["checks"] if c["check"] == "selectors_verified")
        self.assertFalse(sv["ok"])            # 本环境确实未核对
        self.assertIn("adapter-test", sv["note"])
        self.assertEqual(rc, 0)               # WARN 级不影响 doctor 通过

    def test_reconcile_evidence_level_is_honest(self):
        c = self.content()
        tok = self.token(c)
        tid = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)["task_ids"][0]["task_id"]
        t = db.claim_task(self.conn, tid, owner="d", lease_seconds=60)
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        db.release_lease(self.conn, tid, t["lease_token"], "UNKNOWN", effect_state="SUBMITTED")
        r = queue.reconcile(self.conn, self.cfg, tid, outcome="success",
                            evidence_url="https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertTrue(r["ok"])
        self.assertEqual(r["evidence_level"], "url_only_manual")
        self.assertFalse(r["strong_field_match"])
        self.assertIn("未达多强字段阈值", r["note"])
        ev = json.loads(db.get_effect(self.conn, t["idempotency_key"])["evidence"])
        self.assertIn("strong_fields", ev)
        self.assertEqual(ev["min_strong"], 2)


class TestB07EndToEnd(RefineBase):
    """B-07 真实 factory 全链路不受完善项影响。"""
    def test_real_factory(self):
        configure(self.cfg, mode="draft")
        c = self.content()
        tok = self.token(c)
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)
        self.assertEqual(r["code"], "OK")
        w = Worker(self.cfg, self.conn, self.reg)
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "SUCCESS")
        self.assertEqual(out["visibility"], "ONLY_SELF")
        self.assertEqual(db.get_task(self.conn, r["task_ids"][0]["task_id"])["publish_mode"], "draft")


if __name__ == "__main__":
    unittest.main()
