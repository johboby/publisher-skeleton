"""适配器统一协议（开发方案 §6.1）。M2/M5 的具体适配器实现此协议即可注册。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Protocol, runtime_checkable


@dataclass
class Draft:
    title: str
    body: str
    media: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    cover: str | None = None
    extra: dict = field(default_factory=dict)   # 平台专属参数（tid / copyright / extra_fields…）


@dataclass
class PublishResult:
    remote_id: str | None = None
    url: str | None = None
    screenshot: str | None = None
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


@runtime_checkable
class Adapter(Protocol):
    key: str            # 例：zhihu.article / bilibili.video
    platform: str
    form: str           # article | video | dynamic

    def check_auth(self, ctx) -> bool: ...
    def prepare(self, content: Draft) -> Draft: ...
    def publish(self, ctx, d: Draft, dry_run: bool, on_commit=None) -> PublishResult: ...
    def verify(self, ctx, r: PublishResult) -> bool: ...


class AdapterRegistry:
    def __init__(self):
        self._items: dict[tuple[str, str], object] = {}

    def register(self, adapter) -> None:
        key = (adapter.platform, adapter.form)
        if key in self._items:
            raise ValueError(f"适配器已注册: {key}")
        self._items[key] = adapter

    def get(self, platform: str, form: str):
        return self._items.get((platform, form))

    def keys(self) -> list[str]:
        return [a.key for a in self._items.values()]
