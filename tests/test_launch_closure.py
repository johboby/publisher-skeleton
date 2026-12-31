"""v1.4 回归：本机核对闭环、提交前门禁、声明式适配器插件、配置段加载。"""
import io
import json
import shutil
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from _util import ROOT, make_sandbox
from publisher import db
import importlib
from publisher.adapters import plugins
regmod = importlib.import_module("publisher.adapters.registry")
from publisher.config import load_config, validate_config
from publisher.gateway import queue, verification as vf
from publisher.gateway.diagnostics import build_diagnostic
from publisher.gateway.selftest import run_selftest
from publisher.gateway.worker import Worker
from publisher.onboarding import build_onboard, scaffold_adapter
from test_worker import FakeAdapter, FakeSM


class ClosureBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        # 让沙盒具备真实项目根里的平台配置文件（核对记录绑定 spec 哈希）
        dst = self.root / "publisher" / "adapters" / "selectors"
        dst.mkdir(parents=True, exist_ok=True)
        # 只复制内建两份：用户项目里可能已有 scaffold 生成的其它平台配置，
        # 全量复制会让该文件的 scaffold 用例误判 FILES_EXIST（H-00 同类隔离问题）
        for name in ("zhihu.article.yaml", "bilibili.video.yaml"):
            shutil.copy(ROOT / "publisher" / "adapters" / "selectors" / name,
                        dst / name)

    def tearDown(self): self.conn.close()

    def cli(self, *args):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(list(args))
        return rc, json.loads(buf.getvalue())

    def enable_gate(self):
        self.cfg.verify["require_local_check"] = True


class TestI00ConfigSection(ClosureBase):
    """I-00 新增配置段必须真的被 dataclass 加载，不能静默回落到默认值。"""
    def test_verify_loaded(self):
        cfg = load_config()
        self.assertEqual(cfg.verify.get("require_local_check"), False)  # 测试夹具覆盖
        self.assertEqual(cfg.g("verify", "record_ttl_days"), 30)
        src = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        self.assertTrue(src["verify"]["require_local_check"])  # 生产默认开启

    def test_validate_verify(self):
        self.cfg.verify["require_local_check"] = "yes"
        self.assertFalse(validate_config(self.cfg)["ok"])
        self.cfg.verify["require_local_check"] = True
        self.cfg.verify["record_ttl_days"] = -1
        self.assertFalse(validate_config(self.cfg)["ok"])
        self.cfg.verify["record_ttl_days"] = 30
        v = validate_config(self.cfg)
        self.assertTrue(v["ok"])
        self.assertNotIn("verify.require_local_check=false", " ".join(v["warnings"]))

    def test_ensure_dirs_creates_verification(self):
        from publisher.config import ensure_dirs
        ensure_dirs(self.cfg)
        for n in ("verification", "adapters", "diagnostics"):
            self.assertTrue(self.cfg.sub(n).is_dir())


class TestI01VerificationRecords(ClosureBase):
    """I-01 记录签发、失效判定、只读与脱敏。"""
    def test_no_record_by_default(self):
        s = vf.status(self.cfg, "zhihu.article")
        self.assertFalse(s["verified"])
        self.assertEqual(s["code"], "NO_RECORD")

    def test_confirm_is_dry_run_by_default(self):
        r = vf.confirm(self.cfg, "zhihu.article")
        self.assertTrue(r["dry_run"])
        self.assertFalse(vf.is_verified(self.cfg, "zhihu.article"))

    def test_confirm_then_verified(self):
        r = vf.confirm(self.cfg, "zhihu.article", apply=True, note="人工核对截图")
        self.assertFalse(r["dry_run"])
        self.assertTrue(Path(r["path"]).exists())
        s = vf.status(self.cfg, "zhihu.article")
        self.assertTrue(s["verified"])
        self.assertTrue(s["spec_sha256"])
        self.assertTrue(s["env_digest"])
        self.assertTrue(s["expires_at"])

    def test_spec_change_invalidates(self):
        vf.confirm(self.cfg, "zhihu.article", apply=True)
        p = vf.spec_path(self.cfg, "zhihu.article")
        p.write_text(p.read_text(encoding="utf-8") + "\n# 平台改版，更新选择器\n",
                     encoding="utf-8")
        s = vf.status(self.cfg, "zhihu.article")
        self.assertFalse(s["verified"])
        self.assertEqual(s["code"], "STALE_SPEC")

    def test_env_change_invalidates(self):
        vf.confirm(self.cfg, "zhihu.article", apply=True)
        with patch.object(vf, "environment_fingerprint",
                          return_value={"python": "9.9", "bilibili_backend": "x",
                                        "chromium_ok": True}):
            s = vf.status(self.cfg, "zhihu.article")
        self.assertEqual(s["code"], "STALE_ENV")

    def test_ttl_and_revoke(self):
        vf.confirm(self.cfg, "zhihu.article", apply=True)
        self.cfg.verify["record_ttl_days"] = 0
        self.assertEqual(vf.status(self.cfg, "zhihu.article")["code"], "EXPIRED")
        self.cfg.verify["record_ttl_days"] = 30
        self.assertTrue(vf.revoke(self.cfg, "zhihu.article")["ok"])
        self.assertEqual(vf.status(self.cfg, "zhihu.article")["code"], "REVOKED")

    def test_bad_key_and_safe_evidence(self):
        with self.assertRaises(vf.VerificationError) as cm:
            vf.status(self.cfg, "../evil")
        self.assertEqual(cm.exception.code, "BAD_VERIFICATION_KEY")
        r = vf.confirm(self.cfg, "zhihu.article", apply=True,
                       evidence={"cookie": "SESSDATA=leak", "command": "adapter-test",
                                 "checks_passed": 3})
        self.assertNotIn("cookie", r["record"]["evidence"])
        self.assertEqual(r["record"]["evidence"]["checks_passed"], "3")

    def test_cli_commands(self):
        rc, d = self.cli("verify-status")
        self.assertEqual(rc, 0)
        self.assertTrue(d["pending"])
        rc, d = self.cli("verify-check", "--key", "zhihu.article")
        self.assertTrue(d["dry_run"])
        rc, d = self.cli("verify-check", "--key", "zhihu.article", "--confirm")
        self.assertFalse(d["dry_run"])
        rc, d = self.cli("verify-status", "--key", "zhihu.article")
        self.assertTrue(d["status"]["verified"])
        rc, d = self.cli("verify-check", "--key", "zhihu.article", "--revoke")
        self.assertEqual(d["code"], "OK")
        self.cli("verify-check", "--item", "gate_test", "--confirm")
        self.assertTrue(vf.is_verified(self.cfg, "gate_test"))


class TestI02OnboardClosure(ClosureBase):
    """I-02 上线清单能真正关闭门槛，不靠手改 YAML 伪造。"""
    def test_hand_editing_yaml_does_not_fake_verification(self):
        p = vf.spec_path(self.cfg, "zhihu.article")
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["verified"] = True
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        r = build_onboard(self.cfg, self.conn, self.reg)
        sel = next(s for s in r["steps"] if s["key"] == "selectors")
        self.assertFalse(sel["ok"])
        self.assertIn("verify-check", sel["command"])

    def test_confirm_closes_selectors_step(self):
        for k in vf.known_keys(self.cfg):
            vf.confirm(self.cfg, k, apply=True)
        r = build_onboard(self.cfg, self.conn, self.reg)
        self.assertTrue(next(s for s in r["steps"] if s["key"] == "selectors")["ok"])

    def test_onboard_can_close_human_items_without_faking_external_deps(self):
        """人工完成可完成项后 onboard 会真正推进；外部依赖仍如实列为待办。"""
        self.reg.set_status("acct_zhihu_001", "OK")
        with patch("publisher.onboarding.chromium_probe",
                   return_value={"ok": True, "chromium": "x", "headless_shell": "y",
                                 "note": "installed"}):
            # 在同一环境指纹下签发，避免被 STALE_ENV 正确拦下
            for k in vf.known_keys(self.cfg):
                vf.confirm(self.cfg, k, apply=True)
            vf.confirm(self.cfg, "gate_test", item="gate_test", apply=True)
            r = build_onboard(self.cfg, self.conn, self.reg)
            remaining = [s["key"] for s in r["required_remaining"]]
            self.assertNotIn("selectors", remaining)
            self.assertNotIn("login", remaining)
            self.assertTrue(r["steps"])
            # 外部依赖不可由核对记录伪造
            for s in r["required_remaining"]:
                self.assertTrue(s["command"], s["key"])
            self.assertTrue(next(s for s in r["steps"] if s["key"] == "gate_test")["ok"])

    def test_selftest_and_diagnose_reflect(self):
        self.assertFalse(run_selftest(self.cfg, self.conn, self.reg)["warnings"] == [])
        before = run_selftest(self.cfg, self.conn, self.reg)
        self.assertIn("selectors_verified", [c["check"] for c in before["warnings"]])
        for k in vf.known_keys(self.cfg):
            vf.confirm(self.cfg, k, apply=True)
        after = run_selftest(self.cfg, self.conn, self.reg)
        self.assertNotIn("selectors_verified", [c["check"] for c in after["warnings"]])
        d = build_diagnostic(self.cfg, self.conn, self.reg)
        self.assertIn("verification", d["report"])
        self.assertEqual(len(d["report"]["verification"]["verified"]), len(vf.known_keys(self.cfg)))


class TestI03WorkerGate(ClosureBase):
    """I-03 真实平台未核对时，worker 在触发任何副作用前终止任务。"""
    def _enqueue(self):
        c = queue.create_content(self.conn, "门禁用例", "正文")
        from publisher.approval import issue_token
        self.reg.set_status("acct_zhihu_001", "OK")
        tok = issue_token(self.cfg, c["content_hash"], ["acct_zhihu_001"], conn=self.conn)
        r = queue.enqueue(self.conn, self.cfg, c["id"],
                          ["acct_zhihu_001"], tok)
        return r["task_ids"][0]["task_id"]

    def worker(self):
        from publisher.adapters.base import AdapterRegistry
        ar = AdapterRegistry()
        ar.register(FakeAdapter())
        return Worker(self.cfg, self.conn, self.reg, session_manager=FakeSM(),
                      adapters=ar)

    def test_unverified_terminates_before_publish(self):
        self.enable_gate()
        tid = self._enqueue()
        out = self.worker().tick()["processed"][0]
        self.assertEqual(out["result"], "FAILED")
        self.assertEqual(out["code"], "VERIFICATION_REQUIRED")
        t = db.get_task(self.conn, tid)
        self.assertEqual(t["status"], "FAILED")
        self.assertEqual(db.get_effect(self.conn, t["idempotency_key"])["state"], "FAILED")
        self.assertEqual(db.ledger_mismatches(self.conn), [])
        # FakeAdapter 的 publish 没被调用（门禁在 prepare 之前）
        rows = self.conn.execute("SELECT count(*) FROM task_attempts WHERE task_id=?", (tid,)).fetchone()[0]
        self.assertEqual(rows, 0)

    def test_verified_allows_publish(self):
        self.enable_gate()
        vf.confirm(self.cfg, "zhihu.article", apply=True)
        self._enqueue()
        out = self.worker().tick()["processed"][0]
        self.assertEqual(out["result"], "SUCCESS")

    def test_stale_record_blocks_again(self):
        self.enable_gate()
        vf.confirm(self.cfg, "zhihu.article", apply=True)
        p = vf.spec_path(self.cfg, "zhihu.article")
        p.write_text(p.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        self._enqueue()
        out = self.worker().tick()["processed"][0]
        self.assertEqual(out["code"], "VERIFICATION_REQUIRED")
        self.assertIn("STALE_SPEC", out["message"])

    def test_mock_backend_exempt(self):
        self.enable_gate()
        mock_adapter = type("A", (), {"backend": type("B", (), {"name": "mock"})()})()
        self.assertFalse(vf.verification_required(self.cfg, mock_adapter))
        self.assertTrue(vf.verification_required(self.cfg, FakeAdapter()))


class TestI04Plugins(ClosureBase):
    """I-04 扩平台无需改 .py：声明 → 注册 → 账号契约 → 核对闭环。"""
    def scaffold(self):
        # 把生成的适配器文件放到当前项目根，供 prepare_declaration 静态检查
        src = ROOT / "publisher" / "adapters"
        dst = self.cfg.root / "publisher" / "adapters"
        (dst / "selectors").mkdir(parents=True, exist_ok=True)
        r = scaffold_adapter(self.cfg, "weibo", "dynamic", apply=True)
        self.assertTrue(r["ok"], r)
        return r

    def test_register_dry_run_and_apply(self):
        self.scaffold()
        rc, d = self.cli("adapter-register", "--key", "weibo.dynamic")
        self.assertEqual(rc, 0)
        self.assertTrue(d["dry_run"])
        self.assertNotIn("weibo.dynamic", regmod.PLANNED)
        rc, d = self.cli("adapter-register", "--key", "weibo.dynamic", "--apply")
        self.assertFalse(d["dry_run"])
        self.assertTrue(Path(d["path"]).exists())
        decl = yaml.safe_load(Path(d["path"]).read_text(encoding="utf-8"))
        self.assertEqual(decl["class"], "WeiboDynamicAdapter")

    def test_refresh_loads_declaration(self):
        self.scaffold()
        self.cli("adapter-register", "--key", "weibo.dynamic", "--apply")
        r = plugins.refresh_planned(self.cfg, "draft")
        self.assertTrue(r["ok"], r["errors"])
        self.assertIn("weibo.dynamic", r["keys"])
        self.assertIn("weibo.dynamic", regmod.PLANNED)
        self.assertEqual(queue.default_form("weibo"), "dynamic")
        self.assertIsNotNone(regmod.registry.get("weibo", "dynamic"))
        # 清理全局状态，避免污染同进程其它测试
        regmod.PLANNED.pop("weibo.dynamic", None)
        regmod.registry._items.pop(("weibo", "dynamic"), None)

    def test_bad_declaration_is_selftest_error(self):
        p = self.cfg.sub("adapters") / "bad__key.yaml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("key: 'Bad.Key'\nplatform: x\n", encoding="utf-8")
        r = run_selftest(self.cfg, self.conn, self.reg)
        self.assertFalse(r["passed"])
        self.assertIn("adapter_plugins", [c["check"] for c in r["errors"]])

    def test_check_accounts_yaml_accepts_new_platform(self):
        self.scaffold()
        self.cli("adapter-register", "--key", "weibo.dynamic", "--apply")
        plugins.refresh_planned(self.cfg, "draft")
        from publisher.gateway.input_contract import check_accounts_yaml
        items = check_accounts_yaml({"accounts": [
            {"id": "acct_weibo_001", "platform": "weibo"}]})
        self.assertEqual(len(items), 1)
        regmod.PLANNED.pop("weibo.dynamic", None)
        regmod.registry._items.pop(("weibo", "dynamic"), None)

    def test_unregsiter_and_reserved_key(self):
        self.scaffold()
        self.cli("adapter-register", "--key", "weibo.dynamic", "--apply")
        rc, d = self.cli("adapter-register", "--key", "weibo.dynamic",
                         "--unregister", "--apply")
        self.assertEqual(d["action"], "unregistered")
        self.assertEqual(plugins.load_declarations(self.cfg)[0], [])
        p = self.cfg.sub("adapters") / "zhihu__article.yaml"
        p.write_text(yaml.safe_dump({"key": "zhihu.article", "platform": "zhihu",
                                     "form": "article", "module": "zhihu_article",
                                     "class": "ZhihuArticleAdapter"}), encoding="utf-8")
        r = plugins.refresh_planned(self.cfg, "draft")
        self.assertFalse(r["ok"])
        self.assertIn("PLUGIN_RESERVED_KEY", [e["code"] for e in r["errors"]])

    def test_scaffold_instructions_updated(self):
        r = scaffold_adapter(self.cfg, "weibo", "dynamic")
        self.assertIn("adapter-register", r["instructions"])
        self.assertNotIn("PLANNED 增加", r["instructions"])


if __name__ == "__main__":
    unittest.main()
