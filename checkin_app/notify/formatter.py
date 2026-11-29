"""D-07: render only public outbox snapshots; never include credential inputs."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from checkin_app.providers.session_codec import redact

_STATUS = {
    "success": ("✅ 签到成功", "green"),
    "already": ("✅ 今日已签到", "blue"),
    "unverified": ("⚠️ 需要关注：签到结果待核验", "orange"),
    "failed": ("❌ 签到失败", "red"),
    "manual_required": ("🚨 需要人工处理", "red"),
}


def mask_account_name(value: Any) -> str:
    """D-07: even already-redacted names reveal at most one character."""
    text = str(value or "").strip()
    return text[0] + "***" if text and text[0] != "*" else "***"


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


def should_notify(snapshot: dict, strategy: str) -> bool:
    if strategy == "always":
        return True
    if strategy == "fail_only":
        return snapshot.get("status") in {"failed", "manual_required", "unverified"}
    if strategy == "on_change":
        return bool(snapshot.get("status_changed") or snapshot.get("needs_attention"))
    # [DECISION] unknown policies fail closed rather than send unexpected messages.
    return False


def format_notification(snapshot: dict) -> dict:
    """Return a Feishu-compatible text envelope, also used by Telegram senders."""
    title = status_label(snapshot.get("status"))
    lines = [title, f"站点：{redact(snapshot.get('site_name') or snapshot.get('site_key') or '未知')}",
             f"账号：{mask_account_name(snapshot.get('account_name'))}"]
    if snapshot.get("status") in {"success", "already"}:
        lines.extend([f"余额：{amount(balance_value(snapshot.get('balance_after')))}",
                      f"确认奖励：{amount(snapshot.get('reward', 0))}"])
    message = snapshot.get("masked_message", snapshot.get("message", ""))
    if message:
        lines.append(f"说明：{redact(message)}")
    if snapshot.get("needs_relogin"):
        # D-07: no credential URLs, forms or requests to send secrets over IM.
        lines.append("凭据已失效，请到 Web 管理台更新")
    elif snapshot.get("status") == "manual_required":
        lines.append("请登录 Web 管理台处理；凭据更新请登录 Web 管理台")
    elif snapshot.get("status") == "unverified":
        lines.append("需要关注：操作已提交，到账尚未确认，请在 Web 管理台核验")
    return {"msg_type": "text", "content": {"text": "\n".join(lines)}}


def format_feishu_card(snapshot: dict) -> dict:
    """Lark interactive card; semantic theme colours follow light/dark clients."""
    title, colour = _STATUS.get(snapshot.get("status"), ("签到通知", "grey"))
    text = format_notification(snapshot)["content"]["text"]
    # [DECISION] plain_text prevents snapshot content becoming markdown links or
    # mentions, and avoids hardcoded light backgrounds that break dark themes.
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": colour, "title": {"tag": "plain_text", "content": title}},
        "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}],
    }
