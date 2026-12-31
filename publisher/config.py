"""配置加载：零第三方强依赖（仅 PyYAML），支持 PUBLISHER_ROOT / PUBLISHER_HOME 覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml


def default_root() -> Path:
    return Path(os.environ.get("PUBLISHER_ROOT", Path(__file__).resolve().parent.parent)).resolve()


@dataclass
class Config:
    root: Path
    data_dir: Path
    log_level: str = "INFO"
    gateway: dict = field(default_factory=dict)
    limits: dict = field(default_factory=dict)
    approval: dict = field(default_factory=dict)
    publish: dict = field(default_factory=dict)   # mode: draft | live（写入审批令牌）
    verify: dict = field(default_factory=dict)    # require_local_check / record_ttl_days
    precheck: dict = field(default_factory=dict)  # enabled / risk_window_seconds / risk_max_failures
    health: dict = field(default_factory=dict)
    notify: dict = field(default_factory=dict)
    bilibili: dict = field(default_factory=dict)

    def g(self, group: str, key: str, default=None):
        return (getattr(self, group, None) or {}).get(key, default)

    def sub(self, name: str) -> Path:
        """返回 .data 下的子目录路径（不自动创建）。"""
        return self.data_dir / name

    @property
    def db_path(self) -> Path:
        return self.data_dir / "publisher.db"

    @property
    def accounts_yaml(self) -> Path:
        return self.root / "accounts.yaml"

    @property
    def pause_marker(self) -> Path:
        return self.data_dir / "PAUSED"


def load_config(path: str | Path | None = None) -> Config:
    root = default_root()
    cfg_path = Path(path) if path else root / "config.yaml"
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    if os.environ.get("PUBLISHER_HOME"):
        data_dir = Path(os.environ["PUBLISHER_HOME"]).expanduser().resolve()
    else:
        d = Path(raw.get("data_dir", ".data"))
        data_dir = d.resolve() if d.is_absolute() else (root / d).resolve()

    return Config(
        root=root,
        data_dir=data_dir,
        log_level=raw.get("log_level", "INFO"),
        gateway=raw.get("gateway", {}),
        limits=raw.get("limits", {}),
        approval=raw.get("approval", {}),
        publish=raw.get("publish", {}),
        verify=raw.get("verify", {}),
        precheck=raw.get("precheck", {}),
        health=raw.get("health", {}),
        notify=raw.get("notify", {}),
        bilibili=raw.get("bilibili", {}),
    )


def validate_config(cfg: Config) -> dict:
    """启动时校验全局配置，把「配错就静默卡死/每轮崩溃」变成明确的启动拒绝。

    只校验会影响行为或安全性的键；未知键不报错（允许向后兼容地扩展），
    但对已知枚举与格式做硬校验。
    """
    errors, warnings = [], []

    mode = cfg.g("publish", "mode", "draft")
    if mode not in ("draft", "live"):
        errors.append(f"publish.mode 只能是 draft|live，收到 {mode!r}（live 需人工显式开启）")

    q = cfg.g("limits", "quiet_hours", None)
    if q:
        if not isinstance(q, (list, tuple)) or len(q) != 2:
            errors.append("limits.quiet_hours 须为 [\"HH:MM\", \"HH:MM\"] 或 null")
        else:
            parsed = []
            for x in q:
                try:
                    parsed.append(datetime.strptime(str(x), "%H:%M").time())
                except ValueError:
                    errors.append(f"limits.quiet_hours 时间格式非法: {x!r}（须 HH:MM）")
            if len(parsed) == 2 and parsed[0] == parsed[1]:
                errors.append("limits.quiet_hours 起止时间相同会被解释为全天静默；不启用请设 null")

    positive_int = [
        ("gateway", "tick_seconds"), ("gateway", "lease_seconds"),
        ("gateway", "max_attempts"), ("gateway", "max_parallel_accounts"),
        ("gateway", "running_timeout_seconds"), ("gateway", "screenshot_retention_days"),
        ("limits", "min_interval_seconds"), ("limits", "daily_quota"),
        ("approval", "token_ttl_seconds"), ("health", "login_session_ttl_seconds"),
        ("health", "cooldown_base_seconds"), ("health", "login_cooldown_seconds"),
        ("verify", "record_ttl_days"),
    ]
    for group, key in positive_int:
        v = cfg.g(group, key, None)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            errors.append(f"{group}.{key} 须为正数，收到 {v!r}")
    jitter = cfg.g("limits", "jitter_ratio", None)
    if jitter is not None and (isinstance(jitter, bool) or not isinstance(jitter, (int, float))
                               or not 0 <= jitter < 1):
        errors.append(f"limits.jitter_ratio 须在 [0,1)，收到 {jitter!r}")

    ladder = cfg.g("limits", "rate_limit_backoff", None)
    if ladder is not None:
        if not isinstance(ladder, (list, tuple)) or not ladder:
            errors.append("limits.rate_limit_backoff 须为非空列表，如 [\"30m\",\"2h\",\"24h\"]")
        else:
            for x in ladder:
                s = str(x).strip().lower()
                if not (s[:-1].replace(".", "", 1).isdigit() and s[-1] in "smhd") and not s.replace(".", "", 1).isdigit():
                    errors.append(f"limits.rate_limit_backoff 项无法解析: {x!r}")

    rlc = cfg.g("verify", "require_local_check", True)
    if not isinstance(rlc, bool):
        errors.append(f"verify.require_local_check 须为 bool，收到 {rlc!r}")
    elif not rlc:
        warnings.append("verify.require_local_check=false：仅测试/模拟环境可用，真实平台提交将不检查本机核对记录")

    ch = cfg.g("notify", "channel", "local")
    if ch not in ("local", "webhook"):
        errors.append(f"notify.channel 只能是 local|webhook，收到 {ch!r}")
    elif ch == "webhook" and not cfg.g("notify", "webhook_url"):
        warnings.append("notify.channel=webhook 但未配置 webhook_url，告警只会落本地文件")
    url = cfg.g("notify", "webhook_url")
    if url and not str(url).startswith(("https://", "http://")):
        errors.append("notify.webhook_url 须为 http/https URL")
    for key in ("precheck", "risk_window_seconds"), ("precheck", "risk_max_failures"), \
               ("notify", "dedupe_seconds"), ("notify", "timeout_seconds"):
        v = cfg.g(*key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0):
            errors.append(f"{key[0]}.{key[1]} 须为正数，收到 {v!r}")
    pc = cfg.g("precheck", "enabled", True)
    if not isinstance(pc, bool):
        errors.append(f"precheck.enabled 须为 bool，收到 {pc!r}")
    elif not pc:
        warnings.append("precheck.enabled=false：仅测试/模拟环境可用，入队前不再做只读预检")

    if cfg.g("publish", "mode", "draft") == "live":
        warnings.append("publish.mode=live：审批通过后会真实点「发布」，请确认已完成本机核对")
    if not cfg.g("gateway", "heartbeat_enabled", True):
        warnings.append("gateway.heartbeat_enabled=false：长上传可能触发租约误判")

    return {"ok": not errors, "errors": errors, "warnings": warnings}


def ensure_dirs(cfg: Config) -> list[Path]:
    """M0 init：建立全部运行时目录。"""
    names = ["profiles", "secrets", "locks", "screenshots", "logs", "approvals",
             "backups", "drills", "verification", "adapters", "diagnostics"]
    made = []
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    for n in names:
        p = cfg.sub(n)
        p.mkdir(parents=True, exist_ok=True)
        made.append(p)
    return made
