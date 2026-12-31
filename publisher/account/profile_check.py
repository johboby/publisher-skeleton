"""profile 锁安全自检（P1-3）：只报告、不删除 Singleton* 文件。

Chromium 用 SingletonLock / SingletonSocket / SingletonCookie 实现单实例互斥；
异常退出会留下锁与孤儿进程。这里：
  - 网关自己的 owner 文件记录 pid + profile 路径 + 启动时间；
  - 用 /proc/<pid>/cmdline（Linux）或 ps（macOS）核对进程是否真的持有该 profile；
  - 只有 owner 已死且无任何进程命令行匹配该 profile 时才判 orphan 并降级账号；
  - 绝不执行 rm / 强制清理，恢复动作留给本机人工运维。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from .. import db
from ..models import AccountStatus

SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def owner_path(cfg, account_id: str) -> Path:
    return cfg.sub("locks") / f"{account_id}.owner"


def write_owner(cfg, account_id: str, profile_dir: str) -> Path:
    p = owner_path(cfg, account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"pid": os.getpid(), "profile_dir": str(profile_dir),
                             "started_at": time.time(), "account_id": account_id},
                            ensure_ascii=False), encoding="utf-8")
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return p


def clear_owner(cfg, account_id: str) -> None:
    p = owner_path(cfg, account_id)
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="ignore")
    except OSError:
        pass
    try:
        return subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                              capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return ""      # 读不到就保守处理：视为可能存活


def _profile_in_cmdline(profile_dir: str) -> bool:
    """扫描进程命令行，判断是否有 Chromium 仍持有该 user-data-dir。"""
    needle = f"--user-data-dir={profile_dir}"
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="ignore")
            except OSError:
                continue
            if needle in cmd:
                return True
        return False       # /proc 可用且已完整扫描
    except OSError:        # 非 Linux：退化为 ps 全量
        try:
            out = subprocess.run(["ps", "-A", "-o", "command="],
                                 capture_output=True, text=True, timeout=5).stdout
            return needle in out
        except Exception:
            return True    # 无法确认 → 保守认为有进程持有


def inspect(cfg, conn, reg, *, degrade: bool = True) -> dict:
    """逐账号检查锁状态；degrade=True 时把明确孤儿账号标 NEED_PROFILE_RECOVERY。"""
    items, degraded = [], []
    for acc in db.list_accounts(conn):   # 需要 profile_dir 原文，reg.list() 是精简视图
        profile = Path(acc["profile_dir"])
        present = [f for f in SINGLETON_FILES if (profile / f).exists()]
        own = owner_path(cfg, acc["id"])
        owner = None
        if own.exists():
            try:
                owner = json.loads(own.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                owner = {"pid": 0, "profile_dir": str(profile), "corrupt": True}
        alive = bool(owner and _pid_alive(int(owner.get("pid") or 0)))
        cmd_match = bool(alive and str(profile) in _cmdline(int(owner["pid"])))
        holder = _profile_in_cmdline(str(profile)) if present else False

        if not present:
            verdict, action = "OK", ""
        elif alive and (cmd_match or holder):
            verdict, action = "ACTIVE", "会话进行中，勿触碰"
        elif owner and not alive and not holder:
            verdict = "ORPHAN_OWNER"
            action = (f"owner pid={owner.get('pid')} 已退出且无 Chromium 持有该 profile；"
                      "需人工确认后清理 Singleton*，再 publisher profile-check --clear")
        elif not owner and not holder:
            verdict = "STALE_UNKNOWN_OWNER"
            action = "无 owner 记录且无进程持有；需人工确认后清理"
        else:
            verdict, action = "HOLDER_UNCERTAIN", "无法确认持有者，保守不处理"

        if verdict in ("ORPHAN_OWNER", "STALE_UNKNOWN_OWNER") and degrade:
            reg.set_status(acc["id"], AccountStatus.NEED_PROFILE_RECOVERY.value)
            db.audit(conn, "profile_check", "need_profile_recovery", acc["id"],
                     {"verdict": verdict, "singleton_files": present})
            degraded.append(acc["id"])
        items.append({"account_id": acc["id"], "platform": acc["platform"],
                      "profile_dir": str(profile), "singleton_files": present,
                      "owner": owner, "owner_alive": alive, "holder_found": holder,
                      "verdict": verdict, "action": action,
                      "current_status": acc["status"]})
    return {"ok": True, "accounts": items, "degraded": degraded,
            "note": "只报告不删除；确认无 Chromium 进程后由本机人工清理 Singleton* 文件"}


def clear_recovery(cfg, conn, reg, account_id: str) -> dict:
    """人工确认已清理后调用：解除账号降级并清掉陈旧 owner 文件（不删 Singleton*）。"""
    acc = reg.get(account_id)
    if not acc:
        return {"ok": False, "code": "ACCOUNT_NOT_FOUND"}
    clear_owner(cfg, account_id)
    db.clear_cooldown(conn, account_id)
    reg.set_status(account_id, AccountStatus.OK.value)
    db.audit(conn, "cli:profile-check", "clear_recovery", account_id)
    return {"ok": True, "code": "OK", "account_id": account_id,
            "note": "已解除降级；Singleton* 文件若仍存在请先人工清理，再 publisher login --account"}
