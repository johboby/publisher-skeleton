"""知乎「文章」适配器（M2）：Playwright DOM + 配置化 YAML 选择器。

设计取舍：在真实创作页里操作已登录的 DOM，等价于手动发文；不逆向私有写接口。
dry_run=True 只填充 + 截图，不点任何提交按钮；mode='live' 才点「发布」。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..errors import (AuthExpired, ContentRejected, MediaUploadFailed,
                      RateLimited, SelectorChanged)
from ..logging_conf import get_logger
from .base import Draft, PublishResult
from .content_norm import normalize, plain_summary
from .spec_util import assert_css_selector, load_spec, spec_identity

log = get_logger("publisher.adapter.zhihu.article")
SELECTOR_FILE = Path(__file__).parent / "selectors" / "zhihu.article.yaml"


class ZhihuArticleAdapter:
    key = "zhihu.article"
    platform = "zhihu"
    form = "article"

    def __init__(self, cfg=None, mode: str = "draft"):
        self.cfg = cfg
        self.mode = mode  # draft | live
        self.spec = load_spec(SELECTOR_FILE)
        for sel in self.spec["fields"].values():
            assert_css_selector(sel)
        self.f = self.spec["fields"]
        self.err = self.spec["errors"]
        self.rules = self.spec.get("content_rules", {})
        self.screenshots = (cfg.sub("screenshots") if cfg
                            else Path.cwd() / ".data" / "screenshots")

    # ---------- 诊断 ----------
    def _diagnose(self, page, tag: str, missing: list[str] | None = None) -> dict:
        self.screenshots.mkdir(parents=True, exist_ok=True)
        stem = f"{tag}_{int(time.time())}"
        shot = self.screenshots / f"{stem}.png"
        summary = self.screenshots / f"{stem}.dom.json"
        try:
            page.screenshot(path=str(shot), full_page=False)
        except Exception as e:
            log.warning("screenshot failed: %s", e)
        info = {"url": getattr(page, "url", ""),
                "missing_selectors": missing or [],
                "selector_file": SELECTOR_FILE.name,
                "spec": spec_identity(self.spec),
                "body_text": "", "inputs": []}
        try:
            info["body_text"] = page.locator("body").inner_text(timeout=3000)[:2000]
            info["inputs"] = page.locator("input,textarea,[contenteditable]").evaluate_all(
                "els => els.slice(0,25).map(e => ({tag:e.tagName, ph:e.getAttribute('placeholder'), ce:e.getAttribute('contenteditable')}))"
            )
        except Exception:
            pass
        summary.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"screenshot": str(shot), "dom_summary": str(summary)}

    def _check_page_errors(self, page) -> None:
        url = (getattr(page, "url", "") or "").lower()
        if any(k in url for k in self.err.get("login_redirect", [])):
            raise AuthExpired("创作页跳转到登录页")
        try:
            text = page.locator("body").inner_text(timeout=3000)[:4000]
        except Exception:
            return
        for k in self.err.get("rate_limit_text", []):
            if k in text:
                raise RateLimited(f"页面提示：{k}")
        for k in self.err.get("content_reject_text", []):
            if k in text:
                raise ContentRejected(f"平台拒稿提示：{k}")

    def _wait_ready(self, page) -> None:
        ready = self.spec["ready"]
        sel, timeout = ready["selector"], int(ready["timeout_ms"])
        # Playwright 的 wait_for_selector 内部即基于 MutationObserver，不做 sleep 硬等
        try:
            page.wait_for_selector(sel, timeout=timeout, state="attached")
        except Exception as e:
            diag = self._diagnose(page, "selector_changed", [sel])
            raise SelectorChanged(
                f"关键元素未出现: {sel}", detail={"hint": f"检查 {SELECTOR_FILE.name} 的 ready.selector", **diag}
            ) from e

    # ---------- Adapter Protocol ----------
    def check_auth(self, ctx) -> bool:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        url = (page.url or "").lower()
        return not any(k in url for k in self.err.get("login_redirect", []))

    def prepare(self, content: Draft) -> Draft:
        return normalize(content.title, content.body, media=content.media,
                         tags=content.tags, cover=content.cover, rules=self.rules)

    def publish(self, ctx, d: Draft, dry_run: bool = True, on_commit=None) -> PublishResult:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(self.spec["entry_url"], wait_until="domcontentloaded", timeout=30000)
        self._check_page_errors(page)
        self._wait_ready(page)

        # 标题
        try:
            page.locator(self.f["title"]).first.fill(d.title, timeout=8000)
        except Exception as e:
            diag = self._diagnose(page, "title_missing", [self.f["title"]])
            raise SelectorChanged("标题输入框未命中", detail=diag) from e

        # 正文：contenteditable 注入渲染后的 HTML 并触发 input 事件
        try:
            page.locator(self.f["body"]).first.evaluate(
                "(el, html) => { el.innerHTML = html; el.dispatchEvent(new InputEvent('input', {bubbles:true})); }",
                d.body,
            )
        except Exception as e:
            diag = self._diagnose(page, "body_missing", [self.f["body"]])
            raise SelectorChanged("正文编辑器未命中", detail=diag) from e

        # 话题标签（可选）
        for tag in d.tags[:int(self.rules.get("topic_max", 5))]:
            try:
                box = page.locator(self.f["topic"]).first
                box.fill(tag, timeout=3000)
                box.press("Enter")
            except Exception:
                log.warning("话题填充失败（可忽略）: %s", tag)

        # 图片（可选）：任一失败归 MEDIA_UPLOAD_FAILED，可重试
        for path in d.media:
            try:
                page.locator(self.f["image_input"]).first.set_input_files(path, timeout=10000)
            except Exception as e:
                raise MediaUploadFailed(f"图片上传失败: {path}", detail=self._diagnose(page, "media_failed")) from e

        self._check_page_errors(page)
        diag = self._diagnose(page, "filled")
        result = PublishResult(screenshot=diag["screenshot"], raw={
            "mode": "dry_run" if dry_run else self.mode,
            "title": d.title, "summary": plain_summary(d),
            "tags": d.tags, "media_count": len(d.media),
        })

        if dry_run:
            return result  # 不点任何按钮，绝不产生对外动作

        btn_sel = self.f["publish_btn"] if self.mode == "live" else self.f["draft_btn"]
        # 提交边界：真正点击之前写 effect 意图；崩溃时 reaper 据此禁止重跑。
        # 不放在下面的 try 里，避免「租约被接管」被误报成「选择器未命中」。
        if on_commit:
            on_commit()
        try:
            page.locator(btn_sel).first.click(timeout=8000)
        except Exception as e:
            diag = self._diagnose(page, "submit_btn_missing", [btn_sel])
            raise SelectorChanged("提交按钮未命中", detail=diag) from e
        self._check_page_errors(page)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        result.url = page.url or None
        return result

    def verify(self, ctx, r: PublishResult) -> bool:
        if self.mode != "live":
            return True  # 草稿模式：填充完成 + 页面无错误提示即视为成功
        pattern = self.spec["verify"].get("success_url_pattern", "")
        if pattern and pattern in (r.url or ""):
            return True
        page = ctx.pages[0] if ctx.pages else None
        if page:
            try:
                text = page.locator("body").inner_text(timeout=3000)
                if any(k in text for k in self.spec["verify"].get("success_text", [])):
                    return True
            except Exception:
                pass
        return False
