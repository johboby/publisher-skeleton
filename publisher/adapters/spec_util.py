"""选择器/平台配置的版本化加载（P2-1）。

只允许 css_only 策略：不接受任意 JS 片段或模型传入的 selector，
避免提示注入把「改选择器」升级成「在已登录页面执行脚本」。
"""
from __future__ import annotations

import yaml

SUPPORTED_SCHEMA = {1}


class SpecError(ValueError):
    pass


def load_spec(path) -> dict:
    spec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for k in ("platform", "form", "schema_version", "last_verified", "selector_policy"):
        if k not in spec:
            raise SpecError(f"{path.name} 缺少 {k}")
    if int(spec["schema_version"]) not in SUPPORTED_SCHEMA:
        raise SpecError(f"{path.name} schema_version={spec['schema_version']} 不受支持（支持 {sorted(SUPPORTED_SCHEMA)}）")
    if spec["selector_policy"] != "css_only":
        raise SpecError(f"{path.name} selector_policy 必须为 css_only（禁止任意 JS / XPath）")
    return spec


def spec_identity(spec: dict) -> dict:
    """失败诊断里带上配置身份，改版时能立刻定位到哪一版选择器。"""
    return {"platform": spec.get("platform"), "form": spec.get("form"),
            "schema_version": spec.get("schema_version"),
            "last_verified": spec.get("last_verified"),
            "verified": bool(spec.get("verified", False)),
            "selector_policy": spec.get("selector_policy")}


def assert_css_selector(sel: str) -> str:
    """静态配置里的选择器也做一次基本白名单检查（拒绝 JS/URL 伪协议）。"""
    s = str(sel)
    low = s.lower()
    for bad in ("javascript:", "file:", "<script", "=>", "document.", "window.", "fetch("):
        if bad in low:
            raise SpecError(f"非 CSS 选择器（含 {bad}）: {s[:80]}")
    return s
