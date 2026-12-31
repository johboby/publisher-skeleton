"""测试通用夹具：把项目配置复制到临时目录，完全隔离运行时数据。"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 测试必须在受控配置下跑：用户把项目里的 publish.mode 改成 live、或调过租约/限流后，
# 若夹具照抄用户 config.yaml，几百个契约测试会集体误报失败。这里把影响行为断言的
# 字段固定成默认值；产品代码对其它合法配置的适应性由专门的热更/契约用例覆盖。
def controlled_accounts_raw():
    """读取项目 accounts.yaml 但只保留内建平台账号，供夹具/子进程测试隔离用户扩展。"""
    import yaml
    raw = yaml.safe_load((ROOT / "accounts.yaml").read_text(encoding="utf-8")) or {}
    raw["accounts"] = [a for a in (raw.get("accounts") or [])
                       if a.get("platform") in ("zhihu", "bilibili")]
    return raw


TEST_CONFIG_OVERRIDES = {
    "publish": {"mode": "draft"},
    "gateway": {"tick_seconds": 2, "max_parallel_accounts": 2, "lease_seconds": 1800,
                "heartbeat_enabled": True, "running_timeout_seconds": 600,
                "max_attempts": 3, "screenshot_retention_days": 7},
    "limits": {"min_interval_seconds": 1800, "jitter_ratio": 0.3, "daily_quota": 3,
               "quiet_hours": ["02:00", "07:00"],
               "rate_limit_backoff": ["30m", "2h", "24h"]},
    "approval": {"token_ttl_seconds": 600},
    # 测试用 mock 后端与桩适配器，关闭真实平台核对/预检门禁；生产 config.yaml 默认开启，
    # 由 selftest 的 verification_gate / precheck_gate 与 validate_config 明确告警。
    # 专门的预检回归测试会显式打开 enabled=True 验证全部规则（见 tests/test_precheck_notify.py）。
    "verify": {"require_local_check": False, "record_ttl_days": 30},
    "precheck": {"enabled": False, "risk_window_seconds": 3600, "risk_max_failures": 5},
    "bilibili": {"enabled": True, "type": "mock"},
}


def make_sandbox():
    tmp = tempfile.mkdtemp(prefix="publisher-test-")
    root = Path(tmp)
    import yaml
    # 只带内建平台账号：使用者按上线闭环在 accounts.yaml 里登记了新平台账号后，
    # 夹具若照抄会因沙盒未加载该插件声明而在 sync_from_yaml 阶段集体报错。
    (root / "accounts.yaml").write_text(
        yaml.safe_dump(controlled_accounts_raw(), allow_unicode=True), encoding="utf-8")
    cfg_raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    for group, fields in TEST_CONFIG_OVERRIDES.items():
        cfg_raw.setdefault(group, {}).update(fields)
    (root / "config.yaml").write_text(
        yaml.safe_dump(cfg_raw, allow_unicode=True), encoding="utf-8")
    import os
    os.environ["PUBLISHER_ROOT"] = str(root)
    os.environ["PUBLISHER_HOME"] = str(root / ".data")
    from publisher.config import ensure_dirs, load_config
    from publisher import db
    from publisher.account import Registry

    cfg = load_config()
    ensure_dirs(cfg)
    conn = db.connect(cfg)
    db.init_db(conn)
    reg = Registry(cfg, conn)
    reg.sync_from_yaml()
    return cfg, conn, reg, root
