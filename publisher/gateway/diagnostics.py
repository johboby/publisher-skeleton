"""一键脱敏排障包：把「现在到底哪里不对」汇聚成一份可安全分享的 JSON。

定位（与既有命令互补）：
  selftest : 本地代码契约与状态不变量（ERROR/WARN）
  onboard  : 上线清单（外部依赖、人工核对、Trae 配置）
  ledger   : 账本一致性
  diagnose : 以上三者的快照 + 环境 + 脱敏审计 + 任务摘要，落成一个文件

只读承诺：除写出报告文件本身外，不写 audit、不改任何任务/账号/令牌/会话、
不触碰浏览器与外部平台。报告经过统一脱敏，可直接贴给他人或交给 AI 排障。
"""
from __future__ import annotations

import json
import platform
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .. import __version__, db
from ..config import validate_config
from ..logging_conf import redact
from ..onboarding import build_onboard, chromium_probe
from .maintenance import build_status
from .selftest import run_selftest
from . import verification as vf
from .. import notify

def vf_query(conn):
    """轻量指标摘要（默认 24h 窗口），避免把整份慢任务样本塞进排障包。"""
    from . import observability as obs
    q = obs.query(conn, hours=24)
    return {k: q[k] for k in ("tasks_total", "results", "error_codes",
                              "latency_ms", "backlog")}


SENSITIVE_KEY = re.compile(
    r"(?i)(cookie|set-cookie|authorization|refresh_token|access_token|token|password|"
    r"sessdata|access_key|master_key|secret|验证码|手机号|phone|sms_code)"
)

TASK_FIELDS = ("id", "status", "adapter", "account_id", "publish_mode", "attempt",
               "error_code", "visibility", "next_run_at", "created_at", "updated_at")


def _redact_obj(value):
    """递归脱敏：敏感键的值整体替换，其余字符串再跑一遍文本脱敏。"""
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if SENSITIVE_KEY.search(str(k)) else _redact_obj(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_obj(x) for x in value]
    if isinstance(value, str):
        return redact(value)
    return value


def _recent_audit(conn, limit: int) -> list[dict]:
    rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            obj = json.loads(item.get("detail") or "{}")
        except (ValueError, TypeError):
            obj = item.get("detail")
        item["detail"] = _redact_obj(obj)
        out.append(item)
    return out


def _recent_tasks(conn, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM publish_tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [{k: d.get(k) for k in TASK_FIELDS} for d in (dict(r) for r in rows)]


def build_diagnostic(cfg, conn, reg, *, apply: bool = False,
                     audit_limit: int = 200) -> dict:
    st = run_selftest(cfg, conn, reg)
    status = build_status(cfg, conn, reg)
    onb = build_onboard(cfg, conn, reg)
    mm = db.ledger_mismatches(conn)
    cv = validate_config(cfg)
    cp = chromium_probe()

    hints = []
    for h in st["hints"] + status["hints"] + [s["command"] for s in onb["required_remaining"]]:
        if h and h not in hints:
            hints.append(h)

    ov = vf.overview(cfg)
    report = _redact_obj({
        "schema": "local-publisher-diagnostic/1",
        "generated_at": db.now(),
        "version": __version__,
        "environment": {
            "python": sys.version.split()[0], "platform": platform.platform(),
            "journal_mode": str(db.ACTIVE_JOURNAL_MODE),
            "data_dir_absolute": cfg.data_dir.is_absolute(),
            "publish_mode": cfg.g("publish", "mode", "draft"),
            "config": cv,
            "chromium": cp,
        },
        "verdict": {
            "local_contract_ok": st["passed"],
            "ledger_consistent": not mm,
            "onboard_ready": onb["ready"],
            "error_codes": [c["check"] for c in st["errors"]],
            "warning_codes": [c["check"] for c in st["warnings"]],
        },
        "selftest": st,
        "doctor_summary": {
            "tables": len(db.tables(conn)), "expected": len(db.EXPECTED_TABLES),
            "accounts": status["accounts"], "backups": status["backups"],
            "login_sessions": status["login_sessions"],
            "selectors_unverified": status["selectors_unverified"],
        },
        "status_summary": {
            "tasks": status["tasks"], "approvals_active": status["approvals_active"],
            "paused": status["paused"], "hints": status["hints"],
        },
        "ledger": {"checked_tasks": conn.execute(
            "SELECT count(*) FROM publish_tasks").fetchone()[0],
                   "mismatch_count": len(mm), "mismatches": mm},
        "onboard": {"ready": onb["ready"],
                    "required_remaining": onb["required_remaining"],
                    "recommended": onb["recommended"]},
        "verification": ov,
        "metrics": vf_query(conn),
        "gates": {"precheck_enabled": bool(cfg.g("precheck", "enabled", True)),
                  "verification_gate": ov["gate_enabled"],
                  "notify": notify.config_check(cfg)},
        "recent_audit": _recent_audit(conn, audit_limit),
        "recent_tasks": _recent_tasks(conn),
        "next_steps": hints,
        "privacy": "已脱敏：敏感键值整体替换，其余文本过滤 Cookie/Token/手机号/验证码；"
                   "不含凭据文件内容、主密钥、SESSDATA 或登录态",
        "scope": "本地代码/账本/环境快照；不含真实平台页面与投稿接口的核对结果",
    })

    out = {"ok": True, "code": "OK", "apply": apply,
           "verdict": report["verdict"], "next_steps": hints,
           "report_size_chars": len(json.dumps(report, ensure_ascii=False))}
    if not apply:
        out["dry_run"] = True
        out["report"] = report
        return out
    d = cfg.sub("diagnostics")
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"diagnostic-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        p.chmod(0o600)
    except OSError:
        pass
    out.update({"dry_run": False, "path": str(p), "note": "报告可直接分享；不含凭据内容"})
    return out
