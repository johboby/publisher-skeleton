"""数据模型与枚举。与 db.py 的 DDL 字段一一对应。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum


class AccountStatus(str, Enum):
    UNKNOWN = "UNKNOWN"
    OK = "OK"
    NEED_LOGIN = "NEED_LOGIN"
    NEED_PROFILE_RECOVERY = "NEED_PROFILE_RECOVERY"
    PAUSED = "PAUSED"
    BANNED = "BANNED"


class TaskStatus(str, Enum):
    CREATED = "CREATED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    LEASED = "LEASED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    VERIFYING = "VERIFYING"
    RETRY_WAIT = "RETRY_WAIT"
    NEED_LOGIN = "NEED_LOGIN"
    UNKNOWN = "UNKNOWN"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ErrorCode(str, Enum):
    AUTH_EXPIRED = "AUTH_EXPIRED"
    SELECTOR_CHANGED = "SELECTOR_CHANGED"
    RATE_LIMIT = "RATE_LIMIT"
    CONTENT_REJECTED = "CONTENT_REJECTED"
    MEDIA_UPLOAD_FAILED = "MEDIA_UPLOAD_FAILED"
    NETWORK = "NETWORK"
    PROFILE_BUSY = "PROFILE_BUSY"
    POLICY_REJECTED = "POLICY_REJECTED"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    SUBMIT_BOUNDARY_CROSSED = "SUBMIT_BOUNDARY_CROSSED"
    MANUAL_RESOLVED = "MANUAL_RESOLVED"
    CANCEL_REQUESTED_VERIFYING = "CANCEL_REQUESTED_VERIFYING"
    UNKNOWN = "UNKNOWN"


# 可重试的错误类（worker 的退避策略仅对这些生效）
RETRYABLE = {
    ErrorCode.RATE_LIMIT,
    ErrorCode.MEDIA_UPLOAD_FAILED,
    ErrorCode.NETWORK,
    ErrorCode.PROFILE_BUSY,
}


@dataclass
class Account:
    id: str
    platform: str
    display_name: str
    profile_dir: str
    proxy_enc: str | None = None
    timezone: str = "Asia/Shanghai"
    locale: str = "zh-CN"
    enabled: int = 1
    status: str = AccountStatus.UNKNOWN.value
    daily_quota: int = 3
    min_interval: int = 1800
    last_check_at: str | None = None
    last_publish_at: str | None = None
    cooldown_until: str | None = None
    cooldown_reason: str | None = None
    policy: str = "{}"
    risk_score: int = 0
    created_at: str = ""

    def to_row(self) -> dict:
        return asdict(self)


@dataclass
class Content:
    id: str
    title: str
    body_md: str
    content_hash: str
    media_paths: str = "[]"
    tags: str = "[]"
    cover_path: str | None = None
    created_by: str = "cli"
    created_at: str = ""
    nonce: str = ""
    metadata: str = "{}"


@dataclass
class Draft:
    id: str
    content_id: str
    account_id: str
    platform_form: str
    rendered: str | None = None
    remote_draft_id: str | None = None
    status: str = "READY"
    created_at: str = ""


@dataclass
class PublishTask:
    id: str
    idempotency_key: str
    content_id: str
    account_id: str
    adapter: str
    status: str = TaskStatus.QUEUED.value
    confirm_token_hash: str | None = None
    publish_mode: str = "draft"       # 审批绑定的模式；worker 以此为准
    visibility: str | None = None
    scheduled_at: str | None = None
    attempt: int = 0
    next_run_at: str | None = None
    result_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass
class ToolEnvelope:
    """MCP 工具统一返回封套。"""
    ok: bool = True
    code: str = "OK"
    message: str = ""
    data: dict = field(default_factory=dict)
    task_id: str | None = None
    need_login: bool = False
    retryable: bool | None = None
    account_safe: bool | None = None
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)
