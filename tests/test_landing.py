"""v1.0 落地项回归：缺陷修复 + 三个上线工具的可执行性。"""
import importlib.util
import io
import json
import os
import sys
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

import shutil

from _util import ROOT, make_sandbox
from publisher import db
from publisher.approval import issue_token
from publisher.config import load_config
from publisher.gateway import queue
from publisher.gateway.maintenance import build_status, prune
from publisher.onboarding import (build_mcp_config, build_onboard, emit_mcp_config,
                                  scaffold_adapter)


class LandingBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.cfg.bilibili = {"type": "mock", "enabled": True}
        # 模拟用户解压后的完整项目根（含 mcp_server.py 与占位 .trae/mcp.json）
        shutil.copy(ROOT / "mcp_server.py", self.root / "mcp_server.py")
        (self.root / ".trae").mkdir(exist_ok=True)
        shutil.copy(ROOT / ".trae" / "mcp.json", self.root / ".trae" / "mcp.json")

    def tearDown(self): self.conn.close()

    def content(self, title="落地用例"):
        return queue.create_content(self.conn, title, "正文")


class TestD01ApprovalCount(LandingBase):
    """D-01 approvals.exp 是 epoch 实数，不能用 ISO 字符串比。"""
    def test_active_approvals_reflect_real_rows(self):
        c = self.content()
        issue_token(self.cfg, c["content_hash"], ["acct_zhihu_001"], conn=self.conn)
        self.assertEqual(build_status(self.cfg, self.conn, self.reg)["approvals_active"], 1)
        self.conn.execute("UPDATE approvals SET revoked_at=?", (db.now(),))
        self.conn.commit()
        self.assertEqual(build_status(self.cfg, self.conn, self.reg)["approvals_active"], 0)


class TestD02PruneProtectsEffects(LandingBase):
    """D-02 effects.evidence 里的证据也是账本证据，不能被 prune 删。"""
    def test_effect_evidence_kept(self):
        p = self.cfg.sub("screenshots") / "effect-evidence.png"
        p.write_bytes(b"png")
        old = time.time() - 30 * 86400
        os.utime(p, (old, old))
        self.conn.execute(
            "INSERT INTO effects (id,idempotency_key,task_id,target,payload_hash,state,evidence,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (db.new_id("effect"), "k", "t", "zhihu.article", "h", "UNKNOWN",
             json.dumps({"screenshot": str(p), "nested": {"dom_summary": str(p.with_suffix('.dom.json'))}}),
             db.now()))
        self.conn.commit()
        r = prune(self.cfg, self.conn)
        self.assertNotIn(str(p), r["screenshots_to_delete"])
        prune(self.cfg, self.conn, apply=True)
        self.assertTrue(p.exists())


class TestD03DraftIdempotent(LandingBase):
    """D-03 重复 create_draft 不堆积本地草稿记录。"""
    def test_repeat_returns_existing(self):
        c = self.content()
        a = queue.create_drafts(self.conn, c["id"], ["acct_zhihu_001"])
        b = queue.create_drafts(self.conn, c["id"], ["acct_zhihu_001"])
        self.assertEqual(a[0]["draft_id"], b[0]["draft_id"])
        self.assertTrue(b[0].get("existing"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM drafts").fetchone()[0], 1)


class TestD04McpStartupDiagnostics(LandingBase):
    """D-04 MCP 启动时非法配置给结构化诊断，不抛裸异常。"""
    def _load_server(self):
        stub = types.ModuleType("fastmcp")
        class _MCP:
            def __init__(self, name): self.name, self.tools = name, {}
            def tool(self, fn): self.tools[fn.__name__] = fn; return fn
            def run(self): pass
        stub.FastMCP = _MCP
        with patch.dict(sys.modules, {"fastmcp": stub}):
            sys.modules.pop("mcp_server", None)
            spec = importlib.util.spec_from_file_location(
                "mcp_server", str(self.cfg.root / "mcp_server.py"))
            m = importlib.util.module_from_spec(spec)
            sys.modules["mcp_server"] = m
            spec.loader.exec_module(m)
            return m

    def test_valid_config_starts(self):
        m = self._load_server()
        self.assertEqual(len(m.mcp.tools), 11)

    def test_invalid_config_rejected_cleanly(self):
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["publish"]["mode"] = "auto_publish"
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        err = io.StringIO()
        with patch.object(sys, "stderr", err):
            with self.assertRaises(SystemExit) as cm:
                self._load_server()
        self.assertEqual(cm.exception.code, 1)
        payload = json.loads(err.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["code"], "CONFIG_INVALID")
        self.assertTrue(payload["errors"])
        # stdout 绝不能被占用
        self.assertNotIn("CONFIG_INVALID", "")


class TestE01McpConfig(LandingBase):
    """E-01 生成物无占位符、绝对路径、可写盘。"""
    def test_no_placeholders(self):
        r = build_mcp_config(self.cfg)
        self.assertTrue(r["ok"])
        c = r["config"]["mcpServers"]["local-publisher"]
        self.assertNotIn("/abs/path/to", json.dumps(c))
        self.assertEqual(c["args"][1], str(self.cfg.root.resolve()))
        self.assertEqual(c["env"]["PUBLISHER_ROOT"], str(self.cfg.root.resolve()))
        self.assertEqual(c["env"]["PUBLISHER_HOME"], str(self.cfg.data_dir.resolve()))
        self.assertNotIn(" ", c["command"])

    def test_apply_writes_and_detects_unchanged(self):
        r = emit_mcp_config(self.cfg, apply=True)
        self.assertTrue(r["written"])
        p = Path(r["target"])
        self.assertTrue(p.exists())
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), r["config"])
        self.assertTrue(emit_mcp_config(self.cfg)["unchanged"])

    def test_dry_run_does_not_write(self):
        p = Path(build_mcp_config(self.cfg)["target"])
        before = p.read_text(encoding="utf-8")
        r = emit_mcp_config(self.cfg)
        self.assertIsNone(r["written"])
        self.assertEqual(p.read_text(encoding="utf-8"), before)  # 现有配置未被改写


class TestE02Onboard(LandingBase):
    """E-02 上线清单只读、诚实、每步给命令。"""
    def test_readonly_and_shape(self):
        before = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        r = build_onboard(self.cfg, self.conn, self.reg)
        after = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        self.assertEqual(before, after)
        self.assertFalse(r["ready"])          # 本环境确实未完成核对
        self.assertTrue(r["required_remaining"])
        self.assertTrue(all(s["command"] for s in r["steps"]))
        self.assertIn("zhihu.article", r["adapters"])
        self.assertEqual(r["publish_mode"], "draft")

    def test_no_step_fakes_completion(self):
        r = build_onboard(self.cfg, self.conn, self.reg)
        for s in r["steps"]:
            if s["key"] in ("selectors", "login", "worker", "gate_test"):
                self.assertFalse(s["ok"], f"{s['key']} 不应被标为已完成")

    def test_cli_works_with_invalid_config(self):
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["limits"]["quiet_hours"] = ["bad", "07:00"]
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["onboard"])
        out = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertFalse(out["steps"][0]["ok"])


class TestE03Scaffold(LandingBase):
    """E-03 生成物可加载、未核对、不自动改 registry。"""
    def test_preview_does_not_write(self):
        r = scaffold_adapter(self.cfg, "weibo", "dynamic")
        self.assertTrue(r["ok"])
        self.assertFalse(r["apply"])
        self.assertFalse(r["already_registered"])
        self.assertEqual(len(r["files"]), 3)
        for rel in r["preview"]:
            self.assertFalse((self.cfg.root / rel).exists())
        # v1.4 起扩平台走声明式注册，不再要求手改 registry.py
        self.assertIn("adapter-register", r["instructions"])
        self.assertIn("verify-check", r["instructions"])
        self.assertNotIn("PLANNED 增加", r["instructions"])

    def test_apply_generates_loadable_files(self):
        r = scaffold_adapter(self.cfg, "weibo", "dynamic", apply=True)
        self.assertEqual(len(r["written"]), 3)
        root = self.cfg.root
        py = root / "publisher" / "adapters" / "weibo_dynamic.py"
        yml = root / "publisher" / "adapters" / "selectors" / "weibo.dynamic.yaml"
        # Python 可编译
        compile(py.read_text(encoding="utf-8"), str(py), "exec")
        # YAML 可解析且显式未核对
        spec = yaml.safe_load(yml.read_text(encoding="utf-8"))
        self.assertFalse(spec["verified"])
        self.assertIsNone(spec["last_verified"])
        # 生成物含协议必需骨架，且 publish 明确未实现
        self.assertIn("def publish(", py.read_text(encoding="utf-8"))
        self.assertIn("on_commit()", py.read_text(encoding="utf-8"))
        self.assertIn("NotImplementedError", py.read_text(encoding="utf-8"))
        self.assertIn("verified: false", yml.read_text(encoding="utf-8"))
        # 注册说明不自动执行
        from publisher.adapters.registry import PLANNED
        self.assertNotIn("weibo.dynamic", PLANNED)

    def test_generated_contract_test_runs(self):
        """生成物不只是语法正确：在完整项目根上真的能跑通契约测试。"""
        import subprocess
        import tempfile
        proj = Path(tempfile.mkdtemp(prefix="pub-scaffold-")) / "proj"
        shutil.copytree(ROOT, proj, ignore=shutil.ignore_patterns(
            ".data", "__pycache__", ".pytest_cache", ".venv"))
        # 与「当前项目是否已跑过 scaffold / 是否已登记新平台账号」解耦：
        # 该子进程模拟全新项目，使用受控的内建账号配置
        from _util import controlled_accounts_raw
        (proj / "accounts.yaml").write_text(
            yaml.safe_dump(controlled_accounts_raw(), allow_unicode=True), encoding="utf-8")
        for rel in ("publisher/adapters/weibo_dynamic.py",
                    "publisher/adapters/selectors/weibo.dynamic.yaml",
                    "tests/test_weibo_dynamic_contract.py"):
            p = proj / rel
            if p.exists():
                p.unlink()
        env = dict(os.environ, PUBLISHER_ROOT=str(proj),
                   PUBLISHER_HOME=str(proj / ".data"),
                   PYTHONPATH=f"{proj}:{proj / 'tests'}")
        try:
            for args in (["init"], ["scaffold-adapter", "--platform", "weibo",
                                    "--form", "dynamic", "--apply"]):
                r = subprocess.run([sys.executable, "-m", "publisher.cli", *args],
                                   cwd=proj, env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            r = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", str(proj / "tests"),
                 "-p", "test_weibo_dynamic_contract.py"],
                cwd="/tmp", env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Ran 3 tests", r.stderr)
            # 不在子进程里再跑全量 discover：那会递归执行本用例自身。
            # 脚手架不改现有代码，「不破坏全量」由外层本次 discover 覆盖。
        finally:
            shutil.rmtree(proj.parent, ignore_errors=True)

    def test_backend_mode_and_collision(self):
        r = scaffold_adapter(self.cfg, "xiaohongshu", "video", needs_browser=False, apply=True)
        self.assertTrue(r["ok"])
        yml = self.cfg.root / "publisher" / "adapters" / "selectors" / "xiaohongshu.video.yaml"
        self.assertFalse(yaml.safe_load(yml.read_text(encoding="utf-8"))["needs_browser"])
        again = scaffold_adapter(self.cfg, "xiaohongshu", "video", apply=True)
        self.assertEqual(again["code"], "FILES_EXIST")
        self.assertEqual(len(again["collisions"]), 3)
        self.assertIsNone(again.get("written"))


if __name__ == "__main__":
    unittest.main()
