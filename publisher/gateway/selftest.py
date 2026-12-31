"""一键只读自检：把「能不能用、有没有错」变成一条可执行命令。

与 doctor / onboard / ledger 的分工：
  - doctor   ：依赖与环境自检（可写探针）
  - onboard  ：上线清单（外部依赖、人工核对、Trae 配置）
  - ledger   ：账本一致性
  - selftest ：**本地代码契约与状态不变量**的全量断言（本模块）

只读承诺：不写 audit、不改任务/账号/令牌/会话、不触碰浏览器与外部平台，
唯一的写动作是事务内 CREATE TABLE 探针并回滚（同 onboard）。
"""
from __future__ import annotations

import importlib.util
import json

from .. import db
from ..adapters.bilibili_video import SELECTOR_FILE as BILI_SPEC
from ..adapters.registry import PLANNED, get_adapter
from ..adapters.spec_util import load_spec, spec_identity
from ..adapters.zhihu_article import SELECTOR_FILE as ZHIHU_SPEC
from ..config import validate_config
from ..onboarding import chromium_probe, emit_mcp_config


def run_selftest(cfg, conn, reg) -> dict:
    checks = []

    def add(name, ok, note="", *, level="ERROR", hint=""):
        checks.append({"check": name, "ok": bool(ok),
                       "level": "OK" if ok else level, "note": note, "hint": hint})

    # ---- 配置与表 ----
    cv = validate_config(cfg)
    add("config_valid", cv["ok"], "; ".join(cv["errors"]) or "配置合法",
        hint="publisher doctor" if not cv["ok"] else "")
    missing = sorted(db.EXPECTED_TABLES - db.tables(conn))
    add("tables_complete", not missing,
        f"{len(db.tables(conn))}/{len(db.EXPECTED_TABLES)} 张表" if not missing
        else f"缺: {', '.join(missing)}",
        hint="publisher init" if missing else "")
    tables_ok = not missing

    # ---- DB 可写（事务内 DDL 回滚，绝不提交） ----
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS _selftest_probe (x TEXT)")
        conn.rollback()
        add("db_transaction_ok", True, "可获取写锁并完成事务内 DDL（已回滚）")
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        add("db_transaction_ok", False, f"{type(e).__name__}: {str(e)[:150]}",
            hint="把 .data 放到本机文件系统，勿用 NFS/SMB/virtiofs")

    # ---- 账号注册与 YAML（与 sync_from_yaml 用同一份契约，避免两处规则漂移） ----
    from .input_contract import InputContractError, check_accounts_yaml
    try:
        import yaml
        raw = yaml.safe_load(cfg.accounts_yaml.read_text(encoding="utf-8")) or {}
        accounts = check_accounts_yaml(raw)
        add("accounts_yaml", True, f"{len(accounts)} 个账号，契约校验通过")
    except InputContractError as e:
        add("accounts_yaml", False, f"{e.code}: {e.message}",
            hint="修正 accounts.yaml 后执行 publisher account")
    except Exception as e:
        add("accounts_yaml", False, f"{type(e).__name__}: {str(e)[:150]}",
            hint="修正 accounts.yaml 的 YAML 语法")
    if tables_ok:
        accs = reg.list()
        add("accounts_registered", len(accs) > 0, f"{len(accs)} 个账号已登记", level="WARN")
    else:
        add("accounts_registered", False, "账本未初始化，跳过", level="WARN",
            hint="publisher init")

    # ---- 平台配置 + 本机核对记录 ----
    from . import verification as vf
    specs = []
    spec_err = []
    for f in (ZHIHU_SPEC, BILI_SPEC):
        try:
            ident = spec_identity(load_spec(f))
            specs.append(f"{ident['platform']}.{ident['form']}")
        except Exception as e:
            spec_err.append(f"ERR:{f.name}:{type(e).__name__}")
    add("selector_specs", len(specs) == 2 and not spec_err,
        ", ".join(specs + spec_err), hint="检查 selector YAML 语法" if spec_err else "")
    ov = vf.overview(cfg)
    unverified = [x["key"] for x in ov["items"] if not x["verified"]
                  and x["key"] not in ("gate_test", "worker")]
    add("selectors_verified", not unverified,
        "未在本机核对/记录已失效: " + ", ".join(
            f"{x['key']}({x['code']})" for x in ov["pending"]
            if x["key"] not in ("gate_test", "worker"))
        if unverified else f"{len(ov['verified'])} 项已签发有效核对记录",
        level="WARN",
        hint="publisher adapter-test / bili-doctor → publisher verify-check --key <key> --confirm"
        if unverified else "")
    add("verification_gate", True,
        f"提交前核对门禁={'开启' if ov['gate_enabled'] else '关闭（仅测试/模拟环境允许）'}"
        f"，TTL={ov['ttl_days']} 天", level="OK")
    from . import observability as obs
    orphans = obs.scan_orphans(conn) if tables_ok else []
    add("orphan_effects", not orphans,
        f"{len(orphans)} 个超时的 PREPARED effect 待巡检"
        if orphans else "无超时未提交意图",
        level="ERROR" if orphans else "OK",
        hint="publisher orphans --apply → publisher repair --purge-orphans --apply"
        if orphans else "")
    from ..notify import config_check as notify_check
    nc = notify_check(cfg)
    add("notify_config", nc["ok"], nc["note"], level="OK" if nc["ok"] else "ERROR",
        hint="检查 config.yaml 的 notify 段；publisher notify-test --config" if not nc["ok"] else "")
    pc = bool(cfg.g("precheck", "enabled", True))
    add("precheck_gate", True,
        f"入队前只读预检={'开启' if pc else '关闭（仅测试/模拟环境允许）'}", level="OK",
        hint="publisher precheck --content <id> --accounts <ids>" if pc else "")
    metric_tables = {"metrics_hourly", "task_metrics"}
    add("metrics_tables", not (metric_tables - db.tables(conn)),
        "指标表齐备" if not (metric_tables - db.tables(conn))
        else f"缺 {sorted(metric_tables - db.tables(conn))}",
        hint="publisher init" if metric_tables - db.tables(conn) else "")

    # ---- 适配器注册 ----
    registered, reg_err = [], []
    for key, (plat, form, _) in PLANNED.items():
        try:
            a = get_adapter(plat, form)
            registered.append(key if a else f"EMPTY:{key}")
            if not a: reg_err.append(key)
        except Exception as e:
            reg_err.append(f"{key}:{type(e).__name__}")
    add("adapters_registered", not reg_err and len(registered) == len(PLANNED),
        f"{len(registered)}/{len(PLANNED)} 已注册" + (f"；异常 {reg_err}" if reg_err else ""),
        hint="publisher doctor" if reg_err else "")
    from ..adapters.plugins import load_declarations
    decls, plug_err = load_declarations(cfg)
    add("adapter_plugins", not plug_err,
        f"{len(decls)} 份声明" + (f"；{plug_err[0]['code']}: {plug_err[0]['message'][:120]}"
                                  if plug_err else "，全部合法"),
        hint="publisher adapter-register --key <key> --unregister --apply 或修正声明文件"
        if plug_err else "")

    # ---- 状态不变量（全表，不受展示 limit 影响） ----
    if not tables_ok:
        for name in ("publish_mode_valid", "idempotency_unique",
                     "claimable_account_serial", "ledger_consistent",
                     "approvals_sane", "login_sessions_sane"):
            add(name, False, "账本未初始化，跳过", level="WARN", hint="publisher init")
    else:
        bad_mode = conn.execute(
            "SELECT count(*) FROM publish_tasks WHERE publish_mode NOT IN ('draft','live')").fetchone()[0]
        add("publish_mode_valid", bad_mode == 0, f"{bad_mode} 条任务含非法 publish_mode",
            hint="人工核查并修正任务记录" if bad_mode else "")
        dup_idem = conn.execute(
            "SELECT count(*) FROM (SELECT idempotency_key FROM publish_tasks "
            "GROUP BY idempotency_key HAVING count(*)>1)").fetchone()[0]
        add("idempotency_unique", dup_idem == 0, f"{dup_idem} 组重复幂等键",
            hint="检查 publish_tasks 唯一约束" if dup_idem else "")
        claimable = db.claimable_tasks(conn, limit=10000)
        aid_seen = [c["account_id"] for c in claimable]
        add("claimable_account_serial", len(aid_seen) == len(set(aid_seen)),
            f"{len(claimable)} 条可执行任务 / {len(set(aid_seen))} 个账号",
            hint="claimable_tasks 应每账号只取一条" if len(aid_seen) != len(set(aid_seen)) else "")
        mm = db.ledger_mismatches(conn)
        add("ledger_consistent", not mm,
            f"{len(mm)} 处不一致" + (f"；首例: {mm[0]['issue']}" if mm else ""),
            hint="publisher ledger → publisher repair --apply" if mm else "")

        # ---- 令牌 / 会话 ----
        import time
        active = conn.execute(
            "SELECT count(*) FROM approvals WHERE consumed_at IS NULL AND revoked_at IS NULL AND exp>?",
            (time.time(),)).fetchone()[0]
        add("approvals_sane", True, f"{active} 个活跃审批令牌", level="OK")
        waiting = conn.execute(
            "SELECT count(*) FROM login_sessions WHERE state='WAITING_HUMAN' AND expires_at>?",
            (db.now(),)).fetchone()[0]
        add("login_sessions_sane", True, f"{waiting} 个待人工登录会话", level="OK")

    # ---- 依赖 / MCP 配置 ----
    deps = {m: importlib.util.find_spec(m) is not None
            for m in ("yaml", "cryptography", "playwright", "fastmcp")}
    missing_dep = [k for k, v in deps.items() if not v]
    add("python_deps", not missing_dep, ", ".join(sorted(deps)),
        level="WARN", hint="uv sync" if missing_dep else "")
    cp = chromium_probe()
    add("chromium_binary", cp["ok"], cp["note"], level="WARN",
        hint="python -m playwright install chromium" if not cp["ok"] else "")
    mc = emit_mcp_config(cfg)
    add("mcp_config_ready", mc["unchanged"] and mc["ok"],
        "已与当前路径一致" if mc["unchanged"] else "仍是占位符或路径已变",
        level="WARN", hint="publisher mcp-config --apply" if not mc["unchanged"] else "")

    errors = [c for c in checks if not c["ok"] and c["level"] == "ERROR"]
    warns = [c for c in checks if not c["ok"] and c["level"] == "WARN"]
    hints = [c["hint"] for c in checks if c["hint"]]
    return {
        "ok": True, "code": "OK",
        "passed": not errors,
        "checks_total": len(checks),
        "errors": errors, "warnings": warns,
        "checks": checks, "hints": hints,
        "scope": "本地代码契约与状态不变量；不含真实平台页面/投稿接口核对",
        "note": ("ERROR 表示本地代码或账本有问题，必须先修；"
                 "WARN 表示外部依赖/人工核对待办，见 publisher onboard"),
    }
