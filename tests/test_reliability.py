"""v0.4 可靠性回归：租约 fencing、reaper 语义、恢复闭环、令牌单次、证据裁决。"""
import unittest
from datetime import datetime, timedelta, timezone

from _util import make_sandbox
from publisher import db
from publisher.adapters.base import AdapterRegistry, Draft, PublishResult
from publisher.approval import issue_token, revoke_token, verify_token
from publisher.errors import RateLimited, SelectorChanged
from publisher.gateway import queue
from publisher.gateway.worker import Worker

# 复用 test_worker 的桩
from test_worker import FakeAdapter, FakeSM


class ReliabilityTestBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.acc = "acct_zhihu_001"
        self.reg.set_status(self.acc, "OK")

    def tearDown(self): self.conn.close()

    def enqueue(self):
        c = queue.create_content(self.conn, "可靠性标题", "# 小节\n正文")
        token = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn)
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], token)
        return r["task_ids"][0]["task_id"], c

    def expire_lease(self, task_id):
        t = db.get_task(self.conn, task_id)
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.conn.execute("UPDATE publish_tasks SET lease_until=? WHERE id=?", (past, task_id))
        self.conn.commit()

    def worker(self, adapter=None):
        r = AdapterRegistry()
        a = adapter or FakeAdapter()
        r.register(a)
        return Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=r), a


class TestLeaseAndFencing(ReliabilityTestBase):
    def test_claim_requires_queued_and_version(self):
        tid, _ = self.enqueue()
        claimed = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], "LEASED")
        self.assertTrue(claimed["lease_token"])
        # 二次认领失败（状态非 QUEUED）
        self.assertIsNone(db.claim_task(self.conn, tid, owner="w2", lease_seconds=60))

    def test_transition_fences_old_version(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        self.assertTrue(db.transition(self.conn, tid, t["lease_token"], t["version"], "RUNNING"))
        # 旧 version 迁移必须失败
        self.assertFalse(db.transition(self.conn, tid, t["lease_token"], t["version"], "FAILED"))
        # 错误 token 也不能迁移
        fresh = db.get_task(self.conn, tid)
        self.assertFalse(db.transition(self.conn, tid, "wrong", fresh["version"], "FAILED"))
        self.assertEqual(db.get_task(self.conn, tid)["status"], "RUNNING")

    def test_renew_lease(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=1)
        self.assertTrue(db.renew_lease(self.conn, tid, t["lease_token"], 600))
        self.assertGreater(db.get_task(self.conn, tid)["lease_until"], db.now())
        self.assertIsNotNone(db.get_task(self.conn, tid)["heartbeat_at"])

    def test_release_lease_clears_fields(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        self.assertTrue(db.release_lease(self.conn, tid, t["lease_token"], "QUEUED"))
        x = db.get_task(self.conn, tid)
        self.assertIsNone(x["lease_token"])
        self.assertIsNone(x["owner"])
        self.assertEqual(x["status"], "QUEUED")


class TestReaper(ReliabilityTestBase):
    def test_running_before_submit_is_safe_to_requeue(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        db.transition(self.conn, tid, t["lease_token"], t["version"], "RUNNING")
        self.expire_lease(tid)
        out = db.reap_expired_leases(self.conn)
        self.assertEqual(out[0]["to"], "QUEUED")
        self.assertIsNone(db.get_task(self.conn, tid)["lease_token"])

    def test_verifying_after_submit_goes_unknown_not_requeued(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        db.transition(self.conn, tid, t["lease_token"], t["version"], "VERIFYING",
                      effect_state="SUBMITTED")
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        self.expire_lease(tid)
        out = db.reap_expired_leases(self.conn)
        self.assertEqual(out[0]["to"], "UNKNOWN")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "UNKNOWN")
        self.assertEqual(db.get_effect(self.conn, t["idempotency_key"])["state"], "UNKNOWN")
        # 关键：UNKNOWN 任务不可被取走执行
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)

    def test_tick_reaps_before_claiming(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="dead", lease_seconds=60)
        db.transition(self.conn, tid, t["lease_token"], t["version"], "RUNNING")
        self.expire_lease(tid)
        w, _ = self.worker()
        out = w.tick()
        self.assertEqual(len(out["reaped"]), 1)
        self.assertEqual(out["processed"][0]["result"], "SUCCESS")


class TestLoginRecovery(ReliabilityTestBase):
    def test_requeue_needs_login_tasks(self):
        tid, _ = self.enqueue()
        # 模拟 worker 判定登录失效
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        db.release_lease(self.conn, tid, t["lease_token"], "NEED_LOGIN", error_code="AUTH_EXPIRED")
        self.reg.set_status(self.acc, "NEED_LOGIN")
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)
        ids = db.requeue_account_tasks(self.conn, self.acc)
        self.assertEqual(ids, [tid])
        x = db.get_task(self.conn, tid)
        self.assertEqual(x["status"], "QUEUED")
        self.assertIsNone(x["error_code"])
        self.assertIsNone(x["lease_token"])
        self.assertEqual(x["idempotency_key"], t["idempotency_key"])  # 复用业务键，不新建任务
        self.assertEqual(len(db.list_tasks(self.conn)), 1)
        self.assertEqual(db.get_effect(self.conn, t["idempotency_key"])["state"], "PREPARED")

    def test_submitted_task_recovery_goes_unknown(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        db.release_lease(self.conn, tid, t["lease_token"], "NEED_LOGIN", effect_state="SUBMITTED")
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        db.requeue_account_tasks(self.conn, self.acc)
        self.assertEqual(db.get_task(self.conn, tid)["status"], "UNKNOWN")


class TestApprovalHardening(ReliabilityTestBase):
    def test_single_use_and_mode_binding(self):
        chash = "a" * 64
        tok = issue_token(self.cfg, chash, [self.acc], conn=self.conn, publish_mode="draft")
        self.assertEqual(verify_token(self.cfg, tok, chash, [self.acc], conn=self.conn,
                                     consume=True)[0], True)
        ok, reason = verify_token(self.cfg, tok, chash, [self.acc], conn=self.conn, consume=True)
        self.assertFalse(ok)
        self.assertIn("单次", reason)
        # 发布模式改变必须重新审批
        tok2 = issue_token(self.cfg, chash, [self.acc], conn=self.conn, publish_mode="draft")
        self.assertFalse(verify_token(self.cfg, tok2, chash, [self.acc], conn=self.conn,
                                      publish_mode="live")[0])

    def test_revoke(self):
        chash = "b" * 64
        tok = issue_token(self.cfg, chash, [self.acc], conn=self.conn)
        self.assertTrue(revoke_token(self.cfg, token=tok, conn=self.conn)["ok"])
        self.assertFalse(verify_token(self.cfg, tok, chash, [self.acc], conn=self.conn)[0])
        tok2 = issue_token(self.cfg, chash, [self.acc], conn=self.conn)
        revoke_token(self.cfg, all_tokens=True, conn=self.conn)
        self.assertFalse(verify_token(self.cfg, tok2, chash, [self.acc], conn=self.conn)[0])

    def test_enqueue_rolls_back_on_failure(self):
        tid, c = self.enqueue()
        # 令牌已消费；再用新令牌入队应命中幂等而不新增 effect
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn)
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)
        self.assertEqual(len(r["duplicates"]), 1)
        self.assertEqual(len(db.list_effects(self.conn)), 1)


class TestReconcile(ReliabilityTestBase):
    def _make_unknown(self):
        tid, _ = self.enqueue()
        t = db.claim_task(self.conn, tid, owner="w1", lease_seconds=60)
        db.set_effect_state(self.conn, t["idempotency_key"], "SUBMITTED")
        db.release_lease(self.conn, tid, t["lease_token"], "UNKNOWN", effect_state="SUBMITTED",
                         error_code="LEASE_EXPIRED")
        return tid

    def test_success_requires_url_evidence(self):
        tid = self._make_unknown()
        r = queue.reconcile(self.conn, self.cfg, tid, outcome="success")
        self.assertEqual(r["code"], "EVIDENCE_REQUIRED")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "UNKNOWN")
        r = queue.reconcile(self.conn, self.cfg, tid, outcome="success",
                            evidence_url="https://zhuanlan.zhihu.com/p/123")
        self.assertTrue(r["ok"])
        self.assertEqual(db.get_task(self.conn, tid)["status"], "SUCCESS")
        self.assertEqual(db.get_effect(self.conn, db.get_task(self.conn, tid)["idempotency_key"])["state"], "VERIFIED")

    def test_requeue_forbidden_after_submit(self):
        tid = self._make_unknown()
        r = queue.reconcile(self.conn, self.cfg, tid, outcome="requeue")
        self.assertEqual(r["code"], "SUBMIT_BOUNDARY_CROSSED")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "UNKNOWN")

    def test_cancel_respects_boundary(self):
        tid = self._make_unknown()
        r = queue.cancel_task(self.conn, tid)
        self.assertEqual(r["code"], "CANCEL_REQUESTED_VERIFYING")
        import uuid
        c = queue.create_content(self.conn, "另一个标题" + uuid.uuid4().hex[:6], "正文")
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn)
        r2 = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)
        tid2 = r2["task_ids"][0]["task_id"]
        self.assertEqual(queue.cancel_task(self.conn, tid2)["status"], "CANCELLED")

    def test_evidence_bundle(self):
        tid = self._make_unknown()
        ev = queue.get_evidence(self.conn, tid)
        self.assertEqual(ev["effect"]["state"], "SUBMITTED")
        self.assertEqual(ev["effect_state"], "SUBMITTED")


class TestCommitBoundary(ReliabilityTestBase):
    def test_failure_before_commit_retries(self):
        tid, _ = self.enqueue()
        w, _ = self.worker(FakeAdapter(exc=RateLimited("操作过于频繁")))
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "RETRY_WAIT")
        self.assertEqual(out["backoff_seconds"], 1800)
        self.assertEqual(db.get_effect(self.conn, db.get_task(self.conn, tid)["idempotency_key"])["state"], "PREPARED")

    def test_failure_after_commit_goes_unknown(self):
        tid, _ = self.enqueue()
        w, _ = self.worker(FakeAdapter(exc=RateLimited("操作过于频繁"), commit_before_exc=True))
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "UNKNOWN")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "UNKNOWN")
        self.assertEqual(db.get_effect(self.conn, db.get_task(self.conn, tid)["idempotency_key"])["state"], "UNKNOWN")
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)

    def test_selector_changed_before_commit_is_terminal(self):
        tid, _ = self.enqueue()
        w, _ = self.worker(FakeAdapter(exc=SelectorChanged("未命中")))
        self.assertEqual(w.tick()["processed"][0]["result"], "FAILED")

    def test_success_marks_effect_verified(self):
        tid, _ = self.enqueue()
        w, a = self.worker()
        self.assertEqual(w.tick()["processed"][0]["result"], "SUCCESS")
        t = db.get_task(self.conn, tid)
        self.assertEqual(t["effect_state"], "VERIFIED")
        e = db.get_effect(self.conn, t["idempotency_key"])
        self.assertEqual(e["state"], "VERIFIED")
        self.assertEqual(len(a.calls), 1)


class TestAccountSerialization(ReliabilityTestBase):
    def test_claimable_returns_one_per_account(self):
        for _ in range(3):
            self.enqueue_with_nonce()
        rows = db.claimable_tasks(self.conn, limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["account_id"], self.acc)

    def enqueue_with_nonce(self):
        import uuid
        c = queue.create_content(self.conn, "标题" + uuid.uuid4().hex[:6], "正文")
        tok = issue_token(self.cfg, c["content_hash"], [self.acc], conn=self.conn)
        return queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], tok)

    def test_adapter_factory_creates_new_instance_per_task(self):
        made = []
        class Fresh:
            key, platform, form = "zhihu.article", "zhihu", "article"
            needs_browser = False
            mode = "draft"
            def __init__(self, cfg=None, mode="draft"): made.append(self)
            def check_auth(self, ctx): return True
            def prepare(self, raw): return Draft(title=raw.title, body="<p>ok</p>")
            def publish(self, ctx, d, dry_run=False, on_commit=None):
                if on_commit: on_commit()
                return PublishResult(url="https://zhuanlan.zhihu.com/p/new")
            def verify(self, ctx, r): return True
        self.enqueue_with_nonce()
        self.enqueue_with_nonce()
        # 关闭同账号间隔限制，专注验证「每任务独立适配器实例」
        self.conn.execute("UPDATE accounts SET min_interval=0 WHERE id=?", (self.acc,))
        self.conn.commit()
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(),
                   adapter_factory=lambda p, f, m: Fresh(cfg=self.cfg, mode=m))
        # 账号串行：单轮只处理一个
        w.tick()
        self.assertEqual(len(made), 1)
        w.tick()
        self.assertEqual(len(made), 2)
        self.assertIsNot(made[0], made[1])


if __name__ == "__main__":
    unittest.main()
