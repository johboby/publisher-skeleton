"""声明式适配器插件：扩平台不再手改 registry.py / queue.py。

声明文件位于 .data/adapters/<key 中点换双下划线>.yaml，由
`publisher adapter-register --apply` 生成，进程启动时由 configure() 加载：

    key: weibo.dynamic
    platform: weibo
    form: dynamic
    module: weibo_dynamic
    class: WeiboDynamicAdapter
    needs_browser: true
    note: 本机扩展

安全边界：module / class 只允许标识符，且模块路径固定为
publisher.adapters.<module>（本机项目内文件），不接受任意路径或 import 字符串。
"""
from __future__ import annotations

import importlib
import re
import sys

import yaml

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KEY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


class PluginError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def declaration_path(cfg, key: str) -> object:
    from pathlib import Path
    if not KEY_RE.match(key or ""):
        raise PluginError("BAD_PLUGIN_KEY", f"插件 key 非法: {key!r}")
    return cfg.sub("adapters") / f"{key.replace('.', '__')}.yaml"


def parse_declaration(cfg, path) -> dict:
    """严格校验单份声明，返回规范化的 dict；任何异常抛 PluginError。"""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        raise PluginError("BAD_PLUGIN_YAML", f"无法读取 {path.name}: {e}") from e
    if not isinstance(raw, dict):
        raise PluginError("BAD_PLUGIN_YAML", f"{path.name} 顶层须为映射")
    key = raw.get("key")
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise PluginError("BAD_PLUGIN_KEY", f"{path.name} key 非法: {key!r}")
    expected = path.stem.replace("__", ".")
    if key != expected:
        raise PluginError("PLUGIN_FILENAME_MISMATCH",
                          f"{path.name} 声明 key={key!r}，文件名应为 {expected!r}")
    platform, form = key.split(".", 1)
    for field in ("platform", "form"):
        if raw.get(field) != (platform if field == "platform" else form):
            raise PluginError("BAD_PLUGIN_KEY",
                              f"{path.name} {field}={raw.get(field)!r} 与 key 不一致")
    for field in ("module", "class"):
        v = raw.get(field)
        if not isinstance(v, str) or not IDENT.match(v):
            raise PluginError("BAD_PLUGIN_IDENT",
                              f"{path.name} {field} 须为标识符，收到 {v!r}")
    if "needs_browser" in raw and not isinstance(raw["needs_browser"], bool):
        raise PluginError("BAD_PLUGIN_FIELD", f"{path.name} needs_browser 须为 bool")
    return {"key": key, "platform": platform, "form": form,
            "module": raw["module"], "class": raw["class"],
            "needs_browser": bool(raw.get("needs_browser", True)),
            "note": str(raw.get("note") or "")[:200], "file": str(path)}


def load_declarations(cfg) -> tuple[list[dict], list[dict]]:
    """返回 (合法声明, 结构化错误)。不全崩：坏声明单独报告，其它仍可加载。"""
    d = cfg.sub("adapters")
    if not d.is_dir():
        return [], []
    out, errs = [], []
    for p in sorted(d.glob("*.yaml")):
        try:
            out.append(parse_declaration(cfg, p))
        except PluginError as e:
            errs.append({"file": str(p), "code": e.code, "message": e.message})
    keys = [x["key"] for x in out]
    for k in set(keys):
        if keys.count(k) > 1:
            errs.append({"file": "<declarations>", "code": "DUPLICATE_PLUGIN_KEY",
                         "message": f"重复插件 key: {k}"})
    return out, errs


def instantiate(cfg, decl: dict, mode: str = "draft"):
    """固定命名空间内 import 并实例化；类契约不符直接拒绝。"""
    import importlib.util
    from pathlib import Path
    mod_name = f"publisher.adapters.{decl['module']}"
    try:
        mod = importlib.import_module(mod_name)
    except ImportError:
        # 回退：脚手架生成物位于本机项目根但不在已导入的包路径上时，从限定路径加载。
        # 路径固定为 <cfg.root>/publisher/adapters/<module>.py，不接受声明里的任意路径。
        p = cfg.root / "publisher" / "adapters" / f"{decl['module']}.py"
        if not p.is_file():
            raise PluginError("PLUGIN_IMPORT_FAILED",
                              f"{mod_name} 不在包内，且找不到 {p}")
        try:
            spec = importlib.util.spec_from_file_location(mod_name, p)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            try:
                spec.loader.exec_module(mod)
            finally:
                sys.modules.pop(mod_name, None)
        except Exception as e:
            raise PluginError("PLUGIN_IMPORT_FAILED", f"{p} 加载失败: {e}") from e
    except Exception as e:
        raise PluginError("PLUGIN_IMPORT_FAILED", f"{mod_name} 导入失败: {e}") from e
    cls = getattr(mod, decl["class"], None)
    if cls is None:
        raise PluginError("PLUGIN_CLASS_MISSING", f"{mod_name} 中无 {decl['class']}")
    try:
        obj = cls(cfg=cfg, mode=mode)
    except Exception as e:
        raise PluginError("PLUGIN_INIT_FAILED", f"{decl['class']} 构造失败: {e}") from e
    for attr, expect in (("key", decl["key"]), ("platform", decl["platform"]),
                         ("form", decl["form"])):
        if getattr(obj, attr, None) != expect:
            raise PluginError("PLUGIN_CLASS_MISMATCH",
                              f"{decl['class']}.{attr}={getattr(obj, attr, None)!r}，期望 {expect!r}")
    return obj


def prepare_declaration(cfg, key: str) -> dict:
    """校验本机是否已有可注册的适配器，返回将写入的声明内容（不落盘）。"""
    if not KEY_RE.match(key or ""):
        raise PluginError("BAD_PLUGIN_KEY", f"key 须为 <platform>.<form>，收到 {key!r}")
    platform, form = key.split(".", 1)
    module = f"{platform}_{form}"
    cls = "".join(x.capitalize() for x in (platform, form)) + "Adapter"
    py = cfg.root / "publisher" / "adapters" / f"{module}.py"
    yml = cfg.root / "publisher" / "adapters" / "selectors" / f"{key}.yaml"
    if not py.is_file():
        raise PluginError("PLUGIN_MODULE_MISSING",
                          f"找不到 {py}；先 publisher scaffold-adapter --platform {platform} --form {form} --apply")
    if not yml.is_file():
        raise PluginError("PLUGIN_SPEC_MISSING", f"找不到平台配置 {yml}")
    # 只读静态检查，不 import（避免注册命令产生副作用）
    import ast
    try:
        tree = ast.parse(py.read_text(encoding="utf-8"))
    except Exception as e:
        raise PluginError("PLUGIN_MODULE_INVALID", f"{py.name} 语法错误: {e}") from e
    if cls not in [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        raise PluginError("PLUGIN_CLASS_MISSING", f"{py.name} 中没有 class {cls}")
    spec = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
    needs_browser = bool(spec.get("needs_browser", True))
    return {"key": key, "platform": platform, "form": form, "module": module,
            "class": cls, "needs_browser": needs_browser,
            "note": "本机声明式扩展（scaffold 生成，待本机核对）"}


def register_adapter(cfg, key: str, *, apply: bool = False,
                     unregister: bool = False) -> dict:
    path = declaration_path(cfg, key)
    if unregister:
        if not path.is_file():
            return {"ok": False, "code": "NO_DECLARATION", "message": str(path)}
        if not apply:
            return {"ok": True, "code": "OK", "dry_run": True,
                    "action": "unregister", "path": str(path),
                    "note": "加 --apply 才会删除声明；已运行进程仍持有旧注册表，需重启"}
        path.unlink()
        return {"ok": True, "code": "OK", "action": "unregistered", "path": str(path),
                "note": "重启 CLI / worker / MCP 后不再加载该适配器；已入队任务不受影响"}
    try:
        decl = prepare_declaration(cfg, key)
    except PluginError as e:
        return {"ok": False, "code": e.code, "message": e.message}
    content = yaml.safe_dump(decl, allow_unicode=True, sort_keys=False)
    if path.is_file():
        return {"ok": False, "code": "DECLARATION_EXISTS", "message": str(path),
                "hint": "publisher adapter-register --unregister --apply 后可重新注册"}
    out = {"ok": True, "code": "OK", "apply": apply, "key": key, "path": str(path),
           "declaration": decl,
           "next": "publisher doctor ; publisher verify-status ; 在 accounts.yaml 登记账号",
           "note": "声明加载发生在进程启动时；重启 CLI / worker / MCP 后生效，不需改任何 .py"}
    if not apply:
        out["dry_run"] = True
        out["content"] = content
        return out
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    out["dry_run"] = False
    return out


def refresh_planned(cfg, mode: str = "draft") -> dict:
    """把声明合并进 PLANNED 并注册实例，返回结构化报告。"""
    # publisher.adapters 包把 `registry` 导出成 AdapterRegistry 实例，
    # `from . import registry as m` 会拿到实例而非模块；必须显式取 sys.modules 里的模块。
    regmod = importlib.import_module("publisher.adapters.registry")
    decls, errs = load_declarations(cfg)
    registry = regmod.registry
    added, skipped = [], []
    builtin = {"zhihu.article", "bilibili.video"}
    for d in decls:
        if d["key"] in builtin:
            errs.append({"file": d["file"], "code": "PLUGIN_RESERVED_KEY",
                         "message": f"{d['key']} 是内建适配器，不能用声明覆盖"})
            continue
        try:
            obj = instantiate(cfg, d, mode)
        except PluginError as e:
            errs.append({"file": d["file"], "code": e.code, "message": e.message})
            continue
        if registry.get(d["platform"], d["form"]) is None:
            try:
                registry.register(obj)
            except Exception as e:
                errs.append({"file": d["file"], "code": "PLUGIN_REGISTER_FAILED",
                             "message": str(e)[:200]})
                continue
        regmod.PLANNED[d["key"]] = (d["platform"], d["form"],
                                   d["note"] or f"声明式插件（{d['module']}.{d['class']}）")
        added.append(d["key"])
    if errs:
        print(f"[adapter plugins] {len(errs)} 份声明有问题: "
              + "; ".join(f"{e['code']}:{e['message'][:100]}" for e in errs),
              file=sys.stderr)
    return {"ok": not errs, "declared": len(decls), "added": added,
            "skipped": skipped, "errors": errs, "keys": sorted(regmod.PLANNED)}
