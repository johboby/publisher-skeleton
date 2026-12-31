"""v0.6 测试：配置修复、账号策略、审批差异、回查匹配、可见性、灾备演练。"""
import json
import unittest
from pathlib import Path

import yaml

from _util import make_sandbox
from publisher import db
from publisher.adapters.base import AdapterRegistry
from publisher.approval import issue_token, verify_token
from publisher.config import load_config
from publisher.gateway import policy, queue, verify
from publisher.gateway.approval_view import (build_challenge, payload_digest,
                                             prior_challenge, render)
from publisher.gateway.worker import Worker
from test_worker import FakeAdapter, FakeSM


class CompletionBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.acc = "acct_zhihu_001"
        self.reg.set_status(self.acc, "OK")

    def tearDown(self): self.conn.close()

    def content(self, title="完善度标题", **kw):
        return queue.create_content(self.conn, title, kw.get("body", "# 小节\n正文"),
                                    tags=kw.get("tags", ["A", "B"]),
                                    metadata=kw.get("metadata"))

    def enqueue(self, c, ids=None, mode=None):
        ids = ids or [self.acc]
        tok = issue_token(self.cfg, c["content_hash"], ids, conn=self.conn,
                          publish_mode=mode)
        return queue.enqueue(self.conn, self.cfg, c["id"], ids, tok,
                             publish_mode=mode)


class TestConfigFix(CompletionBase):
    def test_publish_mode_is_read_from_config(self):
        cfg = load_config()
        self.assertIn("mode", cfg.publish)
        self.assertEqual(cfg.g("publish", "mode", "draft"), "draft")
        # 改文件后必须真的生效（v0.5 的 bug：Config 缺 publish 字段）
        p = self.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["publish"]["mode"] = "live"
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        self.assertEqual(load_config().g("publish", "mode"), "live")


class TestAccountPolicy(CompletionBase):
    def test_normalize_rejects_invalid(self):
        self.assertEqual(policy.normalize({})["max_visibility"], "public")
        self.assertEqual(policy.normalize({"max_visibility": "only_self"})["allow_public"], False)
        with self.assertRaises(ValueError):
            policy.normalize({"max_visibility": "anyone"})
        # 未知键被丢弃，防止配置注入任意 JSON
        self.assertNotIn("evil", policy.normalize({"evil": "x"}))

    def test_registry_syncs_policy(self):
        self.reg.sync_from_yaml()
        p = policy.effective(db.get_account(self.conn, "acct_zhihu_002"))
        self.assertEqual(p["max_visibility"], "draft")
        self.assertEqual(policy.effective(db.get_account(self.conn, "acct_bili_002"))["max_visibility"],
                         "only_self")

    def test_enqueue_rejects_policy_violation(self):
        self.reg.sync_from_yaml()
        self.reg.set_status("acct_zhihu_002", "OK")
        c = self.content()
        r = self.enqueue(c, ["acct_zhihu_002"], mode="live")
        self.assertEqual(r["code"], "POLICY_REJECTED")
        self.assertIn("禁止", r["message"])
        self.assertEqual(len(db.list_tasks(self.conn)), 0)

    def test_draft_allowed_for_restricted_account(self):
        self.reg.sync_from_yaml()
        self.reg.set_status("acct_zhihu_002", "OK")
        c = self.content()
        r = self.enqueue(c, ["acct_zhihu_002"], mode="draft")
        self.assertEqual(r["code"], "OK")
        self.assertEqual(len(r["task_ids"]), 1)

    def test_policy_change_invalidates_token(self):
        c = self.content()
        ch = build_challenge(self.conn, self.cfg, queue.get_content(self.conn, c["id"]),
                             [self.acc], "draft")
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn,
                          challenge=ch)
        pd = payload_digest(queue.get_content(self.conn, c["id"]))
        self.assertTrue(verify_token(self.cfg, tok, c["content_hash"], [self.acc],
                                    conn=self.conn, payload_digest=pd)[0])
        db.set_policy(self.conn, self.acc, policy.normalize({"max_visibility": "draft"}))
        ok, reason = verify_token(self.cfg, tok, c["content_hash"], [self.acc],
                                  conn=self.conn, payload_digest=pd)
        self.assertFalse(ok)
        self.assertIn("策略", reason)

    def test_worker_second_check(self):
        c = self.content()
        r = self.enqueue(c)
        tid = r["task_ids"][0]["task_id"]
        # 任务按 live 审批入队，之后策略收紧：worker 必须二次拒绝执行
        self.conn.execute("UPDATE publish_tasks SET publish_mode='live' WHERE id=?", (tid,))
        self.conn.commit()
        db.set_policy(self.conn, self.acc, policy.normalize({"max_visibility": "draft"}))
        reg = AdapterRegistry(); reg.register(FakeAdapter())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=reg)
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "FAILED")
        self.assertEqual(db.get_task(self.conn, tid)["error_code"], "CONTENT_REJECTED")

    def test_bilibili_draft_is_only_self_not_draft(self):
        """B站没有草稿：draft 模式实际是仅自己可见投稿，不能绕过 only_self 上限。"""
        self.assertEqual(policy.requested_visibility("draft", "bilibili"), "only_self")
        self.assertEqual(policy.requested_visibility("draft", "zhihu"), "draft")
        meta = {"is_only_self": False}
        self.assertEqual(policy.requested_visibility("draft", "bilibili", metadata=meta), "public")
        db.set_policy(self.conn, "acct_bili_002", policy.normalize({"max_visibility": "draft"}))
        self.reg.set_status("acct_bili_002", "OK")
        c = self.content()
        r = self.enqueue(c, ["acct_bili_002"], mode="draft")
        self.assertEqual(r["code"], "POLICY_REJECTED")

    def test_policy_digest_is_stable(self):
        d1 = policy.policy_digest([self.acc], self.conn)
        db.set_cooldown(self.conn, self.acc, 60)   # 非策略变更
        self.assertEqual(policy.policy_digest([self.acc], self.conn), d1)
        db.set_policy(self.conn, self.acc, policy.normalize({"max_visibility": "only_self"}))
        self.assertNotEqual(policy.policy_digest([self.acc], self.conn), d1)


class TestApprovalChallenge(CompletionBase):
    def test_challenge_contents_and_render(self):
        cover = self.root / "c.jpg"; cover.write_bytes(b"cover-bytes")
        c = queue.create_content(self.conn, "标题", "# 小节\n**粗体** [链接](https://x.com)",
                                 tags=["A"], cover=str(cover))
        row = queue.get_content(self.conn, c["id"])
        ch = build_challenge(self.conn, self.cfg, row, [self.acc], "draft")
        n = ch["normalized"]
        self.assertEqual(n["title"], "标题")
        self.assertNotIn("**", n["summary"])
        self.assertNotIn("https://x.com", n["summary"])
        self.assertEqual(len(n["cover_sha256_16"]), 16)
        self.assertEqual(n["tags"], ["A"])
        self.assertEqual(ch["accounts"][0]["display_name"], "我的知乎主号")
        self.assertEqual(ch["policy_digest"], policy.policy_digest([self.acc], self.conn))
        self.assertTrue(ch["expected_effects"])
        text = render(ch)
        self.assertIn("规范化标题", text)
        self.assertIn("预计副作用", text)
        self.assertNotIn("<p>", text)

    def test_diff_against_prior(self):
        c = self.content(title="旧标题")
        row = queue.get_content(self.conn, c["id"])
        ch1 = build_challenge(self.conn, self.cfg, row, [self.acc], "draft")
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn, challenge=ch1)
        prior = prior_challenge(self.conn, c["content_hash"])
        self.assertEqual(prior["normalized"]["title"], "旧标题")
        ch2 = build_challenge(self.conn, self.cfg, row, [self.acc], "live", prior=prior)
        self.assertIn("publish_mode", ch2["diff"])
        self.assertEqual(ch2["diff"]["publish_mode"]["before"], "draft")
        self.assertEqual(ch2["diff"]["publish_mode"]["after"], "live")
        self.assertIn("!! 与上次审批存在差异", render(ch2))
        # 旧令牌仍可消费，但模式不匹配会被拒（双重保险）
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok, publish_mode="live")
        self.assertEqual(r["code"], "APPROVAL_REJECTED")


class TestVerifyMatcher(CompletionBase):
    def test_requires_two_strong_fields(self):
        exp = {"title": "我的视频", "resource_id": "BV1xx411c7mD", "window_seconds": 3600}
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        weak = {"resource_id": "BV1xx411c7mD", "state": "PUBLIC"}
        r = verify.match(weak, exp)
        self.assertFalse(r["matched"])
        self.assertEqual(r["visibility"], "UNKNOWN")
        strong = {"resource_id": "BV1xx411c7mD", "title_hash": verify.title_hash("我的视频"),
                  "published_at": now, "state": "ONLY_SELF"}
        r = verify.match(strong, exp)
        self.assertTrue(r["matched"])
        self.assertEqual(set(r["strong_fields"]), {"resource_id", "title_hash", "time_window"})
        self.assertEqual(r["visibility"], "ONLY_SELF")

    def test_same_title_old_video_not_matched(self):
        exp = {"title": "我的视频", "window_seconds": 600}
        old = {"title_hash": verify.title_hash("我的视频"),
               "published_at": "2020-01-01T00:00:00+00:00", "state": "PUBLIC"}
        self.assertFalse(verify.match(old, exp)["matched"])

    def test_visibility_from_result(self):
        self.assertEqual(verify.visibility_from_result({"executed": False}, "draft"), "UNKNOWN")
        self.assertEqual(verify.visibility_from_result({"executed": True, "state": "ONLY_SELF"}, "live"),
                         "ONLY_SELF")
        self.assertEqual(verify.visibility_from_result({"executed": True, "state": "审核中"}, "live"),
                         "REVIEWING")
        self.assertEqual(verify.visibility_from_result({"executed": True, "state": "PENDING"}, "live"),
                         "SUBMITTED")
        self.assertEqual(verify.visibility_from_result({"executed": True, "state": "OPEN"}, "live"),
                         "PUBLIC")
        self.assertEqual(verify.visibility_from_result({"executed": True, "is_only_self": True}, "draft"),
                         "ONLY_SELF")
        # is_only_self 优先于 PENDING，不把仅自己可见误写成「已提交」
        self.assertEqual(verify.visibility_from_result(
            {"executed": True, "is_only_self": True, "state": "PENDING"}, "live"), "ONLY_SELF")
        self.assertTrue(verify.is_public("PUBLIC"))
        self.assertFalse(verify.is_public("ONLY_SELF"))

    def test_success_writes_visibility_not_just_success(self):
        c = self.content()
        self.enqueue(c)
        reg = AdapterRegistry(); reg.register(FakeAdapter())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=reg)
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "SUCCESS")
        tid = db.list_tasks(self.conn)[0]["id"]
        t = db.get_task(self.conn, tid)
        self.assertIn(t["visibility"], verify.VISIBILITY_STATES)
        self.assertNotEqual(t["visibility"], "PUBLIC")   # draft 模式不谎称公开
        ev = queue.get_evidence(self.conn, tid)
        self.assertIn("visibility", ev["evidence"])

    def test_reconcile_visibility_defaults_conservative(self):
        c = self.content()
        self.enqueue(c)
        tid = db.list_tasks(self.conn)[0]["id"]
        t = db.claim_task(self.conn, tid, owner="w", lease_seconds=60)
        db.release_lease(self.conn, tid, t["lease_token"], "UNKNOWN", effect_state="SUBMITTED")
        r = queue.reconcile(self.conn, self.cfg, tid, outcome="success",
                            evidence_url="https://zhuanlan.zhihu.com/p/1")
        self.assertEqual(r["visibility"], "SUBMITTED")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "SUCCESS")
        r2 = queue.reconcile(self.conn, self.cfg, tid, outcome="success", visibility="PUBLIC")
        self.assertFalse(r2["ok"])  # 终态不可逆


class TestRestoreDrill(CompletionBase):
    def test_drill_is_readonly_and_reports(self):
        c = self.content()
        self.enqueue(c)
        bak = db.backup_db(self.cfg, self.conn)
        before = db.list_tasks(self.conn)
        r = db.restore_drill(self.cfg, Path(bak["path"]))
        self.assertTrue(r["ok"])
        self.assertEqual(r["integrity_check"], "ok")
        self.assertEqual(r["tasks"], len(before))
        self.assertEqual(r["missing_tables"], [])
        self.assertEqual(r["orphan_effects"], [])
        self.assertTrue((self.cfg.sub("drills")).exists())
        # 生产库未被演练改写
        self.assertEqual(len(db.list_tasks(self.conn)), len(before))
        self.assertFalse(db.restore_drill(self.cfg, Path("/no/such/file"))["ok"])

    def test_drill_detects_success_without_verified_effect(self):
        c = self.content()
        self.enqueue(c)
        tid = db.list_tasks(self.conn)[0]["id"]
        t = db.claim_task(self.conn, tid, owner="w", lease_seconds=60)
        db.release_lease(self.conn, tid, t["lease_token"], "SUCCESS", effect_state="PREPARED")
        db.set_effect_state(self.conn, t["idempotency_key"], "PREPARED")
        bak = db.backup_db(self.cfg, self.conn)
        r = db.restore_drill(self.cfg, Path(bak["path"]))
        self.assertFalse(r["ok"])
        self.assertIn(tid, r["success_unverified"])


if __name__ == "__main__":
    unittest.main()
