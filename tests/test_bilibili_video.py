"""M5 测试：命令构造、风控码、投稿规则、dry_run、稿件回查、worker 联动。"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from _util import make_sandbox
from publisher import db
from publisher.adapters.base import Adapter, AdapterRegistry, Draft
from publisher.adapters.bili_backends import (BiliupCliBackend, MockBackend, UploadSpec,
                                             classify_api_code, extract_api_code, extract_bv)
from publisher.adapters.bilibili_video import SELECTOR_FILE, BilibiliVideoAdapter, md_to_desc
from publisher.approval import issue_token
from publisher.errors import AuthExpired, ContentRejected, MediaUploadFailed, RateLimited, classify
from publisher.gateway import queue
from publisher.gateway.worker import Worker
from publisher.models import ErrorCode


class FakeSM:
    """若被 acquire 就失败：B站适配器必须走无浏览器路径。"""
    def acquire(self, *a, **kw): raise AssertionError("B站任务不应启动 Playwright 会话")


class BiliTestBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.spec = yaml.safe_load(SELECTOR_FILE.read_text(encoding="utf-8"))
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"\x00" * 128)
        self.acc = "acct_bili_001"
        self.reg.set_status(self.acc, "OK")

    def tearDown(self): self.conn.close()

    def adapter(self, backend=None):
        return BilibiliVideoAdapter(cfg=self.cfg, backend=backend or MockBackend(self.cfg, self.spec))

    def worker(self, backend=None):
        r = AdapterRegistry()
        a = self.adapter(backend)
        r.register(a)
        return Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=r), a, r

    def enqueue(self, **kw):
        c = queue.create_content(self.conn, kw.get("title", "B站测试标题"),
                                 kw.get("body", "# 小节\n这是简介 **粗体**"),
                                 media=kw.get("media", [str(self.video)]),
                                 tags=kw.get("tags", ["测试", "Python"]),
                                 metadata=kw.get("metadata"))
        token = issue_token(self.cfg, c["content_hash"], [self.acc])
        r = queue.enqueue(self.conn, self.cfg, c["id"], [self.acc], token)
        return r["task_ids"][0]["task_id"], c


class TestSelectorAndBackend(BiliTestBase):
    def test_yaml_required(self):
        for k in ("platform", "form", "needs_browser", "backend", "cli", "content_rules",
                  "verify", "api_codes"):
            self.assertIn(k, self.spec)
        self.assertFalse(self.spec["needs_browser"])
        self.assertEqual(self.spec["backend"]["type"], "biliup")
        self.assertEqual(self.spec["cli"]["command"], "upload")
        self.assertIn("is_only_self", self.spec["cli"]["default_extra_fields"])

    def test_command_shape(self):
        b = BiliupCliBackend(self.cfg, self.spec)
        s = UploadSpec(title="标题", video_paths=[str(self.video)], tid=171, tag="A,B",
                       desc="简介", copyright=1, extra_fields={"is_only_self": 1})
        cmd = b.build_command(b.cookie_path(self.acc), s)
        self.assertEqual(cmd[0], "biliup")
        self.assertEqual(cmd[1:3], ["-u", str(b.cookie_path(self.acc))])
        self.assertEqual(cmd[3], "upload")
        self.assertIn("--title", cmd); self.assertIn("标题", cmd)
        self.assertIn("--tid", cmd); self.assertIn("171", cmd)
        self.assertIn("--tag", cmd); self.assertIn("A,B", cmd)
        self.assertIn("--extra-fields", cmd)
        self.assertIn('"is_only_self":1', cmd[-2])
        self.assertEqual(cmd[-1], str(self.video))

    def test_code_extraction_and_classification(self):
        self.assertEqual(extract_api_code('{"code": -352, "message": "风控"}'), -352)
        self.assertEqual(extract_api_code("Error: -412 请求被拦截"), -412)
        self.assertEqual(extract_bv("稿件 https://www.bilibili.com/video/BV1xx411c7mD 已提交"), "BV1xx411c7mD")
        for code in (-352, -412, -799, -509):
            self.assertEqual(classify(classify_api_code(code, self.spec)), ErrorCode.RATE_LIMIT)
        for code in (-101, -111, -658):
            self.assertEqual(classify(classify_api_code(code, self.spec)), ErrorCode.AUTH_EXPIRED)
        self.assertEqual(classify(classify_api_code(-617, self.spec)), ErrorCode.MEDIA_UPLOAD_FAILED)
        self.assertEqual(classify(classify_api_code(-400, self.spec)), ErrorCode.CONTENT_REJECTED)

    def test_dry_run_does_not_execute(self):
        b = BiliupCliBackend(self.cfg, self.spec)
        cookie = b.cookie_path(self.acc)
        cookie.write_text("{}", encoding="utf-8")
        s = UploadSpec(title="标题", video_paths=[str(self.video)], extra_fields={"is_only_self": 1})
        r = b.submit(cookie, s, dry_run=True)
        self.assertFalse(r.raw["executed"])
        self.assertEqual(r.state, "DRY_RUN")
        self.assertIn("upload", r.raw["command"])


class TestPrepareRules(BiliTestBase):
    def test_protocol_and_desc(self):
        a = self.adapter()
        self.assertIsInstance(a, Adapter)
        self.assertFalse(a.needs_browser)
        d = a.prepare(Draft(title="标题", body="# 小节\n**粗体** [链接](https://x.com)",
                            media=[str(self.video)], tags=["A", "B"]))
        self.assertNotIn("**", d.body)
        self.assertIn("粗体", d.body)
        self.assertNotIn("https://x.com", d.body)
        self.assertEqual(d.extra["tid"], 171)
        self.assertEqual(d.extra["extra_fields"], {"is_only_self": 1})
        self.assertEqual(a.build_spec(d).tag, "A,B")

    def test_md_to_desc_limit(self):
        self.assertLessEqual(len(md_to_desc("x" * 500, 250)), 250)

    def test_title_and_tag_limits(self):
        a = self.adapter()
        with self.assertRaises(ContentRejected):
            a.prepare(Draft(title="x" * 81, body="正文", media=[str(self.video)]))
        with self.assertRaises(ContentRejected):
            a.prepare(Draft(title="标题", body="正文", media=[str(self.video)],
                            tags=[str(i) * 30 for i in range(10)]))

    def test_media_validation(self):
        a = self.adapter()
        with self.assertRaises(MediaUploadFailed):
            a.prepare(Draft(title="标题", body="正文", media=[]))
        with self.assertRaises(MediaUploadFailed):
            a.prepare(Draft(title="标题", body="正文", media=[str(self.root / "nope.mp4")]))
        with self.assertRaises(MediaUploadFailed):
            a.prepare(Draft(title="标题", body="正文", media=[str(self.root / "a.txt")]))

    def test_tid_copyright_source(self):
        a = self.adapter()
        with self.assertRaises(ContentRejected):
            a.prepare(Draft(title="标题", body="正文", media=[str(self.video)],
                            extra={"tid": 99999}))
        with self.assertRaises(ContentRejected):
            a.prepare(Draft(title="标题", body="正文", media=[str(self.video)],
                            extra={"copyright": 2}))
        d = a.prepare(Draft(title="标题", body="正文", media=[str(self.video)],
                            extra={"tid": 21, "copyright": 2, "source": "原作者授权",
                                   "is_only_self": False}))
        self.assertEqual(d.extra["tid"], 21)
        self.assertEqual(d.extra["copyright"], 2)
        self.assertEqual(d.extra["extra_fields"], {})
        s = a.build_spec(d)
        self.assertEqual(s.source, "原作者授权")
        self.assertEqual(s.extra_fields, {})

    def test_prepare_dry_publish_no_execution(self):
        backend = MockBackend(self.cfg, self.spec)
        a = self.adapter(backend)
        a.bind_account(self.acc)
        d = a.prepare(Draft(title="标题", body="正文", media=[str(self.video)]))
        r = a.publish(None, d, dry_run=True)
        self.assertFalse(r.raw["executed"])
        self.assertTrue(backend.calls[0][1])
        self.assertTrue(a.verify(None, r))

    def test_verify_states(self):
        from publisher.adapters.base import PublishResult
        a = self.adapter()
        self.assertTrue(a.verify(None, PublishResult(remote_id="BV1xx411c7mD",
                                                     raw={"executed": True, "state": "ONLY_SELF"})))
        self.assertFalse(a.verify(None, PublishResult(raw={"executed": True, "state": "PENDING"})))


class TestWorkerIntegration(BiliTestBase):
    def test_success_without_browser(self):
        tid, _ = self.enqueue()
        w, a, _ = self.worker()
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "SUCCESS")
        t = queue.get_task(self.conn, tid)
        self.assertEqual(t["result_url"], "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(a.backend.calls[0][1], False)   # dry_run=False

    def test_risk_control_after_submit_stops_auto_write(self):
        """B站风控发生在 CLI 提交边界之后：禁止自动重试，收敛到 UNKNOWN 等人工裁决。"""
        tid, _ = self.enqueue()
        w, _, _ = self.worker(MockBackend(self.cfg, self.spec, api_code=-352))
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "UNKNOWN")
        self.assertEqual(queue.get_task(self.conn, tid)["status"], "UNKNOWN")
        self.assertEqual(queue.get_task(self.conn, tid)["error_code"], "RATE_LIMIT")
        # 关键：不会被取走重跑，也不会自动换 UA/签名/代理绕过风控
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)
        self.assertEqual(w.tick()["processed"], [])

    def test_auth_expired_downgrades(self):
        """提交边界之后登录态失效：账号降级，但任务必须收敛 UNKNOWN 而非 NEED_LOGIN。

        若降级成 NEED_LOGIN，人工登录后 resume 会把已提交任务重新排队，
        与「已越过提交边界禁止重跑」的不变量冲突。
        """
        tid, _ = self.enqueue()
        w, _, _ = self.worker(MockBackend(self.cfg, self.spec, api_code=-101))
        out = w.tick()["processed"][0]
        self.assertEqual(out["result"], "UNKNOWN")
        self.assertEqual(queue.get_task(self.conn, tid)["status"], "UNKNOWN")
        self.assertEqual(self.reg.get(self.acc)["status"], "NEED_LOGIN")
        self.assertEqual(len(db.claimable_tasks(self.conn)), 0)

    def test_idempotent(self):
        self.enqueue()
        w, a, _ = self.worker()
        self.assertEqual(len(w.tick()["processed"]), 1)
        self.assertEqual(w.tick()["processed"], [])
        self.assertEqual(len(a.backend.calls), 1)

    def test_metadata_override_reaches_spec(self):
        tid, _ = self.enqueue(metadata={"tid": 21, "copyright": 1, "is_only_self": False})
        w, a, _ = self.worker()
        w.tick()
        s = a.backend.calls[0][2]
        self.assertEqual(s.tid, 21)
        self.assertEqual(s.extra_fields, {})

    def test_health_probe_uses_backend(self):
        from publisher.account.health import check_account
        a = self.adapter()
        with patch("publisher.adapters.registry.get_adapter", return_value=a):
            r = check_account(self.cfg, self.conn, self.reg, self.acc, deep=True)
        self.assertEqual(r["status"], "OK")
        self.assertFalse(r["need_login"])


if __name__ == "__main__":
    unittest.main()
