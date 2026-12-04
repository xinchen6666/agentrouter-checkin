"""Platform-independent commands, binding allowlist and D-07/D-08 controls."""

from __future__ import annotations

import asyncio
import hashlib
import html
import inspect
import json
import logging
import math
import re
import secrets
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from checkin_app.bot.models import BotBindingRequestModel
from checkin_app.infra.db import begin_immediate, session_factory as default_session_factory
from checkin_app.infra.models import BotBindingModel, BotMessageModel
from checkin_app.notify.formatter import amount, balance_value, mask_account_name, status_label

_LOG = logging.getLogger(__name__)
_ALIASES = {"checkin": "checkin", "签到": "checkin", "status": "status", "状态": "status",
            "balance": "balance", "余额": "balance", "stats": "stats", "统计": "stats",
            "pause": "pause", "暂停": "pause", "resume": "resume", "恢复": "resume",
            "help": "help", "帮助": "help", "bind": "bind", "绑定": "bind"}
_MUTATIONS = {"checkin", "pause", "resume"}
# Keep well below Telegram's 4096 UTF-16 code unit limit after HTML escaping.
_MAX_REPLY_UNITS = 3500
_MAX_DETAIL_UNITS = 360
_MAX_LABEL_UNITS = 64


def _reply_units(text: str) -> int:
    """Measure Telegram HTML-escaped UTF-16 code units (upper bound for plain text too)."""
    return len(html.escape(text, quote=False).encode("utf-16-le")) // 2


def _truncate_units(text: str, max_units: int, *, ellipsis: str = "…") -> str:
    """Trim text on code-point boundaries to stay within max_units."""
    if max_units <= 0:
        return ""
    if _reply_units(text) <= max_units:
        return text
    ellipsis_units = _reply_units(ellipsis)
    if max_units <= ellipsis_units:
        return ellipsis if max_units == ellipsis_units else ""
    budget = max_units - ellipsis_units
    parts: list[str] = []
    used = 0
    for char in text:
        units = _reply_units(char)
        if used + units > budget:
            break
        parts.append(char)
        used += units
    return "".join(parts) + ellipsis


def _join_bounded(
    header: list[str],
    details: list[str],
    *,
    footer: list[str] = (),
    overflow: Callable[[int], str] | None = None,
    max_units: int = _MAX_REPLY_UNITS,
    max_detail_units: int = _MAX_DETAIL_UNITS,
) -> str:
    """Assemble bounded Bot replies preserving totals and truncation notices."""
    if max_units <= 0:
        return ""
    safe_header = [str(line) for line in header]
    safe_footer = [str(line) for line in footer]

    def _fit_required(lines: list[str], budget: int) -> list[str]:
        if not lines:
            return []
        joined = "\n".join(lines)
        if _reply_units(joined) <= budget:
            return lines
        # Preserve each required line with a fair share of the remaining budget.
        count = len(lines)
        separators = count - 1
        available = max(0, budget - separators)
        per_line = max(1, available // count)
        fitted = [_truncate_units(line, per_line) for line in lines]
        if _reply_units("\n".join(fitted)) <= budget:
            return fitted
        return [_truncate_units("\n".join(fitted), budget)]

    # Reserve footer first if both header and footer exist so summary totals survive.
    if safe_header and safe_footer:
        header_raw = _reply_units("\n".join(safe_header))
        footer_raw = _reply_units("\n".join(safe_footer))
        if header_raw + 1 + footer_raw > max_units:
            footer_budget = min(footer_raw, max_units // 2)
            header_budget = max(0, max_units - footer_budget - 1)
            safe_header = _fit_required(safe_header, header_budget)
            safe_footer = _fit_required(safe_footer, max_units - _reply_units("\n".join(safe_header)) - 1)
    elif safe_header:
        safe_header = _fit_required(safe_header, max_units)
    elif safe_footer:
        safe_footer = _fit_required(safe_footer, max_units)

    header_units = _reply_units("\n".join(safe_header)) if safe_header else 0
    footer_units = _reply_units("\n".join(safe_footer)) if safe_footer else 0
    # Separator between body (header+details/notice) and footer when both exist.
    footer_reserve = (1 + footer_units) if safe_footer else 0

    kept: list[str] = []
    used = header_units
    has_content = bool(safe_header)
    truncated_remaining = 0
    total_details = len(details)

    for index, raw_line in enumerate(details):
        line = _truncate_units(str(raw_line), min(max_detail_units, max_units))
        line_units = _reply_units(line)
        sep = 1 if has_content else 0
        remaining_after = total_details - (index + 1)
        if remaining_after > 0 and overflow is not None:
            notice_reserve = 1 + _reply_units(overflow(remaining_after))
        else:
            notice_reserve = 0
        if used + sep + line_units + notice_reserve + footer_reserve > max_units:
            truncated_remaining = total_details - index
            break
        kept.append(line)
        used += sep + line_units
        has_content = True

    lines = list(safe_header)
    lines.extend(kept)
    if truncated_remaining > 0 and overflow is not None:
        notice = overflow(truncated_remaining)
        sep = 1 if has_content else 0
        avail = max_units - used - sep - footer_reserve
        if avail > 0:
            lines.append(_truncate_units(notice, avail))
    lines.extend(safe_footer)
    return _truncate_units("\n".join(lines), max_units)


def _safe_id_label(value: Any) -> str:
    text = str(value) if value is not None else ""
    if text.isascii() and text.isdecimal() and len(text) <= 20:
        return f"#{text}"
    return f"#{_truncate_units(text, 20)}" if text else "#?"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _date(value: Any, timezone: str) -> str | None:
    try:
        if not isinstance(timezone, str) or len(timezone) > 128:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return _utc(value).astimezone(ZoneInfo(timezone)).date().isoformat()
    except (TypeError, ValueError, AttributeError, KeyError, OSError):
        return None


class BotAdminGate:
    """Only enabled DB bindings grant access; absent users remain invisible.

    Binding-code helpers remain Web-only. A Web-created invitation may capture
    a previously unknown identity silently, but only Web approval grants access.
    """
    def __init__(self, session_factory=default_session_factory, *, clock=None) -> None:
        self.session_factory = session_factory
        self.clock = clock or (lambda: datetime.now(UTC))

    def get_binding(self, platform: str, user_id: str, chat_id: str | None = None):
        with self.session_factory() as session:
            bindings = session.exec(select(BotBindingModel).where(
                BotBindingModel.platform == platform, BotBindingModel.user_id == str(user_id),
                BotBindingModel.enabled == True,  # noqa: E712
            ).order_by(BotBindingModel.id)).all()
            exact = next((b for b in bindings if b.chat_id == str(chat_id)), None)
            # [DECISION] a user-wide binding has chat_id=None; a chat-scoped
            # binding cannot disclose account data in a different group.
            return exact or next((b for b in bindings if b.chat_id is None), None)

    def generate_binding_code(self, platform: str, user_id: str, ttl_seconds: int = 600) -> str:
        if platform not in {"feishu", "telegram"} or not str(user_id).strip() or not 1 <= ttl_seconds <= 86400:
            raise ValueError("Invalid binding code request")
        code = secrets.token_urlsafe(24)
        with self.session_factory() as session:
            # [DECISION] a new disabled placeholder does not revoke an existing
            # enabled binding while Web prepares a new chat association.
            session.add(BotBindingModel(platform=platform, user_id=str(user_id), enabled=False,
                                         binding_code=code, expires_at=_utc(self.clock()) + timedelta(seconds=ttl_seconds)))
            session.commit()
        return code

    def list_bindings(self) -> list[dict]:
        """D-07: project identities and permissions, never one-time codes."""
        fields = ("id", "platform", "user_id", "chat_id", "display_name", "enabled", "is_admin", "created_at")
        with self.session_factory() as session:
            bindings = session.exec(select(BotBindingModel).where(
                BotBindingModel.binding_code == None,  # noqa: E711
            ).order_by(BotBindingModel.id)).all()
            return [{field: getattr(binding, field) for field in fields} for binding in bindings]

    @staticmethod
    def _bound_identity(session, binding_id: int) -> BotBindingModel:
        binding = session.get(BotBindingModel, binding_id)
        if binding is None or binding.binding_code is not None:
            raise LookupError("Binding not found")
        return binding

    def set_admin(self, binding_id: int, is_admin: bool) -> BotBindingModel:
        if not isinstance(is_admin, bool):
            raise ValueError("Administrator permission must be a boolean")
        with self.session_factory() as session:
            binding = self._bound_identity(session, binding_id)
            binding.is_admin = is_admin
            session.add(binding)
            session.commit()
            session.refresh(binding)
            return binding

    def set_enabled(self, binding_id: int, enabled: bool) -> BotBindingModel:
        if not isinstance(enabled, bool):
            raise ValueError("Enabled must be a boolean")
        with self.session_factory() as session:
            binding = self._bound_identity(session, binding_id)
            binding.enabled = enabled
            session.add(binding)
            session.commit()
            session.refresh(binding)
            return binding

    def delete_binding(self, binding_id: int) -> None:
        with self.session_factory() as session:
            session.delete(self._bound_identity(session, binding_id))
            session.commit()

    def consume_binding_code(self, code: str, platform: str, user_id: str, chat_id: str, *, is_admin: bool | None = None) -> BotBindingModel | None:
        if is_admin is not None and not isinstance(is_admin, bool):
            raise ValueError("Administrator permission must be a boolean")
        with self.session_factory() as session:
            placeholder = session.exec(select(BotBindingModel).where(
                BotBindingModel.binding_code == code, BotBindingModel.platform == platform,
                BotBindingModel.user_id == str(user_id), BotBindingModel.enabled == False,  # noqa: E712
                BotBindingModel.expires_at > _utc(self.clock()),
            )).first()
            if placeholder is None:
                return None
            # CAS consumes the one-time code even across simultaneous Web calls.
            result = session.exec(update(BotBindingModel).where(
                BotBindingModel.id == placeholder.id, BotBindingModel.binding_code == code,
                BotBindingModel.enabled == False,  # noqa: E712
            ).values(binding_code=None, expires_at=None).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                session.rollback()
                return None
            existing = session.exec(select(BotBindingModel).where(
                BotBindingModel.platform == platform, BotBindingModel.user_id == str(user_id),
                BotBindingModel.enabled == True,  # noqa: E712
                (BotBindingModel.chat_id == str(chat_id)) | (BotBindingModel.chat_id == None),  # noqa: E711
            ).order_by(BotBindingModel.id)).first()
            binding = existing or placeholder
            binding.enabled, binding.chat_id = True, str(chat_id)
            binding.binding_code = binding.expires_at = None
            if is_admin is not None:
                binding.is_admin = is_admin
            if existing is not None:
                # A consumed code must not leave a second, disabled identity.
                session.delete(placeholder)
            session.add(binding)
            session.commit()
            session.refresh(binding)
            return binding


    def generate_invitation(self, platform: str, ttl_seconds: int = 600) -> str:
        """Web-only: issue an identity-discovery invitation, never a permission."""
        if platform not in {"feishu", "telegram"} or type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 3600:
            raise ValueError("Invalid binding invitation")
        code = secrets.token_urlsafe(24)
        now = _utc(self.clock())
        with self.session_factory() as session:
            session.add(BotBindingRequestModel(
                platform=platform, code_hash=hashlib.sha256(code.encode("ascii")).hexdigest(),
                created_at=now, expires_at=now + timedelta(seconds=ttl_seconds),
            ))
            session.commit()
        return code

    def capture_binding_request(self, code: str, platform: str, user_id: str, chat_id: str,
                                *, message_id: str | int | None = None) -> bool:
        """A valid invitation only creates a silent pending candidate, atomically."""
        if (platform not in {"feishu", "telegram"} or not isinstance(code, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32}", code)
                or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", str(value)) for value in (user_id, chat_id))):
            return False
        now = _utc(self.clock())
        digest = hashlib.sha256(code.encode("ascii")).hexdigest()
        try:
            with self.session_factory() as session:
                begin_immediate(session)
                request = session.exec(select(BotBindingRequestModel).where(
                    BotBindingRequestModel.platform == platform, BotBindingRequestModel.code_hash == digest,
                    BotBindingRequestModel.status == "issued", BotBindingRequestModel.expires_at > now,
                )).first()
                if request is None:
                    return False
                if message_id is not None:
                    session.add(BotMessageModel(platform=platform, chat_id=str(chat_id),
                                                message_id=str(message_id), status="completed", finished_at=now))
                    session.flush()
                claimed = session.exec(update(BotBindingRequestModel).where(
                    BotBindingRequestModel.id == request.id, BotBindingRequestModel.code_hash == digest,
                    BotBindingRequestModel.status == "issued", BotBindingRequestModel.expires_at > now,
                ).values(code_hash=None, status="pending", user_id=str(user_id), chat_id=str(chat_id),
                         submitted_at=now).execution_options(synchronize_session=False))
                if claimed.rowcount != 1:
                    session.rollback()
                    return False
                session.commit()
                return True
        except IntegrityError:
            return False

    def list_binding_requests(self) -> list[dict]:
        """Public candidates only: no invitation codes or their hashes."""
        fields = ("id", "platform", "user_id", "chat_id", "created_at", "submitted_at", "expires_at")
        with self.session_factory() as session:
            requests = session.exec(select(BotBindingRequestModel).where(
                BotBindingRequestModel.status == "pending", BotBindingRequestModel.expires_at > _utc(self.clock()),
            ).order_by(BotBindingRequestModel.id)).all()
            return [{field: getattr(request, field) for field in fields} for request in requests]

    def approve_binding_request(self, request_id: int, *, is_admin: bool = False) -> BotBindingModel:
        """Web-only: explicit approval, exactly the selected least privilege."""
        if type(request_id) is not int or type(is_admin) is not bool:
            raise ValueError("Invalid binding request approval")
        now = _utc(self.clock())
        with self.session_factory() as session:
            begin_immediate(session)
            request = session.get(BotBindingRequestModel, request_id)
            if request is None or request.status != "pending" or _utc(request.expires_at) <= now:
                raise LookupError("Binding request is unavailable")
            claimed = session.exec(update(BotBindingRequestModel).where(
                BotBindingRequestModel.id == request_id, BotBindingRequestModel.status == "pending",
                BotBindingRequestModel.expires_at > now,
            ).values(status="approved", resolved_at=now).execution_options(synchronize_session=False))
            if claimed.rowcount != 1:
                raise LookupError("Binding request is unavailable")
            # Do not widen or change an existing user-wide binding when approving
            # a chat-specific candidate; an exact disabled identity may be re-enabled.
            binding = session.exec(select(BotBindingModel).where(
                BotBindingModel.platform == request.platform, BotBindingModel.user_id == request.user_id,
                BotBindingModel.chat_id == request.chat_id, BotBindingModel.binding_code == None,
            ).order_by(BotBindingModel.id)).first()
            if binding is None:
                binding = BotBindingModel(platform=request.platform, user_id=request.user_id,
                                          chat_id=request.chat_id, created_at=now)
            binding.enabled, binding.is_admin = True, is_admin
            session.add(binding)
            session.flush()
            session.exec(update(BotBindingRequestModel).where(BotBindingRequestModel.id == request_id)
                         .values(binding_id=binding.id).execution_options(synchronize_session=False))
            session.commit()
            session.refresh(binding)
            return binding

    def reject_binding_request(self, request_id: int) -> None:
        """Web-only: discard a candidate without changing existing permissions."""
        with self.session_factory() as session:
            begin_immediate(session)
            result = session.exec(update(BotBindingRequestModel).where(
                BotBindingRequestModel.id == request_id, BotBindingRequestModel.status == "pending",
            ).values(status="rejected", resolved_at=_utc(self.clock())).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise LookupError("Binding request is unavailable")
            session.commit()


def _rich_text(value: Any) -> str:
    if isinstance(value, str):
        try:
            structured = json.loads(value)
        except (ValueError, TypeError):
            return value
        return _rich_text(structured) if isinstance(structured, (dict, list)) else value
    if isinstance(value, list):
        return " ".join(_rich_text(item) for item in value)
    if isinstance(value, dict):
        if value.get("tag") in {"at", "img", "media"}:
            return ""
        if isinstance(value.get("text"), str):
            return value["text"]
        if "content" in value:
            return _rich_text(value["content"])
        for language in ("zh_cn", "en_us", "ja_jp"):
            if language in value:
                return _rich_text(value[language])
    return ""


def parse_command(text: Any) -> tuple[str | None, str]:
    plain = _rich_text(text)
    plain = re.sub(r"<at\b[^>]*>.*?</at>", " ", plain, flags=re.I | re.S)
    plain = html.unescape(re.sub(r"<[^>]+>", " ", plain))
    plain = re.sub(r"(?<!\S)@\S+", " ", plain)
    parts = plain.strip().split(maxsplit=1)
    if not parts:
        return None, ""
    token = parts[0]
    name = (token[1:] if token.startswith("/") else token).split("@", 1)[0].lower()
    # Bare commands are exact known words, never fuzzy substring matching. In
    # particular pasted credentials or arbitrary chat sentences remain inert.
    argument = parts[1].strip().strip('"\'') if len(parts) > 1 else ""
    return _ALIASES.get(name), argument


async def _resolve(result):
    return await result if inspect.isawaitable(result) else result


class CommandRouter:
    def __init__(self, account_service, checkin_service, site_service, admin_gate=None, *, clock=None) -> None:
        self.account_service, self.checkin_service, self.site_service = account_service, checkin_service, site_service
        self.admin_gate = admin_gate if admin_gate is not None else BotAdminGate(getattr(account_service, "session_factory", default_session_factory))
        self.clock = clock or getattr(checkin_service, "clock", None) or (lambda: datetime.now(UTC))
        self.session_factory = getattr(self.admin_gate, "session_factory", default_session_factory)
        self._seen: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._followups: dict[asyncio.Task, str] = {}
        self._closed_platforms: set[str] = set()

    @staticmethod
    def _help(admin: bool) -> str:
        lines = ["命令（也可直接发送中文）：/status /状态 [站点或账号ID]、/balance /余额 [站点或账号ID]、/stats /统计、/help /帮助、/bind /绑定"]
        if admin:
            lines.append("管理员：/checkin /签到 [站点或账号]、/pause /暂停 <账号>、/resume /恢复 <账号>")
        lines.append("凭据更新请登录 Web 管理台")
        return "\n".join(lines)

    @staticmethod
    def _field(binding, field: str) -> bool:
        return bool(binding.get(field, False) if isinstance(binding, Mapping) else getattr(binding, field, False))

    async def _binding(self, context):
        lookup = getattr(self.admin_gate, "get_binding", self.admin_gate)
        return await _resolve(lookup(*context))

    async def _allowed(self, context, *, admin: bool = False) -> bool:
        if context[0] in self._closed_platforms:
            return False
        binding = await self._binding(context)
        return binding is not None and self._field(binding, "enabled") and (not admin or self._field(binding, "is_admin"))

    async def handle(self, platform, user_id, chat_id, text, message_id, *, reply_callback=None) -> str | None:
        context = (str(platform), str(user_id), str(chat_id))
        if context[0] in self._closed_platforms:
            return None
        command, argument = parse_command(text)
        capture = getattr(self.admin_gate, "capture_binding_request", None)
        if command == "bind" and callable(capture):
            # A Web invitation also works for a reader/administrator adding a
            # different chat. Capturing it is always silent, never an auto-grant.
            try:
                if await _resolve(capture(argument, *context, message_id=message_id)):
                    return None
            except Exception:
                _LOG.warning("Bot 绑定候选记录失败")
        binding = await self._binding(context)
        if binding is None or not self._field(binding, "enabled"):
            return None
        if command in _MUTATIONS and message_id is None:
            return "消息标识缺失，未执行操作；请重新发送指令。"
        key = (context[0], context[2], str(message_id))
        if message_id is not None:
            if key in self._seen:
                self._seen.move_to_end(key)
                return None
            try:
                with self.session_factory() as session:
                    session.add(BotMessageModel(platform=key[0], chat_id=key[1], message_id=key[2]))
                    session.commit()
            except IntegrityError:
                return None
            # A crash leaves processing reserved; redelivery never repeats business.
            self._seen[key] = None
            if len(self._seen) > 200:
                self._seen.popitem(last=False)
        request_id = "bot-" + hashlib.sha256(json.dumps((*context, str(message_id)), ensure_ascii=True).encode("ascii")).hexdigest()
        try:
            return await self._dispatch(binding, text, context=context, reply_callback=reply_callback, request_id=request_id)
        finally:
            if message_id is not None:
                with self.session_factory() as session:
                    session.exec(update(BotMessageModel).where(
                        BotMessageModel.platform == key[0], BotMessageModel.chat_id == key[1],
                        BotMessageModel.message_id == key[2]).values(status="completed", finished_at=_utc(self.clock())))
                    session.commit()

    async def _dispatch(self, binding, text, *, context, reply_callback=None, request_id=None):
        admin = self._field(binding, "is_admin")
        command, argument = parse_command(text)
        if command in _MUTATIONS and not admin:
            return "仅管理员可执行该操作。可用 /帮助 查看查询命令。"
        if command == "help":
            return self._help(admin)
        if command == "bind":
            return "生成绑定码请到 Web 管理台；可在 Web 生成邀请，发送 /绑定 邀请码 后回到 Web 确认身份与权限。凭据更新请登录 Web 管理台。"
        if command is None:
            return "未识别命令，请发送 /帮助。凭据更新请登录 Web 管理台。"
        try:
            if command == "stats":
                stats = await _resolve(self.checkin_service.get_stats())
                return self._stats(stats)
            accounts = await _resolve(self.account_service.list_accounts())
            if command in {"status", "balance"}:
                if argument:
                    filtered, error = await self._filter_query_accounts(accounts, argument)
                    if error is not None:
                        return error
                    accounts = filtered
                return self._status(accounts) if command == "status" else self._balance(accounts)
            if command == "checkin" and not argument:
                return await self._trigger(accounts, context, reply_callback, request_id)
            if command in {"checkin", "pause", "resume"}:
                if not argument:
                    return "请指定账号名或账号 ID，例如 /暂停 1。"
                matches = [a for a in accounts if argument in {str(a['id']), a['name']}]
                if len(matches) == 1:
                    account = matches[0]
                    if command == "checkin":
                        return await self._trigger(accounts, context, reply_callback, request_id, account_id=account["id"])
                    if not await self._allowed(context, admin=True):
                        return "权限已变更，未执行操作；请到 Web 管理台检查。"
                    updated = await _resolve(getattr(self.account_service, command)(account["id"]))
                    text = "已暂停" if command == "pause" else "已恢复"
                    suffix = "；仍需到 Web 管理台处理人工暂停" if command == "resume" and updated.get("manual_hold") else ""
                    return f"#{account['id']} {mask_account_name(account['name'])}：{text}{suffix}"
                if len(matches) > 1:
                    return "账号名有重名，请使用账号 ID。"
                if command == "checkin":
                    sites = await _resolve(self.site_service.list_sites())
                    found = [s for s in sites if argument.casefold() in {str(s['key']).casefold(), str(s['name']).casefold()}]
                    if len(found) == 1:
                        return await self._trigger(accounts, context, reply_callback, request_id, site_key=found[0]["key"])
                return "未找到匹配账号或站点，请发送 /状态 查看账号 ID。"
        except Exception:
            _LOG.warning("Bot 命令处理失败")
            return "操作暂时失败，请到 Web 管理台查看。"
        return "请发送 /帮助 查看命令。"

    async def _trigger(self, accounts, context, reply_callback, request_id, *, account_id=None, site_key=None):
        if not await self._allowed(context, admin=True):
            return "权限已变更，未执行操作；请到 Web 管理台检查。"
        submit = getattr(self.checkin_service, "submit_batch", None)
        if callable(submit):
            job = await _resolve(submit(site_key=site_key, account_id=account_id, trigger="bot", request_id=request_id))
            if job.get("status") not in {"queued", "running"}:
                return self._batch_reply(job.get("results", []), accounts, job_status=job.get("status"))
            receipt = (f"Bot 指令签到已受理：{job.get('total', 0)} 个账号，任务 {job['id']}。\n"
                       "跨站并发、同站串行等待；完成后回报确认奖励与余额，期间可发送 状态 或到 Web 查看进度。")
            if reply_callback is None:
                return receipt
            if not await self._allowed(context, admin=True):
                return None
            # Receipt attempt finishes before the final callback can run. A failed
            # or timed-out reply never resubmits the accepted business operation.
            await self._send_reply(reply_callback, receipt)
            if context[0] not in self._closed_platforms:
                task = asyncio.create_task(self._finish_batch(job["id"], accounts, context, reply_callback), name="bot-checkin-reply")
                self._followups[task] = context[0]
                task.add_done_callback(self._forget_followup)
            return None
        # Compatibility for legacy injected services; production supplies submit_batch.
        if account_id is not None:
            result = await _resolve(self.checkin_service.trigger_checkin(account_id, trigger="bot"))
            item = self._result_data(result)
            item["account_id"] = account_id
            return self._batch_reply([item], accounts)
        parameters = {"trigger": "bot"}
        if site_key is not None:
            parameters["site_key"] = site_key
        results = await _resolve(self.checkin_service.trigger_all(**parameters))
        return self._batch_reply(results, accounts)

    async def _send_reply(self, callback, text: str) -> None:
        try:
            await asyncio.wait_for(_resolve(callback(text)), timeout=10)
        except Exception:
            _LOG.warning("Bot 结果回复发送失败；签到不会重放")

    async def _finish_batch(self, job_id, accounts, context, callback):
        try:
            job = await _resolve(self.checkin_service.wait_batch(job_id))
            # Revocation and chat scope apply to delayed replies as well as new
            # commands. A former administrator cannot receive cached results.
            if await self._allowed(context, admin=True):
                reply = self._batch_reply(job.get("results", []), accounts, job_status=job.get("status"))
                await self._send_reply(callback, reply)
        except Exception:
            _LOG.warning("Bot 签到结果读取失败；请到 Web 查看任务")

    def _forget_followup(self, task):
        self._followups.pop(task, None)
        if not task.cancelled():
            task.exception()  # retrieve failures; never log credential-bearing exceptions

    async def start(self, *, platform: str | None = None) -> None:
        if platform is None:
            self._closed_platforms.clear()
        else:
            self._closed_platforms.discard(platform)

    async def stop(self, *, platform: str | None = None) -> None:
        self._closed_platforms.update({platform} if platform else {"feishu", "telegram"})
        tasks = [task for task, owner in self._followups.items() if platform is None or owner == platform]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for task in tasks:
            self._followups.pop(task, None)

    @staticmethod
    def _result(result: Any) -> str:
        status = result if isinstance(result, str) else result.get("status") if isinstance(result, Mapping) else getattr(result, "status", None)
        return {"already_running": "该账号正在执行中", "manual_hold": "账号需人工处理，请到 Web 管理台更新凭据或解除暂停",
                "paused": "账号已暂停", "disabled": "账号已暂停", "site_disabled": "站点已停用",
                "interrupted": "执行中断，请到 Web 人工核验"}.get(status, status_label(status))

    @staticmethod
    def _result_data(result):
        if isinstance(result, Mapping):
            return dict(result)
        if isinstance(result, str):
            return {"status": result}
        evidence = getattr(result, "verification", None)
        return {"status": getattr(result, "status", None), "reward": getattr(evidence, "reward_confirmed", None),
                "balance_before": getattr(result, "balance_before", None), "balance_after": getattr(result, "balance_after", None),
                "balance_delta": getattr(result, "balance_delta", None), "usage": getattr(result, "usage", None)}

    @staticmethod
    def _balance_value(snapshot):
        return balance_value(snapshot) if isinstance(snapshot, Mapping) else getattr(snapshot, "quota", snapshot)

    @staticmethod
    def _number(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
            return number if math.isfinite(number) else None
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _amount_total(values: list[float]) -> str:
        if not values:
            return "未知"
        try:
            # Sum raw values, not account-level two-decimal display strings.
            return amount(math.fsum(values))
        except (ValueError, OverflowError):
            return "未知"

    async def _filter_query_accounts(self, accounts: list, argument: str) -> tuple[list | None, str | None]:
        """Filter status/balance by exact account ID or exact site key/name; reject ambiguity."""
        needle = argument.casefold()
        id_matches = (
            [
                account for account in accounts
                if not isinstance(account.get("id"), bool)
                and account.get("id") is not None
                and str(account["id"]) == argument
            ]
            if argument.isascii() and argument.isdecimal()
            else []
        )
        sites_by_key: dict[str, dict[str, Any]] = {}
        if self.site_service is not None:
            for site in await _resolve(self.site_service.list_sites()):
                key = str(site.get("key") or "")
                if key:
                    sites_by_key[key.casefold()] = {"key": key, "name": str(site.get("name") or "")}
        for account in accounts:
            key = str(account.get("site_key") or "")
            if key and key.casefold() not in sites_by_key:
                sites_by_key[key.casefold()] = {"key": key, "name": str(account.get("site_name") or "")}
        site_matches = [
            site for site in sites_by_key.values()
            if needle == site["key"].casefold() or (site["name"] and needle == site["name"].casefold())
        ]
        if len(id_matches) > 1 or len(site_matches) > 1 or (id_matches and site_matches):
            return None, "筛选条件存在歧义，请使用明确的账号 ID 或站点 key。"
        if len(id_matches) == 1:
            return id_matches, None
        if len(site_matches) == 1:
            target_key = site_matches[0]["key"].casefold()
            matched = [account for account in accounts if str(account.get("site_key") or "").casefold() == target_key]
            if not matched:
                return None, "该站点暂无账号。"
            return matched, None
        return None, "未找到匹配账号 ID 或站点，请发送 /状态 查看账号 ID。"

    def _stats(self, stats: Mapping[str, Any]) -> str:
        def reward_text(values: Mapping[str, Any], prefix: str = "") -> str:
            field = prefix + "reward"
            if field + "_known" not in values:
                # Older injected service facades expose amounts only.
                return amount(values.get(field, 0))
            known, unknown = values[field + "_known"], values.get(field + "_unknown", 0)
            if not known:
                return f"金额未确认（{unknown} 个账号日）" if unknown else "暂无记录"
            text = f"${amount(values.get(field, 0))}"
            return text + (f"（另有 {unknown} 个账号日金额未确认）" if unknown else "")

        header = [
            f"今日统计（账号最终状态）：成功 {stats.get('success', 0)}，失败 {stats.get('failed', 0)}，"
            f"待核验 {stats.get('unverified', 0)}，需人工 {stats.get('manual_required', 0)}",
            f"今日确认奖励：{reward_text(stats)}",
            f"累计确认奖励：{reward_text(stats, 'total_')}",
        ]
        sites = list((stats.get("sites") or {}).values())
        details = []
        for site in sites:
            site_name = _truncate_units(str(site.get("site_name") or site.get("site_key") or "未知"), _MAX_LABEL_UNITS)
            site_date = _truncate_units(str(site.get("date") or ""), _MAX_LABEL_UNITS)
            site_tz = _truncate_units(str(site.get("timezone") or ""), _MAX_LABEL_UNITS)
            details.append(
                f"{site_name}（{site_date}，{site_tz}）："
                f"今日 {reward_text(site)}；累计 {reward_text(site, 'total_')}"
            )
        return _join_bounded(
            header,
            details,
            overflow=lambda remaining: f"另有 {remaining} 个站点详情（共 {len(sites)} 个站点），请到 Web 查看。",
        )

    def _batch_reply(self, results: list, accounts: list, *, job_status=None) -> str:
        if not results:
            return "任务已中断，请到 Web 检查；未自动重放签到。" if job_status == "interrupted" else "没有可执行的账号。"
        names = {a["id"]: f"{_safe_id_label(a['id'])} {mask_account_name(a['name'])}" for a in accounts}
        counts = {"success": 0, "failed": 0, "unverified": 0, "manual_required": 0, "skipped": 0}
        rewards, balances = [], []
        lines = []
        for value in results:
            result = self._result_data(value)
            status = getattr(result.get("status"), "value", result.get("status"))
            bucket = "success" if status in {"success", "already"} else status if status in counts else "skipped"
            counts[bucket] += 1
            reward_number = self._number(result.get("reward")) if bucket == "success" and result.get("reward_known") is not False else None
            reward = amount(reward_number)
            if reward_number is not None:
                rewards.append(reward_number)
            before, after = result.get("balance_before"), result.get("balance_after")
            balance_number = self._number(self._balance_value(after))
            balance = amount(balance_number)
            if balance_number is not None:
                balances.append(balance_number)
            details = f"{names.get(result.get('account_id'), '***')}：{self._result(result)}；余额 ${balance}；确认奖励 ${reward}"
            before_number = self._number(self._balance_value(before))
            if before_number is not None and balance_number is not None:
                net = self._number(balance_number - before_number)
                if net is not None:
                    details += f"；可用余额净变动 {net:+.2f}"
                pool_delta = self._number(result.get("balance_delta"))
                usage = self._number(result.get("usage"))
                if pool_delta is not None:
                    details += f"；余额池变动 {pool_delta:+.2f}（参考）"
                if usage is not None:
                    details += f"；期间消耗 {amount(usage)}（参考）"
            lines.append(details)
        header = (f"Bot 指令签到结果：成功 {counts['success']}，失败 {counts['failed']}，待核验 {counts['unverified']}，"
                  f"需人工 {counts['manual_required']}，未执行 {counts['skipped']}")
        if job_status == "interrupted":
            header += "（任务中断，未自动重放）"
        summary = [
            header,
            f"确认奖励合计：${self._amount_total(rewards)}（已确认 {len(rewards)} 个账号）；已知余额合计：${self._amount_total(balances)}（{len(balances)}/{len(results)} 个账号）",
        ]
        # Leave room for Telegram's 4096 UTF-16 code unit limit after HTML escaping;
        # totals still include every account even when the detail list is bounded.
        return _join_bounded(
            summary,
            lines,
            overflow=lambda remaining: f"另有 {remaining} 个账号详情，请到 Web 查看。",
        )

    def _status(self, accounts: list) -> str:
        if not accounts:
            return "暂无账号。"
        counts = {"success": 0, "failed": 0, "unverified": 0, "manual_required": 0, "not_run": 0}
        details = []
        for account in accounts:
            timezone = account.get("timezone") or "Asia/Shanghai"
            latest = account.get("latest_run") or {}
            today = _date(self.clock(), timezone)
            is_today = today is not None and (latest.get("business_date") or _date(latest.get("started_at"), timezone)) == today
            raw_status = getattr(latest.get("status"), "value", latest.get("status"))
            if is_today:
                state = status_label(raw_status)
                bucket = "success" if raw_status in {"success", "already"} else raw_status if raw_status in counts else "not_run"
                counts[bucket] += 1
            else:
                state = "今日未运行"
                counts["not_run"] += 1
            if not account.get("enabled", True):
                state += "（已暂停）"
            elif account.get("manual_hold"):
                state += "（需人工处理）"
            value = account.get("next_run_at")
            try:
                if not isinstance(timezone, str) or len(timezone) > 128:
                    raise ValueError
                value = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
                next_at = _utc(value).astimezone(ZoneInfo(timezone)).strftime("%m-%d %H:%M") if value else "未计划"
            except (TypeError, ValueError, AttributeError, KeyError, OSError):
                next_at = "未计划"
            tz_label = _truncate_units(str(timezone), _MAX_LABEL_UNITS)
            details.append(f"{_safe_id_label(account.get('id'))} {mask_account_name(account.get('name'))}：{state}；下次 {next_at} ({tz_label})")
        return _join_bounded(
            ["账号今日状态："],
            details,
            overflow=lambda remaining: (
                f"另有 {remaining} 个账号详情（共 {len(accounts)} 个账号：成功 {counts['success']}，"
                f"失败 {counts['failed']}，待核验 {counts['unverified']}，需人工 {counts['manual_required']}，"
                f"未运行 {counts['not_run']}），请到 Web 查看。"
            ),
        )

    def _balance(self, accounts: list) -> str:
        details, balances = [], []
        for account in accounts:
            latest = account.get("latest_run") or {}
            after = latest.get("balance_after")
            before = latest.get("balance_before")
            number = self._number(self._balance_value(after if after is not None else before))
            balance = amount(number)
            if number is not None:
                balances.append(number)
            status = getattr(latest.get("status"), "value", latest.get("status"))
            reward = self._number(latest.get("reward")) if status in {"success", "already"} and latest.get("reward_known") is not False else None
            line = f"{_safe_id_label(account.get('id'))} {mask_account_name(account.get('name'))}：{balance}；最近确认奖励 {amount(reward)}"
            before_number = self._number(self._balance_value(before))
            after_number = self._number(self._balance_value(after))
            if before_number is not None and after_number is not None:
                net = self._number(after_number - before_number)
                if net is not None:
                    line += f"；可用余额净变动 {net:+.2f}"
                delta = self._number(latest.get("balance_delta"))
                if delta is not None:
                    line += f"；余额池变动 {delta:+.2f}（参考）"
                usage = self._number(latest.get("usage"))
                if usage is not None:
                    line += f"；期间消耗 {amount(usage)}（参考）"
            details.append(line)
        footer = [f"已知余额合计：{self._amount_total(balances)}（{len(balances)}/{len(accounts)} 个账号）"]
        return _join_bounded(
            ["余额汇总："],
            details,
            footer=footer,
            overflow=lambda remaining: f"另有 {remaining} 个账号详情，请到 Web 查看。",
        )


async def dispatch_reply(router, platform, user_id, chat_id, text, message_id, callback):
    """Adapters use streaming replies when explicitly supported, not by guessing."""
    try:
        supports_callback = "reply_callback" in inspect.signature(router.handle).parameters
    except (TypeError, ValueError):
        supports_callback = False
    kwargs = {"reply_callback": callback} if supports_callback else {}
    reply = await _resolve(router.handle(platform, user_id, chat_id, text, message_id, **kwargs))
    if reply:
        await _resolve(callback(reply))


async def router_lifecycle(router, action: str, platform: str):
    method = getattr(router, action, None)
    if callable(method):
        await _resolve(method(platform=platform))
