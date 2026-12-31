"""异常体系 + 错误分类映射（对应开发方案 §7.3）。"""
from __future__ import annotations

from .models import ErrorCode, RETRYABLE


class PublisherError(Exception):
    code = ErrorCode.UNKNOWN

    def __init__(self, message: str = "", *, account_id: str | None = None, detail: dict | None = None):
        super().__init__(message or self.__class__.__name__)
        self.account_id = account_id
        self.detail = detail or {}


class AuthExpired(PublisherError):
    code = ErrorCode.AUTH_EXPIRED


class SelectorChanged(PublisherError):
    code = ErrorCode.SELECTOR_CHANGED


class RateLimited(PublisherError):
    code = ErrorCode.RATE_LIMIT


class ContentRejected(PublisherError):
    code = ErrorCode.CONTENT_REJECTED


class MediaUploadFailed(PublisherError):
    code = ErrorCode.MEDIA_UPLOAD_FAILED


class NetworkError(PublisherError):
    code = ErrorCode.NETWORK


class SessionBusy(PublisherError):
    code = ErrorCode.PROFILE_BUSY


class BiliApiError(PublisherError):
    """B站接口返回非零 code 但无法归入既有类别时。"""
    code = ErrorCode.UNKNOWN

    def __init__(self, message: str = "", *, api_code: int | None = None, **kw):
        super().__init__(message, **kw)
        self.api_code = api_code
        if api_code is not None:
            self.detail["api_code"] = api_code


RATE_LIMIT_TEXT = ["操作过于频繁", "请稍后再试", "请求过于频繁", "-352", "-412", "-799", "429"]
LOGIN_TEXT = ["signin", "passport", "/login", "请登录", "登录后继续"]
CONTENT_TEXT = ["违规", "敏感", "标题过长", "不能为空", "审核未通过", "内容不符合"]


def classify(exc: BaseException, page_text: str = "") -> ErrorCode:
    """把异常与页面文案归到统一错误码。worker 据此决定退避/降级/终止。"""
    if isinstance(exc, PublisherError):
        return exc.code
    text = (page_text or "") + " " + str(exc)
    if any(k in text for k in RATE_LIMIT_TEXT):
        return ErrorCode.RATE_LIMIT
    if any(k in text for k in LOGIN_TEXT):
        return ErrorCode.AUTH_EXPIRED
    if any(k in text for k in CONTENT_TEXT):
        return ErrorCode.CONTENT_REJECTED
    if any(k in text.lower() for k in ("timeout", "dns", "connection reset", "econn", "网络")):
        return ErrorCode.NETWORK
    return ErrorCode.UNKNOWN


def is_retryable(code: ErrorCode) -> bool:
    return code in RETRYABLE
