"""全局适配器注册表。

M2: zhihu.article（Playwright DOM）
M5: bilibili.video（biliup CLI 后端，无浏览器）
新增平台：实现 Adapter Protocol → 在 configure() 里 register 一次。
"""
from __future__ import annotations

from .base import AdapterRegistry
from .bilibili_video import BilibiliVideoAdapter
from .zhihu_article import ZhihuArticleAdapter

registry = AdapterRegistry()

PLANNED = {
    "zhihu.article": ("zhihu", "article", "Playwright DOM + YAML 选择器（M2）"),
    "bilibili.video": ("bilibili", "video", "biliup CLI 后端 / UPOS+WBI 由后端维护（M5）"),
}

_configured = False


def configure(cfg, mode: str = "draft") -> AdapterRegistry:
    """幂等地把真实适配器装入注册表。需在 load_config() 之后调用一次。"""
    global _configured
    if not _configured:
        registry.register(ZhihuArticleAdapter(cfg=cfg, mode=mode))
        registry.register(BilibiliVideoAdapter(cfg=cfg, mode=mode))
        # 声明式插件：本机扩平台无需改 registry.py；坏声明只报告不阻断启动
        try:
            from .plugins import refresh_planned
            refresh_planned(cfg, mode)
        except Exception as e:
            import sys
            print(f"[adapter plugins] 加载失败（内建适配器仍可用）: {e}", file=sys.stderr)
        _configured = True
    return registry


def _default_form(platform: str) -> str:
    for _key, (plat, form, _note) in PLANNED.items():
        if plat == platform:
            return form
    return {"zhihu": "article", "bilibili": "video"}.get(platform, "article")


def adapter_key(platform: str, form: str | None = None) -> str:
    form = form or _default_form(platform)
    k = f"{platform}.{form}"
    if k not in PLANNED:
        raise ValueError(f"未登记适配器: {k}")
    return k


def get_adapter(platform: str, form: str | None = None):
    form = form or _default_form(platform)
    a = registry.get(platform, form)
    if a is None:
        raise NotImplementedError(
            f"适配器 {platform}.{form} 尚未实现：{PLANNED.get(f'{platform}.{form}', ('', '', '待排期'))[2]}")
    return a
