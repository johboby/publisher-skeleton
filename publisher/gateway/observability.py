"""运行期可观测性：小时聚合指标、任务耗时样本、超时熔断、孤儿 effect 巡检。

设计边界：
  - 只在「任务结束 / tick 周期」写指标，不在页面操作热路径里写，避免拖慢主库
  - 超时熔断用 wall-clock 独立线程，不受后台心跳持续续租影响（心跳防的是租约过期，
    防不了「页面卡死但心跳还在」）
  - 孤儿巡检只处理 PREPARED（尚未提交）的意图；已提交 effect 一律不动
  - 所有状态变更走条件 UPDATE，与在途 worker 的 fencing token 兼容
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime, timedelta, timezone

from .. import db

METRICS_DDL = """
CREATE TABLE IF NOT EXISTS metrics_hourly (
  hour       TEXT NOT NULL,
  platform   TEXT NOT NULL,
  metric     TEXT NOT NULL,
  value      INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (hour, platform, metric)
);
CREATE TABLE IF NOT EXISTS task_metrics (
  id          TEXT PRIMARY KEY,
  task_id     TEXT NOT NULL,
  platform    TEXT NOT NULL,
  result      TEXT NOT NULL,
  error_code  TEXT,
  latency_ms  INTEGER NOT NULL,
  started_at  TEXT NOT NULL,
  ended_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_metrics_started ON task_metrics(started_at);
"""

# 超时默认值（秒）：B站视频上传远慢于网页填表
DEFAULT_TIMEOUTS = {"bilibili.video": 3600, "zhihu.article": 300}
DEFAULT_TIMEOUT = 300
ORPHAN_MAX_AGE_SECONDS = 7200


def hour_bucket(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).strftime("%Y-%m-%dT%H")


def timeout_seconds(adapter_key: str, cfg=None) -> int:
    override = None
    if cfg is not None:
        override = cfg.g("gateway", "task_timeout_seconds", None)
    if isinstance(override, (int, float)) and not isinstance(override, bool) and override > 0:
        # 向上取整且至少 1 秒：配置 0.3 被 int() 截成 0 会让看门狗根本不启动
        return max(1, math.ceil(float(override)))
    return DEFAULT_TIMEOUTS.get(adapter_key, DEFAULT_TIMEOUT)


# ---------- 指标写入 ----------

def incr(conn, metric: str, platform: str = "-", *, n: int = 1, commit: bool = True) -> None:
    """小时桶 UPSERT 计数；同桶同键只占一行，不会随任务数膨胀。"""
    conn.execute(
        """INSERT INTO metrics_hourly (hour, platform, metric, value, updated_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT(hour, platform, metric)
           DO UPDATE SET value=value+excluded.value, updated_at=excluded.updated_at""",
        (hour_bucket(), platform, metric, int(n), db.now()))
    if commit:
        conn.commit()


def record_task(conn, task: dict, result: str, error_code: str | None,
                latency_ms: int, started_at: str, *, commit: bool = True) -> None:
    """一次任务一行样本 + 三个聚合计数。结果名统一为 SUCCESS/FAILED/UNKNOWN/DEFERRED。"""
    platform = (task.get("adapter") or "-").split(".", 1)[0]
    conn.execute(
        """INSERT INTO task_metrics (id, task_id, platform, result, error_code,
                                     latency_ms, started_at, ended_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (db.new_id("metric"), task["id"], platform, result, error_code,
         max(0, int(latency_ms)), started_at, db.now()))
    incr(conn, f"task_{result.lower()}", platform, commit=False)
    if error_code:
        incr(conn, f"error_{error_code.lower()}", platform, commit=False)
    if commit:
        conn.commit()


def queue_backlog(conn) -> dict:
    r = conn.execute(
        """SELECT status, count(*) AS n FROM publish_tasks
           WHERE status IN ('QUEUED','LEASED','RUNNING','VERIFYING','RETRY_WAIT','UNKNOWN')
           GROUP BY status""").fetchall()
    return {x["status"]: x["n"] for x in r}


def record_backlog(conn, *, commit: bool = True) -> None:
    for status, n in queue_backlog(conn).items():
        incr(conn, f"backlog_{status.lower()}", "-", n=n, commit=False)
    if commit:
        conn.commit()


def cleanup(conn, retention_days: int = 30, *, commit: bool = True) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(timespec="seconds")
    a = conn.execute("DELETE FROM task_metrics WHERE started_at < ?", (cutoff,)).rowcount
    b = conn.execute("DELETE FROM metrics_hourly WHERE hour < ?",
                     (cutoff[:13],)).rowcount
    if commit:
        conn.commit()
    return {"task_metric_rows": a, "hourly_rows": b, "cutoff": cutoff}


# ---------- 查询 ----------

def _percentiles(values: list[int]) -> dict:
    if not values:
        return {"p50": None, "p95": None, "p99": None, "samples": 0}
    s = sorted(values)
    def at(q):
        return s[min(len(s) - 1, int(q * len(s)))]
    return {"p50": at(0.50), "p95": at(0.95), "p99": at(0.99), "samples": len(s)}


def query(conn, *, platform: str | None = None, hours: int = 24) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    params: list = [cutoff]
    where = "WHERE started_at >= ?"
    if platform:
        where += " AND platform = ?"
        params.append(platform)
    rows = conn.execute(
        f"SELECT * FROM task_metrics {where} ORDER BY started_at DESC", params).fetchall()
    results: dict[str, int] = {}
    errors: dict[str, int] = {}
    latencies = []
    for r in rows:
        results[r["result"]] = results.get(r["result"], 0) + 1
        if r["error_code"]:
            errors[r["error_code"]] = errors.get(r["error_code"], 0) + 1
        latencies.append(r["latency_ms"])
    hparams: list = [cutoff[:13]]
    hwhere = "WHERE hour >= ?"
    if platform:
        hwhere += " AND platform = ?"
        hparams.append(platform)
    counters = {}
    for r in conn.execute(
            f"SELECT metric, sum(value) AS v FROM metrics_hourly {hwhere} GROUP BY metric",
            hparams).fetchall():
        counters[r["metric"]] = r["v"]
    slowest = [{"task_id": r["task_id"], "platform": r["platform"],
                "result": r["result"], "latency_ms": r["latency_ms"]}
               for r in sorted(rows, key=lambda x: x["latency_ms"], reverse=True)[:5]]
    return {
        "ok": True, "code": "OK", "window_hours": hours, "platform": platform or "all",
        "tasks_total": len(rows), "results": results, "error_codes": errors,
        "latency_ms": _percentiles(latencies), "slowest": slowest,
        "counters": counters, "backlog": queue_backlog(conn),
        "retention_days": 30,
        "note": "指标为本地账本内的运行事实；不含平台侧真实曝光/审核状态",
    }


# ---------- 超时熔断 ----------

def enforce_timeout(conn, task_id: str, lease_token: str, started_epoch: float,
                    timeout_s: int) -> dict | None:
    """纯函数式检查：超时则条件终态化并返回报告，未超时返回 None。

    effect 已提交 → 只进 UNKNOWN（绝不重跑）；未提交 → FAILED/TIMEOUT 并收敛 effect。
    release_lease 带 version+token 条件，会让仍在阻塞中的主线程后续写入被 fencing。
    """
    if time.time() - started_epoch < timeout_s:
        return None
    t = db.get_task(conn, task_id)
    if not t or t.get("lease_token") != lease_token or t["status"] not in (
            "LEASED", "RUNNING", "VERIFYING"):
        return None
    eff = db.get_effect(conn, t["idempotency_key"])
    crossed = bool(eff and eff["state"] in ("SUBMITTED", "VERIFIED", "UNKNOWN")) \
        or t.get("status") == "VERIFYING"
    new_status = "UNKNOWN" if crossed else "FAILED"
    msg = ("任务执行超过 wall-clock 超时且已越过提交边界，结果未知；"
           "禁止自动重跑，用 publisher reconcile 人工裁决" if crossed else
           f"任务执行超过 wall-clock 超时 {timeout_s}s（心跳仍在续租也不会放行）")
    ok = db.release_lease(conn, task_id, lease_token, new_status,
                          error_code="TIMEOUT", error_message=msg,
                          effect_state="UNKNOWN" if crossed else "FAILED")
    if not ok:
        return None
    if crossed:
        db.set_effect_state(conn, t["idempotency_key"], "UNKNOWN",
                            {"reason": "timeout_after_submit"})
    else:
        db.conclude_effect(conn, t["idempotency_key"], "FAILED",
                           {"error_code": "TIMEOUT"})
    record_task(conn, t, "UNKNOWN" if crossed else "FAILED", "TIMEOUT",
                int((time.time() - started_epoch) * 1000),
                t.get("started_at") or db.now())
    incr(conn, "task_timeout", (t.get("adapter") or "-").split(".", 1)[0])
    db.audit(conn, "watchdog", "task_timeout", task_id,
             {"timeout_seconds": timeout_s, "crossed": crossed, "to": new_status})
    return {"task_id": task_id, "code": "TIMEOUT", "to": new_status,
            "crossed": crossed, "timeout_seconds": timeout_s}


class TimeoutWatchdog:
    """每 min(2s, timeout/10) 检查一次 wall-clock 超时；独立 SQLite 连接。"""
    def __init__(self, cfg, task_id: str, lease_token: str,
                 started_epoch: float, timeout_s: int):
        self.cfg, self.task_id, self.token = cfg, task_id, lease_token
        self.started, self.timeout_s = started_epoch, timeout_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.report: dict | None = None

    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name=f"timeout-{self.task_id[:16]}")
        self._thread.start()
        return self

    def _loop(self):
        gap = min(2.0, max(0.2, self.timeout_s / 10))
        while not self._stop.wait(gap):
            try:
                c = db.connect(self.cfg)
                try:
                    self.report = enforce_timeout(
                        c, self.task_id, self.token, self.started, self.timeout_s)
                finally:
                    c.close()
                if self.report:
                    return
            except Exception:
                return   # 监视器自身异常绝不干扰主发布流程

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)


# ---------- 孤儿 effect 巡检 ----------

def _age_seconds(ts: str | None) -> float:
    if not ts:
        return float("inf")
    try:
        return (datetime.now(timezone.utc) -
                datetime.fromisoformat(ts)).total_seconds()
    except (ValueError, TypeError):
        return 0.0   # 无法解析的时间视为新鲜，不误判


def scan_orphans(conn, *, max_age_seconds: int = ORPHAN_MAX_AGE_SECONDS):
    rows = conn.execute(
        """SELECT e.*, t.status AS task_status FROM effects e
           LEFT JOIN publish_tasks t ON t.idempotency_key = e.idempotency_key
           WHERE e.state='PREPARED'""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        no_task = d.get("task_status") is None
        stale = _age_seconds(d.get("updated_at")) > max_age_seconds
        if no_task or stale:
            out.append({"idempotency_key": d["idempotency_key"], "task_id": d["task_id"],
                        "age_seconds": int(_age_seconds(d.get("updated_at"))),
                        "reason": "任务记录已不存在" if no_task else "PREPARED 超过阈值"})
    return out


def mark_orphaned(conn, items: list[dict], *, commit: bool = True) -> int:
    n = 0
    for it in items:
        cur = conn.execute(
            "UPDATE effects SET state='ORPHANED', "
            "evidence=?, updated_at=? WHERE idempotency_key=? AND state='PREPARED'",
            (json.dumps({"reason": it["reason"], "orphaned_at": db.now()}, ensure_ascii=False),
             db.now(), it["idempotency_key"]))
        n += cur.rowcount
    if n:
        db.audit(conn, "worker", "orphan_effects_marked", detail={"count": n})
    if commit:
        conn.commit()
    return n


def purge_orphans(conn, *, apply: bool = False) -> dict:
    """只清理「没有任务引用」的 ORPHANED effect，不触碰其它状态。

    有任务引用的 ORPHANED 行必须保留：删掉它会让账本出现「任务缺 effect 记录」
    的新矛盾（ledger_mismatches 会立即报错），反而把状态修坏。这类行由标记
    为 ORPHANED 后保持即可，账本一致且 prune 不再保护它。
    """
    rows = conn.execute(
        """SELECT e.idempotency_key, e.task_id FROM effects e
           LEFT JOIN publish_tasks t ON t.idempotency_key = e.idempotency_key
           WHERE e.state='ORPHANED' AND t.id IS NULL""").fetchall()
    items = [dict(r) for r in rows]
    kept = conn.execute(
        """SELECT count(*) FROM effects e
           JOIN publish_tasks t ON t.idempotency_key = e.idempotency_key
           WHERE e.state='ORPHANED'""").fetchone()[0]
    out = {"ok": True, "code": "OK", "apply": apply, "count": len(items),
           "items": items, "kept_with_task": kept,
           "note": "仅删除无任务引用的 ORPHANED effect；有任务引用的保留以维持账本一致；"
                   "绝不触碰 SUBMITTED/VERIFIED/UNKNOWN"}
    if apply and items:
        conn.executemany("DELETE FROM effects WHERE idempotency_key=? AND state='ORPHANED'",
                         [(x["idempotency_key"],) for x in items])
        conn.commit()
        db.audit(conn, "cli:repair", "purge_orphans", detail={"count": len(items)})
    return out


def orphan_scan(conn, *, apply: bool = True, max_age_seconds: int = ORPHAN_MAX_AGE_SECONDS) -> dict:
    items = scan_orphans(conn, max_age_seconds=max_age_seconds)
    n = mark_orphaned(conn, items) if apply and items else 0
    if n:
        incr(conn, "orphan_effects", "-", n=n)
    return {"ok": True, "code": "OK", "scanned": len(items), "marked": n,
            "items": items, "apply": apply}
