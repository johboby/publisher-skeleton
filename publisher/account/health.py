"""登录态健康探测：把「掉线」变成 NEED_LOGIN 降级 + 一键恢复，而不是静默发错号。"""
from __future__ import annotations

from datetime import datetime, timezone

from .. import db
from ..errors import classify
from ..logging_conf import get_logger
from ..models import AccountStatus
from .session import SessionManager

log = get_logger("publisher.health")


def action_for(status: str, account_id: str) -> str:
    if status == AccountStatus.OK.value:
        return "账号可用"
    if status == AccountStatus.NEED_LOGIN.value:
        return f"publisher login --account {account_id} && publisher resume --account {account_id}"
    if status == AccountStatus.NEED_PROFILE_RECOVERY.value:
        return (f"publisher profile-check --account {account_id}  # 确认无残留 Chromium 后人工恢复，"
                f"再 publisher resume --account {account_id}")
    if status == AccountStatus.PAUSED.value:
        return f"publisher resume --account {account_id}"
    return f"publisher login --status  # 尚未登录 {account_id}"


def apply_cooldown(cfg, conn, account_id: str, *, kind: str, base_seconds: int | None = None) -> dict:
    """账号级指数冷却：重复风控/失效越频繁，冷却越长；不扩散到全局。"""
    acc = db.get_account(conn, account_id) or {}
    score = int(acc.get("risk_score") or 0)
    base = int(base_seconds or cfg.g("health", "cooldown_base_seconds", 600))
    # 2^min(score,4) 倍，上限 24h；容忍本地时钟回拨
    seconds = min(base * (2 ** min(score, 4)), 86400)
    return db.set_cooldown(conn, account_id, seconds,
                           reason=f"{kind}: 风险分={score}，指数冷却", risk_delta=1)


def mark_need_login(cfg, conn, registry, account_id: str, reason: str = "") -> None:
    registry.set_status(account_id, AccountStatus.NEED_LOGIN.value)
    db.audit(conn, "health", "mark_need_login", account_id, {"reason": reason[:300]})
    # 短冷却避免对失效账号反复探测；不删除 QUEUED/RETRY_WAIT 任务
    apply_cooldown(cfg, conn, account_id, kind="AUTH_EXPIRED",
                   base_seconds=int(cfg.g("health", "login_cooldown_seconds", 300)))
    # 不删除该账号的 QUEUED/RETRY_WAIT 任务；claimable_tasks 会因账号状态非 OK 自动跳过
    log.warning("account %s -> NEED_LOGIN: %s", account_id, reason)


def check_account(cfg, conn, registry, account_id: str, deep: bool = False) -> dict:
    acc = registry.get(account_id)
    if not acc:
        return {"ok": False, "code": "ACCOUNT_NOT_FOUND", "message": f"未注册账号 {account_id}"}

    status = acc["status"]
    if not deep:
        # 默认只查库状态：不启动浏览器，避免 IDE 内每次检查都拉起 Chromium
        return {
            "ok": True, "code": "OK", "status": status, "need_login": status != "OK",
            "account_id": account_id, "last_check_at": acc["last_check_at"],
            "action": action_for(status, account_id),
        }

    # 无浏览器适配器（如 B站 biliup 后端）：走后端自己的登录态检查
    try:
        from ..adapters.registry import get_adapter
        from ..gateway.queue import default_form
        try:
            adapter = get_adapter(acc["platform"], default_form(acc["platform"]))
        except NotImplementedError:
            adapter = None
        if adapter is not None and not getattr(adapter, "needs_browser", True):
            if hasattr(adapter, "bind_account"):
                adapter.bind_account(account_id)
            adapter.check_auth(None)
            registry.touch_check(account_id)
            if status != AccountStatus.OK.value:
                registry.set_status(account_id, AccountStatus.OK.value)
            db.audit(conn, "health", "backend_probe_ok", account_id)
            return {"ok": True, "code": "OK", "status": "OK", "need_login": False,
                    "account_id": account_id, "action": "账号可用"}
    except Exception as e:
        code = classify(e).value
        if code == "AUTH_EXPIRED":
            mark_need_login(cfg, conn, registry, account_id, str(e))
            return {"ok": True, "code": "OK", "status": "NEED_LOGIN", "need_login": True,
                    "account_id": account_id, "error_code": code,
                    "action": action_for("NEED_LOGIN", account_id)}
        return {"ok": False, "code": code, "status": status,
                "account_id": account_id, "message": str(e), "action": "publisher doctor"}

    sm = SessionManager(cfg, conn, registry)
    try:
        with sm.acquire(account_id, headless=True, check_identity=True):
            registry.touch_check(account_id)
            if status != AccountStatus.OK.value:
                registry.set_status(account_id, AccountStatus.OK.value)
            db.audit(conn, "health", "probe_ok", account_id)
            return {
                "ok": True, "code": "OK", "status": "OK", "need_login": False,
                "account_id": account_id, "action": "账号可用",
            }
    except Exception as e:
        code = classify(e).value
        if code == "AUTH_EXPIRED":
            mark_need_login(cfg, conn, registry, account_id, str(e))
            return {
                "ok": True, "code": "OK", "status": "NEED_LOGIN", "need_login": True,
                "account_id": account_id, "error_code": code,
                "action": action_for("NEED_LOGIN", account_id),
            }
        return {"ok": False, "code": code, "status": status, "account_id": account_id,
                "message": str(e), "action": "publisher doctor"}


def probe_idle(cfg, conn, registry, force: bool = False) -> dict:
    """空闲账号周期探测（每 health.idle_check_seconds 一次，不产生写操作）。"""
    ttl = int(cfg.g("health", "idle_check_seconds", 7200))
    checked, changed = [], []
    for acc in registry.list():
        if acc["status"] != AccountStatus.OK.value:
            continue
        ts = acc.get("last_check_at")
        if not force and ts:
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds()
                if age < ttl:
                    continue
            except ValueError:
                pass
        r = check_account(cfg, conn, registry, acc["id"], deep=True)
        checked.append(acc["id"])
        if r.get("need_login"):
            changed.append(acc["id"])
    return {"checked": checked, "need_login": changed}
