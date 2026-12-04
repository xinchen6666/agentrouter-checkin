"""Public notification copy: no credentials, conservative balances and stable IDs."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from checkin_app.providers.session_codec import redact

_STATUS = {
    "success": ("✅ 签到成功", "green"),
    "already": ("✅ 今日已签到", "blue"),
    "unverified": ("⚠️ 需要关注：签到结果待核验", "orange"),
    "failed": ("❌ 签到失败", "red"),
    "manual_required": ("🚨 需要人工处理", "red"),
}
_TRIGGER = {"cron": "定时调度", "catchup": "启动补签", "manual": "Web 手动", "bot": "Bot 指令", "test": "Web 测试通知"}


def mask_account_name(value: Any, account_id: Any = None) -> str:
    """Reveal at most one name character; a numeric account ID disambiguates."""
    text = str(value or "").strip()
    masked = text[0] + "***" if text and text[0] != "*" else "***"
    # Never echo a caller-provided arbitrary string in the identifier slot.
    identifier = str(account_id) if not isinstance(account_id, bool) else ""
    if len(identifier) <= 20 and identifier.isascii() and identifier.isdecimal() and int(identifier) > 0:
        return f"#{identifier} {masked}"
    return masked


account_label = mask_account_name


def amount(value: Any) -> str:
    try:
        number = float(value)
        return f"{number:.2f}" if math.isfinite(number) else "未知"
    except (TypeError, ValueError, OverflowError):
        return "未知"


def balance_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return value.get("quota", value.get("balance"))
    return value


def status_label(status: Any) -> str:
    return _STATUS.get(getattr(status, "value", status), ("未运行", "grey"))[0]


def trigger_label(trigger: Any) -> str:
    return _TRIGGER.get(getattr(trigger, "value", trigger), "来源未记录")


def should_notify(snapshot: dict, strategy: str) -> bool:
    if strategy == "always":
        return True
    if strategy == "fail_only":
        return snapshot.get("status") in {"failed", "manual_required", "unverified"}
    if strategy == "on_change":
        return bool(snapshot.get("status_changed") or snapshot.get("needs_attention"))
    # Unknown policies fail closed rather than send unexpected messages.
    return False


def _local_time(value: Any, timezone: Any) -> str | None:
    try:
        zone = ZoneInfo(timezone) if isinstance(timezone, str) else ZoneInfo("Asia/Shanghai")
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return None
        value = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        local = value.astimezone(zone)
        return f"{local:%Y-%m-%d %H:%M:%S %z} ({zone.key})"
    except (TypeError, ValueError, OverflowError, KeyError):
        return None


def _signed_amount(value: Any) -> str:
    rendered = amount(value)
    return "未知" if rendered == "未知" else f"{float(rendered):+.2f}"


def format_notification(snapshot: dict) -> dict:
    """Feishu-compatible text envelope also used by Telegram, not raw snapshots."""
    is_test = snapshot.get("trigger") == "test"
    title = "🔔 通知渠道测试" if is_test else status_label(snapshot.get("status"))
    lines = [title]
    if not is_test:
        lines.extend([
            f"站点：{redact(snapshot.get('site_name') or snapshot.get('site_key') or '未知')}",
            f"账号：{mask_account_name(snapshot.get('account_name'), snapshot.get('account_id'))}",
        ])
    lines.append(f"触发来源：{trigger_label(snapshot.get('trigger'))}")
    when = _local_time(snapshot.get("finished_at") or snapshot.get("started_at"), snapshot.get("timezone"))
    if when:
        lines.append(f"运行时间：{when}")
    if not is_test:
        before = balance_value(snapshot.get("balance_before"))
        after = balance_value(snapshot.get("balance_after"))
        lines.append(f"余额：{amount(after)}")
        if before is not None:
            lines.append(f"签到前余额：{amount(before)}")
        # A missing snapshot must never imply a known zero change.
        if amount(before) != "未知" and amount(after) != "未知":
            net = round(float(after) - float(before), 6)
            lines.append(f"可用余额净变动：{_signed_amount(net)}")
            if snapshot.get("balance_delta") is not None:
                lines.append(f"总额度池变动（参考）：{_signed_amount(snapshot['balance_delta'])}")
            if snapshot.get("usage") is not None:
                lines.append(f"期间消耗（参考）：{amount(snapshot['usage'])}")
        # Zero is also the legacy aggregate placeholder when upstream confirms
        # check-in state but cannot establish its reward amount. New snapshots
        # carry reward_known; absent flags retain the old snapshot contract.
        reward = (snapshot.get("reward") if snapshot.get("status") in {"success", "already"}
                  and snapshot.get("reward_known") is not False else None)
        if reward is not None:
            lines.append(f"确认奖励：{amount(reward)}")
        else:
            lines.append("确认奖励：未知")
    message = snapshot.get("masked_message", snapshot.get("message", ""))
    if message:
        lines.append(f"说明：{redact(message)}")
    if snapshot.get("needs_relogin"):
        lines.append("凭据已失效，请到 Web 管理台更新")
    elif snapshot.get("status") == "manual_required":
        lines.append("请登录 Web 管理台处理；凭据更新请登录 Web 管理台")
    elif snapshot.get("status") == "unverified":
        lines.append("需要关注：操作已提交，到账尚未确认，请在 Web 管理台核验")
    return {"msg_type": "text", "content": {"text": "\n".join(lines)}}


def format_feishu_card(snapshot: dict) -> dict:
    title, colour = _STATUS.get(snapshot.get("status"), ("签到通知", "grey"))
    if snapshot.get("trigger") == "test":
        title, colour = "🔔 通知渠道测试", "blue"
    text = format_notification(snapshot)["content"]["text"]
    # plain_text prevents links/mentions and follows clients' native dark theme.
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": colour, "title": {"tag": "plain_text", "content": title}},
        "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}],
    }
