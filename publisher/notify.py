"""P2 分级告警：本地结构化文件 + 可选 webhook，带去重与脱敏。

兼容边界：本地 notifications.jsonl 保持原有字段与 level 取值（HIGH/INFO），
因为 status / diagnose 依赖它取近期告警；新增 severity 字段承载标准等级。
不回传模型、不占 MCP stdout、不含凭据内容。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import db
from .logging_conf import redact

log = logging.getLogger("publisher.notify")

# 标准等级 → 本地文件里的 level（兼容既有 status 取 HIGH 的逻辑）
SEVERITY_TO_LEVEL = {"INFO": "INFO", "WARN": "WARN", "CRITICAL": "HIGH", "HIGH": "HIGH"}
_LOCK = threading.Lock()
_RECENT: dict[str, float] = {}


def _safe_detail(detail: dict) -> dict:
    """递归脱敏：敏感键整体替换，其余字符串跑文本脱敏。"""
    from .logging_conf import SENSITIVE_KEY
    def conv(v):
        if isinstance(v, dict):
            return {k: ("[REDACTED]" if SENSITIVE_KEY.search(str(k)) else conv(x))
                    for k, x in v.items()}
        if isinstance(v, list):
            return [conv(x) for x in v]
        if isinstance(v, str):
            return redact(v)[:500]
        return v
    return conv(detail or {})


def _dedupe_key(level: str, action: str, detail: dict) -> str:
    # 只用少量稳定字段做去重键，避免 task_id 不同导致同类告警刷屏
    parts = [level.upper(), action]
    for k in ("account_id", "adapter", "code", "error_code"):
        if k in detail:
            parts.append(f"{k}={detail[k]}")
    return "|".join(parts)


def _write_local(cfg, record: dict) -> None:
    p = cfg.sub("logs") / "notifications.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        p.chmod(0o600)
    except OSError:
        pass


def _post_webhook(cfg, record: dict) -> dict:
    url = cfg.g("notify", "webhook_url")
    if not url:
        return {"sent": False, "reason": "webhook_url 未配置"}
    if not str(url).startswith(("https://", "http://")):
        return {"sent": False, "reason": "webhook_url 协议非法"}
    timeout = float(cfg.g("notify", "timeout_seconds", 3))
    body = json.dumps({"msgtype": "text", "text": {"content":
                      f"[local-publisher] {record['severity']} {record['action']}\n"
                      + json.dumps(record["detail"], ensure_ascii=False)[:800]}},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(str(url), data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"sent": True, "status": resp.status}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"sent": False, "reason": f"webhook 投递失败: {type(e).__name__}: {str(e)[:150]}"}
    except Exception as e:
        return {"sent": False, "reason": f"webhook 投递失败: {type(e).__name__}"}


def emit(cfg, level: str, action: str, detail: dict | None = None,
         *, force: bool = False) -> dict:
    """发一条告警。返回结构化结果；任何告警通道失败都不影响业务主流程。

    level: INFO / WARN / CRITICAL（兼容旧调用方的 HIGH）
    """
    if not cfg.g("notify", "enabled", True):
        return {"ok": True, "skipped": "notify.enabled=false"}
    sev = "CRITICAL" if str(level).upper() in ("CRITICAL", "HIGH") else str(level).upper()
    sev = sev if sev in ("INFO", "WARN", "CRITICAL") else "INFO"
    detail = _safe_detail(detail or {})
    key = _dedupe_key(sev, action, detail)
    ttl = int(cfg.g("notify", "dedupe_seconds", 300))
    with _LOCK:
        now = time.monotonic()
        for k in [k for k, t in _RECENT.items() if now - t > ttl]:
            _RECENT.pop(k, None)
        if not force and key in _RECENT:
            return {"ok": True, "skipped": "deduped", "key": key,
                    "note": f"相同告警 {ttl}s 内只推一次"}
        _RECENT[key] = now
    local_level = SEVERITY_TO_LEVEL.get(sev, "INFO")
    record = {"ts": db.now(), "level": local_level, "severity": sev,
              "action": action, "detail": detail}
    out = {"ok": True, "code": "OK", "level": sev, "action": action,
           "local": False, "webhook": {"sent": False, "reason": "channel=local"}}
    try:
        _write_local(cfg, record)
        out["local"] = True
    except Exception as e:
        out["local_error"] = f"{type(e).__name__}: {str(e)[:150]}"
    channel = cfg.g("notify", "channel", "local")
    if channel == "webhook" and sev in ("WARN", "CRITICAL"):
        out["webhook"] = _post_webhook(cfg, record)
    try:
        log.warning("notify %s %s: %s", sev, action, detail)
    except Exception:
        pass
    return out


def config_check(cfg) -> dict:
    """只读配置检查，供 doctor / selftest 使用（不发任何告警）。"""
    ch = cfg.g("notify", "channel", "local")
    url = cfg.g("notify", "webhook_url")
    issues, warnings = [], []
    if ch not in ("local", "webhook"):
        issues.append(f"notify.channel={ch!r} 只支持 local|webhook")
    if ch == "webhook" and not url:
        warnings.append("notify.channel=webhook 但未配置 webhook_url，告警只会落本地文件")
    if url and not str(url).startswith(("https://", "http://")):
        issues.append("notify.webhook_url 协议非法（须 http/https）")
    note = "webhook 仅投递 WARN/CRITICAL；失败只记日志不影响发布链路"
    if issues:
        note = "; ".join(issues)
    elif warnings:
        note += "；注意: " + "; ".join(warnings)
    return {"ok": not issues, "channel": ch, "webhook_configured": bool(url),
            "dedupe_seconds": int(cfg.g("notify", "dedupe_seconds", 300)),
            "issues": issues, "warnings": warnings, "note": note}


def recent(cfg, limit: int = 20) -> list[dict]:
    p = cfg.sub("logs") / "notifications.jsonl"
    if not p.is_file():
        return []
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines()[-limit:]:
            if line.strip():
                out.append(json.loads(line))
    except (OSError, ValueError):
        return out
    return out
