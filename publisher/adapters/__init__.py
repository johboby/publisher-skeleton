"""平台适配器层（M2 已实现 zhihu.article）。"""
from .base import Adapter, AdapterRegistry, Draft, PublishResult
from .registry import PLANNED, configure, get_adapter, registry

__all__ = ["Adapter", "AdapterRegistry", "Draft", "PublishResult", "registry",
           "PLANNED", "configure", "get_adapter"]
