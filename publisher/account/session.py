"""一账号一 profile 的会话管理：文件锁 + Playwright 持久化上下文 + 启动身份断言。

铁律（开发方案 §5.1）：
  1. 一个 acct_id ↔ 一个 user_data_dir
  2. 不在同一 profile 内「退出再登另一个号」
  3. 同一 profile 禁止两进程同时打开（fcntl 锁 + Chromium SingletonLock）
  4. 关闭必须 context.close()，不可 SIGKILL
  5. 代理 / timezone / locale 固定绑定，会话中途不换
"""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path

from .. import db
from ..errors import AuthExpired, SessionBusy
from ..logging_conf import get_logger
from .credentials import CredentialStore
from .profile_check import clear_owner, write_owner

log = get_logger("publisher.session")

LOGIN_REDIRECT = ["signin", "passport", "/login", "account.zhihu.com", "passport.bilibili.com"]


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError("未安装 playwright：执行 `uv sync && playwright install chromium`") from e
    return sync_playwright()


class SessionManager:
    def __init__(self, cfg, conn, registry):
        self.cfg, self.conn, self.reg = cfg, conn, registry
        self.creds = CredentialStore(cfg)

    def lock_path(self, account_id: str) -> Path:
        return self.cfg.sub("locks") / f"{account_id}.lock"

    def profile_dir(self, acc: dict) -> Path:
        p = Path(acc["profile_dir"])
        p.mkdir(parents=True, exist_ok=True)
        return p

    @contextmanager
    def acquire(self, account_id: str, *, headless: bool = True, check_identity: bool = True):
        """取得该账号独占的持久化浏览器上下文。"""
        acc = self.reg.get(account_id)
        if not acc:
            raise ValueError(f"账号未注册: {account_id}")
        if not acc["enabled"]:
            raise SessionBusy(f"账号已禁用: {account_id}", account_id=account_id)

        lock = self.lock_path(account_id)
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+") as lf:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise SessionBusy(f"profile 正被占用: {account_id}", account_id=account_id) from e

            profile = self.profile_dir(acc)
            write_owner(self.cfg, account_id, str(profile))
            pw = None
            ctx = None
            try:
                pw = _playwright().start()
                kwargs = dict(
                    user_data_dir=str(profile),
                    headless=headless,
                    timezone_id=acc["timezone"],
                    locale=acc["locale"],
                    args=["--disable-blink-features=AutomationControlled"],
                )
                if acc.get("proxy_enc"):
                    kwargs["proxy"] = {"server": self.creds.decrypt(acc["proxy_enc"])}
                ctx = pw.chromium.launch_persistent_context(**kwargs)
                if check_identity and not self._assert_identity(ctx, acc):
                    raise AuthExpired(f"登录态失效或身份不符: {account_id}", account_id=account_id)
                yield ctx
            finally:
                # 关闭顺序：context.close → 浏览器退出 → 清 owner 记录 → 释放文件锁
                if ctx is not None:
                    ctx.close()  # 必须完整关闭，Chromium 才能 flush Cookie/Storage
                if pw is not None:
                    pw.stop()
                clear_owner(self.cfg, account_id)
                fcntl.flock(lf, fcntl.LOCK_UN)

    def _assert_identity(self, ctx, acc: dict) -> bool:
        """启动后第一件事：确认仍在该账号的已登录会话中，防串号。"""
        if acc["status"] == "NEED_LOGIN":
            return False
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        url = (page.url or "").lower()
        if any(k in url for k in LOGIN_REDIRECT):
            db.audit(self.conn, "session", "identity_failed", acc["id"], {"url": page.url})
            return False
        # 轻量身份探测：打开创作页，检查是否跳转登录页 / 出现登录引导
        from .login_cli import entry_for
        entry, _ready = entry_for(acc["platform"])
        try:
            page.goto(entry, wait_until="domcontentloaded", timeout=15000)
            cur = (page.url or "").lower()
            if any(k in cur for k in LOGIN_REDIRECT):
                db.audit(self.conn, "session", "identity_failed", acc["id"], {"url": page.url})
                return False
            text = page.locator("body").inner_text(timeout=5000)[:2000]
            if "扫码登录" in text or "验证码登录" in text:
                return False
        except Exception as e:  # 网络异常不直接判登录失效，交给后续 classify
            log.warning("identity probe inconclusive: %s", e)
        db.touch_check(self.conn, acc["id"])
        return True

    def orphan_locks(self) -> list[str]:
        """启动时扫描残留锁文件（无法直接判断持有者，交给 doctor 报告）。"""
        return [p.name for p in self.cfg.sub("locks").glob("*.lock")] if self.cfg.sub("locks").exists() else []
