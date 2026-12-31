"""本机平台核对记录（上线闭环）：把「已在本机核对过」变成可判定、可失效的事实。

背景：选择器 YAML 里的 `verified: false` 只是配置身份，手工把它改成 true 等于
自己给自己盖章；onboard / selftest 因而永远显示「未核对」，用户跑完 adapter-test /
bili-doctor 后系统没有任何"记住"的能力，上线门槛无法真正关闭。

设计：
  - 记录由人显式执行 `publisher verify-check --key <key> --confirm` 签发（模型不能签发）
  - 绑定 spec 文件内容哈希 + 平台 key + 本机环境指纹 + TTL；任一变化即 STALE
  - 只读消费方：onboard / selftest / diagnose / worker 提交前门禁
  - 绝不读取 Cookie / 凭据内容，报告可安全分享
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import db

KEY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
ITEM_KEYS = {"gate_test", "worker"}
SCHEMA = "local-publisher-verification/1"


class VerificationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def spec_path(cfg, key: str) -> Path:
    return cfg.root / "publisher" / "adapters" / "selectors" / f"{key}.yaml"


def _check_key(key: str) -> str:
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise VerificationError("BAD_VERIFICATION_KEY",
                                f"key 须为 <platform>.<form>（小写字母/数字/下划线），收到 {key!r}")
    return key


def spec_fingerprint(cfg, key: str) -> str:
    p = spec_path(cfg, key)
    if not p.is_file():
        raise VerificationError("SPEC_NOT_FOUND", f"找不到平台配置: {p}")
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def environment_fingerprint(cfg) -> dict:
    """轻量环境指纹：不启动浏览器、不执行外部投稿命令，避免核对本身产生副作用。"""
    out = {"python": sys.version.split()[0],
           "bilibili_backend": str((cfg.g("bilibili", "type") or "biliup")),
           "chromium_ok": False}
    try:
        from ..onboarding import chromium_probe
        out["chromium_ok"] = bool(chromium_probe()["ok"])
    except Exception:
        pass
    for k in ("binary", "version"):
        v = cfg.g("bilibili", k)
        if v:
            out[f"bilibili_{k}"] = str(v)
    return out


def _env_digest(env: dict) -> str:
    return hashlib.sha256(json.dumps(env, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def record_path(cfg, key: str) -> Path:
    safe = key.replace(".", "__") if key in ITEM_KEYS or KEY_RE.match(key) else "item"
    return cfg.sub("verification") / f"{safe}.json"


def read_record(cfg, key: str) -> dict | None:
    p = record_path(cfg, key)
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def status(cfg, key: str) -> dict:
    """返回可判定的核对状态：verified / code / reason / expires_at。"""
    key = _check_key(key) if key not in ITEM_KEYS else key
    rec = read_record(cfg, key)
    base = {"key": key, "verified": False, "record": bool(rec)}
    if not rec:
        return {**base, "code": "NO_RECORD", "reason": "尚无本机核对记录"}
    if rec.get("schema") != SCHEMA:
        return {**base, "code": "BAD_SCHEMA", "reason": "记录格式不受支持，请重新核对"}
    if rec.get("revoked_at"):
        return {**base, "code": "REVOKED", "reason": "核对记录已被撤销"}
    if key not in ITEM_KEYS:
        try:
            fp = spec_fingerprint(cfg, key)
        except VerificationError as e:
            return {**base, "code": e.code, "reason": e.message}
        if rec.get("spec_sha256") != fp:
            return {**base, "code": "STALE_SPEC",
                    "reason": f"平台配置已变更（{rec.get('spec_sha256')} → {fp}），需重新核对"}
        env = environment_fingerprint(cfg)
        if rec.get("env_digest") != _env_digest(env):
            return {**base, "code": "STALE_ENV", "reason": "本机环境已变化（浏览器/后端/版本），需重新核对"}
    ttl = int(cfg.g("verify", "record_ttl_days", 30)) * 86400
    confirmed = float(rec.get("confirmed_at_epoch") or 0)
    age = time.time() - confirmed
    if age > ttl:
        return {**base, "code": "EXPIRED", "reason": f"核对记录已超过 {ttl // 86400} 天，需重新核对",
                "expires_at": datetime.fromtimestamp(confirmed + ttl, timezone.utc).isoformat()}
    return {**base, "verified": True, "code": "OK", "reason": "本机核对有效",
            "confirmed_at": rec.get("confirmed_at"),
            "spec_sha256": rec.get("spec_sha256"),
            "env_digest": rec.get("env_digest"), "item": rec.get("item"),
            "expires_at": datetime.fromtimestamp(confirmed + ttl, timezone.utc).isoformat()}


def is_verified(cfg, key: str) -> bool:
    try:
        return bool(status(cfg, key)["verified"])
    except VerificationError:
        return False


def confirm(cfg, key: str, *, item: str = "selector", note: str = "",
            evidence: dict | None = None, apply: bool = False) -> dict:
    """人工签发核对记录。apply=False 只预览要写什么，绝不落盘。"""
    key = _check_key(key) if key not in ITEM_KEYS else key
    if item not in ("selector", "gate_test", "worker", "doctor"):
        return {"ok": False, "code": "BAD_VERIFICATION_ITEM", "message": f"item 非法: {item}"}
    if item == "selector" and key in ITEM_KEYS:
        return {"ok": False, "code": "BAD_VERIFICATION_KEY", "message": "selector 核对需要平台 key"}
    env = environment_fingerprint(cfg)
    rec = {
        "schema": SCHEMA, "key": key, "item": item,
        "confirmed_at": db.now(), "confirmed_at_epoch": time.time(),
        "confirmed_by": "local-cli:verify-check", "note": note[:300],
        "env": env, "env_digest": _env_digest(env),
        "evidence": _safe_evidence(evidence),
    }
    if key not in ITEM_KEYS:
        try:
            rec["spec_sha256"] = spec_fingerprint(cfg, key)
        except VerificationError as e:
            return {"ok": False, "code": e.code, "message": e.message}
    out = {"ok": True, "code": "OK", "apply": apply, "key": key, "item": item,
           "record": rec, "previous": read_record(cfg, key),
           "next": "publisher verify-status ; publisher onboard ; publisher selftest"}
    if not apply:
        out["dry_run"] = True
        out["note"] = "仅预览；加 --confirm 才会真正写入核对记录"
        return out
    p = record_path(cfg, key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        p.chmod(0o600)
    except OSError:
        pass
    out.update({"dry_run": False, "path": str(p),
                "note": "记录绑定配置哈希与环境指纹；改动后自动失效"})
    return out


def _safe_evidence(evidence: dict | None) -> dict:
    """证据摘要只允许少量非敏感标量与短字符串，防把 Cookie 写进记录。"""
    if not isinstance(evidence, dict):
        return {}
    allowed = {"command", "checks_passed", "checks_total", "account_id", "binary",
               "chromium", "backend", "result", "render_only"}
    return {k: str(v)[:200] for k, v in evidence.items() if k in allowed}


def revoke(cfg, key: str) -> dict:
    key = _check_key(key) if key not in ITEM_KEYS else key
    rec = read_record(cfg, key)
    if not rec:
        return {"ok": False, "code": "NO_RECORD", "message": key}
    rec["revoked_at"] = db.now()
    p = record_path(cfg, key)
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "code": "OK", "key": key, "path": str(p), "note": "已撤销；需重新核对"}


def verification_required(cfg, adapter) -> bool:
    """提交前门禁是否适用：本机模拟/测试后端豁免，真实平台一律要求。"""
    if not bool(cfg.g("verify", "require_local_check", True)):
        return False
    backend = getattr(adapter, "backend", None)
    if backend is not None and getattr(backend, "name", None) == "mock":
        return False
    if getattr(adapter, "_test_stub", False):
        return False
    return True


def known_keys(cfg) -> list[str]:
    """列出当前登记的所有平台 key（含插件声明），供核对状态总览使用。"""
    try:
        from ..adapters.registry import PLANNED
        return sorted(PLANNED)
    except Exception:
        return ["zhihu.article", "bilibili.video"]


def overview(cfg) -> dict:
    items = []
    for k in known_keys(cfg):
        try:
            s = status(cfg, k)
        except VerificationError as e:
            s = {"key": k, "verified": False, "code": e.code, "reason": e.message}
        items.append(s)
    for k in ("gate_test", "worker"):
        try:
            items.append(status(cfg, k))
        except VerificationError as e:
            items.append({"key": k, "verified": False, "code": e.code, "reason": e.message})
    return {"ok": True, "code": "OK", "items": items,
            "verified": [x["key"] for x in items if x["verified"]],
            "pending": [x for x in items if not x["verified"]],
            "gate_enabled": bool(cfg.g("verify", "require_local_check", True)),
            "ttl_days": int(cfg.g("verify", "record_ttl_days", 30))}
