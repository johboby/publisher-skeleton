"""模型驱动入口的数据契约校验。

MCP 工具由大模型调用，参数类型不可信；CLI 也可能传入非法 --meta / --media。
把「脏数据写进账本、到 worker 才炸」提前成「入口明确拒绝」，且拒绝时不写任何行。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class InputContractError(Exception):
    """入口参数不满足契约；携带可直接返回给调用方的结构化错误码。"""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_str_list(v, *, allow_none=True) -> bool:
    if v is None:
        return allow_none
    return isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v)


def check_content_input(*, title, body_md, media=None, tags=None,
                        cover=None, metadata=None, account_ids=None) -> None:
    """不满足契约即抛 InputContractError；否则无副作用返回。

    只做「类型与明显非法」的校验，平台业务规则（标题长度、分区 tid 等）仍由
    适配器 / YAML content_rules 负责，避免两处规则漂移。
    """
    if not isinstance(title, str) or not title.strip():
        raise InputContractError("BAD_TITLE", "title 必须是非空字符串")
    if len(title.strip()) > 500:
        raise InputContractError("BAD_TITLE", "title 超过 500 字符，明显异常")
    if not isinstance(body_md, str):
        raise InputContractError("BAD_BODY", "body_md 必须是字符串（可为空串）")
    if "\x00" in title or "\x00" in body_md:
        raise InputContractError("BAD_CONTENT_INPUT", "标题/正文含 NUL 控制字符")

    if not _is_str_list(media):
        raise InputContractError("BAD_MEDIA", "media 必须是字符串列表（本地文件路径）")
    if not _is_str_list(tags):
        raise InputContractError("BAD_TAGS", "tags 必须是字符串列表")
    if cover is not None and not isinstance(cover, str):
        raise InputContractError("BAD_COVER", "cover 必须是字符串路径或 null")

    if metadata is not None:
        if not isinstance(metadata, dict) or not all(isinstance(k, str) for k in metadata):
            raise InputContractError("BAD_METADATA", "metadata 必须是 JSON 对象（键为字符串）")
        try:
            json.dumps(metadata, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            raise InputContractError("BAD_METADATA", f"metadata 不可 JSON 序列化: {e}") from e

    if account_ids is not None:
        if not _is_str_list(account_ids, allow_none=False) or not account_ids:
            raise InputContractError("BAD_ACCOUNT_IDS", "account_ids 必须是非空字符串列表")
        if any(not x.strip() for x in account_ids):
            raise InputContractError("BAD_ACCOUNT_IDS", "account_ids 含空字符串")


def check_publish_input(content_id, account_ids, confirm_token, schedule_at=None) -> None:
    if not isinstance(content_id, str) or not content_id.strip():
        raise InputContractError("BAD_CONTENT_ID", "content_id 必须是非空字符串")
    if not _is_str_list(account_ids, allow_none=False) or not account_ids:
        raise InputContractError("BAD_ACCOUNT_IDS", "account_ids 必须是非空字符串列表")
    if not isinstance(confirm_token, str):
        raise InputContractError("BAD_TOKEN", "confirm_token 必须是字符串（空串会被明确拒绝）")
    if schedule_at is not None and not isinstance(schedule_at, str):
        raise InputContractError("BAD_SCHEDULE_AT", "schedule_at 必须是 ISO 8601 字符串或 null")


def check_accounts_yaml(raw, *, known_platforms=None) -> list[dict]:
    """全量校验 accounts.yaml；**先整份校验通过再写库**，避免部分写入。

    返回原始 items（调用方仍按原逻辑构造 Account）。任何一项不合规立即抛
    InputContractError，带精确码与账号定位，绝不出现「前两条已同步、第三条炸了」。
    """
    if not isinstance(raw, dict):
        raise InputContractError("BAD_ACCOUNTS_YAML", "accounts.yaml 顶层必须是映射")
    items = raw.get("accounts")
    if not isinstance(items, list):
        raise InputContractError("BAD_ACCOUNTS_YAML", "accounts 必须是列表")
    if not items:
        raise InputContractError("BAD_ACCOUNTS_YAML", "accounts 不能为空")
    if known_platforms is None:
        try:
            from ..adapters.registry import PLANNED
            known_platforms = {p for p, _, _ in PLANNED.values()}
        except Exception:
            known_platforms = {"zhihu", "bilibili"}
    known_platforms = set(known_platforms)

    seen = set()
    for i, it in enumerate(items):
        where = f"accounts[{i}]"
        if not isinstance(it, dict):
            raise InputContractError("BAD_ACCOUNT_ITEM", f"{where} 必须是映射")
        aid = it.get("id")
        if not isinstance(aid, str) or not _ID_RE.match(aid):
            raise InputContractError("BAD_ACCOUNT_ID",
                                     f"{where}.id 须为 1-64 位 [A-Za-z0-9_.-]，收到 {aid!r}")
        if aid in seen:
            raise InputContractError("DUPLICATE_ACCOUNT_ID", f"{where}.id 重复: {aid}")
        seen.add(aid)
        plat = it.get("platform")
        if not isinstance(plat, str) or plat not in known_platforms:
            raise InputContractError("BAD_ACCOUNT_PLATFORM",
                                     f"{where}({aid}).platform 非法: {plat!r}；"
                                     f"已登记平台: {', '.join(sorted(known_platforms))}")
        for key in ("display_name", "timezone", "locale", "profile_dir"):
            if key in it and not isinstance(it[key], str):
                raise InputContractError("BAD_ACCOUNT_FIELD",
                                         f"{where}({aid}).{key} 必须是字符串")
        tz = it.get("timezone", "Asia/Shanghai")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as e:
            raise InputContractError("BAD_ACCOUNT_TIMEZONE",
                                     f"{where}({aid}).timezone 无法识别: {tz!r}（需 IANA 名称，如 Asia/Shanghai）") from e
        if "enabled" in it and not isinstance(it["enabled"], (bool, int)):
            raise InputContractError("BAD_ACCOUNT_FIELD",
                                     f"{where}({aid}).enabled 须为 bool")
        for key in ("daily_quota", "min_interval"):
            if key in it:
                v = it[key]
                if isinstance(v, bool) or not isinstance(v, int) or v < (1 if key == "daily_quota" else 0):
                    raise InputContractError("BAD_ACCOUNT_LIMIT",
                                             f"{where}({aid}).{key} 须为正整数，收到 {v!r}")
        pol = it.get("policy")
        if pol is not None:
            if not isinstance(pol, dict):
                raise InputContractError("BAD_ACCOUNT_POLICY",
                                         f"{where}({aid}).policy 必须是映射")
            try:
                from .policy import normalize
                normalize(pol)
            except Exception as e:
                raise InputContractError("BAD_ACCOUNT_POLICY",
                                         f"{where}({aid}).policy 非法: {e}") from e
    return items


def check_media_paths(media: list[str] | None) -> dict:
    """只读检查：报告媒体文件是否在本机存在/可读，不抛异常、不阻塞登记。

    worker / 适配器会在提交前再次校验；这里只给模型与人工一个早期提示。
    """
    if not media:
        return {"required": False, "missing": [], "note": "无媒体文件（图文形态）"}
    missing = []
    for p in media:
        try:
            f = Path(p)
            if not f.is_file() or not f.stat().st_size:
                missing.append(p)
        except OSError:
            missing.append(p)
    return {"required": True, "missing": missing,
            "note": "媒体文件缺失；worker 提交前会再次校验并拒绝" if missing else "媒体文件均存在"}
