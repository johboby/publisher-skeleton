"""v1.6 P1/P2 回归：入队前预检流水线、分级告警、配置与自检衔接。"""
import io
import json
import shutil
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from _util import ROOT, make_sandbox
from publisher import db, notify
from publisher.approval import issue_token
from publisher.gateway import precheck, queue
from publisher.gateway.diagnostics import build_diagnostic
from publisher.gateway.selftest import run_selftest
from publisher.gateway.worker import Worker
from test_worker import FakeAdapter, FakeSM


class PNBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        # 让项目根带真实的 selector YAML，验证预检规则来自 YAML 而非复制的常量
        dst = self.root / "publisher" / "adapters" / "selectors"
        dst.mkdir(parents=True, exist_ok=True)
        for f in (ROOT / "publisher" / "adapters" / "selectors").glob("*.yaml"):
            if f.name in ("zhihu.article.yaml", "bilibili.video.yaml"):
                shutil.copy(f, dst / f.name)

    def tearDown(self): self.conn.close()

    def cli(self, *args):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(list(args))
        return rc, json.loads(buf.getvalue())

    def enable(self):
        self.cfg.precheck["enabled"] = True

    def content(self, *, title="预检标题", body="正文", media=None, tags=None,
                metadata=None):
        return queue.create_content(
            self.conn, title, body, media=media or [], tags=tags or [],
            metadata=metadata or {})

    def token_for(self, c, ids):
        return issue_token(self.cfg, c["content_hash"], ids, conn=self.conn)

    def precheck(self, c, ids):
        return precheck.run_precheck(self.conn, self.cfg, c["id"], ids)

    def video(self, name="v.mp4", size=128):
        p = self.root / name
        p.write_bytes(b"\0" * size)
        return str(p)

    def ok_account(self, aid="acct_zhihu_001"):
        self.reg.set_status(aid, "OK")


class TestK01PrecheckDimensions(PNBase):
    """K-01 五个维度各自能拦，且拦截时不消费令牌、不写任务。"""
    def setUp(self):
        super().setUp()
        self.enable()

    def test_rules_come_from_yaml(self):
        s = precheck.spec_for(self.cfg, "bilibili.video")
        self.assertEqual(s["content_rules"]["title_max_chars"], 80)
        self.assertEqual(s["content_rules"]["min_media"], 1)
        self.assertEqual(s["content_rules"]["copyright_default"], 1)

    def test_spec_fallback_to_package(self):
        # 项目根没有该平台配置时回退包内，不静默退化成宽松规则
        s = precheck.spec_for(self.cfg, "zhihu.article")
        self.assertEqual(s["content_rules"]["title_max_chars"], 100)
        p = self.root / "publisher" / "adapters" / "selectors" / "zhihu.article.yaml"
        p.write_text(yaml.safe_dump({**s, "content_rules": {**s["content_rules"],
                                                            "title_max_chars": 7}},
                                    allow_unicode=True), encoding="utf-8")
        self.assertEqual(precheck.spec_for(self.cfg, "zhihu.article")["content_rules"]["title_max_chars"], 7)

    def test_clean_content_passes(self):
        self.ok_account()
        c = self.content()
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertTrue(r["ok"], r["errors"])
        self.assertGreater(r["total_checks"], 8)
        self.assertIn("zhihu.article", r["adapters"])

    def test_title_too_long(self):
        self.ok_account()
        c = self.content(title="标" * 101)
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertFalse(r["ok"])
        self.assertIn("TITLE_LENGTH_INVALID", [x["code"] for x in r["errors"]])

    def test_yaml_change_moves_rule(self):
        """规则不漂移：改 YAML 上限后预检立刻跟着变。"""
        p = self.root / "publisher" / "adapters" / "selectors" / "zhihu.article.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["content_rules"]["title_max_chars"] = 4
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        self.ok_account()
        c = self.content(title="五个字符标题")
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertIn("TITLE_LENGTH_INVALID", [x["code"] for x in r["errors"]])

    def test_account_disabled_and_cooling(self):
        self.ok_account()
        self.conn.execute("UPDATE accounts SET enabled=0 WHERE id='acct_zhihu_001'")
        self.conn.commit()
        c = self.content()
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertIn("ACCOUNT_DISABLED", [x["code"] for x in r["errors"]])
        db.set_cooldown(self.conn, "acct_zhihu_001", 600, reason="风控")
        self.conn.execute("UPDATE accounts SET enabled=1 WHERE id='acct_zhihu_001'")
        self.conn.commit()
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertIn("ACCOUNT_COOLING", [x["code"] for x in r["errors"]])

    def test_daily_quota_full(self):
        self.ok_account()
        self.conn.execute("UPDATE accounts SET daily_quota=1 WHERE id='acct_zhihu_001'")
        self.conn.commit()
        c = self.content()
        self.conn.execute(
            "INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,status,created_at,updated_at,effect_state) "
            "VALUES ('t_old','k_old',?,?,?,'SUCCESS',?,?,'VERIFIED')",
            (c["id"], "acct_zhihu_001", "zhihu.article", db.now(), db.now()))
        self.conn.commit()
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertIn("DAILY_QUOTA_EXCEEDED", [x["code"] for x in r["errors"]])

    def test_bilibili_media_and_tid_and_source(self):
        self.ok_account("acct_bili_001")
        c = self.content(title="视频标题", metadata={"tid": 999})
        r = self.precheck(c, ["acct_bili_001"])
        codes = [x["code"] for x in r["errors"]]
        self.assertIn("MEDIA_REQUIRED", codes)
        self.assertIn("BAD_TID", codes)
        c2 = self.content(title="转载", media=[self.video()],
                          metadata={"copyright": 2})
        r2 = self.precheck(c2, ["acct_bili_001"])
        self.assertIn("BAD_COPYRIGHT_OR_SOURCE", [x["code"] for x in r2["errors"]])
        c3 = self.content(title="正常", media=[self.video("ok.mp4")])
        self.assertTrue(self.precheck(c3, ["acct_bili_001"])["ok"])

    def test_media_format_and_size(self):
        self.ok_account("acct_bili_001")
        c = self.content(title="格式错", media=[self.video("v.mov")])
        r = self.precheck(c, ["acct_bili_001"])
        self.assertIn("MEDIA_INVALID", [x["code"] for x in r["errors"]])

    def test_risk_limit(self):
        self.ok_account()
        self.cfg.precheck["risk_max_failures"] = 2
        c = self.content()
        for i in range(2):
            self.conn.execute(
                "INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,status,created_at,updated_at,effect_state) "
                "VALUES (?,?,?,?,?,'FAILED',?,?,'FAILED')",
                (f"t_f{i}", f"k_f{i}", c["id"], "acct_zhihu_001", "zhihu.article",
                 db.now(), db.now()))
        self.conn.commit()
        r = self.precheck(c, ["acct_zhihu_001"])
        self.assertIn("RISK_LIMIT_EXCEEDED", [x["code"] for x in r["errors"]])

    def test_reject_consumes_no_token_and_writes_no_task(self):
        self.ok_account()
        c = self.content(title="标" * 101)
        tok = self.token_for(c, ["acct_zhihu_001"])
        r = queue.enqueue(self.conn, self.cfg, c["id"], ["acct_zhihu_001"], tok)
        self.assertEqual(r["code"], "PRECHECK_REJECTED")
        self.assertIn("errors", r)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM publish_tasks").fetchone()[0], 0)
        # 令牌仍可消费：修好内容后换一份合法内容但同 hash 不可行，改为验证 approvals 未消费
        a = self.conn.execute("SELECT consumed_at FROM approvals").fetchone()
        self.assertIsNone(a["consumed_at"])

    def test_policy_violation_keeps_legacy_code(self):
        self.reg.sync_from_yaml()
        self.ok_account("acct_zhihu_002")
        c = self.content()
        tok = self.token_for(c, ["acct_zhihu_002"])
        r = queue.enqueue(self.conn, self.cfg, c["id"], ["acct_zhihu_002"], tok,
                          publish_mode="live")
        self.assertEqual(r["code"], "POLICY_REJECTED")
        self.assertIn("禁止", r["message"])

    def test_cli_precheck_is_readonly(self):
        self.ok_account()
        c = self.content()
        before = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        rc, d = self.cli("precheck", "--content", c["id"], "--accounts", "acct_zhihu_001")
        self.assertEqual(rc, 0)
        self.assertTrue(d["ok"])
        self.assertIn("只读预检", d["note"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0], before)


class TestK02Notify(PNBase):
    """K-02 分级告警：脱敏、去重、兼容旧格式、webhook 配置检查、失败不抛出。"""
    def test_levels_and_local_file(self):
        notify._RECENT.clear()
        r = notify.emit(self.cfg, "CRITICAL", "unit_test",
                        {"account_id": "acct_zhihu_001", "note": "验证"})
        self.assertTrue(r["local"])
        rows = notify.recent(self.cfg)
        self.assertEqual(rows[-1]["level"], "HIGH")     # 兼容 status 读 HIGH
        self.assertEqual(rows[-1]["severity"], "CRITICAL")
        self.assertEqual(rows[-1]["action"], "unit_test")

    def test_dedupe(self):
        notify._RECENT.clear()
        notify.emit(self.cfg, "WARN", "same", {"code": "X"})
        r = notify.emit(self.cfg, "WARN", "same", {"code": "X"})
        self.assertEqual(r.get("skipped"), "deduped")
        self.assertTrue(notify.emit(self.cfg, "WARN", "same", {"code": "X"}, force=True)["local"])

    def test_dedupe_different_code_not_suppressed(self):
        notify._RECENT.clear()
        notify.emit(self.cfg, "WARN", "same", {"code": "A"})
        r = notify.emit(self.cfg, "WARN", "same", {"code": "B"})
        self.assertTrue(r["local"])

    def test_redaction(self):
        notify._RECENT.clear()
        notify.emit(self.cfg, "CRITICAL", "sensitive",
                    {"cookie": "SESSDATA=leakme", "note": "手机号 13800138000"})
        text = json.dumps(notify.recent(self.cfg)[-1], ensure_ascii=False)
        self.assertNotIn("SESSDATA=leakme", text)
        self.assertNotIn("13800138000", text)
        self.assertIn("[REDACTED]", text)

    def test_disabled(self):
        self.cfg.notify["enabled"] = False
        notify._RECENT.clear()
        self.assertEqual(notify.emit(self.cfg, "INFO", "x", {}).get("skipped"),
                         "notify.enabled=false")

    def test_config_check(self):
        self.assertTrue(notify.config_check(self.cfg)["ok"])
        self.cfg.notify["channel"] = "webhook"
        c = notify.config_check(self.cfg)
        self.assertTrue(c["ok"])     # 只是警告，不阻断
        self.assertTrue(any("webhook_url" in x for x in c["warnings"]))
        self.assertEqual(c["issues"], [])
        self.cfg.notify["channel"] = "alien"
        self.assertFalse(notify.config_check(self.cfg)["ok"])
        self.cfg.notify["channel"] = "webhook"
        self.cfg.notify["webhook_url"] = "javascript:alert(1)"
        self.assertFalse(notify.config_check(self.cfg)["ok"])

    def test_webhook_failure_is_swallowed(self):
        self.cfg.notify["channel"] = "webhook"
        self.cfg.notify["webhook_url"] = "http://127.0.0.1:1/nope"
        self.cfg.notify["timeout_seconds"] = 1
        notify._RECENT.clear()
        r = notify.emit(self.cfg, "WARN", "webhook_fail", {}, force=True)
        self.assertTrue(r["ok"])
        self.assertFalse(r["webhook"]["sent"])
        self.assertTrue(r["local"])

    def test_webhook_only_warn_and_critical(self):
        self.cfg.notify["channel"] = "webhook"
        self.cfg.notify["webhook_url"] = "http://127.0.0.1:1/nope"
        notify._RECENT.clear()
        r = notify.emit(self.cfg, "INFO", "info_only", {}, force=True)
        self.assertEqual(r["webhook"]["reason"], "channel=local")

    def test_worker_notify_uses_gateway(self):
        from publisher.adapters.base import AdapterRegistry
        ar = AdapterRegistry(); ar.register(FakeAdapter())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=ar)
        notify._RECENT.clear()
        w._notify("HIGH", "worker_test", {"account_id": "acct_zhihu_001"})
        rows = notify.recent(self.cfg)
        self.assertEqual(rows[-1]["severity"], "CRITICAL")
        self.assertEqual(rows[-1]["level"], "HIGH")

    def test_cli_notify_test(self):
        notify._RECENT.clear()
        rc, d = self.cli("notify-test", "--config")
        self.assertTrue(d["ok"])
        rc, d = self.cli("notify-test", "--level", "CRITICAL")
        self.assertTrue(d["local"])
        self.assertEqual(d["level"], "CRITICAL")


class TestK03Wiring(PNBase):
    """K-03 配置段、自检、排障包、热更衔接。"""
    def test_config_defaults_in_production(self):
        raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        self.assertTrue(raw["precheck"]["enabled"])
        self.assertEqual(raw["notify"]["dedupe_seconds"], 300)
        from publisher.config import load_config
        c = load_config()
        self.assertIsInstance(c.precheck, dict)

    def test_validate_precheck_and_notify(self):
        from publisher.config import validate_config
        self.cfg.precheck["enabled"] = "yes"
        self.assertFalse(validate_config(self.cfg)["ok"])
        self.cfg.precheck["enabled"] = False
        v = validate_config(self.cfg)
        self.assertTrue(v["ok"])
        self.assertTrue(any("precheck.enabled=false" in x for x in v["warnings"]))
        self.cfg.notify["channel"] = "alien"
        self.assertFalse(validate_config(self.cfg)["ok"])

    def test_selftest_new_checks(self):
        r = run_selftest(self.cfg, self.conn, self.reg)
        names = [c["check"] for c in r["checks"]]
        self.assertIn("notify_config", names)
        self.assertIn("precheck_gate", names)
        self.assertTrue(r["passed"])

    def test_selftest_flags_bad_notify_config(self):
        self.cfg.notify["channel"] = "webhook"
        self.cfg.notify["webhook_url"] = "ftp://bad"
        r = run_selftest(self.cfg, self.conn, self.reg)
        self.assertIn("notify_config", [c["check"] for c in r["errors"]])

    def test_diagnose_gates(self):
        d = build_diagnostic(self.cfg, self.conn, self.reg)
        g = d["report"]["gates"]
        self.assertIn("precheck_enabled", g)
        self.assertIn("verification_gate", g)
        self.assertTrue(g["notify"]["ok"])

    def test_worker_result_always_has_code(self):
        """所有 processed 结果统一带 code，避免消费方取 code 时 KeyError。"""
        from publisher.adapters.base import AdapterRegistry
        from publisher.approval import issue_token
        ar = AdapterRegistry(); ar.register(FakeAdapter())
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(), adapters=ar)
        self.ok_account()
        c = self.content()
        tok = self.token_for(c, ["acct_zhihu_001"])
        queue.enqueue(self.conn, self.cfg, c["id"], ["acct_zhihu_001"], tok)
        claimed = db.claim_task(self.conn,
                                self.conn.execute("SELECT id FROM publish_tasks").fetchone()[0],
                                owner="test", lease_seconds=1800)
        out = w.process(claimed)
        self.assertIn("code", out)
        self.assertEqual(out["result"], "SUCCESS")

    def test_notify_hot_reload(self):
        w = Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM())
        p = self.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["notify"]["dedupe_seconds"] = 42
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        import os
        t = p.stat().st_mtime + 5
        os.utime(p, (t, t))
        r = w._maybe_reload_config()
        self.assertIn("notify.dedupe_seconds", r["hot_fields"])
        self.assertEqual(w.cfg.notify["dedupe_seconds"], 42)


if __name__ == "__main__":
    unittest.main()
