"""B站投稿后端：把「怎么把视频交出去」与「发布网关」解耦。

默认后端调本机 biliup CLI（参数依据 biliup-rs `biliup upload` Usage / Guide）。
后端只负责产生 SubmitResult，不碰网关的任务状态、不决定重试策略。

替换后端：实现 UploadBackend Protocol → 在 selectors/bilibili.video.yaml 里
切换 backend.type → 在 load_backend() 里登记，即可接入 BilibiliApis / 开放平台。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..errors import AuthExpired, BiliApiError, ContentRejected, MediaUploadFailed, RateLimited
from ..logging_conf import get_logger

log = get_logger("publisher.backend.bilibili")


@dataclass
class UploadSpec:
    """一次投稿的规范化参数（字段名与 biliup / 开放平台对齐）。"""
    title: str
    video_paths: list[str]
    tid: int = 171
    tag: str = ""
    desc: str = ""
    cover: str | None = None
    copyright: int = 1
    source: str | None = None
    dynamic: str | None = None
    line: str | None = None
    limit: int | None = None
    dtime: int | None = None
    extra_fields: dict = field(default_factory=dict)


@dataclass
class SubmitResult:
    resource_id: str | None = None       # BV 号
    url: str | None = None
    state: str = "PENDING"
    raw: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


@runtime_checkable
class UploadBackend(Protocol):
    name: str

    def check_auth(self, cookie_file: Path) -> bool: ...
    def renew(self, cookie_file: Path) -> bool: ...
    def submit(self, cookie_file: Path, spec: UploadSpec, dry_run: bool) -> SubmitResult: ...
    def verify(self, cookie_file: Path, resource_id: str) -> str: ...


def classify_api_code(code: int, spec: dict | None = None):
    """B站数字错误码 → 本网关异常对象（供 worker.classify 统一归类）。"""
    spec = spec or {}
    groups = spec.get("api_codes", {})
    code = int(code)
    if code in groups.get("rate_limit", [-352, -412, -799, -509]):
        return RateLimited(f"B站风控/限流 {code}", detail={"api_code": code})
    if code in groups.get("auth_expired", [-101, -111, -658, -2, -403]):
        return AuthExpired(f"B站登录态/权限 {code}", detail={"api_code": code})
    if code in groups.get("media_failed", [-616, -617]):
        return MediaUploadFailed(f"B站文件错误 {code}", detail={"api_code": code})
    if code in groups.get("content_rejected", [-400, -401, -632, -650, -689, -404]):
        return ContentRejected(f"B站拒稿 {code}", detail={"api_code": code})
    return BiliApiError(f"B站接口返回 {code}", api_code=code)


def known_api_codes(spec: dict | None = None) -> set[int]:
    """YAML 里登记过的错误码集合（含 server_error 等所有分组）。"""
    codes = set()
    for group, vals in (spec or {}).get("api_codes", {}).items():
        if isinstance(vals, list):
            codes.update(int(v) for v in vals if isinstance(v, (int, float)))
    return codes


def extract_api_code(text: str, spec: dict | None = None) -> int | None:
    """从 CLI 输出 / JSON 响应里抓 B站数字错误码。

    宽松的「任意负数」正则会把进度、日志、时间戳里的负数误判成接口错误码，
    造成成功投稿被判失败。因此裸负数只有在属于 YAML 已登记错误码时才采纳；
    带 `"code":` 的 JSON 上下文仍然照单全收（那是明确的接口返回）。
    """
    m = re.search(r'"code"\s*:\s*(-?\d+)', text or "")
    if m:
        return int(m.group(1))
    m = re.search(r'(?<![\w.])(-\d{2,5})(?!\d)', text or "")
    if not m:
        return None
    code = int(m.group(1))
    known = known_api_codes(spec)
    if known and code not in known:
        return None
    return code


def extract_bv(text: str, pattern: str = r"BV[0-9A-Za-z]{10}") -> str | None:
    m = re.search(pattern, text or "")
    return m.group(0) if m else None


class BiliupCliBackend:
    """调本机 biliup CLI。dry_run=True 只返回命令，不执行任何子进程。"""
    name = "biliup"

    def __init__(self, cfg, spec: dict):
        self.cfg = cfg
        self.yaml = spec
        b = spec.get("backend", {})
        self.binary = b.get("binary", "biliup")
        self.cookie_dir = (cfg.root / b.get("cookie_dir", ".data/biliup")).resolve()
        self.cookie_dir.mkdir(parents=True, exist_ok=True)
        self.login_args = b.get("login_args", []) or []
        self.renew_args = b.get("renew_args", []) or []

    def cookie_path(self, account_id: str) -> Path:
        return self.cookie_dir / f"{account_id}.json"

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def probe_capabilities(self) -> dict:
        """按 `biliup upload --help` 指纹探测能力，缓存到 .data。

        社区反馈不同发行版对 --extra-fields 解析不一致；未知版本默认只允许
        已验证的基础参数，绝不在「仅自己可见」不可确认时降级为公开投稿。
        """
        cache = self.cfg.data_dir / "biliup_capabilities.json" if self.cfg else None
        binary_path = shutil.which(self.binary) or ""
        try:
            st = Path(binary_path).stat()
            fingerprint = f"{binary_path}|{int(st.st_mtime)}|{st.st_size}"
        except OSError:
            fingerprint = binary_path
        if cache and cache.exists():
            try:
                obj = json.loads(cache.read_text(encoding="utf-8"))
                # 按二进制指纹缓存：biliup 升级后必须重新探测，不能只看路径
                if obj.get("fingerprint") == fingerprint:
                    return obj
            except Exception:
                pass
        cap = {"binary_path": binary_path, "fingerprint": fingerprint, "probed": False,
               "supports_only_self": None, "version": None, "help_tail": "",
               "supported_options": [], "unsupported_options": []}
        if self.available():
            try:
                p = subprocess.run([self.binary, "upload", "--help"],
                                   capture_output=True, text=True, timeout=30)
                h = (p.stdout or "") + (p.stderr or "")
                cap.update(probed=p.returncode == 0,
                           supports_only_self="--extra-fields" in h,
                           help_tail=h[-400:])
                # 核对 YAML 里写的每个 CLI 参数是否真的被该版本支持（防「参数幻觉」上线）
                opts = [v for v in self.yaml.get("cli", {}).get("options", {}).values()] + [
                    self.yaml.get("cli", {}).get("extra_fields_option")]
                cap["supported_options"] = [o for o in dict.fromkeys(opts) if o and o in h]
                cap["unsupported_options"] = [o for o in dict.fromkeys(opts) if o and o not in h]
                m = re.search(r"(?:biliup|version)\s+([0-9][0-9A-Za-z.\-]*)", h)
                cap["version"] = m.group(1) if m else None
            except Exception as e:
                cap["error"] = str(e)[:200]
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(cap, ensure_ascii=False, indent=2), encoding="utf-8")
        return cap

    def require_capabilities(self, s: UploadSpec) -> dict:
        """执行前门禁：only_self 不可确认时直接失败，不静默改成公开。"""
        cap = self.probe_capabilities()
        # 只检查本次命令真正会用到的参数，避免把可选参数缺失当成硬错误
        used = [self.yaml["cli"]["options"][k] for k in ("title", "tid", "tag", "desc", "copyright")
                if k in self.yaml["cli"].get("options", {})]
        bad = [o for o in used if o in (cap.get("unsupported_options") or [])]
        if cap.get("probed") and bad:
            raise ContentRejected(
                f"当前 biliup 版本不支持 YAML 配置的参数 {bad}；请核对 biliup upload --help 并更新 bilibili.video.yaml",
                detail={"capabilities": cap, "unsupported": bad})
        wants_only_self = bool((s.extra_fields or {}).get("is_only_self"))
        opt = self.yaml["cli"].get("extra_fields_option")
        supported = bool(opt) and cap.get("supports_only_self") is True
        if wants_only_self and not supported:
            raise ContentRejected(
                "biliup 版本未确认支持 --extra-fields/仅自己可见；禁止降级为公开投稿",
                detail={"capabilities": cap,
                        "hint": "升级 biliup，或人工在客户端完成一次仅自己可见投稿后再试"})
        return cap

    def build_command(self, cookie_file: Path, s: UploadSpec) -> list[str]:
        cli = self.yaml["cli"]
        cmd = [self.binary]
        for item in cli.get("global_options", []):
            cmd.append(item.replace("{cookie_file}", str(cookie_file)))
        cmd.append(cli["command"])
        opts = cli["options"]
        mapping = {
            "title": s.title, "tid": s.tid, "tag": s.tag, "desc": s.desc,
            "cover": s.cover, "copyright": s.copyright, "source": s.source,
            "dynamic": s.dynamic, "line": s.line, "limit": s.limit, "dtime": s.dtime,
        }
        for key, val in mapping.items():
            if val is None or val == "" or key not in opts:
                continue
            cmd += [opts[key], str(val)]
        extra = dict(s.extra_fields or {})
        opt = cli.get("extra_fields_option")
        if opt and extra:
            cmd += [opt, json.dumps(extra, ensure_ascii=False, separators=(",", ":"))]
        cmd += list(s.video_paths)
        return cmd

    def _run(self, args: list[str], timeout: int = 7200) -> str:
        if not self.available():
            raise MediaUploadFailed(
                f"未找到 {self.binary}：安装 biliup 后重试",
                detail={"hint": "npm i -g @biliup/cli 或下载 biliupR release"},
            )
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + "\n" + (p.stderr or "")
        if p.returncode != 0:
            code = extract_api_code(out, self.yaml)
            if code is not None and code != 0:
                raise classify_api_code(code, self.yaml)
            raise BiliApiError(f"biliup 退出码 {p.returncode}: {out[-500:]}")
        code = extract_api_code(out, self.yaml)
        if code is not None and code != 0:
            raise classify_api_code(code, self.yaml)
        return out

    def login(self, cookie_file: Path, timeout: int = 600) -> bool:
        """交互式登录：人在终端完成扫码/短信/密码，凭据由 biliup 自己写入 cookie 文件。
        本网关不读取、不复制、不保存 Cookie 内容，只登记文件路径。"""
        if not self.available():
            raise MediaUploadFailed(f"未找到 {self.binary}", detail={"hint": "npm i -g @biliup/cli"})
        args = [self.binary, "-u", str(cookie_file), "login", *self.login_args]
        p = subprocess.run(args, timeout=timeout)
        return p.returncode == 0 and cookie_file.exists()

    def check_auth(self, cookie_file: Path) -> bool:
        if not cookie_file.exists():
            raise AuthExpired(f"缺少 biliup 登录文件: {cookie_file}",
                              detail={"hint": "publisher bili-login --account <id>"})
        return True

    def renew(self, cookie_file: Path) -> bool:
        """refresh_token 续期交给 biliup renew，避免自己实现签名/刷新链路。"""
        # _run 已校验退出码与接口 code；再用 "error" in stdout 做判断会把
        # "0 errors" 之类的正常日志误判为失败。
        self._run([self.binary, "-u", str(cookie_file), "renew", *self.renew_args], timeout=120)
        return True

    def submit(self, cookie_file: Path, s: UploadSpec, dry_run: bool = True) -> SubmitResult:
        self.check_auth(cookie_file)
        cmd = self.build_command(cookie_file, s)
        if dry_run:
            return SubmitResult(state="DRY_RUN", raw={"command": cmd, "executed": False,
                                                      "capabilities_unchecked": True})
        cap = self.require_capabilities(s)
        out = self._run(cmd)
        bv = extract_bv(out, self.yaml.get("verify", {}).get("bv_pattern", r"BV[0-9A-Za-z]{10}"))
        url = None
        if bv:
            tpl = self.yaml.get("verify", {}).get("url_template", "https://www.bilibili.com/video/{resource_id}")
            url = tpl.format(resource_id=bv)
        return SubmitResult(resource_id=bv, url=url,
                            state="ONLY_SELF" if (s.extra_fields or {}).get("is_only_self") else "PENDING",
                            raw={"command": cmd, "executed": True, "stdout_tail": out[-1000:],
                                 "capabilities": cap})

    def verify(self, cookie_file: Path, resource_id: str) -> str:
        """回查稿件状态：优先 biliup show；不可用则报 UNKNOWN 让人工 reconcile。"""
        if not resource_id:
            return "UNKNOWN"
        if not self.available():
            return "UNKNOWN"
        try:
            out = self._run([self.binary, "-u", str(cookie_file), "show", resource_id], timeout=60)
            code = extract_api_code(out, self.yaml)
            if code is not None and code != 0:
                raise classify_api_code(code, self.yaml)
            return "OPEN" if resource_id in out else "PENDING"
        except Exception as e:
            log.warning("verify inconclusive for %s: %s", resource_id, e)
            return "UNKNOWN"


class MockBackend:
    """契约测试 / 无环境 CI：不执行外部命令。"""
    name = "mock"

    def __init__(self, cfg=None, spec=None, *, api_code: int | None = None, bv: str = "BV1xx411c7mD"):
        self.cfg, self.yaml = cfg, spec or {}
        self.api_code, self.bv, self.calls = api_code, bv, []

    def cookie_path(self, account_id): return Path(f"/mock/{account_id}.json")
    def available(self): return True
    def login(self, cookie_file, timeout=600): self.calls.append(("login", cookie_file)); return True
    def check_auth(self, cookie_file): return True
    def renew(self, cookie_file): return True
    def submit(self, cookie_file, s, dry_run=True):
        self.calls.append(("submit", dry_run, s))
        if self.api_code is not None:
            raise classify_api_code(self.api_code, self.yaml)
        if dry_run:
            return SubmitResult(state="DRY_RUN", raw={"command": ["mock"], "executed": False})
        return SubmitResult(resource_id=self.bv, url=f"https://www.bilibili.com/video/{self.bv}",
                            state="PENDING", raw={"mock": True})
    def verify(self, cookie_file, resource_id): return "OPEN" if resource_id else "UNKNOWN"


def load_backend(cfg, original: dict):
    """后端工厂 + config.yaml 的 bilibili 段覆盖。新增后端时在此登记。"""
    import copy
    spec = copy.deepcopy(original)
    ov = {k: v for k, v in (getattr(cfg, "bilibili", {}) or {}).items()
          if v is not None and k != "enabled"}
    b = spec.setdefault("backend", {})
    for k in ("type", "binary", "cookie_dir", "login_args", "renew_args"):
        if k in ov:
            b[k] = ov[k]
    rules = spec.setdefault("content_rules", {})
    if "tid" in ov:
        rules["tid_default"] = ov["tid"]
    if "copyright" in ov:
        rules["copyright_default"] = ov["copyright"]
    cli = spec.setdefault("cli", {})
    if "is_only_self" in ov and not ov["is_only_self"]:
        cli.setdefault("default_extra_fields", {}).pop("is_only_self", None)
    for k in ("line", "limit"):
        if k in ov:
            cli.setdefault("defaults", {})[k] = ov[k]

    t = b.get("type", "biliup")
    if t == "biliup":
        return BiliupCliBackend(cfg, spec)
    if t == "mock":
        return MockBackend(cfg, spec)
    raise ValueError(f"未知投稿后端: {t}（可选 biliup / mock）")
