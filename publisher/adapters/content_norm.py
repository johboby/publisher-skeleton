"""Markdown → 平台形态的轻量规范化（零新依赖，可替换为 markdown / doocs-md）。

职责：校验平台内容规则、把 Markdown 渲染成可注入 contenteditable 的 HTML 片段、
统一标签/封面/媒体形态。不负责任何网络动作。
"""
from __future__ import annotations

import html
import re

from ..errors import ContentRejected
from .base import Draft


def md_to_html(md: str) -> str:
    """够用的最小子集：代码块、标题、列表、粗斜体、行内代码、链接、段落。"""
    out: list[str] = []
    in_code = False
    buf: list[str] = []

    def flush_para():
        if buf:
            out.append("<p>" + "<br>".join(buf) + "</p>")
            buf.clear()

    for line in (md or "").splitlines():
        if line.strip().startswith("```"):
            flush_para()
            if in_code:
                out.append("</code></pre>")
                in_code = False
            else:
                out.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            out.append(html.escape(line))
            continue
        s = line.rstrip()
        if not s.strip():
            flush_para()
            continue
        h = re.match(r"^(#{1,6})\s+(.*)$", s)
        if h:
            flush_para()
            lvl = min(len(h.group(1)), 6)
            out.append(f"<h{lvl}>{inline(h.group(2))}</h{lvl}>")
            continue
        li = re.match(r"^\s*[-*]\s+(.*)$", s)
        if li:
            flush_para()
            out.append(f"<li>{inline(li.group(1))}</li>")
            continue
        buf.append(inline(s))
    flush_para()
    if in_code:
        out.append("</code></pre>")
    return "\n".join(out)


def inline(s: str) -> str:
    s = html.escape(s, quote=False)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', s)
    return s


def normalize(title: str, body_md: str, *, media: list[str] | None = None,
              tags: list[str] | None = None, cover: str | None = None,
              rules: dict | None = None) -> Draft:
    r = rules or {}
    t = (title or "").strip()
    body = body_md or ""
    max_title = int(r.get("title_max_chars", 100))
    min_body = int(r.get("body_min_chars", 1))
    max_topic = int(r.get("topic_max", 5))

    if not t:
        raise ContentRejected("标题不能为空")
    if len(t) > max_title:
        raise ContentRejected(f"标题 {len(t)} 字，超过 {max_title} 字上限")
    if len(body.strip()) < min_body:
        raise ContentRejected("正文不能为空")
    tg = [x.strip() for x in (tags or []) if x and x.strip()]
    if len(tg) > max_topic:
        raise ContentRejected(f"话题最多 {max_topic} 个，当前 {len(tg)}")
    if r.get("cover_required") and not cover:
        raise ContentRejected("该平台要求封面图")
    return Draft(
        title=t,
        body=md_to_html(body),
        media=list(media or []),
        tags=tg,
        cover=cover,
    )


def plain_summary(d: Draft, limit: int = 300) -> str:
    text = re.sub(r"<[^>]+>", "", d.body)
    return text[:limit]
