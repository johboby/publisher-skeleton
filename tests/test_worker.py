"""M3-lite worker 测试：成功链路、幂等、登录失效降级、风控退避、暂停、终态。"""
import unittest
from contextlib import contextmanager

from _util import make_sandbox
from publisher import db
from publisher.adapters.base import AdapterRegistry, Draft, PublishResult
from publisher.approval import issue_token
from publisher.errors import AuthExpired, RateLimited, SelectorChanged
from publisher.gateway import queue
from publisher.gateway.worker import Worker


class FakeAdapter:
    key = "zhihu.article"
    platform = "zhihu"
    form = "article"

    def __init__(self, exc=None, url="https://zhuanlan.zhihu.com/p/fake", commit_before_exc=False):
        self.exc, self.url, self.mode = exc, url, "draft"
        self.commit_before_exc, self.calls = commit_before_exc, []

    def check_auth(self, ctx): return True
    def prepare(self, raw: Draft): return Draft(title=raw.title, body="<p>ok</p>")
    def publish(self, ctx, d, dry_run=False, on_commit=None):
        self.calls.append(("publish", dry_run))
        if self.exc:
            if on_commit and self.commit_before_exc:
                on_commit()   # 模拟「已点提交，随后崩溃/异常」
            raise self.exc
        if on_commit:
            on_commit()
        return PublishResult(remote_id="fake", url=self.url)
    def verify(self, ctx, r): return True


class FakeSM:
    def __init__(self, exc=None): self.exc = exc; self.acquired = []
    @contextmanager
    def acquire(self, account_id, **kw):
        if self.exc:
            raise self.exc
        self.acquired.append(account_id)
        yield object()


class WorkerTestBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None  # 避免测试受当前时段影响
        self.acc_id = "acct_zhihu_001"
        self.reg.set_status(self.acc_id, "OK")
        self.adapters = AdapterRegistry()

    def tearDown(self): self.conn.close()

    def _enqueue(self):
        c = queue.create_content(self.conn, "标题", "正文")
        token = issue_token(self.cfg, c["content_hash"], [self.acc_id])
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc_id], token)
        return r["task_ids"][0]["task_id"]

    def _worker(self, adapter=None, sm_exc=None):
        self.adapters.register(adapter or FakeAdapter())
        return Worker(self.cfg, self.conn, self.reg,
                      session_manager=FakeSM(sm_exc), adapters=self.adapters)


class TestWorker(WorkerTestBase):
    def test_success_and_idempotent(self):
        tid = self._enqueue()
        w = self._worker()
        out = w.tick()
        self.assertEqual(out["processed"][0]["result"], "SUCCESS")
        t = db.get_task(self.conn, tid)
        self.assertEqual(t["status"], "SUCCESS")
        self.assertEqual(t["result_url"], "https://zhuanlan.zhihu.com/p/fake")
        self.assertEqual(t["attempt"], 1)
        self.assertIsNotNone(self.reg.get(self.acc_id)["last_publish_at"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM task_attempts").fetchone()[0], 1)
        self.assertEqual(w.tick()["processed"], [])       # 幂等：不再消费
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)

    def test_auth_expired_downgrades_account(self):
        tid = self._enqueue()
        w = self._worker(sm_exc=AuthExpired("302 登录页"))
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "NEED_LOGIN")
        self.assertEqual(db.get_task(self.conn, tid)["status"], "NEED_LOGIN")
        self.assertEqual(self.reg.get(self.acc_id)["status"], "NEED_LOGIN")
        self.assertIn("publisher login", out["action"])
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)

    def test_rate_limit_backoff(self):
        tid = self._enqueue()
        w = self._worker(adapter=FakeAdapter(exc=RateLimited("操作过于频繁")))
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "RETRY_WAIT")
        self.assertEqual(out["backoff_seconds"], 1800)
        t = db.get_task(self.conn, tid)
        self.assertEqual(t["status"], "RETRY_WAIT")
        self.assertEqual(t["error_code"], "RATE_LIMIT")
        self.assertGreater(t["next_run_at"], db.now())
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)

    def test_selector_changed_is_terminal(self):
        tid = self._enqueue()
        w = self._worker(adapter=FakeAdapter(exc=SelectorChanged("未命中")))
        self.assertEqual(w.tick()["processed"][0]["result"], "FAILED")
        t = db.get_task(self.conn, tid)
        self.assertEqual(t["error_code"], "SELECTOR_CHANGED")

    def test_paused_marker_blocks(self):
        tid = self._enqueue()
        self.cfg.pause_marker.write_text("paused", encoding="utf-8")
        out = self._worker().tick()
        self.assertTrue(out["paused"])
        self.assertEqual(db.get_task(self.conn, tid)["status"], "QUEUED")

    def test_cancel_before_consumption(self):
        tid = self._enqueue()
        self.assertTrue(queue.cancel_task(self.conn, tid)["ok"])
        self.assertEqual(self._worker().tick()["processed"], [])
        self.assertEqual(db.get_task(self.conn, tid)["status"], "CANCELLED")

    def test_draft_create_and_preview(self):
        c = queue.create_content(self.conn, "标题", "# 小节\n正文", tags=["Python"])
        ds = queue.create_drafts(self.conn, c["id"], [self.acc_id])
        self.assertEqual(len(ds), 1)
        self.assertEqual(ds[0]["adapter"], "zhihu.article")
        r = queue.preview(self.conn, self.cfg, c["id"], self.acc_id)
        self.assertTrue(r["ok"])
        self.assertEqual(r["tags"], ["Python"])
        self.assertEqual(r["title"], "标题")


if __name__ == "__main__":
    unittest.main()
