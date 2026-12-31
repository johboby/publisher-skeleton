"""落地工具：把「本机首次上线」与「扩平台」变成可执行的检查与脚手架。

三个能力都坚持「默认只读 / 预览，写动作显式」：
  - mcp_config：生成填好绝对路径的 .trae/mcp.json（--apply 才写盘）
  - onboard：一屏上线检查清单 + 每步命令（完全只读）
  - scaffold_adapter：生成新平台适配器骨架（--apply 才写盘，且默认标未核对）
"""
from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

from . import db
from .adapters.registry import PLANNED
from .adapters.spec_util import load_spec, spec_identity
from .adapters.bilibili_video import SELECTOR_FILE as BILI_SPEC
from .adapters.zhihu_article import SELECTOR_FILE as ZHIHU_SPEC
from .config import validate_config

MCP_SERVER_NAME = "local-publisher"


# ---------------------------------------------------------------- MCP 配置

def build_mcp_config(cfg) -> dict:
    """按当前实际路径生成 .trae/mcp.json，并做 IDE 侧的可启动性检查。"""
    root = str(cfg.root.resolve())
    data = str(cfg.data_dir.resolve())
    uv = shutil.which("uv")
    cfg_obj = {
        "mcpServers": {
            MCP_SERVER_NAME: {
                "command": uv or "uv",
                "args": ["--directory", root, "run", "python", "mcp_server.py"],
                "env": {"PUBLISHER_HOME": data, "PUBLISHER_ROOT": root},
            }
        }
    }
    checks = [
        {"check": "uv_in_path", "ok": uv is not None, "level": "WARN",
         "note": uv or "当前 shell 未找到 uv；Trae 进程环境可能不同，"
                 "必要时把 command 换成 uv 的绝对路径"},
        {"check": "command_no_space", "ok": " " not in (uv or "uv"), "level": "REQUIRED",
         "note": "Trae 要求 command 不含空格"},
        {"check": "project_root", "ok": (cfg.root / "mcp_server.py").exists(),
         "level": "REQUIRED", "note": root},
        {"check": "accounts_yaml", "ok": cfg.accounts_yaml.exists(),
         "level": "REQUIRED", "note": str(cfg.accounts_yaml)},
        {"check": "data_dir_absolute", "ok": cfg.data_dir.is_absolute(),
         "level": "REQUIRED", "note": data},
    ]
    # uv 不在当前 PATH 不应阻断生成配置文件：Trae 的环境常与终端不同
    return {"ok": all(c["ok"] for c in checks if c["level"] == "REQUIRED"),
            "warnings": [c["note"] for c in checks if c["level"] == "WARN" and not c["ok"]],
            "config": cfg_obj,
            "checks": checks, "target": str(cfg.root / ".trae" / "mcp.json"),
            "note": "在 Trae 设置里启用「项目级 MCP」后，先问「我有哪些账号」验证只读工具"}


def emit_mcp_config(cfg, *, apply: bool = False) -> dict:
    r = build_mcp_config(cfg)
    p = Path(r["target"])
    r["exists"] = p.exists()
    r["current"] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    r["unchanged"] = r["current"] == r["config"]
    if apply and r["ok"]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r["config"], ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
        r["written"] = str(p)
    else:
        r["written"] = None
    return r


# ---------------------------------------------------------------- 上线清单

def build_onboard(cfg, conn, reg) -> dict:
    """只读：逐项给出「已完成 / 待办 + 该跑什么命令」，不修改任何状态。"""
    steps = []

    def add(key, ok, title, cmd, note="", level="REQUIRED"):
        steps.append({"key": key, "ok": bool(ok), "title": title,
                      "command": cmd, "note": note, "level": level})

    cv = validate_config(cfg)
    add("config", cv["ok"], "config.yaml 合法",
        "publisher doctor", "; ".join(cv["errors"]) or "通过", "REQUIRED")

    # 依赖与二进制
    deps = {m: importlib.util.find_spec(m) is not None
            for m in ("yaml", "cryptography", "playwright", "fastmcp")}
    missing = [k for k, v in deps.items() if not v]
    add("deps", not missing, "Python 依赖齐备",
        "uv sync", f"缺: {', '.join(missing)}" if missing else "; ".join(sorted(deps)))
    cp = chromium_probe()
    add("chromium", cp["ok"], "Playwright chromium / headless shell 二进制",
        "python -m playwright install chromium", cp["note"],
        "REQUIRED" if any(a["platform"] != "bilibili" for a in reg.list()) else "OPTIONAL")
    biliup = shutil.which("biliup")
    add("biliup", bool(biliup), "biliup CLI（B站视频投稿）",
        "安装 biliup 后执行 publisher bili-doctor",
        biliup or "未安装；B站视频投稿不可用",
        "REQUIRED" if any(a["platform"] == "bilibili" for a in reg.list()) else "OPTIONAL")

    # 本机核对：以「人工签发的核对记录」为准，YAML 的 verified 字段只是配置身份，
    # 手改 YAML 不等于核对过（防自己给自己盖章）。
    from .gateway import verification as vf
    checks, pending = [], []
    for key in vf.known_keys(cfg):
        st = vf.status(cfg, key)
        checks.append(st)
        if not st["verified"]:
            pending.append(f"{key}({st['code']})")
    add("selectors", not pending, "选择器 / CLI 参数已在本机核对并签发记录",
        "publisher adapter-test --account <知乎号> ; publisher bili-doctor ; "
        "publisher verify-check --key <key> --confirm",
        "待核对/已失效: " + ", ".join(pending) + "；记录绑定配置哈希与环境指纹"
        if pending else f"{len(checks)} 个平台均已签发有效核对记录")

    # 登录态
    accs = reg.list()
    logged = [a["id"] for a in accs if a["status"] == "OK"]
    add("login", len(logged) > 0, "至少完成一个账号的人工登录",
        "publisher login --account <知乎号> ; publisher bili-login --account <B站号>",
        f"已 OK: {', '.join(logged) or '无'}；共 {len(accs)} 个账号")
    gt = vf.status(cfg, "gate_test")
    add("gate_test", gt["verified"], "多账号 profile 隔离自检（需人工确认）",
        "publisher gate-test --a <号A> --b <号B> ; publisher verify-check --item gate_test --confirm",
        gt["reason"] + "；人工核对 cookie_names 无交叉，B站核对独占 cookie 文件", "RECOMMENDED")

    # 数据目录 / 运行时
    add("filesystem", _doctor_writable(conn), ".data 位于支持 SQLite 的本机文件系统",
        "把 PUBLISHER_HOME 指向本机磁盘目录，勿用 NFS/SMB/virtiofs",
        str(cfg.data_dir))
    add("init", not (db.EXPECTED_TABLES - db.tables(conn)), "账本已初始化",
        "publisher init", f"{len(db.tables(conn))}/{len(db.EXPECTED_TABLES)} 张表")
    wk = vf.status(cfg, "worker")
    add("worker", wk["verified"], "worker 常驻（人工确认）",
        "python -m publisher.cli worker ; publisher verify-check --item worker --confirm",
        wk["reason"] + "；onboard 不检测进程，请另开终端常驻，否则任务保持 QUEUED",
        "RECOMMENDED")

    mc = emit_mcp_config(cfg)  # 只读预览，取 unchanged
    add("mcp_config", mc["unchanged"] and mc["ok"], "Trae MCP 配置已填好绝对路径",
        "publisher mcp-config --apply",
        "当前仍是占位符或路径已变" if not mc["unchanged"] else "已与当前路径一致；在 Trae 启用项目级 MCP")

    required = [s for s in steps if s["level"] == "REQUIRED"]
    return {
        "ok": True, "code": "OK",
        "ready": all(s["ok"] for s in required),
        "required_remaining": [s for s in required if not s["ok"]],
        "recommended": [s for s in steps if s["level"] == "RECOMMENDED"],
        "steps": steps,
        "adapters": sorted(PLANNED),
        "publish_mode": cfg.g("publish", "mode", "draft"),
        "note": "完全只读；平台侧核对与人工登录无法由工具代做，未完成时系统会拒绝危险动作",
    }


def chromium_probe() -> dict:
    """用 Playwright 自己报告的路径探测浏览器二进制，尊重 PLAYWRIGHT_BROWSERS_PATH 与版本。

    launch_persistent_context(headless=True) 在新版 Playwright 使用
    chromium_headless_shell 而非完整 chromium；旧实现只扫 Path.home()/.cache，
    在缓存目录由环境变量指定时会把「已安装」误报成「未安装」。
    """
    info = {"ok": False, "chromium": None, "headless_shell": None,
            "note": "未检测到 Playwright 浏览器二进制"}
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            exe = Path(p.chromium.executable_path)
            info["chromium"] = str(exe)
            shell = Path(str(exe)
                         .replace("chromium-", "chromium_headless_shell-")
                         .replace("chrome-linux/chrome", "chrome-headless-shell-linux64/chrome-headless-shell")
                         .replace("chrome-linux64/chrome", "chrome-headless-shell-linux64/chrome-headless-shell"))
            info["headless_shell"] = str(shell)
            has_chromium, has_shell = exe.exists(), shell.exists()
            info["ok"] = has_chromium or has_shell
            if has_shell:
                info["note"] = f"headless shell 已安装: {shell}"
            elif has_chromium:
                info["note"] = (f"完整 chromium 已安装，但缺 headless shell: {shell}；"
                                "launch_persistent_context(headless=True) 可能失败，建议 playwright install chromium")
            else:
                info["note"] = f"未安装（Playwright 期望: {exe} 或 {shell}）"
    except Exception as e:
        info["note"] = f"Playwright 探测失败: {e}"
    return info


def _doctor_writable(conn) -> bool:
    """与 doctor.db_writable 同语义，但绝不留痕：只做事务内 DDL 并回滚。

    这里刻意不提交（onboard 承诺完全只读），因此 virtiofs 这类「提交时才失败」
    的挂载无法检出；doctor 的真实提交检查仍是权威判定。
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS _onboard_probe (x TEXT)")
        conn.rollback()
        return True
    except Exception:
        try: conn.rollback()
        except Exception: pass
        return False


# ---------------------------------------------------------------- 适配器脚手架

ADAPTER_TMPL = '''"""{platform}.{form} 适配器骨架（由 publisher scaffold-adapter 生成）。

状态：未实现、未核对。方法默认抛 NotImplementedError，注册后不会被误当作可发布。
落地步骤见同批生成的 REGISTER.txt 与 tests 下的契约测试。
"""
from __future__ import annotations

from pathlib import Path

from ..errors import ContentRejected
from .base import Draft, PublishResult
from .spec_util import load_spec, spec_identity

SELECTOR_FILE = Path(__file__).parent / "selectors" / "{platform}.{form}.yaml"


class {cls}:
    key = "{platform}.{form}"
    platform = "{platform}"
    form = "{form}"
    needs_browser = {needs_browser}

    def __init__(self, cfg=None, mode: str = "draft"):
        self.cfg, self.mode = cfg, mode
        self.spec = load_spec(SELECTOR_FILE)
        self.rules = self.spec.get("content_rules", {{}})

    def check_auth(self, ctx=None) -> bool:
        raise NotImplementedError("{key}: 实现登录态判定")

    def prepare(self, content: Draft) -> Draft:
        title = (content.title or "").strip()
        if not title:
            raise ContentRejected("标题不能为空")
        return Draft(title=title, body=content.body, media=list(content.media),
                     tags=list(content.tags), cover=content.cover,
                     extra=dict(content.extra or {{}}))

    def publish(self, ctx, d: Draft, dry_run: bool = True, on_commit=None) -> PublishResult:
        raise NotImplementedError(
            "{key}: 实现提交；真正触发副作用前必须调用 on_commit()，"
            "dry_run=True 不得产生任何对外动作")

    def verify(self, ctx, r: PublishResult) -> bool:
        raise NotImplementedError("{key}: 实现发布后回查")

    def bind_account(self, account_id: str) -> None:
        """无浏览器后端：绑定该账号独占的凭据文件路径。"""
        self._account_id = account_id

    @property
    def spec_identity(self) -> dict:
        return spec_identity(self.spec)
'''

YAML_TMPL = '''# {platform}.{form} 配置骨架（由 scaffold-adapter 生成，尚未在本机核对）。
# 核对真实页面/CLI 后填写 last_verified 并置 verified: true。
schema_version: 1
last_verified: null
verified: false
selector_policy: css_only
platform: {platform}
form: {form}
needs_browser: {needs_browser_yaml}

content_rules:
  title_max_chars: 100
  body_min_chars: 1

# browser 型：填 ready / fields / verify / errors；backend 型：填 cli / api_codes
'''

TEST_TMPL = '''"""{platform}.{form} 契约测试骨架（生成后先在真实平台核对再补断言）。"""
import sys
import unittest
from pathlib import Path

# 生成物位于 <root>/tests，自定位项目根，保证在任意 cwd 下都能跑到新适配器
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from publisher.adapters.{mod} import {cls}
from publisher.adapters.base import Draft
from publisher.adapters.spec_util import load_spec
from publisher.adapters.{mod} import SELECTOR_FILE


class {cls}Contract(unittest.TestCase):
    def setUp(self):
        self.a = {cls}()

    def test_spec_unverified_by_default(self):
        self.assertFalse(load_spec(SELECTOR_FILE).get("verified", False))

    def test_prepare_normalizes_title(self):
        d = self.a.prepare(Draft(title="  标题  ", body="正文"))
        self.assertEqual(d.title, "标题")

    def test_publish_is_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            self.a.publish(None, Draft(title="x", body="y"), dry_run=True)


if __name__ == "__main__":
    unittest.main()
'''

REGISTER_TMPL = '''把 {platform}.{form} 接入网关（全程无需手改任何 .py）：

1. 实现 publisher/adapters/{mod}.py 的 publish() / verify()，补契约测试断言
   （当前生成物明确抛 NotImplementedError，不会误发）

2. publisher adapter-register --key {key} --apply
   （写声明到 .data/adapters/ 下，文件名由 key 生成；重启 CLI / worker / MCP 后自动加载）

3. accounts.yaml 里登记账号（platform: {platform}），再 publisher init

4. publisher adapter-test --account <id> 或 publisher bili-doctor 核对真实页面/CLI

5. 人工核对通过后：publisher verify-check --key {key} --confirm
   （核对记录绑定配置哈希与环境指纹；改动或超过 TTL 自动失效）

6. publisher doctor ; publisher onboard ; publisher selftest 确认后即可发布
'''


def scaffold_adapter(cfg, platform: str, form: str, *, needs_browser: bool = True,
                     apply: bool = False) -> dict:
    """生成新平台适配器骨架。默认只预览；--apply 才写文件，绝不改现有 registry。"""
    key = f"{platform}.{form}"
    mod = f"{platform}_{form}"
    cls = "".join(x.capitalize() for x in (platform, form)) + "Adapter"
    ident = {"platform": platform, "form": form, "key": key, "mod": mod, "cls": cls,
             "needs_browser": repr(needs_browser),
             "needs_browser_yaml": "true" if needs_browser else "false"}
    base = cfg.root
    files = {
        base / "publisher" / "adapters" / f"{mod}.py": ADAPTER_TMPL.format(**ident),
        base / "publisher" / "adapters" / "selectors" / f"{key}.yaml": YAML_TMPL.format(**ident),
        base / "tests" / f"test_{mod}_contract.py": TEST_TMPL.format(**ident),
    }
    # 注册说明只返回文本，不自动改 registry.py（避免破坏现有可运行代码）
    instructions = REGISTER_TMPL.format(**ident)
    collisions = [str(p) for p in files if p.exists()]
    out = {
        "ok": not collisions, "code": "OK" if not collisions else "FILES_EXIST",
        "key": key, "class": cls, "apply": apply,
        "files": {str(p): len(c) for p, c in files.items()},
        "preview": {str(p.relative_to(base)): c for p, c in files.items()},
        "instructions": instructions,
        "collisions": collisions,
        "already_registered": key in PLANNED,
        "note": "生成物标 verified:false 且 publish/verify 抛 NotImplementedError；"
                "注册说明不自动执行，需人工按步骤接入",
    }
    if not apply or collisions:
        return out
    for p, content in files.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    out["written"] = [str(p) for p in files]
    return out
