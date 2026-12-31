"""B站「视频」适配器（M5）：把网关的 Draft 翻译成投稿后端参数并回查稿件状态。

不自己实现 WBI 签名 / UPOS 分片 / refresh_token 续期：这些交给 biliup CLI 后端
（或替换成 BilibiliApis / 开放平台后端），适配器只做规则校验、参数装配、状态回查。
"""
from __future__ import annotations

import html
import re
from pathlib import Path

from ..errors import ContentRejected, MediaUploadFailed
from ..logging_conf import get_logger
from .base import Draft, PublishResult
from .bili_backends import UploadSpec, load_backend
from .spec_util import load_spec, spec_identity

log = get_logger("publisher.adapter.bilibili.video")
SELECTOR_FILE = Path(__file__).parent / "selectors" / "bilibili.video.yaml"


def md_to_desc(md: str, max_chars: int) -> str:
    """简介用纯文本：去 Markdown 标记、去 HTML 标签、压缩空白、截断。"""
    s = re.sub(r"```.*?```", "", md or "", flags=re.S)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"^\s{0,3}#{1,6}\s+", "", s, flags=re.M)
    s = re.sub(r"[*_`>#]", "", s)
    s = html.unescape(s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+\n", "\n", s)
    s = re.sub(r"[ \t]{2,}", " ", s).strip()
    return s[:max_chars]


class BilibiliVideoAdapter:
    key = "bilibili.video"
    platform = "bilibili"
    form = "video"
    needs_browser = False          # worker 据此跳过 Playwright 会话
    _last_cookie = None            # 由 worker 在任务级绑定账号 cookie 文件

    def __init__(self, cfg=None, mode: str = "draft", backend=None):
        self.cfg = cfg
        self.mode = mode           # draft | live
        self.spec = load_spec(SELECTOR_FILE)
        self.rules = self.spec.get("content_rules", {})
        self.backend = backend or load_backend(cfg, self.spec)

    def cookie_file(self, account_id: str) -> Path:
        return self.backend.cookie_path(account_id)

    # ---------- Adapter Protocol ----------
    def check_auth(self, ctx=None) -> bool:
        # ctx 由 worker 传入（本适配器为 None）；登录态由后端自己的 cookie 文件判定
        return self.backend.check_auth(self._last_cookie or self.cookie_file("default"))

    def prepare(self, content: Draft) -> Draft:
        r = self.rules
        title = (content.title or "").strip()
        if not title:
            raise ContentRejected("稿件标题不能为空")
        if len(title) > int(r.get("title_max_chars", 80)):
            raise ContentRejected(f"标题 {len(title)} 字，超过 {r.get('title_max_chars', 80)} 字上限")

        tag_str = (r.get("tag_separator", ",") or ",").join(
            t.strip() for t in (content.tags or []) if t and t.strip()
        )
        if len(tag_str) > int(r.get("tag_max_chars", 200)):
            raise ContentRejected(f"标签总长 {len(tag_str)}，超过 {r.get('tag_max_chars', 200)}")
        if len([t for t in (content.tags or []) if t.strip()]) > int(r.get("tag_max_count", 10)):
            raise ContentRejected("标签数量超限")

        media = list(content.media or [])
        if len(media) < int(r.get("min_media", 1)):
            raise MediaUploadFailed("视频投稿至少需要一个视频文件（content 的 media）")
        exts = tuple(r.get("video_ext", [".mp4", ".flv"]))
        for p in media:
            if exts and not str(p).lower().endswith(exts):
                raise MediaUploadFailed(f"不支持的视频格式: {p}")
            if not Path(p).exists():
                raise MediaUploadFailed(f"视频文件不存在: {p}")
            if Path(p).stat().st_size > int(r.get("max_file_bytes", 4294967296)):
                raise MediaUploadFailed(f"文件超过 4GB: {p}")

        extra = dict(content.extra or {})
        tid = int(extra.get("tid", r.get("tid_default", 171)))
        allowed = r.get("tid_allowed") or []
        if allowed and tid not in allowed:
            raise ContentRejected(f"分区 tid={tid} 不在允许列表，核对 /archive/type/list")
        copyright_ = int(extra.get("copyright", r.get("copyright_default", 1)))
        if copyright_ not in (1, 2):
            raise ContentRejected("copyright 只能是 1(原创) 或 2(转载)")
        source = extra.get("source")
        if copyright_ == 2 and not source:
            raise ContentRejected("转载稿件必须填 source")

        cli = self.spec.get("cli", {})
        defaults = cli.get("defaults", {}) or {}
        for k in ("line", "limit", "dtime"):
            if extra.get(k) is None and k in defaults:
                extra[k] = defaults[k]

        default_extra = dict(cli.get("default_extra_fields", {}) or {})
        extra_fields = dict(default_extra)
        extra_fields.update(dict(extra.get("extra_fields") or {}))
        only_self = bool(extra.get("is_only_self", default_extra.get("is_only_self", 0)))
        if only_self:
            extra_fields.setdefault("is_only_self", 1)
        else:
            extra_fields.pop("is_only_self", None)

        return Draft(
            title=title,
            body=md_to_desc(content.body, int(r.get("desc_max_chars", 250))),
            media=media, tags=[t.strip() for t in (content.tags or []) if t.strip()],
            cover=content.cover,
            extra={"tid": tid, "copyright": copyright_, "source": source,
                   "dynamic": extra.get("dynamic"), "line": extra.get("line"),
                   "limit": extra.get("limit"), "dtime": extra.get("dtime"),
                   "extra_fields": extra_fields, "is_only_self": only_self},
        )

    def build_spec(self, d: Draft) -> UploadSpec:
        e = d.extra or {}
        return UploadSpec(
            title=d.title,
            video_paths=list(d.media),
            tid=int(e.get("tid", self.rules.get("tid_default", 171))),
            tag=(self.rules.get("tag_separator", ",") or ",").join(d.tags),
            desc=d.body,
            cover=d.cover,
            copyright=int(e.get("copyright", 1)),
            source=e.get("source"), dynamic=e.get("dynamic"), line=e.get("line"),
            limit=e.get("limit"), dtime=e.get("dtime"),
            extra_fields=dict(e.get("extra_fields") or {}),
        )

    def publish(self, ctx, d: Draft, dry_run: bool = True, on_commit=None) -> PublishResult:
        cookie = getattr(self, "_last_cookie", None)
        if cookie is None:
            # 单独调用（如 CLI adapter-test）时给一个默认路径，由后端 check_auth 判定
            cookie = self.cookie_file("default")
        s = self.build_spec(d)
        if not dry_run and on_commit:
            # 提交边界：执行 biliup 命令之前写 effect 意图
            on_commit()
        r = self.backend.submit(cookie, s, dry_run=dry_run)
        return PublishResult(remote_id=r.resource_id, url=r.url, raw={
            "mode": "dry_run" if dry_run else self.mode,
            "state": r.state, "executed": r.raw.get("executed", False),
            "command": r.raw.get("command"), "backend": self.backend.name,
            "spec": spec_identity(self.spec),
            "tid": s.tid, "copyright": s.copyright, "tag": s.tag,
            "video_count": len(s.video_paths), "is_only_self": bool(s.extra_fields.get("is_only_self")),
        })

    def verify(self, ctx, r: PublishResult) -> bool:
        # 草稿/dry_run：命令未执行或后端返回 ONLY_SELF 都视为投递完成（人工复核后再公开）
        if r.raw.get("executed") is False:
            return True
        state = (r.raw.get("state") or "").upper()
        ok_states = {s.upper() for s in self.spec["verify"].get("success_state", [])}
        if state in ok_states:
            return True
        if not r.remote_id:
            # 后端没给出 BV 号：不判成功，交给人工 reconcile，避免「假成功」
            log.warning("no BV id returned, verify inconclusive")
            return False
        cookie = getattr(self, "_last_cookie", None) or self.cookie_file("default")
        state = (self.backend.verify(cookie, r.remote_id) or "UNKNOWN").upper()
        return state in ok_states or state in {s.upper() for s in self.spec["verify"].get("pending_state", [])}

    def bind_account(self, account_id: str) -> None:
        """worker 在处理某账号任务前调用：绑定该账号独占的 cookie 文件。"""
        self._last_cookie = self.cookie_file(account_id)
