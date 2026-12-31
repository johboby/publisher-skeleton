"""供 Trae 等 MCP 客户端调用的 stdio Server（11 个受控工具）。

写操作只到「本地入队」为止，真正的浏览器动作由本机常驻 worker 执行；
publish 必须携带人工签发的 confirm_token，模型无法自行签发。

注意：stdio 传输下 stdout 是协议通道，日志只能进 stderr 或文件。
"""
from __future__ import annotations

import functools
import json
import sys
import traceback

try:
    from fastmcp import FastMCP
except ImportError:
    print("缺少 fastmcp：先在项目目录执行 `uv sync`（MCP Server 依赖）", file=sys.stderr)
    raise SystemExit(1)

from datetime import datetime, timedelta, timezone

from publisher import db
from publisher.account.health import action_for, check_account
from publisher.account.registry import Registry
from publisher.adapters.registry import configure as configure_adapters
from publisher.config import load_config, validate_config
from publisher.gateway import queue
from publisher.logging_conf import setup_logging
from publisher.models import ToolEnvelope


def _fatal(code: str, message: str, **extra) -> None:
    """stdio 下 stdout 是协议通道，启动诊断只能进 stderr。"""
    print(json.dumps({"ok": False, "code": code, "message": message, **extra},
                     ensure_ascii=False), file=sys.stderr)
    raise SystemExit(1)


cfg = load_config()
cv = validate_config(cfg)
if not cv["ok"]:
    _fatal("CONFIG_INVALID", "config.yaml 校验失败，MCP Server 拒绝启动；"
           "在终端执行 publisher doctor 查看全部错误", errors=cv["errors"])
try:
    conn = db.connect(cfg)
    db.init_db(conn)
except Exception as e:
    _fatal("DB_UNAVAILABLE", f"无法打开/初始化本地账本：{e}；"
           "确认 .data 位于本机文件系统（非 NFS/SMB/virtiofs），并执行 publisher init",
           hint="publisher doctor")
reg = Registry(cfg, conn)
configure_adapters(cfg, mode=cfg.g("publish", "mode", "draft"))
setup_logging(cfg, to_file=True, quiet=True)  # 绝不占用 stdout
for w in cv["warnings"]:
    print(f"[config warning] {w}", file=sys.stderr)

mcp = FastMCP("local-publisher")


def _env(**kw) -> dict:
    return ToolEnvelope(**kw).as_dict()


def safe_tool(fn):
    """所有 MCP 工具的统一异常边界：模型侧永远拿到结构化 envelope，不收到裸异常。

    functools.wraps 保留 __wrapped__ 与函数签名，FastMCP 仍能正确生成工具 schema。
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            from publisher.gateway.input_contract import InputContractError
            if isinstance(e, InputContractError):
                return _env(ok=False, code=e.code, message=e.message,
                            details={"hint": "入口参数不满足契约，未写入任何数据"})
            traceback.print_exc(file=sys.stderr)  # stdout 是协议通道
            return _env(ok=False, code="TOOL_ERROR",
                        message=f"工具执行失败：{type(e).__name__}: {str(e)[:300]}",
                        details={"hint": "完整调用栈见 stderr；可先跑 publisher selftest / publisher doctor"})
    return wrapper


# ---------- 只读 ----------

@mcp.tool
@safe_tool
def list_accounts(platform: str | None = None) -> dict:
    """列出本机已注册账号及登录态。只读，不产生任何对外动作。"""
    return _env(data={"accounts": reg.list(platform)})


@mcp.tool
@safe_tool
def check_login(account_id: str, deep: bool = False) -> dict:
    """检查某账号登录态。deep=True 会启动本机浏览器做一次轻量探测（较慢）；
    默认只查库状态，不启动浏览器。返回 need_login 与建议执行的本机命令。"""
    r = check_account(cfg, conn, reg, account_id, deep=deep)
    fail_action = "" if r.get("ok") else "publisher doctor  # 检查 chromium 与凭据"
    return _env(
        ok=r.get("ok", False), code=r.get("code", "OK"), message=r.get("message", ""),
        data={"account": r,
              "action": r.get("action") or fail_action
                        or action_for(r.get("status", "UNKNOWN"), account_id)},
        need_login=bool(r.get("need_login")),
    )


@mcp.tool
@safe_tool
def request_login(account_id: str) -> dict:
    """为账号创建一次人工登录会话并返回本机执行命令。
    不启动浏览器、不索取密码：扫码/验证码必须由人在本机完成。"""
    acc = reg.get(account_id)
    if not acc:
        return _env(ok=False, code="ACCOUNT_NOT_FOUND", message=f"未注册账号 {account_id}")
    sid = db.new_id("login")
    ttl = int(cfg.g("health", "login_session_ttl_seconds", 600))
    db.expire_login_sessions(conn, account_id)
    # 同一账号只保留一个待办会话，避免重复 request_login 堆积 WAITING_HUMAN
    conn.execute("UPDATE login_sessions SET state='SUPERSEDED' "
                 "WHERE account_id=? AND state='WAITING_HUMAN'", (account_id,))
    conn.execute(
        "INSERT INTO login_sessions (id, account_id, state, created_at, expires_at) VALUES (?,?,?,?,?)",
        (sid, account_id, "WAITING_HUMAN", db.now(),
         (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()),
    )
    conn.commit()
    db.audit(conn, "mcp:request_login", "request_login", account_id, {"session": sid})
    # B站登录态由 biliup 后端管理，不能走 Playwright 有头登录
    login_cmd = (f"publisher bili-login --account {account_id}"
                 if acc["platform"] == "bilibili" else f"publisher login --account {account_id}")
    return _env(
        need_login=True,
        data={"session_id": sid, "account_id": account_id, "platform": acc["platform"],
              "expires_in_seconds": ttl, "command": login_cmd,
              "then": f"publisher login --status && publisher resume --account {account_id}",
              "note": "登录态只保存在本机 profile 与加密凭据中；完成后用 check_login 复查"},
    )


@mcp.tool
@safe_tool
def preview_draft(content_id: str, account_id: str) -> dict:
    """预览某内容在目标平台的渲染摘要（标题/正文摘要/标签/字数）。只读，不开浏览器。"""
    r = queue.preview(conn, cfg, content_id, account_id)
    return _env(ok=r.get("ok", False), code=r.get("code", "OK"),
                message=r.get("message", ""), data=r)


@mcp.tool
@safe_tool
def get_task_status(task_id: str) -> dict:
    """查询发布任务状态、重试次数、错误码、结果链接与证据引用。只读。
    status=UNKNOWN 表示外部结果不可判定，需人工 publisher reconcile 收敛。"""
    t = queue.get_task(conn, task_id)
    if not t:
        return _env(ok=False, code="TASK_NOT_FOUND", message=task_id)
    ev = queue.get_evidence(conn, task_id)
    return _env(data={"task": t, "evidence": ev.get("evidence"), "effect": ev.get("effect"),
                      "action": action_for(t.get("status", ""), t["account_id"])
                      if t.get("status") == "NEED_LOGIN" else
                      ("publisher reconcile --task " + task_id + " --outcome success --url <稿件URL>"
                       if t.get("status") == "UNKNOWN" else "")})


@mcp.tool
@safe_tool
def list_tasks(status: str | None = None, limit: int = 20) -> dict:
    """列出发布任务摘要。只读。"""
    return _env(data={"tasks": queue.list_tasks(conn, status, limit)})


# ---------- 本地写（不入队浏览器动作） ----------

@mcp.tool
@safe_tool
def create_draft(title: str, body_md: str, account_ids: list[str],
                 media: list[str] | None = None, tags: list[str] | None = None,
                 cover: str | None = None, metadata: dict | None = None) -> dict:
    """把内容登记为本地草稿，不发布、不开浏览器。
    B站视频必须传 media（本地视频路径）；metadata 可覆盖平台参数，如 {"tid":21,"copyright":1}。
    返回 content_id 与每个账号的 draft_id；用 preview_draft 预览后由人工签发审批令牌。"""
    try:
        c = queue.create_content(conn, title, body_md, media=media, tags=tags,
                                 cover=cover, metadata=metadata,
                                 created_by="mcp:create_draft")
        drafts = queue.create_drafts(conn, c["id"], account_ids, created_by="mcp:create_draft")
    except Exception as e:
        from publisher.gateway.input_contract import InputContractError
        if isinstance(e, InputContractError):
            return _env(ok=False, code=e.code, message=e.message,
                        details={"hint": "入口参数不满足契约，未写入任何数据"})
        return _env(ok=False, code="CREATE_FAILED", message=str(e))
    from publisher.gateway.input_contract import check_media_paths
    media_check = check_media_paths(media)
    return _env(data={"content_id": c["id"], "content_hash": c["content_hash"],
                      "drafts": drafts, "media_check": media_check,
                      "next": "preview_draft → 人工 publisher approve → publish(confirm_token)"})


@mcp.tool
@safe_tool
def publish(content_id: str, account_ids: list[str], confirm_token: str,
            schedule_at: str | None = None) -> dict:
    """提交发布任务（仅本地入队，浏览器动作由 worker 执行）。
    必须携带由本机 `publisher approve` 人工签发的 confirm_token；缺失或校验失败时
    只返回拒绝原因，不产生任何对外动作。重复提交同一内容会命中幂等键。"""
    r = queue.enqueue(conn, cfg, content_id, account_ids, confirm_token, schedule_at=schedule_at)
    return _env(ok=r.get("ok", False), code=r.get("code", "OK"),
                message=r.get("message", ""),
                data={k: v for k, v in r.items() if k not in ("ok", "code", "message")})


@mcp.tool
@safe_tool
def cancel_task(task_id: str) -> dict:
    """取消未越过提交边界且未进入终态的发布任务。
    已 VERIFYING / effect=SUBMITTED 时返回 CANCEL_REQUESTED_VERIFYING，不承诺撤销副作用。"""
    r = queue.cancel_task(conn, task_id)
    return _env(ok=r.get("ok", False), code=r.get("code", "OK"),
                message=r.get("message", ""), data=r,
                task_id=task_id)


@mcp.tool
@safe_tool
def resume_login_recovery(account_id: str) -> dict:
    """人工在本机完成登录后调用：确认账号健康，并复用原业务幂等键恢复挂起任务。
    不读取/导出 Cookie，不新建任务；已提交的任务转 UNKNOWN 等待人工裁决。"""
    from publisher.cli import _resume_one
    r = _resume_one(cfg, conn, reg, account_id)
    ok = not r["probe"].get("need_login") and r["probe"].get("ok", False)
    return _env(ok=ok, code="OK" if ok else "NEED_LOGIN",
                need_login=not ok, data=r,
                message="" if ok else "登录态尚未确认，请先在终端完成人工登录")


@mcp.tool
@safe_tool
def revoke_token(token: str | None = None, content_hash: str | None = None,
                 all_tokens: bool = False) -> dict:
    """保护性工具：撤销审批令牌（按 token / 内容哈希 / 全局 kill-switch）。
    不触发任何发布动作，可用于发现异常时立即收窄授权面。"""
    from publisher.approval import revoke_token as do_revoke
    r = do_revoke(cfg, token=token, conn=conn, content_hash=content_hash, all_tokens=all_tokens)
    return _env(ok=r.get("ok", False), code=r.get("code", "OK"), data=r)


def main() -> None:
    mcp.run()  # 默认 stdio


if __name__ == "__main__":
    main()
