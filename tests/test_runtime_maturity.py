"""v1.3 回归：账号配置契约、时区日界、配置热更、脱敏排障包。"""
import io
import json
import os
import stat
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

from _util import make_sandbox
from publisher import db
from publisher.config import load_config
from publisher.gateway import queue
from publisher.gateway.diagnostics import build_diagnostic
from publisher.gateway.input_contract import InputContractError, check_accounts_yaml
from publisher.gateway.selftest import run_selftest
from publisher.gateway.worker import Worker
from test_worker import FakeSM


class RuntimeBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.cfg.bilibili = {"type": "mock", "enabled": True}

    def tearDown(self): self.conn.close()

    def write_accounts(self, mutate):
        p = self.cfg.accounts_yaml
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        mutate(d)
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")

    def write_config(self, mutate):
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        mutate(d)
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")

    def worker(self):
        return Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM())

    def set_field(self, group, key, preferred, alternative=None):
        """写入一个「保证与当前文件值不同」的字段，让测试不依赖项目初始配置。"""
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        cur = (d.get(group) or {}).get(key)
        val = preferred if cur != preferred else alternative
        assert val != cur and val is not None, "需要两个与当前值不同的候选"
        d.setdefault(group, {})[key] = val
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        self.bump()
        return val, cur

    def bump(self):
        p = self.cfg.root / "config.yaml"
        t = p.stat().st_mtime + 5
        os.utime(p, (t, t))


class TestH00FixtureIsolation(RuntimeBase):
    """H-00 测试夹具必须隔离于用户项目的实际配置，否则合法改配置会让套件误报。"""
    def test_sandbox_uses_controlled_defaults(self):
        self.assertEqual(self.cfg.publish["mode"], "draft")
        self.assertEqual(self.cfg.g("gateway", "lease_seconds"), 1800)
        self.assertEqual(self.cfg.g("approval", "token_ttl_seconds"), 600)

    def test_root_config_may_differ(self):
        from _util import ROOT
        import yaml
        raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
        # 只断言夹具不会把 ROOT 的值原样带进沙盒
        if raw.get("publish", {}).get("mode") != "draft":
            self.assertEqual(self.cfg.publish["mode"], "draft")


class TestH01AccountsContract(RuntimeBase):
    """H-01 accounts.yaml 整份校验，非法即零写入。"""
    def _expect(self, mutate, code):
        # 每次从受控的内建账号配置开始，避免用例残留与用户新增平台账号干扰判定
        import yaml
        from _util import controlled_accounts_raw
        self.cfg.accounts_yaml.write_text(
            yaml.safe_dump(controlled_accounts_raw(), allow_unicode=True), encoding="utf-8")
        self.write_accounts(mutate)
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["account"])
        d = json.loads(buf.getvalue())
        self.assertEqual(rc, 2, f"{code}: {d}")
        self.assertEqual(d["code"], code, d)

    def test_missing_id(self):
        self._expect(lambda d: d["accounts"][0].pop("id"), "BAD_ACCOUNT_ID")

    def test_bad_id_chars(self):
        self._expect(lambda d: d["accounts"][0].update(id="../etc/passwd"), "BAD_ACCOUNT_ID")

    def test_duplicate_id(self):
        def m(d):
            d["accounts"].append(dict(d["accounts"][0]))
        self._expect(m, "DUPLICATE_ACCOUNT_ID")

    def test_unknown_platform(self):
        self._expect(lambda d: d["accounts"][0].update(platform="weibo"),
                     "BAD_ACCOUNT_PLATFORM")

    def test_bad_limits(self):
        self._expect(lambda d: d["accounts"][0].update(daily_quota=-5),
                     "BAD_ACCOUNT_LIMIT")
        self._expect(lambda d: d["accounts"][0].update(min_interval="abc"),
                     "BAD_ACCOUNT_LIMIT")

    def test_bad_timezone_and_policy(self):
        self._expect(lambda d: d["accounts"][0].update(timezone="Mars/Olympus"),
                     "BAD_ACCOUNT_TIMEZONE")
        self._expect(lambda d: d["accounts"][0].update(policy={"max_visibility": "alien"}),
                     "BAD_ACCOUNT_POLICY")

    def test_non_dict_item(self):
        self._expect(lambda d: d["accounts"].append("oops"), "BAD_ACCOUNT_ITEM")

    def test_no_partial_write(self):
        """前两条合法、第三条非法：不能出现同步了一半。"""
        before = self.conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
        def m(d):
            d["accounts"].append({"id": "acct_new_ok", "platform": "zhihu"})
        self.write_accounts(m)
        self.write_accounts(lambda d: d["accounts"].append(
            {"id": "acct_new_bad", "platform": "zhihu", "daily_quota": -1}))
        from publisher.cli import main
        with redirect_stdout(io.StringIO()):
            rc = main(["account"])
        self.assertEqual(rc, 2)
        after = self.conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
        self.assertEqual(after, before)  # 合法的新账号也没被写入

    def test_valid_sync_still_works(self):
        self.write_accounts(lambda d: d["accounts"].append(
            {"id": "acct_new_ok", "platform": "zhihu", "daily_quota": 7}))
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["account"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIsNotNone(db.get_account(self.conn, "acct_new_ok"))
        self.assertEqual(db.get_account(self.conn, "acct_new_ok")["daily_quota"], 7)

    def test_selftest_uses_same_contract(self):
        self.write_accounts(lambda d: d["accounts"][0].update(platform="weibo"))
        r = run_selftest(self.cfg, self.conn, self.reg)
        self.assertFalse(r["passed"])
        self.assertIn("accounts_yaml", [c["check"] for c in r["errors"]])

    def test_check_accounts_yaml_direct(self):
        with self.assertRaises(InputContractError):
            check_accounts_yaml({"accounts": []})
        self.assertEqual(len(check_accounts_yaml(
            {"accounts": [{"id": "a", "platform": "zhihu"}]},
            known_platforms={"zhihu"})), 1)


class TestH02TimezoneQuota(RuntimeBase):
    """H-02 日配额按账号 timezone 的日界，而非 UTC 日界。"""
    FIXED = datetime(2026, 1, 2, 2, 0, 0, tzinfo=timezone.utc)  # 北京 1/2 10:00

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return TestH02TimezoneQuota.FIXED if tz else TestH02TimezoneQuota.FIXED.replace(tzinfo=None)

    def _add_success(self, updated_at):
        conn = self.conn
        conn.execute("INSERT INTO contents (id,title,body_md,content_hash,created_at) "
                     "VALUES ('ctz','t','b','htz',?)", (db.now(),))
        conn.execute(
            "INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,"
            "status,created_at,updated_at,effect_state) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ttz", "ktz", "ctz", "acct_zhihu_001", "zhihu.article", "SUCCESS",
             db.now(), updated_at, "VERIFIED"))
        conn.commit()

    def test_local_today_counts_even_if_utc_yesterday(self):
        # UTC 1/1 18:00 == 北京 1/2 02:00：属账号本地今日，但 substr(UTC 日期) 是昨天
        self._add_success("2026-01-01T18:00:00+00:00")
        acc = db.get_account(self.conn, "acct_zhihu_001")
        self.conn.execute("UPDATE accounts SET daily_quota=1, min_interval=0 WHERE id=?",
                          (acc["id"],)); self.conn.commit()
        acc = db.get_account(self.conn, acc["id"])
        w = self.worker()
        with patch("publisher.gateway.worker.datetime", self.FrozenDatetime):
            ok, reason = w.limits_check(acc)
        self.assertFalse(ok, reason)
        self.assertIn("日配额已满", reason)
        self.assertIn("Asia/Shanghai", reason)

    def test_local_tomorrow_not_counted(self):
        # UTC 1/2 18:00 == 北京 1/3 02:00：属本地明日，不应占用今日配额
        self._add_success("2026-01-02T18:00:00+00:00")
        self.conn.execute("UPDATE accounts SET daily_quota=1, min_interval=0 WHERE id='acct_zhihu_001'")
        self.conn.commit()
        acc = db.get_account(self.conn, "acct_zhihu_001")
        with patch("publisher.gateway.worker.datetime", self.FrozenDatetime):
            ok, reason = self.worker().limits_check(acc)
        self.assertTrue(ok, reason)

    def test_invalid_timezone_falls_back(self):
        self.conn.execute("UPDATE accounts SET timezone='Not/AZone', daily_quota=1, min_interval=0 "
                          "WHERE id='acct_zhihu_001'"); self.conn.commit()
        acc = db.get_account(self.conn, "acct_zhihu_001")
        with patch("publisher.gateway.worker.datetime", self.FrozenDatetime):
            ok, _ = self.worker().limits_check(acc)
        self.assertTrue(ok)   # 退回旧判据，不让限流失效


class TestH03ConfigReload(RuntimeBase):
    """H-03 worker 长驻时，白名单配置可热更，安全关键字段明确要求重启。"""
    def test_no_change_no_reload(self):
        w = self.worker()
        self.assertIsNone(w._maybe_reload_config())

    def test_hot_limits_applied(self):
        w = self.worker()
        before_mode = w.cfg.g("publish", "mode", "draft")
        val, _ = self.set_field("limits", "min_interval_seconds", 4321, 4322)
        r = w._maybe_reload_config()
        self.assertTrue(r["applied"])
        self.assertIn("limits.min_interval_seconds", r["hot_fields"])
        self.assertEqual(w.cfg.limits["min_interval_seconds"], val)
        self.assertEqual(w.cfg.g("publish", "mode", "draft"), before_mode)

    def test_restart_fields_not_hot_applied(self):
        w = self.worker()
        before = w.cfg.publish["mode"]
        self.set_field("publish", "mode", "live" if before == "draft" else "draft",
                       "draft" if before == "live" else "live")
        r = w._maybe_reload_config()
        self.assertIn("publish.mode", r["requires_restart"])
        self.assertFalse(r["applied"])
        self.assertEqual(w.cfg.publish["mode"], before)  # 绝不热更安全关键字段

    def test_lease_seconds_needs_restart(self):
        w = self.worker()
        before = w.lease_seconds
        self.set_field("gateway", "lease_seconds", 9999, 9998)
        r = w._maybe_reload_config()
        self.assertIn("gateway.lease_seconds", r["requires_restart"])
        self.assertEqual(w.lease_seconds, before)  # 心跳已按旧值启动，不中途改

    def test_invalid_config_rejected_keeps_old(self):
        w = self.worker()
        old = dict(w.cfg.limits)
        self.write_config(lambda d: d["limits"].update(quiet_hours=["bad", "07:00"]))
        self.bump()
        r = w._maybe_reload_config()
        self.assertFalse(r["applied"])
        self.assertEqual(r["code"], "CONFIG_INVALID")
        self.assertEqual(w.cfg.limits, old)

    def test_tick_exposes_reload_report(self):
        w = self.worker()
        self.set_field("gateway", "tick_seconds", 9, 8)
        out = w.tick()
        self.assertIn("config_reload", out)
        self.assertIn("gateway.tick_seconds", out["config_reload"]["hot_fields"])

    def test_restart_warning_only_once(self):
        w = self.worker()
        before = w.cfg.publish["mode"]
        self.set_field("publish", "mode", "live" if before == "draft" else "draft",
                       "draft" if before == "live" else "live")
        w._maybe_reload_config()
        self.assertTrue(w._cfg_warned)
        # mtime 未再变化时不再重复告警
        self.assertIsNone(w._maybe_reload_config())


class TestH04Diagnostics(RuntimeBase):
    """H-04 排障包：脱敏、只读、可落盘、如实反映账本问题。"""
    def test_dry_run_no_file(self):
        r = build_diagnostic(self.cfg, self.conn, self.reg)
        self.assertTrue(r["dry_run"])
        self.assertIsNone(r.get("path"))
        self.assertIn("report", r)
        self.assertEqual(r["report"]["schema"], "local-publisher-diagnostic/1")
        self.assertTrue(r["verdict"]["local_contract_ok"])
        self.assertFalse(r["verdict"]["onboard_ready"])  # 不伪装全绿

    def test_redaction(self):
        db.audit(self.conn, "test", "inject", detail={
            "cookie": "SESSDATA=abcdef123456", "token": "appr_secret_value",
            "note": "手机号 13800138000", "safe": "ok"})
        r = build_diagnostic(self.cfg, self.conn, self.reg)
        text = json.dumps(r["report"], ensure_ascii=False)
        self.assertNotIn("SESSDATA=abcdef123456", text)
        self.assertNotIn("appr_secret_value", text)
        self.assertNotIn("13800138000", text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("ok", text)

    def test_apply_writes_0600(self):
        r = build_diagnostic(self.cfg, self.conn, self.reg, apply=True)
        p = Path(r["path"])
        self.assertTrue(p.exists())
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        d = json.loads(p.read_text(encoding="utf-8"))
        self.assertIn("selftest", d)
        self.assertIn("next_steps", d)
        self.assertTrue(d["privacy"])

    def test_readonly_except_report(self):
        before = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        build_diagnostic(self.cfg, self.conn, self.reg, apply=True)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0], before)

    def test_reflects_ledger_mismatch(self):
        conn = self.conn
        conn.execute("INSERT INTO contents (id,title,body_md,content_hash,created_at) "
                     "VALUES ('cd','t','b','hd',?)", (db.now(),))
        conn.execute(
            "INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,"
            "status,created_at,updated_at,effect_state) VALUES (?,?,?,?,?,?,?,?,?)",
            ("td", "kd", "cd", "acct_zhihu_001", "zhihu.article", "FAILED",
             db.now(), db.now(), "PREPARED"))
        db.ensure_effect(conn, "kd", "td", "zhihu.article", "hd", commit=False)
        conn.commit()
        r = build_diagnostic(self.cfg, conn, self.reg)
        self.assertFalse(r["verdict"]["ledger_consistent"])
        self.assertFalse(r["verdict"]["local_contract_ok"])
        self.assertTrue(any("repair" in h for h in r["next_steps"]))

    def test_cli(self):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["diagnose", "--apply", "--audit-limit", "10"])
        self.assertEqual(rc, 0)
        d = json.loads(buf.getvalue())
        self.assertTrue(Path(d["path"]).exists())
        self.assertNotIn("report", d)  # 落盘时 stdout 不重复输出整份大报告


if __name__ == "__main__":
    unittest.main()
