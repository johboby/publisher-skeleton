"""发布网关 worker（v0.4）：租约 + 双层账本 + 账号级串行 + 未知态收敛。

核心不变量：
  - 队列只能承诺「至少一次执行」；外部副作用靠 effect 账本与平台回查收敛，不假装恰好一次。
  - RUNNING（未提交）崩溃可安全重排；VERIFYING/effect=SUBMITTED 崩溃只进 UNKNOWN，绝不重跑。
  - 每任务构造独立适配器实例，禁止单例适配器在任务间 bind(account) 共享可变状态。
  - 所有状态迁移校验 lease_token + version（fencing），旧 worker 无法覆写新状态。
"""
from __future__ import annotations

import json
import random
import signal
import sqlite3
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from .. import db
from ..account.health import apply_cooldown, mark_need_login
from . import policy, verify as verify_mod
from ..account.session import SessionManager
from ..adapters.base import Draft
from ..adapters.registry import get_adapter
from ..errors import classify, is_retryable
from ..logging_conf import get_logger
from ..models import ErrorCode, TaskStatus

log = get_logger("publisher.worker")

TERMINAL = {TaskStatus.SUCCESS.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value}
CROSS_BOUNDARY = "SUBMITTED"


def parse_backoff(v) -> int:
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().lower()
    for suffix, m in {"s": 1, "m": 60, "h": 3600, "d": 86400}.items():
        if s.endswith(suffix):
            return int(float(s[:-1]) * m)
    return int(float(s))


def backoff_seconds(cfg, code: str, attempt: int) -> int:
    if code == ErrorCode.RATE_LIMIT.value:
        ladder = cfg.g("limits", "rate_limit_backoff", ["30m", "2h", "24h"])
        return parse_backoff(ladder[min(attempt - 1, len(ladder) - 1)])
    return [5, 30, 120][min(attempt - 1, 2)]


def _in_quiet_hours(cfg) -> bool:
    q = cfg.g("limits", "quiet_hours", None)
    if not q or len(q) != 2:
        return False
    try:
        a, b = datetime.strptime(str(q[0]), "%H:%M").time(), datetime.strptime(str(q[1]), "%H:%M").time()
    except (ValueError, TypeError):
        # 配置校验会在 CLI 启动时拒绝；这里仍防御性返回 False，
        # 避免某个直接调用 Worker 的进程在每轮 tick 抛 ValueError。
        log.warning("quiet_hours 格式非法，忽略静默窗: %r", q)
        return False
    if a == b:
        return False   # 起止相同＝不启用静默；旧实现会变成全天静默、任务永远 DEFERRED
    cur = datetime.now().time()
    return (a <= cur < b) if a < b else (cur >= a or cur < b)


class Heartbeat:
    """后台续租：间隔 = lease/3，用独立 SQLite 连接，不与任务事务抢同一个连接。

    解决「长上传过程中没有检查点可续租」的窗口：只要进程活着，租约就不会被 reaper
    误判为死亡；进程真的死了，心跳线程随之消失，租约按预期过期。
    """
    def __init__(self, cfg, task_id: str, token: str, lease_seconds: int):
        self.cfg, self.task_id, self.token = cfg, task_id, token
        self.interval = max(1.0, lease_seconds / 3)
        self.lease_seconds = lease_seconds
        self._stop = threading.Event()
        self._thread = None
        self.renewals = 0
        self.last_error = None

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="lease-heartbeat", daemon=True)
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                c = sqlite3.connect(str(self.cfg.db_path), timeout=10, check_same_thread=False)
                try:
                    if db.renew_lease(c, self.task_id, self.token, self.lease_seconds):
                        self.renewals += 1
                finally:
                    c.close()
            except Exception as e:
                self.last_error = str(e)[:200]
                log.warning("heartbeat renew failed for %s: %s", self.task_id, e)

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)


class Worker:
    def __init__(self, cfg, conn, registry, *, session_manager=None, adapters=None,
                 adapter_factory=None, owner: str | None = None):
        self.cfg, self.conn, self.reg = cfg, conn, registry
        self.sm = session_manager or SessionManager(cfg, conn, registry)
        self.mode = cfg.g("publish", "mode", "draft")
        self.owner = owner or f"worker-{db.new_id('w')[2:10]}"
        self.lease_seconds = int(cfg.g("gateway", "lease_seconds", 1800))
        self.heartbeat_enabled = bool(cfg.g("gateway", "heartbeat_enabled", True))
        self._stopping = False
        self._cfg_mtime = self._config_mtime()
        self._cfg_snapshot = self._config_snapshot()
        self._cfg_warned = False   # 需重启类变更只告警一次，避免每 tick 刷屏
        self._last_orphan_scan = 0.0
        self._last_backlog_record = 0.0
        if adapter_factory is not None:
            self.factory = adapter_factory
        elif adapters is not None:
            self.factory = lambda p, f, m: adapters.get(p, f)      # 测试注入
        else:
            # 生产路径：每任务新建实例，账号上下文不跨任务泄漏
            self.factory = lambda p, f, m: get_adapter(p, f).__class__(cfg=cfg, mode=m)

    # ---------- 限流 ----------
    def limits_check(self, acc: dict) -> tuple[bool, str]:
        cool = db.cooldown_remaining(acc)
        if cool > 0:
            return False, f"账号冷却中（剩余 {cool}s，原因：{acc.get('cooldown_reason') or '风控/登录失效'}）"
        if _in_quiet_hours(self.cfg):
            return False, "夜间静默窗口"
        if acc.get("last_publish_at"):
            try:
                last = datetime.fromisoformat(acc["last_publish_at"])
                gap = (datetime.now(timezone.utc) - last).total_seconds()
                need = int(acc["min_interval"]) * (1 - float(self.cfg.g("limits", "jitter_ratio", 0.3)) * random.random())
                if gap < need:
                    return False, f"间隔不足（{int(gap)}s/{int(need)}s）"
            except ValueError:
                pass
        # 日配额按「账号自己的时区」的日界计算：accounts.yaml 里的 timezone 此前
        # 只用于浏览器指纹，配额却按 UTC 日界，导致北京时间早 8 点才换日。
        # 用本地日 [00:00, 次日 00:00) 换算成 UTC 区间，与 db.now() 的 UTC ISO 直接比较。
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(acc.get("timezone") or "Asia/Shanghai")
            now_local = datetime.now(timezone.utc).astimezone(tz)
            start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            start_utc = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
            end_utc = (start_local + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
        except Exception:
            tz_name, start_utc, end_utc = "UTC", None, None
        else:
            tz_name = str(tz)
        if start_utc:
            n = self.conn.execute(
                "SELECT count(*) FROM publish_tasks WHERE account_id=? AND status='SUCCESS' "
                "AND updated_at>=? AND updated_at<?",
                (acc["id"], start_utc, end_utc)).fetchone()[0]
        else:  # 时区数据异常时退回旧的 UTC 判据，不让限流失效
            n = self.conn.execute(
                "SELECT count(*) FROM publish_tasks WHERE account_id=? AND status='SUCCESS' "
                "AND substr(updated_at,1,10)=?",
                (acc["id"], datetime.now(timezone.utc).date().isoformat())).fetchone()[0]
        if n >= int(acc["daily_quota"]):
            return False, f"日配额已满 {n}/{acc['daily_quota']}（{tz_name} 日界）"
        return True, ""

    def _move(self, t: dict, status: str, **fields) -> dict:
        """条件迁移：失败说明租约/版本已被接管，当前执行者必须放弃。"""
        ok = db.transition(self.conn, t["id"], t["lease_token"], t["version"], status, **fields)
        return db.get_task(self.conn, t["id"]) if ok else {}

    def _record_attempt(self, task_id, attempt, started, code=None, shot=None, lease=None) -> None:
        self.conn.execute(
            "INSERT INTO task_attempts (task_id, attempt, started_at, ended_at, error_code, screenshot, latency_ms, lease_token) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (task_id, attempt, started, db.now(), code, shot, int((time.time() - self._t0) * 1000), lease))
        self.conn.commit()
        db.audit(self.conn, "worker", "attempt", task_id,
                 {"attempt": attempt, "error_code": code, "screenshot": shot, "lease": lease})

    def _notify(self, level: str, action: str, detail: dict) -> None:
        """分级告警统一入口：脱敏 + 去重 + 本地文件 / 可选 webhook。

        旧实现直接 append JSONL，重复告警会刷屏且没有脱敏；emit 保持
        notifications.jsonl 的字段与 level 取值兼容 status / diagnose。
        """
        from ..notify import emit
        try:
            emit(self.cfg, level, action, detail)
        except Exception as e:
            # 告警通道失败绝不影响发布链路
            log.warning("notify emit failed: %s", e)

    # ---------- 单任务 ----------
    def process(self, claimed: dict) -> dict:
        """包装层：心跳续租 + wall-clock 超时看门狗 + 任务级指标。

        心跳防的是「长上传被 reaper 误判」，看门狗防的是「页面卡死但心跳仍在续租」——
        两者互不替代。指标只在任务结束时写一次，不在页面操作热路径里。
        """
        from . import observability as obs
        tid, token = claimed["id"], claimed.get("lease_token")
        t0, started_at = time.time(), db.now()
        timeout_s = obs.timeout_seconds(claimed.get("adapter") or "", self.cfg)
        # 写 started_at 走 lease_token 条件：租约已被接管时不写
        self.conn.execute(
            "UPDATE publish_tasks SET started_at=?, timeout_seconds=? WHERE id=? AND lease_token=?",
            (started_at, timeout_s, tid, token))
        self.conn.commit()
        hb = wd = None
        if self.heartbeat_enabled and token:
            hb = Heartbeat(self.cfg, tid, token, self.lease_seconds).start()
        if token and timeout_s > 0:
            wd = obs.TimeoutWatchdog(self.cfg, tid, token, t0, timeout_s).start()
        out = None
        try:
            out = self._process_inner(claimed)
            # 结果 envelope 统一带 code：原先只有 _err() 的错误结果有，
            # SUCCESS/DEFERRED 没有，消费方脚本/指标取 code 会 KeyError。
            if isinstance(out, dict) and "code" not in out:
                out["code"] = "OK" if out.get("result") == "SUCCESS" else (out.get("result") or "UNKNOWN")
            return out
        finally:
            if hb:
                hb.stop()
            if wd:
                wd.stop()
            try:
                result = (out or {}).get("result") or "UNKNOWN"
                if result != "LOST_LEASE":
                    code = (out or {}).get("code") or (out or {}).get("error_code")
                    obs.record_task(self.conn, claimed, result, code,
                                    int((time.time() - t0) * 1000), started_at)
                # 看门狗熔断后主线程可能仍返回旧结果；报告以数据库终态为准
                if wd and wd.report:
                    self._notify("HIGH", "task_timeout", wd.report)
            except Exception as e:
                # 指标写入失败绝不影响发布结果本身
                log.warning("record task metric failed for %s: %s", tid, e)

    def _process_inner(self, claimed: dict) -> dict:
        t = claimed
        tid, acc_id = t["id"], t["account_id"]
        lease = t["lease_token"]
        # 发布模式以「审批时写入任务」为准，绝不允许 worker 进程的启动参数覆盖它。
        # 否则 draft 审批的令牌 + `worker --live` 就能未经公开审批直接点「发布」。
        # 旧任务缺列时按最保守的 draft 处理，不回退到 worker 的配置模式。
        mode = t.get("publish_mode") or "draft"
        if mode not in ("draft", "live"):
            db.release_lease(self.conn, tid, lease, "FAILED",
                             error_code="CONTENT_REJECTED",
                             error_message=f"非法 publish_mode: {mode}")
            db.conclude_effect(self.conn, t["idempotency_key"], "FAILED",
                               {"error_code": "CONTENT_REJECTED"})
            return self._err(tid, "FAILED", "POLICY_REJECTED", f"非法发布模式 {mode}")
        acc = self.reg.get(acc_id)
        if not acc:
            db.release_lease(self.conn, tid, lease, "FAILED", error_code="ACCOUNT_NOT_FOUND")
            db.conclude_effect(self.conn, t["idempotency_key"], "FAILED",
                               {"error_code": "ACCOUNT_NOT_FOUND"})
            return self._err(tid, "FAILED", "ACCOUNT_NOT_FOUND", "账号不存在")
        # 二次策略确认：审批后策略被改严时，worker 也不执行（不依赖入队时的判断）
        p = policy.effective(acc)
        c_meta = {}
        c_row = self.conn.execute("SELECT metadata FROM contents WHERE id=?",
                                  (t["content_id"],)).fetchone()
        if c_row:
            try:
                c_meta = json.loads(c_row[0] or "{}")
            except (ValueError, TypeError):
                pass
        want = policy.requested_visibility(mode, acc["platform"],
                                           c_meta.get("extra_fields") or {}, c_meta)
        if policy.VISIBILITY_RANK[want] > policy.VISIBILITY_RANK[p["max_visibility"]]:
            db.release_lease(self.conn, tid, lease, "FAILED",
                             error_code="CONTENT_REJECTED",
                             error_message=f"策略禁止 {want}（上限 {p['max_visibility']}）")
            db.conclude_effect(self.conn, t["idempotency_key"], "FAILED",
                               {"error_code": "CONTENT_REJECTED"})
            return self._err(tid, "FAILED", "POLICY_REJECTED",
                             f"账号策略禁止 {want}，任务已终止")

        ok, reason = self.limits_check(acc)
        if not ok:
            db.release_lease(self.conn, tid, lease, "QUEUED",
                             next_run_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
            return {"task_id": tid, "result": "DEFERRED", "reason": reason,
                    "retryable": False, "account_safe": True}

        attempt = int(t["attempt"]) + 1
        t = self._move(t, "RUNNING", attempt=attempt)
        if not t:
            return self._err(tid, "LOST_LEASE", "LEASE_FENCED", "租约已被接管，放弃本次执行")
        started, self._t0 = db.now(), time.time()
        code, shot, phase = None, None, "RUNNING"

        try:
            platform, form = t["adapter"].split(".", 1)
            adapter = self.factory(platform, form, mode)
            if getattr(adapter, "mode", None) is not None:
                adapter.mode = mode

            # 提交前门禁：真实平台必须有有效的「本机核对记录」才允许动浏览器/投稿后端。
            # 未核对时直接终态化，不重试、不产生任何对外副作用；仅 mock/测试后端豁免。
            from ..gateway import verification as vf
            if vf.verification_required(cfg=self.cfg, adapter=adapter) \
                    and not vf.is_verified(self.cfg, t["adapter"]):
                st = vf.status(self.cfg, t["adapter"])
                msg = (f"平台 {t['adapter']} 尚无有效本机核对记录（{st['code']}: {st['reason']}）；"
                       "先跑 adapter-test / bili-doctor，再由人工 publisher verify-check --confirm 签发")
                db.release_lease(self.conn, tid, lease, "FAILED",
                                 error_code="VERIFICATION_REQUIRED", error_message=msg)
                db.conclude_effect(self.conn, t["idempotency_key"], "FAILED",
                                   {"error_code": "VERIFICATION_REQUIRED"})
                self._notify("HIGH", "verification_required",
                             {"task_id": tid, "adapter": t["adapter"], "code": st["code"]})
                db.audit(self.conn, "worker", "verification_required", tid,
                         {"adapter": t["adapter"], "code": st["code"]})
                return self._err(tid, "FAILED", "VERIFICATION_REQUIRED", msg)

            c = self.conn.execute("SELECT * FROM contents WHERE id=?", (t["content_id"],)).fetchone()
            if not c:
                raise RuntimeError(f"内容不存在: {t['content_id']}")
            raw = Draft(
                title=c["title"], body=c["body_md"],
                media=json.loads(c["media_paths"] or "[]"),
                tags=json.loads(c["tags"] or "[]"), cover=c["cover_path"],
                extra=json.loads(c["metadata"] or "{}"))
            d = adapter.prepare(raw)

            # 检查点：准备完成、尚未触发副作用，续租
            if not db.renew_lease(self.conn, tid, lease, self.lease_seconds):
                raise RuntimeError("续租失败：租约已被接管")
            t = db.get_task(self.conn, tid)

            eff = db.get_effect(self.conn, t["idempotency_key"])
            if eff and eff["state"] in ("SUBMITTED", "VERIFIED", "UNKNOWN"):
                # 已越过提交边界：只回查，不再执行 publish
                return self._on_crossed(t, lease, attempt, started)

            if getattr(adapter, "needs_browser", True):
                session = self.sm.acquire(acc_id, headless=True, check_identity=True)
            else:
                session = nullcontext(None)
                if hasattr(adapter, "bind_account"):
                    adapter.bind_account(acc_id)

            with session as ctx:
                if not adapter.check_auth(ctx):
                    from ..errors import AuthExpired
                    raise AuthExpired("check_auth 判定未登录")

                # 提交边界由适配器在「真正点按钮 / 执行 CLI」之前触发，
                # 填表或上传阶段的失败仍可安全重试，不会误判成未知态。
                committed = {"v": False}

                def on_commit():
                    # 顺序至关重要：先核对租约与 effect 状态，再标记提交边界，
                    # 最后迁移任务。看门狗/接管可能在 adapter.publish() 阻塞期间已把
                    # 任务终态化；此时必须中止，不能让迟到的回调把 effect 改回 SUBMITTED。
                    fresh = db.get_task(self.conn, tid)
                    if not fresh or fresh["lease_token"] != lease:
                        raise RuntimeError("提交边界检查失败：租约已被接管/超时，放弃本次提交")
                    if not db.mark_submit_boundary(
                            self.conn, t["idempotency_key"],
                            {"adapter": t["adapter"], "mode": mode, "attempt": attempt}):
                        raise RuntimeError("提交边界标记失败：effect 已收敛或任务已终态化，放弃本次提交")
                    committed["v"] = True
                    fresh = db.get_task(self.conn, tid)
                    # 迁移失败说明租约/版本已被接管：必须中止提交，不能继续点按钮，
                    # 否则会出现「effect=SUBMITTED 但 task 仍 RUNNING」的重复发布窗口。
                    if not db.transition(self.conn, tid, lease, fresh["version"], "VERIFYING",
                                         effect_state=CROSS_BOUNDARY):
                        raise RuntimeError("提交边界状态迁移失败：租约已被接管，放弃本次提交")

                r = adapter.publish(ctx, d, dry_run=False, on_commit=on_commit)
                if committed["v"]:
                    phase = "VERIFYING"
                    t = db.get_task(self.conn, tid)
                shot = r.screenshot
                if not adapter.verify(ctx, r):
                    raise RuntimeError("发布后回查未通过：未找到成功信号（结果未知，禁止自动重试）")

            visibility = verify_mod.visibility_from_result(r.raw, mode)
            evidence = {"url": r.url, "backend": r.raw.get("backend"),
                        "mode": mode, "verified_at": db.now(),
                        "visibility": visibility,
                        "spec": r.raw.get("spec"),
                        "is_public": verify_mod.is_public(visibility)}
            db.set_effect_state(self.conn, t["idempotency_key"], "VERIFIED", evidence)
            db.release_lease(self.conn, tid, lease, "SUCCESS", result_url=r.url,
                             error_code=None, error_message=None,
                             effect_state="VERIFIED", visibility=visibility,
                             evidence=json.dumps(evidence, ensure_ascii=False))
            self.conn.execute("UPDATE accounts SET last_publish_at=? WHERE id=?", (db.now(), acc_id))
            self.conn.commit()
            self._record_attempt(tid, attempt, started, None, shot, lease)
            db.audit(self.conn, "worker", "success", tid, {"url": r.url, "mode": mode})
            return {"task_id": tid, "result": "SUCCESS", "url": r.url, "mode": mode,
                    "visibility": visibility,
                    "retryable": False, "account_safe": True, "effect_state": "VERIFIED"}

        except Exception as e:
            code = classify(e).value
            detail = getattr(e, "detail", None) or {}
            shot = shot or detail.get("screenshot")
            self._record_attempt(tid, attempt, started, code, shot, lease)
            return self._on_error(t, attempt, code, e, phase)

    def _on_crossed(self, t, lease, attempt, started) -> dict:
        """恢复路径遇到已提交 effect：交人工/回查裁决，不重新 publish。"""
        tid = t["id"]
        db.release_lease(self.conn, tid, lease, "UNKNOWN",
                         error_code="SUBMIT_BOUNDARY_CROSSED",
                         error_message="effect 已 SUBMITTED，禁止重跑；用 publisher reconcile 补判")
        db.set_effect_state(self.conn, t["idempotency_key"], "UNKNOWN",
                            {"reason": "recovered_after_submit", "attempt": attempt})
        self._notify("HIGH", "reconcile_required", {"task_id": tid, "attempt": attempt})
        return self._err(tid, "UNKNOWN", "SUBMIT_BOUNDARY_CROSSED",
                         "已越过提交边界，结果未知；请 publisher reconcile", phase="VERIFYING")

    def _err(self, task_id, result, code, message, *, phase="", **extra) -> dict:
        return {"task_id": task_id, "result": result, "code": code, "message": message,
                "error_code": code, "retryable": False, "account_safe": True,
                "phase": phase, **extra}

    def _on_error(self, t, attempt, code, exc, phase) -> dict:
        tid, acc_id = t["id"], t["account_id"]
        # 以 SQLite 里的 effect/task 事实为准，不依赖异常路径上的局部 phase 变量
        t = db.get_task(self.conn, tid) or t
        eff = db.get_effect(self.conn, t["idempotency_key"])
        crossed = (t["status"] in ("VERIFYING", "UNKNOWN") or
                   bool(eff and eff["state"] in ("SUBMITTED", "VERIFIED", "UNKNOWN")))
        lease = t.get("lease_token")
        msg = str(exc)[:500]
        retryable = is_retryable(ErrorCode(code)) if code != "UNKNOWN" else False

        # 已越过提交边界：无论错误码都不自动重试，收敛到 UNKNOWN 等人工证据。
        # 必须排在 AUTH_EXPIRED 之前：点完按钮后回查时登录态失效，真实情况是
        # 「已提交、结果未知」，不能降级成 NEED_LOGIN 再被 resume 重新排队。
        if crossed:
            if code == ErrorCode.AUTH_EXPIRED.value:
                # 账号确实掉线了，照常降级账号并通知，但任务本身保持 UNKNOWN
                mark_need_login(self.cfg, self.conn, self.reg, acc_id, reason=msg)
                self._notify("HIGH", "need_login", {"account_id": acc_id, "tasks_paused": True})
            released = db.release_lease(self.conn, tid, lease, "UNKNOWN",
                                        error_code=code, error_message=msg)
            if not released:
                # 租约已被其它实体接管：不并发改写 effect/reaper 的权威事实源，
                # 仅告警并让接管方（reaper / 人工裁决）收敛。
                self._notify("HIGH", "reconcile_required",
                             {"task_id": tid, "error_code": code, "lease_lost": True})
                return self._err(tid, "LOST_LEASE", "LEASE_FENCED",
                                 "提交后租约已被接管，放弃本次状态写入；由 reaper / reconcile 收敛",
                                 phase=phase)
            db.set_effect_state(self.conn, t["idempotency_key"], "UNKNOWN",
                                {"error_code": code, "phase": phase})
            self._notify("HIGH", "reconcile_required", {"task_id": tid, "error_code": code})
            return self._err(tid, "UNKNOWN", code,
                             "提交后结果未知，禁止自动重试；请 publisher reconcile", phase=phase)

        if code == ErrorCode.AUTH_EXPIRED.value:
            mark_need_login(self.cfg, self.conn, self.reg, acc_id, reason=msg)
            db.release_lease(self.conn, tid, lease, "NEED_LOGIN", error_code=code, error_message=msg)
            self._notify("HIGH", "need_login", {"account_id": acc_id, "tasks_paused": True})
            return {"task_id": tid, "result": "NEED_LOGIN", "error_code": code,
                    "retryable": False, "account_safe": True,
                    "action": f"publisher login --account {acc_id} && publisher resume --account {acc_id}"}

        if code == ErrorCode.RATE_LIMIT.value or (eff and eff["state"] == "UNKNOWN"):
            cool = apply_cooldown(self.cfg, self.conn, acc_id, kind=code)
            self._notify("HIGH", "account_cooldown",
                         {"account_id": acc_id, "seconds": cool["seconds"], "error_code": code})

        max_attempts = int(self.cfg.g("gateway", "max_attempts", 3))
        if retryable and attempt < max_attempts:
            delay = backoff_seconds(self.cfg, code, attempt)
            db.release_lease(self.conn, tid, lease, "RETRY_WAIT", error_code=code, error_message=msg,
                             next_run_at=(datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat())
            return {"task_id": tid, "result": "RETRY_WAIT", "error_code": code,
                    "backoff_seconds": delay, "retryable": True, "account_safe": True}
        db.release_lease(self.conn, tid, lease, "FAILED", error_code=code, error_message=msg)
        # 终态必须让 effect 账本同步收敛，否则会永久残留一条 PREPARED 意图
        db.conclude_effect(self.conn, t["idempotency_key"], "FAILED",
                           {"error_code": code, "attempt": attempt})
        db.audit(self.conn, "worker", "failed", tid,
                 {"error_code": code, "detail": {k: str(v)[:200] for k, v in (getattr(exc, "detail", None) or {}).items()}})
        return self._err(tid, "FAILED", code, msg, phase=phase)

    # ---------- 配置热更（受限白名单） ----------
    # 只有「不触及已启动的运行结构」的字段允许热更。publish.mode 是安全关键
    # （审批令牌签发模式）、lease/heartbeat 与适配器已按旧值初始化，一律拒绝热更
    # 并明确提示重启，绝不静默地让新配置半生效。
    HOT_GROUPS = {
        "limits",          # 间隔 / 抖动 / 配额 / 静默窗 / 退避阶梯
        "health",          # 冷却 / 空闲探测
        "notify",          # 分级告警开关 / 去重窗口 / webhook 配置（emit 每次读 cfg）
    }
    HOT_GATEWAY = {"tick_seconds", "max_attempts", "running_timeout_seconds",
                   "screenshot_retention_days", "orphan_scan_interval_seconds",
                   "metrics_retention_days", "task_timeout_seconds"}
    # publish/approval/bilibili/data_dir 均属需重启字段

    def _config_mtime(self) -> float | None:
        try:
            return (self.cfg.root / "config.yaml").stat().st_mtime
        except OSError:
            return None

    def _config_snapshot(self):
        """读取 config.yaml 的原始映射：热更比对的是「文件变了什么」，不是内存 cfg。"""
        try:
            import yaml
            return yaml.safe_load((self.cfg.root / "config.yaml").read_text(encoding="utf-8")) or {}
        except Exception:
            return None

    def _maybe_reload_config(self) -> dict | None:
        """config.yaml 变更时，校验通过后只热更白名单字段；其余变更要求重启 worker。

        以「旧文件快照 vs 新文件」逐键 diff 为准，避免把调用方在内存里做的合法
        覆盖（如测试注入、CLI 覆盖 bilibili 后端）误判成配置变更或整组覆盖掉。
        """
        mt = self._config_mtime()
        if mt is None or mt == self._cfg_mtime:
            return None
        self._cfg_mtime = mt
        try:
            from ..config import load_config, validate_config
            fresh = load_config()
            cv = validate_config(fresh)
            if not cv["ok"]:
                self._notify("HIGH", "config_reload_rejected", {"errors": cv["errors"]})
                return {"applied": False, "code": "CONFIG_INVALID", "errors": cv["errors"],
                        "reason": "新配置非法，继续沿用旧配置"}
            new_raw = self._config_snapshot()
            if new_raw is None:
                return {"applied": False, "code": "CONFIG_UNREADABLE", "reason": "无法读取新配置"}
        except Exception as e:
            return {"applied": False, "code": "CONFIG_UNREADABLE", "reason": str(e)[:200]}

        old_raw = self._cfg_snapshot or {}
        changed_hot, need_restart = [], []

        def diff_group(group, hot: bool, allowed: set | None = None):
            old, new = old_raw.get(group, {}) or {}, new_raw.get(group, {}) or {}
            for key in sorted(set(old) | set(new)):
                if old.get(key) == new.get(key):
                    continue
                field = f"{group}.{key}"
                if hot and (allowed is None or key in allowed):
                    changed_hot.append(field)
                    getattr(self.cfg, group)[key] = new.get(key)  # 只覆盖变化键
                else:
                    need_restart.append(field)

        for group in sorted(self.HOT_GROUPS):
            diff_group(group, hot=True)
        diff_group("gateway", hot=True, allowed=self.HOT_GATEWAY)
        for group in ("publish", "approval", "bilibili", "verify"):
            diff_group(group, hot=False)
        if old_raw.get("data_dir") != new_raw.get("data_dir"):
            need_restart.append("data_dir")
        if old_raw.get("log_level") != new_raw.get("log_level"):
            changed_hot.append("log_level")
            self.cfg.log_level = new_raw.get("log_level", "INFO")
        self._cfg_snapshot = new_raw

        report = {"applied": bool(changed_hot), "hot_fields": changed_hot,
                  "requires_restart": need_restart,
                  "note": "需重启字段不会在本次进程生效；重启 publisher worker 后应用"}
        if changed_hot:
            self._notify("INFO", "config_reloaded", {"hot_fields": changed_hot})
        if need_restart and not self._cfg_warned:
            self._cfg_warned = True
            self._notify("HIGH", "config_restart_required", {"fields": need_restart})
        return report

    # ---------- tick ----------
    def stop(self) -> dict:
        """请求优雅关闭：停止新认领；当前任务继续到检查点并正常关闭浏览器/上下文。"""
        self._stopping = True
        self._notify("INFO", "graceful_shutdown_requested", {"owner": self.owner})
        return {"ok": True, "stopping": True, "owner": self.owner}

    def tick(self) -> dict:
        if self._stopping:
            return {"paused": False, "stopping": True, "processed": [], "reaped": []}
        if self.cfg.pause_marker.exists():
            return {"paused": True, "processed": [], "reaped": []}
        reload_report = self._maybe_reload_config()
        from . import observability as obs
        # 周期性孤儿巡检 + 积压/指标采样（低频，不进页面操作热路径）
        now_mono = time.monotonic()
        interval = float(self.cfg.g("gateway", "orphan_scan_interval_seconds", 1800))
        if now_mono - self._last_orphan_scan >= interval:
            self._last_orphan_scan = now_mono
            try:
                r = obs.orphan_scan(self.conn, apply=True)
                if r["marked"]:
                    self._notify("HIGH", "orphan_effects_marked", {"count": r["marked"]})
            except Exception as e:
                log.warning("orphan scan failed: %s", e)
        if now_mono - self._last_backlog_record >= 60:
            self._last_backlog_record = now_mono
            try:
                obs.record_backlog(self.conn)
                obs.cleanup(self.conn, int(self.cfg.g("gateway", "metrics_retention_days", 30)))
            except Exception as e:
                log.warning("metrics sampling failed: %s", e)
        reaped = db.reap_expired_leases(self.conn)
        if reaped:
            self._notify("HIGH", "leases_reaped", {"count": len(reaped), "items": reaped})
        rows = self.conn.execute(
            "SELECT id FROM publish_tasks WHERE status='RETRY_WAIT' AND next_run_at<=?", (db.now(),)).fetchall()
        for r in rows:
            # 带状态条件的更新：避免与人工 cancel / reconcile 的并发写竞争
            cur = self.conn.execute(
                "UPDATE publish_tasks SET status='QUEUED', error_code=NULL, "
                "error_message=NULL, version=version+1, updated_at=? "
                "WHERE id=? AND status='RETRY_WAIT' AND lease_token IS NULL",
                (db.now(), r[0]))
            if cur.rowcount == 1:
                db.audit(self.conn, "worker", "promote_retry_wait", r[0])
        processed = []
        for cand in db.claimable_tasks(self.conn, limit=int(self.cfg.g("gateway", "max_parallel_accounts", 2))):
            if self.cfg.pause_marker.exists():
                break
            claimed = db.claim_task(self.conn, cand["id"], owner=self.owner, lease_seconds=self.lease_seconds)
            if not claimed:
                continue
            processed.append(self.process(claimed))
        out = {"paused": False, "processed": processed, "reaped": reaped, "owner": self.owner}
        if reload_report:
            out["config_reload"] = reload_report
        return out

    def run(self, *, once: bool = True, interval: float | None = None) -> None:
        # 每轮重新读取：gateway.tick_seconds 属于热更白名单，不能在循环外固化
        if not once:
            def on_signal(signum, frame):
                # 只置标志：不中断正在执行的浏览器会话，避免留下 SingletonLock 孤儿
                self.stop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, on_signal)
                except ValueError:  # 非主线程
                    pass
        while True:
            out = self.tick()
            if out.get("processed") or out.get("reaped"):
                log.info("tick: %s", out)
            if once or self._stopping:
                # 关闭顺序：停止新认领 → 当前任务的 context.close()/pw.stop() 已在其
                # 上下文管理器 finally 内完成 → 心跳线程随 process 结束 → 最后关连接
                log.info("worker stopped (owner=%s)", self.owner)
                return
            time.sleep(interval or float(self.cfg.g("gateway", "tick_seconds", 2)))
