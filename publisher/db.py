"""SQLite（WAL）连接、幂等迁移与 DAO。

v0.4 双层账本：
  - publish_tasks = 队列状态（lease / version / heartbeat）
  - effects       = 外部副作用意图（业务幂等键唯一，PREPARED→SUBMITTED→VERIFIED）
  - approvals     = 一次性审批句柄（只存哈希，可撤销）
所有状态迁移走短事务 + 条件 UPDATE；浏览器/CLI 动作一律在事务外。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Account, AccountStatus

DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS accounts (
  id            TEXT PRIMARY KEY,
  platform      TEXT NOT NULL,
  display_name  TEXT NOT NULL,
  profile_dir   TEXT NOT NULL UNIQUE,
  proxy_enc     TEXT,
  timezone      TEXT NOT NULL DEFAULT 'Asia/Shanghai',
  locale        TEXT NOT NULL DEFAULT 'zh-CN',
  enabled       INTEGER NOT NULL DEFAULT 1,
  status        TEXT NOT NULL DEFAULT 'UNKNOWN',
  daily_quota   INTEGER NOT NULL DEFAULT 3,
  min_interval  INTEGER NOT NULL DEFAULT 1800,
  last_check_at TEXT,
  last_publish_at TEXT,
  cooldown_until TEXT,
  cooldown_reason TEXT,
  policy        TEXT NOT NULL DEFAULT '{}',   -- 账号级发布策略（JSON）
  risk_score    INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contents (
  id           TEXT PRIMARY KEY,
  title        TEXT NOT NULL,
  body_md      TEXT NOT NULL,
  media_paths  TEXT,
  tags         TEXT,
  cover_path   TEXT,
  content_hash TEXT NOT NULL,
  created_by   TEXT NOT NULL DEFAULT 'cli',
  created_at   TEXT NOT NULL,
  nonce        TEXT NOT NULL DEFAULT '',
  metadata     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS drafts (
  id           TEXT PRIMARY KEY,
  content_id   TEXT NOT NULL REFERENCES contents(id),
  account_id   TEXT NOT NULL REFERENCES accounts(id),
  platform_form TEXT NOT NULL,
  rendered     TEXT,
  remote_draft_id TEXT,
  status       TEXT NOT NULL DEFAULT 'READY',
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publish_tasks (
  id            TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL UNIQUE,
  content_id    TEXT NOT NULL REFERENCES contents(id),
  account_id    TEXT NOT NULL REFERENCES accounts(id),
  adapter       TEXT NOT NULL,
  status        TEXT NOT NULL,
  confirm_token_hash TEXT,
  publish_mode  TEXT NOT NULL DEFAULT 'draft',  -- 审批时绑定的模式，worker 以此为准
  scheduled_at  TEXT,
  attempt       INTEGER NOT NULL DEFAULT 0,
  next_run_at   TEXT,
  result_url    TEXT,
  error_code    TEXT,
  error_message TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  -- v0.4 租约与状态版本
  lease_token   TEXT,
  lease_until   TEXT,
  heartbeat_at  TEXT,
  owner         TEXT,
  version       INTEGER NOT NULL DEFAULT 0,
  effect_state  TEXT NOT NULL DEFAULT 'PREPARED',
  evidence      TEXT NOT NULL DEFAULT '{}',
  visibility    TEXT             -- SUBMITTED/REVIEWING/ONLY_SELF/PUBLIC/UNKNOWN
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_next ON publish_tasks(status, next_run_at);
CREATE INDEX IF NOT EXISTS idx_tasks_lease ON publish_tasks(lease_until, status);

CREATE TABLE IF NOT EXISTS effects (
  id              TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL UNIQUE,   -- 与 publish_tasks 同一业务键
  task_id         TEXT NOT NULL,
  target          TEXT NOT NULL,          -- zhihu.article / bilibili.video
  payload_hash    TEXT NOT NULL,
  state           TEXT NOT NULL,          -- PREPARED | SUBMITTED | VERIFIED | FAILED | UNKNOWN
  submitted_at    TEXT,
  verified_at     TEXT,
  evidence        TEXT NOT NULL DEFAULT '{}',
  updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
  token_hash   TEXT PRIMARY KEY,
  content_hash TEXT NOT NULL,
  account_ids  TEXT NOT NULL,
  publish_mode TEXT NOT NULL DEFAULT 'draft',
  policy_version INTEGER NOT NULL DEFAULT 1,
  exp          REAL NOT NULL,
  consumed_at  TEXT,
  revoked_at   TEXT,
  challenge    TEXT NOT NULL DEFAULT '{}',  -- 人工确认时展示的规范化差异摘要
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_attempts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id    TEXT NOT NULL REFERENCES publish_tasks(id),
  attempt    INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  ended_at   TEXT,
  error_code TEXT,
  screenshot TEXT,
  latency_ms INTEGER,
  lease_token TEXT
);

CREATE TABLE IF NOT EXISTS login_sessions (
  id         TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  state      TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         TEXT NOT NULL,
  actor      TEXT NOT NULL,
  action     TEXT NOT NULL,
  target     TEXT,
  detail     TEXT
);
"""

EXPECTED_TABLES = {
    "accounts", "contents", "drafts", "publish_tasks", "effects", "approvals",
    "task_attempts", "login_sessions", "audit_log",
    "metrics_hourly", "task_metrics",
}

ACTIVE_JOURNAL_MODE = "WAL"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def connect(cfg) -> sqlite3.Connection:
    global ACTIVE_JOURNAL_MODE
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    existed = cfg.db_path.exists()
    last = None
    for _ in range(3):
        try:
            conn = sqlite3.connect(str(cfg.db_path), check_same_thread=False, timeout=10)
            break
        except sqlite3.OperationalError as e:
            last = e
            time.sleep(0.2)
    else:
        raise RuntimeError(
            f"无法打开 SQLite（{last}）：确认 .data 位于本机文件系统，非 NFS/SMB/virtiofs 等"
            "网络或虚拟挂载（这类挂载常不支持 SQLite 日志与文件锁），"
            "且 publisher.db-wal / -shm 未被其他进程占用；用 publisher doctor 排查"
        ) from last
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    # 只读查询当前 journal_mode。绝不在这里执行 PRAGMA journal_mode=XXX：
    # 多进程（worker + MCP + CLI）并发时对已被 WAL 占用的库做模式切换会失败，
    # 旧实现据此降级到 DELETE 甚至 MEMORY（内存库＝静默丢数据）。
    try:
        current = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    except sqlite3.OperationalError as e:
        conn.close()
        raise RuntimeError(f"无法读取 SQLite journal_mode：{e}；用 publisher doctor 排查") from e
    if current == "memory":
        conn.close()
        raise RuntimeError("数据库处于 MEMORY 模式（数据不落盘），拒绝启动；删除该 DB 后重新 init")
    # 仅在首次创建（DELETE 且库为空）时尝试切到 WAL；失败保持 DELETE，不再降级。
    if current == "delete" and not existed:
        try:
            current = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
        except sqlite3.OperationalError:
            current = "delete"
    ACTIVE_JOURNAL_MODE = current
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    from .gateway.observability import METRICS_DDL
    conn.executescript(METRICS_DDL)
    # 幂等列迁移（SQLite 无 ADD COLUMN IF NOT EXISTS）
    for table, cols in {
        "accounts": {
            "cooldown_until": "TEXT", "risk_score": "INTEGER NOT NULL DEFAULT 0",
            "cooldown_reason": "TEXT", "policy": "TEXT NOT NULL DEFAULT '{}'",
        },
        "approvals": {"challenge": "TEXT NOT NULL DEFAULT '{}'"},
        "publish_tasks": {"visibility": "TEXT"},
        "contents": {"metadata": "TEXT NOT NULL DEFAULT '{}'"},
        "publish_tasks": {
            "lease_token": "TEXT", "lease_until": "TEXT", "heartbeat_at": "TEXT",
            "owner": "TEXT", "version": "INTEGER NOT NULL DEFAULT 0",
            "effect_state": "TEXT NOT NULL DEFAULT 'PREPARED'",
            "evidence": "TEXT NOT NULL DEFAULT '{}'",
            "publish_mode": "TEXT NOT NULL DEFAULT 'draft'",
            "started_at": "TEXT", "timeout_seconds": "INTEGER",
        },
        "task_attempts": {"lease_token": "TEXT"},
    }.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for c, decl in cols.items():
            if c not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {c} {decl}")
    conn.commit()


def tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# ---------- accounts ----------

def upsert_account(conn, acc: Account) -> None:
    row = acc.to_row()
    cols, marks = ",".join(row), ",".join("?" for _ in row)
    conn.execute(f"INSERT OR IGNORE INTO accounts ({cols}) VALUES ({marks})", tuple(row.values()))
    conn.commit()


def sync_account_config(conn, acc: "Account") -> None:
    """只更新 accounts.yaml 里的「版本化配置」列，绝不触碰运行时状态/凭据/冷却/时间戳。

    upsert_account 用 INSERT OR IGNORE，改 daily_quota / enabled / min_interval 等
    配置后重新 sync 不会生效；这里显式补齐，且不覆盖 status / last_publish_at /
    cooldown_until / risk_score / proxy / storage_state。
    """
    row = acc.to_row()
    cols = ("display_name", "profile_dir", "timezone", "locale", "enabled",
            "daily_quota", "min_interval", "policy")
    conn.execute(
        f"UPDATE accounts SET {','.join(c + '=?' for c in cols)} WHERE id=?",
        (*(row[c] for c in cols), acc.id))
    conn.commit()


def expire_login_sessions(conn, account_id: str | None = None) -> int:
    """收敛登录会话记录：过期的 WAITING_HUMAN → EXPIRED。

    MCP request_login 会插入 WAITING_HUMAN；若人工从未完成登录，这些记录会永久堆积，
    且 login --status / 审计里看不出真实待办。只改状态，不删历史。
    """
    sql = ("UPDATE login_sessions SET state='EXPIRED' "
           "WHERE state='WAITING_HUMAN' AND expires_at <= ?")
    args = [now()]
    if account_id:
        sql += " AND account_id=?"
        args.append(account_id)
    cur = conn.execute(sql, args)
    conn.commit()
    return cur.rowcount


def get_account(conn, account_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    return dict(r) if r else None


def list_accounts(conn, platform: str | None = None) -> list[dict]:
    rows = (conn.execute("SELECT * FROM accounts WHERE platform=? ORDER BY id", (platform,))
            if platform else conn.execute("SELECT * FROM accounts ORDER BY id"))
    return [dict(r) for r in rows]


def set_account_status(conn, account_id: str, status: str) -> None:
    conn.execute("UPDATE accounts SET status=? WHERE id=?", (status, account_id))
    conn.commit()


def touch_check(conn, account_id: str) -> None:
    conn.execute("UPDATE accounts SET last_check_at=? WHERE id=?", (now(), account_id))
    conn.commit()


def set_policy(conn, account_id: str, policy: dict) -> None:
    conn.execute("UPDATE accounts SET policy=? WHERE id=?",
                 (json.dumps(policy, ensure_ascii=False), account_id))
    conn.commit()
    audit(conn, "registry", "set_policy", account_id, {"policy": policy})


def get_policy(conn, account_id: str) -> dict:
    a = get_account(conn, account_id) or {}
    try:
        return json.loads(a.get("policy") or "{}")
    except (ValueError, TypeError):
        return {}


def set_visibility(conn, task_id: str, visibility: str, evidence: dict | None = None) -> None:
    t = get_task(conn, task_id)
    if not t:
        return
    ev = json.loads(t.get("evidence") or "{}")
    if evidence:
        ev.update(evidence)
    conn.execute("UPDATE publish_tasks SET visibility=?, evidence=?, updated_at=? WHERE id=?",
                 (visibility, json.dumps(ev, ensure_ascii=False), now(), task_id))
    conn.commit()
    audit(conn, "verify", "set_visibility", task_id, {"visibility": visibility})


def set_proxy(conn, account_id: str, proxy_enc: str) -> None:
    conn.execute("UPDATE accounts SET proxy_enc=? WHERE id=?", (proxy_enc, account_id))
    conn.commit()


# ---------- audit ----------

def audit(conn, actor: str, action: str, target: str | None = None, detail: dict | None = None) -> None:
    conn.execute("INSERT INTO audit_log (ts, actor, action, target, detail) VALUES (?,?,?,?,?)",
                 (now(), actor, action, target, json.dumps(detail or {}, ensure_ascii=False)))
    conn.commit()


# ---------- tasks：条件状态迁移 ----------

def insert_task(conn, task: dict, *, commit: bool = True) -> tuple[str, bool]:
    """返回 (task_id, created)。命中幂等键时返回既有任务。"""
    cols, marks = ",".join(task), ",".join("?" for _ in task)
    cur = conn.execute(f"INSERT OR IGNORE INTO publish_tasks ({cols}) VALUES ({marks})", tuple(task.values()))
    if commit:
        conn.commit()
    if cur.rowcount == 1:
        return task["id"], True
    r = conn.execute("SELECT id FROM publish_tasks WHERE idempotency_key=?", (task["idempotency_key"],)).fetchone()
    return r[0], False


def get_task(conn, task_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM publish_tasks WHERE id=?", (task_id,)).fetchone()
    return dict(r) if r else None


def list_tasks(conn, status: str | None = None, limit: int = 20) -> list[dict]:
    rows = (conn.execute("SELECT * FROM publish_tasks WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit))
            if status else conn.execute("SELECT * FROM publish_tasks ORDER BY created_at DESC LIMIT ?", (limit,)))
    return [dict(r) for r in rows]


def claimable_tasks(conn, limit: int = 20) -> list[dict]:
    """取可执行任务：账号必须 OK 且启用；每个账号只取最早一条，再按账号数 LIMIT。

    limit 的语义是「本轮最多并行多少账号」（对应 gateway.max_parallel_accounts），
    不是「最多扫多少行任务」。旧实现先 SQL LIMIT 再去重账号：若最老的 N 条都属于
    同一账号，其它账号虽有可执行任务却整轮饿死。
    """
    # created_at 精度为秒、id 是随机 uuid：同一秒内入队的多条任务若按
    # (created_at, id) 排序，「最早一条」是随机的。改用 SQLite rowid（插入顺序，
    # 单调递增）保证 FIFO 确定性，也让窗口函数取到真正的账号首任务。
    rows = conn.execute(
        """SELECT * FROM (
               SELECT t.*, t.rowid AS _ord, ROW_NUMBER() OVER (
                   PARTITION BY t.account_id ORDER BY t.rowid) AS _rn
               FROM publish_tasks t
               JOIN accounts a ON a.id = t.account_id
               WHERE t.status='QUEUED' AND a.status='OK' AND a.enabled=1
                 AND (t.next_run_at IS NULL OR t.next_run_at <= ?)
           ) WHERE _rn = 1 ORDER BY _ord LIMIT ?""", (now(), max(1, int(limit)))).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("_rn", None)
        d.pop("_ord", None)
        out.append(d)
    return out


def claim_task(conn, task_id: str, *, owner: str, lease_seconds: int) -> dict | None:
    """原子认领：条件 UPDATE 校验 QUEUED 与 version，成功返回带 lease_token 的任务行。"""
    t = get_task(conn, task_id)
    if not t or t["status"] != "QUEUED":
        return None
    token, until = uuid.uuid4().hex, (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat()
    cur = conn.execute(
        """UPDATE publish_tasks SET status='LEASED', lease_token=?, lease_until=?,
              heartbeat_at=?, owner=?, version=version+1, updated_at=?
           WHERE id=? AND status='QUEUED' AND version=?""",
        (token, until, now(), owner, now(), task_id, t["version"]))
    conn.commit()
    if cur.rowcount != 1:
        return None
    return get_task(conn, task_id)


def renew_lease(conn, task_id: str, lease_token: str, lease_seconds: int) -> bool:
    until = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat()
    cur = conn.execute(
        """UPDATE publish_tasks SET lease_until=?, heartbeat_at=?, version=version+1
           WHERE id=? AND lease_token=? AND status IN ('LEASED','RUNNING','VERIFYING','UNKNOWN')""",
        (until, now(), task_id, lease_token))
    conn.commit()
    return cur.rowcount == 1


def transition(conn, task_id: str, lease_token: str, expected_version: int,
               status: str, **fields) -> bool:
    """持有有效租约且版本匹配才允许迁移；fencing token 防止旧 worker 覆写新状态。"""
    fields.update(status=status, updated_at=now(), version=expected_version + 1)
    sets = ",".join(f"{k}=?" for k in fields)
    cur = conn.execute(
        f"UPDATE publish_tasks SET {sets} WHERE id=? AND lease_token=? AND version=?",
        (*fields.values(), task_id, lease_token, expected_version))
    conn.commit()
    return cur.rowcount == 1


def release_lease(conn, task_id: str, lease_token: str, status: str, **fields) -> bool:
    t = get_task(conn, task_id)
    if not t or t.get("lease_token") != lease_token:
        return False
    fields.update(status=status, updated_at=now(), version=t["version"] + 1,
                  lease_token=None, lease_until=None, heartbeat_at=None, owner=None)
    sets = ",".join(f"{k}=?" for k in fields)
    cur = conn.execute(
        f"UPDATE publish_tasks SET {sets} WHERE id=? AND lease_token=? AND version=?",
        (*fields.values(), task_id, lease_token, t["version"]))
    conn.commit()
    return cur.rowcount == 1


def reap_expired_leases(conn) -> list[dict]:
    """独立 reaper：只接管过期租约。

    RUNNING（尚未越过提交边界，effect=PREPARED）→ 回 QUEUED；
    VERIFYING / effect 已 SUBMITTED → 只进 UNKNOWN，绝不重跑（防重复公开）。
    LEASED 过期 → QUEUED。
    """
    cutoff = now()
    rows = conn.execute(
        """SELECT * FROM publish_tasks
           WHERE lease_until IS NOT NULL AND lease_until <= ?
             AND status IN ('LEASED','RUNNING','VERIFYING','UNKNOWN')""", (cutoff,)).fetchall()
    out = []
    for t in rows:
        t = dict(t)
        # 关键：effects 表才是「是否已触发外部副作用」的权威事实源。
        # 进程可能崩在 set_effect_state(SUBMITTED) 之后、transition(VERIFYING) 之前，
        # 此时 task.effect_state 仍是 PREPARED；只看 tasks 会误判成未提交并重复发布。
        eff = get_effect(conn, t["idempotency_key"])
        eff_state = (eff or {}).get("state")
        crossed = (t["status"] in ("VERIFYING", "UNKNOWN")
                   or t["effect_state"] in ("SUBMITTED", "VERIFIED", "UNKNOWN")
                   or eff_state in ("SUBMITTED", "VERIFIED", "UNKNOWN"))
        if crossed:
            new_status, reason = "UNKNOWN", "提交边界已越过，禁止自动重跑；需 reconcile 回查"
        else:
            new_status, reason = "QUEUED", "租约过期且未提交，安全重排"
        # 条件 UPDATE：防止「读到 rows 后、心跳恰好续租」的竞态把活跃任务误杀。
        cur = conn.execute(
            """UPDATE publish_tasks SET status=?, lease_token=NULL, lease_until=NULL,
                  heartbeat_at=NULL, owner=NULL, version=version+1, updated_at=?,
                  error_code=?, error_message=?
               WHERE id=? AND version=? AND lease_token=? AND lease_until <= ?""",
            (new_status, now(), "LEASE_EXPIRED" if crossed else None,
             reason if crossed else None, t["id"], t["version"], t["lease_token"], cutoff))
        if cur.rowcount != 1:
            continue          # 已被续租/接管，本轮不动它（也不改 effects）
        if crossed:
            conn.execute("UPDATE effects SET state='UNKNOWN', updated_at=? WHERE idempotency_key=?",
                         (now(), t["idempotency_key"]))
        out.append({"task_id": t["id"], "from": t["status"], "to": new_status,
                    "effect_state": t["effect_state"], "effects_state": eff_state,
                    "reason": reason})
    if out:
        conn.commit()
        audit(conn, "reaper", "reap_expired_leases", detail={"reaped": out})
    return out


def requeue_account_tasks(conn, account_id: str) -> list[str]:
    """人工登录恢复：把该账号挂起的 NEED_LOGIN 任务按原业务幂等键重新入队。
    不新建任务、不复用旧租约；attempt 不因登录失效增长。"""
    rows = conn.execute(
        "SELECT id, effect_state FROM publish_tasks WHERE account_id=? AND status='NEED_LOGIN'",
        (account_id,)).fetchall()
    ids = []
    for r in rows:
        # effect 已 SUBMITTED：恢复后应先回查，而不是重新填表 → 交给 reconcile
        if r["effect_state"] in ("SUBMITTED", "VERIFIED"):
            conn.execute("UPDATE publish_tasks SET status='UNKNOWN', updated_at=? WHERE id=?", (now(), r["id"]))
        else:
            conn.execute(
                """UPDATE publish_tasks SET status='QUEUED', next_run_at=?, lease_token=NULL,
                      lease_until=NULL, owner=NULL, error_code=NULL, error_message=NULL,
                      version=version+1, updated_at=? WHERE id=?""", (now(), now(), r["id"]))
        ids.append(r["id"])
    if ids:
        conn.commit()
        audit(conn, "recovery", "requeue_account_tasks", account_id, {"tasks": ids})
    return ids


# ---------- effects 双层账本 ----------

def ensure_effect(conn, idempotency_key: str, task_id: str, target: str, payload_hash: str,
                  *, commit: bool = True) -> dict:
    row = conn.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
    if row:
        return dict(row)
    eid = new_id("effect")
    conn.execute(
        """INSERT INTO effects (id, idempotency_key, task_id, target, payload_hash, state, updated_at)
           VALUES (?,?,?,?,?,'PREPARED',?)""",
        (eid, idempotency_key, task_id, target, payload_hash, now()))
    if commit:
        conn.commit()
    return {"id": eid, "state": "PREPARED"}


def set_effect_state(conn, idempotency_key: str, state: str, evidence: dict | None = None) -> None:
    fields = {"state": state, "updated_at": now()}
    if state == "SUBMITTED":
        fields["submitted_at"] = now()
    if state == "VERIFIED":
        fields["verified_at"] = now()
    if evidence:
        row = conn.execute("SELECT evidence FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        old = json.loads(row[0] or "{}") if row else {}
        old.update(evidence)
        fields["evidence"] = json.dumps(old, ensure_ascii=False)
    sets = ",".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE effects SET {sets} WHERE idempotency_key=?", (*fields.values(), idempotency_key))
    conn.commit()


def mark_submit_boundary(conn, idempotency_key: str, evidence: dict | None = None) -> bool:
    """提交边界：仅当 effect 仍 PREPARED 且任务仍持有效租约时允许标记 SUBMITTED。

    超时看门狗 / reaper 可能已经把任务终态化并收敛 effect；此时主线程若仍卡在
    adapter.publish() 里，绝不能再把 effect 改回 SUBMITTED，否则会出现
    「任务 FAILED 但 effect=SUBMITTED」的账本矛盾，并被误判成「已发布、禁止重跑」。
    """
    row = conn.execute("SELECT state, evidence FROM effects WHERE idempotency_key=?",
                       (idempotency_key,)).fetchone()
    if not row or row["state"] != "PREPARED":
        return False
    t = conn.execute(
        "SELECT status, lease_token FROM publish_tasks WHERE idempotency_key=?",
        (idempotency_key,)).fetchone()
    if not t or t["lease_token"] is None or t["status"] not in ("RUNNING", "LEASED", "VERIFYING"):
        return False
    old = {}
    try:
        old = json.loads(row["evidence"] or "{}")
    except (ValueError, TypeError):
        pass
    old.update(evidence or {})
    cur = conn.execute(
        "UPDATE effects SET state='SUBMITTED', submitted_at=?, evidence=?, updated_at=? "
        "WHERE idempotency_key=? AND state='PREPARED'",
        (now(), json.dumps(old, ensure_ascii=False), now(), idempotency_key))
    conn.commit()
    return cur.rowcount == 1


def conclude_effect(conn, idempotency_key: str, state: str,
                    evidence: dict | None = None) -> bool:
    """仅当 effect 仍为 PREPARED 时收敛到终态（FAILED / CANCELLED）。

    防止「任务 FAILED/CANCELLED，但 effect 永久残留 PREPARED」——那会让账本
    看起来像一个尚未提交的意图，prune 也会一直把它当未收敛证据保护。
    绝不覆盖 SUBMITTED / VERIFIED / UNKNOWN（外部副作用已发生或结果未知）。
    """
    r = conn.execute("SELECT state FROM effects WHERE idempotency_key=?",
                     (idempotency_key,)).fetchone()
    if not r or r["state"] != "PREPARED":
        return False
    fields = {"state": state, "updated_at": now()}
    if evidence:
        try:
            old = json.loads(conn.execute(
                "SELECT evidence FROM effects WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()[0] or "{}")
        except (ValueError, TypeError):
            old = {}
        old.update(evidence)
        fields["evidence"] = json.dumps(old, ensure_ascii=False)
    conn.execute(
        f"UPDATE effects SET {','.join(k + '=?' for k in fields)} "
        "WHERE idempotency_key=? AND state='PREPARED'",
        (*fields.values(), idempotency_key))
    conn.commit()
    return True


def get_effect(conn, idempotency_key: str) -> dict | None:
    r = conn.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
    return dict(r) if r else None


def ledger_mismatches(conn) -> list[dict]:
    """全表对账：不受 ledger 展示 limit 影响，检查所有任务与 effect 的一致性。

    判据（双向）：
      - 任务缺 effect 记录
      - SUCCESS 但 effect 非 VERIFIED
      - VERIFYING/UNKNOWN 但 effect 仍 PREPARED（未知态却没有提交证据）
      - FAILED/CANCELLED 但 effect 已 SUBMITTED/VERIFIED（终态与已提交的外部副作用矛盾）
      - FAILED/CANCELLED 且 effect 仍 PREPARED（终态未收敛，账本会永久残留"待提交"意图）
      - effect 存在但没有任何任务引用（孤儿意图）
    """
    out = []
    rows = conn.execute(
        """SELECT t.id, t.status, t.effect_state, t.idempotency_key,
                  e.state AS e_state
           FROM publish_tasks t
           LEFT JOIN effects e ON e.idempotency_key = t.idempotency_key""").fetchall()
    for r in rows:
        tid, st, es, key = r["id"], r["status"], r["e_state"], r["idempotency_key"]
        if es is None:
            out.append({"task_id": tid, "issue": "缺少 effect 记录"})
        elif st == "SUCCESS" and es != "VERIFIED":
            out.append({"task_id": tid, "issue": f"SUCCESS 但 effect={es}"})
        elif st in ("VERIFYING", "UNKNOWN") and es == "PREPARED":
            out.append({"task_id": tid, "issue": "未知态但 effect 仍 PREPARED"})
        elif st in ("FAILED", "CANCELLED") and es in ("SUBMITTED", "VERIFIED"):
            out.append({"task_id": tid, "issue": f"终态 {st} 但 effect={es}（外部副作用已发生）"})
        elif st in ("FAILED", "CANCELLED") and es == "PREPARED":
            out.append({"task_id": tid, "issue": f"终态 {st} 但 effect 未收敛（仍 PREPARED）"})
    orphan = conn.execute(
        """SELECT e.idempotency_key FROM effects e
           LEFT JOIN publish_tasks t ON t.idempotency_key = e.idempotency_key
           WHERE t.id IS NULL""").fetchall()
    for r in orphan:
        out.append({"task_id": None, "issue": f"孤儿 effect 意图: {r['idempotency_key']}"})
    return out


def list_effects(conn, state: str | None = None, limit: int = 50) -> list[dict]:
    rows = (conn.execute("SELECT * FROM effects WHERE state=? ORDER BY updated_at DESC LIMIT ?", (state, limit))
            if state else conn.execute("SELECT * FROM effects ORDER BY updated_at DESC LIMIT ?", (limit,)))
    return [dict(r) for r in rows]


# ---------- 账号冷却窗口（账号级，不扩散到全局） ----------

def set_cooldown(conn, account_id: str, seconds: int, *, reason: str = "",
                 risk_delta: int = 1) -> dict:
    until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    conn.execute(
        """UPDATE accounts SET cooldown_until=?, cooldown_reason=?,
              risk_score=min(100, risk_score+?) WHERE id=?""",
        (until, reason[:300], int(risk_delta), account_id))
    conn.commit()
    audit(conn, "health", "set_cooldown", account_id,
          {"seconds": seconds, "reason": reason[:200], "until": until})
    return {"account_id": account_id, "cooldown_until": until, "seconds": seconds,
            "reason": reason}


def clear_cooldown(conn, account_id: str) -> dict:
    conn.execute("UPDATE accounts SET cooldown_until=NULL, cooldown_reason=NULL, risk_score=0 WHERE id=?",
                 (account_id,))
    conn.commit()
    audit(conn, "cli", "clear_cooldown", account_id)
    return {"ok": True, "account_id": account_id, "risk_score": 0}


def cooldown_remaining(acc: dict) -> int:
    """返回剩余冷却秒数；时钟回拨 / 解析失败一律按已过处理（容忍本地时钟）。"""
    v = acc.get("cooldown_until")
    if not v:
        return 0
    try:
        delta = (datetime.fromisoformat(v) - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(delta))
    except (ValueError, TypeError):
        return 0


# ---------- 一致性备份 ----------

def backup_db(cfg, conn, *, target: Path | None = None) -> dict:
    """用 SQLite backup API 生成一致性快照：WAL 内容一并固化，绝不直接复制单文件。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = Path(target) if target else cfg.sub("backups") / f"publisher-{stamp}.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return {"ok": False, "code": "BACKUP_EXISTS", "path": str(dest)}
    out = sqlite3.connect(str(dest), timeout=10)
    try:
        conn.backup(out)
    finally:
        out.close()
    # 备份文件权限收敛：与 cookie / profile 同等敏感
    try:
        dest.chmod(0o600)
    except OSError:
        pass
    audit(conn, "cli:backup", "backup_db", None, {"path": str(dest), "bytes": dest.stat().st_size})
    return {"ok": True, "code": "OK", "path": str(dest), "bytes": dest.stat().st_size,
            "journal_mode": ACTIVE_JOURNAL_MODE,
            "note": "SQLite backup API 一致性快照，含 WAL 内容；profile/cookie/主密钥需另行本地备份"}


def restore_drill(cfg, backup: Path, *, keep: bool = False) -> dict:
    """灾备演练（P2-2）：在独立目录打开备份快照做完整性/账本一致性核对。

    只读快照、绝不写生产库；演练产物留在 .data/drills，可定期人工复核。
    """
    import shutil
    backup = Path(backup)
    if not backup.exists():
        return {"ok": False, "code": "BACKUP_NOT_FOUND", "path": str(backup)}
    drill_dir = cfg.sub("drills") / f"drill-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    drill_dir.mkdir(parents=True, exist_ok=True)
    snap = drill_dir / "snapshot.db"
    shutil.copy2(backup, snap)
    c = sqlite3.connect(f"file:{snap}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        integrity = c.execute("PRAGMA integrity_check").fetchone()[0]
        have = tables(c)
        missing = sorted(EXPECTED_TABLES - have)
        tasks = c.execute("SELECT count(*) FROM publish_tasks").fetchone()[0] if "publish_tasks" in have else 0
        effs = c.execute("SELECT count(*) FROM effects").fetchone()[0] if "effects" in have else 0
        orphan_effects, success_unverified = [], []
        if {"publish_tasks", "effects"} <= have:
            orphan_effects = [r[0] for r in c.execute(
                "SELECT e.idempotency_key FROM effects e LEFT JOIN publish_tasks t "
                "ON t.idempotency_key=e.idempotency_key WHERE t.id IS NULL")]
            success_unverified = [r[0] for r in c.execute(
                "SELECT t.id FROM publish_tasks t LEFT JOIN effects e "
                "ON t.idempotency_key=e.idempotency_key "
                "WHERE t.status='SUCCESS' AND (e.state IS NULL OR e.state!='VERIFIED')")]
        unknown_tasks = [r[0] for r in c.execute(
            "SELECT id FROM publish_tasks WHERE status='UNKNOWN'")] if "publish_tasks" in have else []
    finally:
        c.close()
    ok = (integrity == "ok" and not missing and not orphan_effects
          and not success_unverified)
    report = {
        "ok": ok, "code": "OK" if ok else "DRILL_FAILED",
        "backup": str(backup), "snapshot": str(snap),
        "integrity_check": integrity, "tables": len(have), "missing_tables": missing,
        "tasks": tasks, "effects": effs,
        "orphan_effects": orphan_effects, "success_unverified": success_unverified,
        "unknown_tasks": unknown_tasks,
        "note": "快照只读核对；未触碰生产库。" +
                ("UNKNOWN 任务需人工 reconcile。" if unknown_tasks else ""),
    }
    (drill_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not keep:
        try:
            snap.unlink()       # 只保留报告，不长期占用备份副本
        except OSError:
            pass
    return report


def export_audit(conn, dest: Path, *, limit: int = 10000) -> dict:
    """审计导出：结构化 JSONL，脱敏后不含 cookie / token / 凭据内容。"""
    import re
    dest.parent.mkdir(parents=True, exist_ok=True)
    sensitive = re.compile(r"(?i)(cookie|token|password|secret|authorization|sessdata|access_key|master_key)")
    rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    written = 0
    with open(dest, "w", encoding="utf-8") as f:
        for r in rows:
            item = dict(r)
            detail = item.get("detail") or "{}"
            try:
                obj = json.loads(detail)
                if isinstance(obj, dict):
                    obj = {k: ("[REDACTED]" if sensitive.search(str(k)) else v)
                           for k, v in obj.items()}
                    detail = json.dumps(obj, ensure_ascii=False)
            except (ValueError, TypeError):
                pass
            item["detail"] = detail
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
            written += 1
    try:
        dest.chmod(0o600)
    except OSError:
        pass
    return {"ok": True, "code": "OK", "path": str(dest), "rows": written,
            "note": "已脱敏敏感字段；不含 Cookie / 令牌 / 主密钥内容"}
