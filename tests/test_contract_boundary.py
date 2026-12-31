"""v1.2 回归：模型驱动入口契约、CLI/MCP 异常边界、一键自检。"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from _util import ROOT, make_sandbox
from publisher import db
from publisher.gateway import queue
from publisher.gateway.input_contract import InputContractError, check_content_input
from publisher.gateway.selftest import run_selftest


def load_mcp(root):
    stub = types.ModuleType("fastmcp")
    class _MCP:
        def __init__(self, name): self.name, self.tools = name, {}
        def tool(self, fn): self.tools[fn.__name__] = fn; return fn
        def run(self): pass
    stub.FastMCP = _MCP
    with patch.dict(sys.modules, {"fastmcp": stub}):
        sys.modules.pop("mcp_server", None)
        spec = importlib.util.spec_from_file_location("mcp_server", str(root / "mcp_server.py"))
        m = importlib.util.module_from_spec(spec)
        sys.modules["mcp_server"] = m
        spec.loader.exec_module(m)
        return m


class ContractBase(unittest.TestCase):
    def setUp(self):
        self.cfg, self.conn, self.reg, self.root = make_sandbox()
        self.cfg.limits["quiet_hours"] = None
        self.cfg.bilibili = {"type": "mock", "enabled": True}

    def tearDown(self): self.conn.close()


class TestG01InputContract(ContractBase):
    """G-01 脏数据必须在入口被挡，且不写任何行。"""
    def test_bad_inputs_raise_with_code(self):
        base = dict(title="标题", body_md="正文")
        cases = [
            ({"title": "", "body_md": "正文"}, "BAD_TITLE"),
            ({"title": "  ", "body_md": "正文"}, "BAD_TITLE"),
            ({"title": 123, "body_md": "正文"}, "BAD_TITLE"),
            ({"title": "t", "body_md": None}, "BAD_BODY"),
            ({"title": "t", "body_md": "b", "media": "/tmp/a.mp4"}, "BAD_MEDIA"),
            ({"title": "t", "body_md": "b", "media": [1, 2]}, "BAD_MEDIA"),
            ({"title": "t", "body_md": "b", "tags": "A,B"}, "BAD_TAGS"),
            ({"title": "t", "body_md": "b", "cover": 7}, "BAD_COVER"),
            ({"title": "t", "body_md": "b", "metadata": "不是dict"}, "BAD_METADATA"),
            ({"title": "t", "body_md": "b", "metadata": {1: "x"}}, "BAD_METADATA"),
            ({"title": "t", "body_md": "b", "account_ids": []}, "BAD_ACCOUNT_IDS"),
            ({"title": "t\x00", "body_md": "b"}, "BAD_CONTENT_INPUT"),
        ]
        for kw, expect in cases:
            with self.subTest(expect=expect, kw=str(kw)[:60]):
                with self.assertRaises(InputContractError) as cm:
                    check_content_input(**{**base, **kw} if "title" not in kw else kw)
                self.assertEqual(cm.exception.code, expect)

    def test_no_rows_written_on_reject(self):
        before = self.conn.execute("SELECT count(*) FROM contents").fetchone()[0]
        with self.assertRaises(InputContractError):
            queue.create_content(self.conn, "", "正文")
        after = self.conn.execute("SELECT count(*) FROM contents").fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM audit_log WHERE action='create_content'").fetchone()[0], 0)

    def test_valid_input_accepted(self):
        c = queue.create_content(self.conn, "正常标题", "正文",
                                 media=["/tmp/a.mp4"], tags=["A"],
                                 metadata={"tid": 21})
        self.assertEqual(json.loads(c["metadata"]), {"tid": 21})

    def test_enqueue_checks_publish_input(self):
        r = queue.enqueue(self.conn, self.cfg, "c", ["acct_zhihu_001"], 123)
        self.assertEqual(r["code"], "BAD_TOKEN")
        r2 = queue.enqueue(self.conn, self.cfg, "c", "notalist", "t")
        self.assertEqual(r2["code"], "BAD_ACCOUNT_IDS")
        r3 = queue.enqueue(self.conn, self.cfg, "c", ["acct_zhihu_001"], "t",
                           schedule_at=123)
        self.assertEqual(r3["code"], "BAD_SCHEDULE_AT")


class TestG02CliBoundary(ContractBase):
    """G-02 CLI 永远输出结构化 envelope，不把裸 Traceback 混进 stdout。"""
    def test_content_bad_meta_returns_contract_code(self):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["content", "--title", "t", "--meta", "[1,2]"])
        d = json.loads(buf.getvalue())
        self.assertEqual(rc, 2)
        self.assertEqual(d["code"], "BAD_METADATA")
        self.assertIn("hint", d)

    def test_unexpected_exception_becomes_internal_error(self):
        from publisher.cli import main
        err = io.StringIO()
        with patch.object(queue, "create_content", side_effect=RuntimeError("模拟未知故障")):
            with redirect_stdout(io.StringIO()) as buf, patch.object(sys, "stderr", err):
                rc = main(["content", "--title", "t"])
        d = json.loads(buf.getvalue())
        self.assertEqual(rc, 3)
        self.assertEqual(d["code"], "INTERNAL_ERROR")
        self.assertNotIn("Traceback", buf.getvalue())
        self.assertIn("Traceback", err.getvalue())   # 栈只在 stderr

    def test_broken_accounts_yaml_returns_internal_error(self):
        from publisher.cli import main
        self.cfg.accounts_yaml.write_text("accounts: [\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stdout(io.StringIO()) as buf, patch.object(sys, "stderr", err):
            rc = main(["account"])
        d = json.loads(buf.getvalue())
        self.assertEqual(rc, 3)
        self.assertEqual(d["code"], "INTERNAL_ERROR")
        self.assertNotIn("Traceback", buf.getvalue())

    def test_db_unavailable_returns_structured(self):
        """启动期 db.connect 失败：以前是裸 traceback。"""
        bad = Path(self.root) / "badroot"
        bad.mkdir()
        (bad / "config.yaml").write_text((self.root / "config.yaml").read_text(encoding="utf-8"),
                                         encoding="utf-8")
        (bad / ".data").mkdir()
        (bad / ".data" / "publisher.db").write_bytes(b"not a sqlite db")
        env = dict(os.environ, PUBLISHER_ROOT=str(bad), PUBLISHER_HOME=str(bad / ".data"),
                   PYTHONPATH=f"{ROOT}:{ROOT / 'tests'}")
        r = subprocess.run([sys.executable, "-m", "publisher.cli", "doctor"],
                           cwd=bad, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        d = json.loads(r.stdout)
        self.assertEqual(d["code"], "DB_UNAVAILABLE")
        self.assertNotIn("Traceback", r.stdout)
        self.assertIn("publisher doctor", d["hint"])


class TestG03McpBoundary(ContractBase):
    """G-03 模型侧 11 个工具对脏输入永远结构化返回。"""
    def setUp(self):
        super().setUp()
        import shutil
        shutil.copy(ROOT / "mcp_server.py", self.root / "mcp_server.py")
        (self.root / ".trae").mkdir(exist_ok=True)
        shutil.copy(ROOT / ".trae" / "mcp.json", self.root / ".trae" / "mcp.json")
        self.m = load_mcp(self.root)

    def test_all_tools_return_envelopes_on_bad_input(self):
        m = self.m
        calls = [
            ("list_accounts", lambda: m.list_accounts("不存在平台")),
            ("check_login", lambda: m.check_login("no_account")),
            ("request_login", lambda: m.request_login("no_account")),
            ("preview_draft", lambda: m.preview_draft("no_c", "no_a")),
            ("get_task_status", lambda: m.get_task_status("no_t")),
            ("list_tasks", lambda: m.list_tasks("BOGUS")),
            ("publish", lambda: m.publish("no_c", ["no_a"], "")),
            ("cancel_task", lambda: m.cancel_task("no_t")),
            ("resume_login_recovery", lambda: m.resume_login_recovery("no_a")),
            ("revoke_token", lambda: m.revoke_token("bogus")),
        ]
        self.assertEqual(len(m.mcp.tools), 11)
        for name, fn in calls:
            with self.subTest(tool=name):
                r = fn()
                self.assertIsInstance(r, dict)
                self.assertIn("code", r)
                self.assertIn("ok", r)

    def test_create_draft_bad_inputs_have_precise_codes(self):
        m = self.m
        self.assertEqual(m.create_draft("", "", [])["code"], "BAD_TITLE")
        self.assertEqual(m.create_draft("t", "b", ["acct_zhihu_001"],
                                        metadata="no")["code"], "BAD_METADATA")
        self.assertEqual(m.create_draft("t", "b", ["acct_zhihu_001"],
                                        tags="A,B")["code"], "BAD_TAGS")
        before = self.conn.execute("SELECT count(*) FROM contents").fetchone()[0]
        m.create_draft("", "", [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM contents").fetchone()[0], before)

    def test_safe_tool_catches_unexpected(self):
        r = self.m.safe_tool(lambda: 1 / 0)()
        self.assertEqual(r["code"], "TOOL_ERROR")
        self.assertFalse(r["ok"])

    def test_signature_preserved_for_fastmcp(self):
        import inspect
        sig = inspect.signature(self.m.create_draft)
        self.assertIn("title", sig.parameters)
        self.assertIn("metadata", sig.parameters)

    def test_invalid_config_rejected_at_startup(self):
        p = self.cfg.root / "config.yaml"
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        d["publish"]["mode"] = "auto_publish"
        p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
        err = io.StringIO()
        with patch.object(sys, "stderr", err):
            with self.assertRaises(SystemExit):
                load_mcp(self.root)
        self.assertIn("CONFIG_INVALID", err.getvalue())


class TestG04Selftest(ContractBase):
    """G-04 一键自检：只读、可判定、能发现账本矛盾。"""
    def test_passed_on_clean_project(self):
        r = run_selftest(self.cfg, self.conn, self.reg)
        self.assertTrue(r["passed"], r["errors"])
        self.assertGreaterEqual(r["checks_total"], 15)
        self.assertTrue(any(not c["ok"] for c in r["warnings"]))  # 不伪装全绿

    def test_readonly(self):
        before = self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0]
        run_selftest(self.cfg, self.conn, self.reg)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM audit_log").fetchone()[0], before)
        self.assertFalse((self.cfg.data_dir / "_selftest_probe").exists())

    def test_detects_ledger_mismatch(self):
        conn = self.conn
        conn.execute("INSERT INTO contents (id,title,body_md,content_hash,created_at) "
                     "VALUES ('cs','t','b','hs',?)", (db.now(),))
        conn.execute(
            "INSERT INTO publish_tasks (id,idempotency_key,content_id,account_id,adapter,"
            "status,created_at,updated_at,effect_state) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ts", "ks", "cs", "acct_zhihu_001", "zhihu.article", "FAILED",
             db.now(), db.now(), "PREPARED"))
        db.ensure_effect(conn, "ks", "ts", "zhihu.article", "hs", commit=False)
        conn.commit()
        r = run_selftest(self.cfg, conn, self.reg)
        self.assertFalse(r["passed"])
        self.assertIn("ledger_consistent", [c["check"] for c in r["errors"]])
        self.assertTrue(any("repair" in h for h in r["hints"]))

    def test_cli_selftest_rc_and_uninitialized(self):
        from publisher.cli import main
        with redirect_stdout(io.StringIO()) as buf:
            rc = main(["selftest"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["passed"])

        # 未初始化的空项目：selftest 仍可运行、不抛异常，返回非 0 与明确诊断
        empty = Path(self.root) / "empty"
        empty.mkdir()
        (empty / "config.yaml").write_text((self.root / "config.yaml").read_text(encoding="utf-8"),
                                          encoding="utf-8")
        (empty / "accounts.yaml").write_text((self.root / "accounts.yaml").read_text(encoding="utf-8"),
                                             encoding="utf-8")
        env = dict(os.environ, PUBLISHER_ROOT=str(empty), PUBLISHER_HOME=str(empty / ".data"),
                   PYTHONPATH=f"{ROOT}:{ROOT / 'tests'}")
        r = subprocess.run([sys.executable, "-m", "publisher.cli", "selftest"],
                           cwd=empty, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        d = json.loads(r.stdout)
        self.assertFalse(d["passed"])
        self.assertIn("tables_complete", [c["check"] for c in d["errors"]])
        self.assertNotIn("Traceback", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
