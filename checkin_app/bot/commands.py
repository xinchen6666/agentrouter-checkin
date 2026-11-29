"""Platform-independent commands, binding allowlist and D-07/D-08 controls."""

from __future__ import annotations

import html
import inspect
import json
import logging
import re
import secrets
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from checkin_app.infra.db import session_factory as default_session_factory
from checkin_app.infra.models import BotBindingModel, BotMessageModel
from checkin_app.notify.formatter import amount, balance_value, mask_account_name, status_label

_LOG = logging.getLogger(__name__)
_ALIASES = {"checkin": "checkin", "签到": "checkin", "status": "status", "状态": "status",
            "balance": "balance", "余额": "balance", "stats": "stats", "统计": "stats",
            "pause": "pause", "暂停": "pause", "resume": "resume", "恢复": "resume",
            "help": "help", "帮助": "help", "bind": "bind", "绑定": "bind"}
_MUTATIONS = {"checkin", "pause", "resume"}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _date(value: Any, timezone: str) -> str | None:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return _utc(value).astimezone(ZoneInfo(timezone)).date().isoformat()
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


class BotAdminGate:
    """Only enabled DB bindings grant access; absent users remain invisible.

    Binding-code helpers are called by Web only. The Router never generates or
    consumes a code, including for an unbound user sending /bind (D-07).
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
    if not parts or not parts[0].startswith("/"):
        return None, ""
    name = parts[0][1:].split("@", 1)[0].lower()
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

    @staticmethod
    def _help(admin: bool) -> str:
        lines = ["命令：/status /状态、/balance /余额、/stats /统计、/help /帮助、/bind /绑定"]
        if admin:
            lines.append("管理员：/checkin /签到 [站点或账号]、/pause /暂停 <账号>、/resume /恢复 <账号>")
        lines.append("凭据更新请登录 Web 管理台")
        return "\n".join(lines)

    async def handle(self, platform, user_id, chat_id, text, message_id) -> str | None:
        lookup = getattr(self.admin_gate, "get_binding", self.admin_gate)
        binding = await _resolve(lookup(str(platform), str(user_id), str(chat_id)))
        if binding is None:
            return None
        enabled = binding.get("enabled", False) if isinstance(binding, Mapping) else getattr(binding, "enabled", False)
        if not enabled:
            return None
        key = (str(platform), str(chat_id), str(message_id))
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
        try:
            return await self._dispatch(binding, text)
        finally:
            if message_id is not None:
                with self.session_factory() as session:
                    session.exec(update(BotMessageModel).where(
                        BotMessageModel.platform == key[0], BotMessageModel.chat_id == key[1],
                        BotMessageModel.message_id == key[2]).values(status="completed", finished_at=_utc(self.clock())))
                    session.commit()

    async def _dispatch(self, binding, text):
        admin = bool(binding.get("is_admin", False) if isinstance(binding, Mapping) else getattr(binding, "is_admin", False))
        command, argument = parse_command(text)
        if command in _MUTATIONS and not admin:
            return "仅管理员可执行该操作。可用 /帮助 查看查询命令。"
        if command == "help":
            return self._help(admin)
        if command == "bind":
            return "生成绑定码请到 Web 管理台；绑定在 Web 管理台完成。凭据更新请登录 Web 管理台。"
        if command is None:
            return "未识别命令，请发送 /帮助。凭据更新请登录 Web 管理台。"
        try:
            if command == "stats":
                stats = await _resolve(self.checkin_service.get_stats())
                return (f"今日统计：成功 {stats.get('success', 0)}，失败 {stats.get('failed', 0)}，"
                        f"待核验 {stats.get('unverified', 0)}，需人工 {stats.get('manual_required', 0)}\n"
                        f"今日确认奖励：{amount(stats.get('reward', 0))}\n累计确认奖励：{amount(stats.get('total_reward', 0))}")
            accounts = await _resolve(self.account_service.list_accounts())
            if command == "status":
                return self._status(accounts)
            if command == "balance":
                return self._balance(accounts)
            if command == "checkin" and not argument:
                results = await _resolve(self.checkin_service.trigger_all(trigger="bot"))
                return self._batch_reply(results, accounts)
            if command in {"checkin", "pause", "resume"}:
                if not argument:
                    return "请指定账号名或账号 ID，例如 /暂停 1。"
                matches = [a for a in accounts if argument in {str(a['id']), a['name']}]
                if len(matches) == 1:
                    account = matches[0]
                    if command == "checkin":
                        result = await _resolve(self.checkin_service.trigger_checkin(account["id"], trigger="bot"))
                        return f"{mask_account_name(account['name'])}：{self._result(result)}"
                    updated = await _resolve(getattr(self.account_service, command)(account["id"]))
                    text = "已暂停" if command == "pause" else "已恢复"
                    suffix = "；仍需到 Web 管理台处理人工暂停" if command == "resume" and updated.get("manual_hold") else ""
                    return f"{mask_account_name(account['name'])}：{text}{suffix}"
                if len(matches) > 1:
                    return "账号名有重名，请使用账号 ID。"
                if command == "checkin":
                    sites = await _resolve(self.site_service.list_sites())
                    found = [s for s in sites if argument.casefold() in {str(s['key']).casefold(), str(s['name']).casefold()}]
                    if len(found) == 1:
                        results = await _resolve(self.checkin_service.trigger_all(site_key=found[0]["key"], trigger="bot"))
                        return self._batch_reply(results, accounts)
                return "未找到匹配账号或站点，请发送 /状态 查看账号 ID。"
        except Exception:
            _LOG.warning("Bot 命令处理失败")
            return "操作暂时失败，请到 Web 管理台查看。"
        return "请发送 /帮助 查看命令。"

    @staticmethod
    def _result(result: Any) -> str:
        if isinstance(result, str):
            return {"already_running": "该账号正在执行中", "manual_hold": "账号需人工处理，请到 Web 管理台更新凭据或解除暂停",
                    "disabled": "账号已暂停", "site_disabled": "站点已停用"}.get(result, "操作已处理，请到 Web 管理台查看")
        status = result.get("status") if isinstance(result, Mapping) else getattr(result, "status", None)
        return status_label(status)

    def _batch_reply(self, results: list, accounts: list) -> str:
        names = {a["id"]: mask_account_name(a["name"]) for a in accounts}
        if not results:
            return "没有可执行的账号。"
        return "\n".join(f"{names.get(r.get('account_id'), '***')}：{self._result(r.get('status') if r.get('status') == 'already_running' else r)}" for r in results)

    def _status(self, accounts: list) -> str:
        if not accounts:
            return "暂无账号。"
        lines = ["账号今日状态："]
        for account in accounts:
            timezone = account.get("timezone") or "Asia/Shanghai"
            latest = account.get("latest_run") or {}
            today = _date(self.clock(), timezone)
            state = status_label(latest.get("status")) if (latest.get("business_date") or _date(latest.get("started_at"), timezone)) == today else "今日未运行"
            if not account.get("enabled", True):
                state += "（已暂停）"
            elif account.get("manual_hold"):
                state += "（需人工处理）"
            value = account.get("next_run_at")
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
                next_at = _utc(value).astimezone(ZoneInfo(timezone)).strftime("%m-%d %H:%M") if value else "未计划"
            except (TypeError, ValueError, AttributeError, KeyError):
                next_at = "未计划"
            lines.append(f"#{account['id']} {mask_account_name(account['name'])}：{state}；下次 {next_at} ({timezone})")
        return "\n".join(lines)

    @staticmethod
    def _balance(accounts: list) -> str:
        lines, total, known = ["余额汇总："], 0.0, 0
        for account in accounts:
            latest = account.get("latest_run") or {}
            balance = amount(balance_value(latest.get("balance_after") or latest.get("balance_before")))
            if balance != "未知":
                total += float(balance)
                known += 1
            lines.append(f"#{account['id']} {mask_account_name(account['name'])}：{balance}")
        lines.append(f"已知余额合计：{amount(total)}（{known}/{len(accounts)} 个账号）")
        return "\n".join(lines)
