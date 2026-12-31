"""M2 适配器契约测试：YAML 配置、Protocol、内容规范化、DOM 动作、成功回查。"""
import unittest
from pathlib import Path

from _util import make_sandbox
from publisher.adapters.base import Adapter, AdapterRegistry, Draft, PublishResult
from publisher.adapters.content_norm import md_to_html, normalize, plain_summary
from publisher.adapters.registry import configure, get_adapter, registry
from publisher.errors import ContentRejected, SelectorChanged
from publisher.adapters.zhihu_article import SELECTOR_FILE, ZhihuArticleAdapter

import yaml


class FakeLocator:
    def __init__(self, page, sel): self.page, self.sel = page, sel
    @property
    def first(self): return self
    def fill(self, v, **kw): self.page.actions.append(("fill", self.sel, v))
    def click(self, **kw): self.page.actions.append(("click", self.sel, None))
    def press(self, k): self.page.actions.append(("press", self.sel, k))
    def evaluate(self, script, arg): self.page.actions.append(("eval_html", self.sel, arg))
    def set_input_files(self, p, **kw): self.page.actions.append(("file", self.sel, p))
    def inner_text(self, **kw): return self.page.text
    def count(self): return 1
    def evaluate_all(self, script): return []
    def screenshot(self, **kw): return None


class FakePage:
    def __init__(self, text="正文 发布成功", url="https://zhuanlan.zhihu.com/write"):
        self.actions, self.text, self.url = [], text, url
    def locator(self, sel): return FakeLocator(self, sel)
    def goto(self, url, **kw): self.actions.append(("goto", url, None))
    def wait_for_selector(self, sel, **kw): self.actions.append(("wait", sel, None))
    def wait_for_load_state(self, **kw): pass
    def screenshot(self, **kw): pass
    def inner_text(self, **kw): return self.text


class FakeCtx:
    def __init__(self, page): self.pages = [page]


class TestSelectorSpec(unittest.TestCase):
    def test_yaml_required_fields(self):
        spec = yaml.safe_load(SELECTOR_FILE.read_text(encoding="utf-8"))
        for k in ("platform", "form", "entry_url", "ready", "fields", "verify", "errors", "content_rules"):
            self.assertIn(k, spec)
        for k in ("title", "body", "topic", "draft_btn", "publish_btn"):
            self.assertIn(k, spec["fields"])
        self.assertEqual(spec["ready"]["strategy"], "playwright_selector")


class TestContract(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.a = ZhihuArticleAdapter(cfg=self.cfg)

    def tearDown(self): self.conn.close()

    def test_protocol_and_registry(self):
        self.assertIsInstance(self.a, Adapter)
        r = AdapterRegistry()
        r.register(self.a)
        self.assertIn("zhihu.article", r.keys())
        configure(self.cfg)
        self.assertIsNotNone(registry.get("zhihu", "article"))
        self.assertIsInstance(get_adapter("zhihu", "article"), ZhihuArticleAdapter)
        from publisher.adapters.bilibili_video import BilibiliVideoAdapter
        self.assertIsInstance(get_adapter("bilibili", "video"), BilibiliVideoAdapter)

    def test_normalize_rules(self):
        d = normalize("标题", "**粗体** 与 `code`", tags=["A", "B"], rules=self.a.rules)
        self.assertIn("<strong>粗体</strong>", d.body)
        self.assertIn("<code>code</code>", d.body)
        self.assertEqual(d.tags, ["A", "B"])
        self.assertIn("粗体", plain_summary(d))
        with self.assertRaises(ContentRejected):
            normalize("x" * 101, "正文", rules=self.a.rules)
        with self.assertRaises(ContentRejected):
            normalize("", "正文", rules=self.a.rules)
        with self.assertRaises(ContentRejected):
            normalize("标题", "", rules=self.a.rules)
        with self.assertRaises(ContentRejected):
            normalize("标题", "正文", tags=[str(i) for i in range(6)], rules=self.a.rules)

    def test_md_to_html_blocks(self):
        h = md_to_html("# T\n\n- a\n- b\n\n```\nprint(1)\n```")
        self.assertIn("<h1>T</h1>", h)
        self.assertIn("<li>a</li>", h)
        self.assertIn("<pre><code>", h)
        self.assertIn("print(1)", h)

    def test_prepare_from_raw_markdown(self):
        d = self.a.prepare(Draft(title="标题", body="# 小节\n正文", tags=["Python"]))
        self.assertIn("<h1>小节</h1>", d.body)

    def test_publish_dry_run_never_clicks(self):
        page = FakePage()
        ctx = FakeCtx(page)
        d = self.a.prepare(Draft(title="标题", body="正文", tags=["Python"]))
        r = self.a.publish(ctx, d, dry_run=True)
        self.assertIsInstance(r, PublishResult)
        self.assertTrue(any(a[0] == "fill" and a[2] == "标题" for a in page.actions))
        self.assertTrue(any(a[0] == "eval_html" for a in page.actions))
        self.assertFalse(any(a[0] == "click" for a in page.actions))
        self.assertEqual(r.raw["mode"], "dry_run")

    def test_publish_draft_mode_clicks_draft_button(self):
        page = FakePage()
        d = self.a.prepare(Draft(title="标题", body="正文"))
        r = self.a.publish(FakeCtx(page), d, dry_run=False)
        clicks = [a[1] for a in page.actions if a[0] == "click"]
        self.assertEqual(len(clicks), 1)
        self.assertIn("存草稿", clicks[0])
        self.assertTrue(self.a.verify(FakeCtx(page), r))

    def test_verify_live_requires_success_signal(self):
        self.a.mode = "live"
        self.assertTrue(self.a.verify(None, PublishResult(url="https://zhuanlan.zhihu.com/p/123")))
        self.assertTrue(self.a.verify(FakeCtx(FakePage(text="发布成功")), PublishResult()))
        self.assertFalse(self.a.verify(FakeCtx(FakePage(text="草稿箱")), PublishResult()))

    def test_missing_selector_raises_with_diagnosis(self):
        page = FakePage()

        def broken(sel, **kw):
            raise TimeoutError("timeout")
        page.wait_for_selector = broken
        with self.assertRaises(SelectorChanged) as cm:
            self.a.publish(FakeCtx(page), self.a.prepare(Draft(title="标题", body="正文")), dry_run=True)
        self.assertIn("hint", cm.exception.detail)
        self.assertTrue(Path(cm.exception.detail["dom_summary"]).exists())

    def test_check_auth(self):
        self.assertTrue(self.a.check_auth(FakeCtx(FakePage())))
        self.assertFalse(self.a.check_auth(FakeCtx(FakePage(url="https://www.zhihu.com/signin"))))


if __name__ == "__main__":
    unittest.main()
