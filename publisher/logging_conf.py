"""结构化日志 + 脱敏。关键：日志只走 stderr / 文件，绝不占用 stdout（MCP stdio 协议）。"""
from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SENSITIVE_KEY = re.compile(
    r"(?i)(cookie|set-cookie|authorization|refresh_token|access_token|token|password|"
    r"验证码|手机号|phone|sms_code|secret)"
)
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
CODE = re.compile(r"(?i)(验证码|sms_code|verify_code)\D{0,6}(\d{4,8})")


def redact(text: str) -> str:
    text = PHONE.sub("<redacted:phone>", text)
    text = CODE.sub(lambda m: f"{m.group(1)}<redacted:code>", text)
    # 形如 key=value / "key": "value" 中的敏感值
    text = re.sub(
        r"(?i)((?:cookie|set-cookie|authorization|refresh_token|access_token|token|password|secret)\s*[:=]\s*)(\"?)([^\s,;\"']+)(\"?)",
        lambda m: f"{m.group(1)}{m.group(2)}<redacted>{m.group(4)}",
        text,
    )
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # 先按原始参数类型完成格式化，再脱敏；否则把 args 转成 str 会让
            # log.info("x=%d", 1) 这类 %d 占位在 getMessage() 时抛 TypeError。
            if record.args:
                record.msg = record.getMessage()
                record.args = ()
            record.msg = redact(str(record.msg))
        except Exception:
            pass
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(cfg, to_file: bool = True, quiet: bool = False) -> logging.Logger:
    cfg.sub("logs").mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    # 先 close 再移除：root.handlers.clear() 不会关旧 FileHandler，
    # 重复调用（CLI + MCP 启动）会泄漏 .data/logs/publisher.log 的句柄。
    for h in list(root.handlers):
        try:
            h.close()
        except Exception:
            pass
        root.removeHandler(h)
    root.setLevel(getattr(logging, str(cfg.log_level).upper(), logging.INFO))
    fmt = JsonFormatter()
    filt = RedactingFilter()

    if not quiet:
        sh = logging.StreamHandler(sys.stderr)  # stdout 留给 MCP
        sh.setFormatter(fmt)
        sh.addFilter(filt)
        root.addHandler(sh)
    if to_file:
        fh = logging.FileHandler(cfg.sub("logs") / "publisher.log", encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(filt)
        root.addHandler(fh)
    return logging.getLogger("publisher")


def get_logger(name: str = "publisher") -> logging.Logger:
    return logging.getLogger(name)
