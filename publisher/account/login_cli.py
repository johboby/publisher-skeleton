"""一次性人工登录 CLI 的核心逻辑：有头浏览器 → 扫码/验证码 → 加密落凭据 → 恢复队列。

不自动填密码、不破解验证码、不做自动重新登录（验证码/扫码必须人参与）。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from .. import db
from ..models import AccountStatus
from .session import SessionManager

ENTRY = {
    "zhihu": ("https://zhuanlan.zhihu.com/write", "[contenteditable='true']"),
    "bilibili": ("https://member.bilibili.com/platform/upload/video/frame", "input[type='file']"),
}
READY_TEXT = ("创作中心", "投稿", "写文章", "发布")


def entry_for(platform: str) -> tuple[str, str]:
    return ENTRY.get(platform, ("https://www.zhihu.com", "body"))


def _looks_logged_in(page, ready_selector: str) -> bool:
    url = (page.url or "").lower()
    if any(k in url for k in ("signin", "passport", "/login", "account.zhihu.com")):
        return False
    try:
        if page.locator(ready_selector).count() > 0:
            return True
        text = page.locator("body").inner_text(timeout=3000)
        return any(k in text for k in READY_TEXT) and "扫码登录" not in text
    except Exception:
        return False


def run_login(cfg, conn, registry, account_id: str, timeout: int | None = None) -> dict:
    acc = registry.get(account_id)
    if not acc:
        return {"ok": False, "code": "ACCOUNT_NOT_FOUND", "message": f"未注册 {account_id}"}
    # B站等无浏览器适配器：登录态由后端（biliup cookie 文件）管理，
    # 走 Playwright 有头登录保存的 storage_state 不会被后端读取，属于无效路径。
    try:
        from ..adapters.registry import get_adapter
        from ..gateway.queue import default_form
        adapter = get_adapter(acc["platform"], default_form(acc["platform"]))
        if adapter is not None and not getattr(adapter, "needs_browser", True):
            return {"ok": False, "code": "WRONG_LOGIN_PATH",
                    "message": f"{acc['platform']} 不使用浏览器登录态；请用 publisher bili-login --account {account_id}"}
    except NotImplementedError:
        pass
    ttl = int(timeout or cfg.g("health", "login_session_ttl_seconds", 600))
    entry, ready = entry_for(acc["platform"])
    sid = db.new_id("login")
    db.audit(conn, "cli:login", "request_login", account_id, {"session": sid})
    conn.execute(
        "INSERT INTO login_sessions (id, account_id, state, created_at, expires_at) VALUES (?,?,?,?,?)",
        (sid, account_id, "WAITING_HUMAN", db.now(),
         (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()),
    )
    conn.commit()

    sm = SessionManager(cfg, conn, registry)
    try:
        with sm.acquire(account_id, headless=False, check_identity=False) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(entry, wait_until="domcontentloaded", timeout=30000)
            print(f"[{account_id}] 已打开浏览器，请完成扫码/验证码登录（{ttl}s 内）…")
            deadline = time.time() + ttl
            while time.time() < deadline:
                if _looks_logged_in(page, ready):
                    break
                time.sleep(2)
            else:
                conn.execute("UPDATE login_sessions SET state='TIMEOUT' WHERE id=?", (sid,))
                conn.commit()
                return {"ok": False, "code": "LOGIN_TIMEOUT", "message": "登录等待超时，请重试"}

            # 只持久化登录态，绝不存密码
            state = ctx.storage_state()
            sm.creds.save_json(account_id, "storage_state", state)
            conn.execute("UPDATE login_sessions SET state='COMPLETED' WHERE id=?", (sid,))
            conn.commit()
    except Exception as e:
        return {"ok": False, "code": "LOGIN_ERROR", "message": str(e)}

    # 收敛同账号其它待办会话（含 MCP request_login 创建的）：登录已完成，不再显示为待办
    conn.execute("UPDATE login_sessions SET state='COMPLETED' "
                 "WHERE account_id=? AND state='WAITING_HUMAN'", (account_id,))
    conn.commit()
    registry.set_status(account_id, AccountStatus.OK.value)
    registry.touch_check(account_id)
    db.audit(conn, "cli:login", "login_completed", account_id, {"session": sid})
    return {"ok": True, "code": "OK", "account_id": account_id,
            "message": "登录态已加密保存，队列可恢复"}


def login_status(cfg, conn, registry) -> list[dict]:
    from .health import action_for
    sm = SessionManager(cfg, conn, registry)
    try:
        from ..adapters.registry import get_adapter
        from ..gateway.queue import default_form
        bili = get_adapter("bilibili", default_form("bilibili"))
    except Exception:
        bili = None
    out = []
    for a in registry.list():
        # B站凭据由 biliup 后端自己保存；这里只显示「文件在不在」，不读内容
        cred = (bili.cookie_file(a["id"]).exists() if bili and a["platform"] == "bilibili"
                else sm.creds.has(a["id"]))
        out.append({
            "id": a["id"], "platform": a["platform"], "display_name": a["display_name"],
            "status": a["status"], "last_check_at": a["last_check_at"],
            "has_credential": cred,
            "credential_kind": "biliup cookie 文件" if a["platform"] == "bilibili" else "加密 storage_state",
            "action": action_for(a["status"], a["id"]),
        })
    return out
