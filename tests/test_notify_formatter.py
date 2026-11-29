"""D-07: five-state copy, conservative identity masking and policy filtering."""

import copy
import json

import pytest

from checkin_app.notify.formatter import format_feishu_card, format_notification, should_notify


@pytest.fixture
def snapshot():
    return {"status": "success", "account_name": "主账号-private", "site_key": "agentrouter", "site_name": "AgentRouter",
            "masked_message": "处理完成", "balance_after": {"quota": 123.5}, "reward": 25,
            "status_changed": False, "needs_attention": False, "needs_relogin": False}


@pytest.mark.parametrize("state,expected", [("success", "签到成功"), ("already", "今日已签到"),
                                            ("unverified", "需要关注"), ("failed", "签到失败"), ("manual_required", "需要人工处理")])
def test_five_status_templates_and_mask(snapshot, state, expected):
    snapshot["status"] = state
    original = copy.deepcopy(snapshot)
    result = format_notification(snapshot)
    text = result["content"]["text"]
    assert result["msg_type"] == "text" and expected in text
    assert "主***" in text and "主账号-private" not in text
    assert "AgentRouter" in text
    if state in {"success", "already"}:
        assert "123.50" in text and "25.00" in text
    assert original == snapshot


def test_d7_relogin_points_only_to_web(snapshot):
    # D-07: no credential import link or IM credential request is ever rendered.
    snapshot.update(status="manual_required", needs_relogin=True, secret_cipher="not-public", credentials={"cookie": "secret"})
    for rendered in (format_notification(snapshot), format_feishu_card(snapshot)):
        text = json.dumps(rendered, ensure_ascii=False)
        assert "凭据已失效，请到 Web 管理台更新" in text
        assert "http" not in text and "not-public" not in text and "cookie" not in text
        assert "发送凭据" not in text


@pytest.mark.parametrize("name,expected", [("张三", "张***"), ("主***", "主***"), ("x", "x***"), ("", "***"), (None, "***")])
def test_name_mask_is_idempotent(snapshot, name, expected):
    snapshot["account_name"] = name
    assert f"账号：{expected}" in format_notification(snapshot)["content"]["text"]


@pytest.mark.parametrize("state", ["success", "already", "unverified", "failed", "manual_required"])
def test_all_policies(snapshot, state):
    snapshot["status"] = state
    assert should_notify(snapshot, "always")
    assert should_notify(snapshot, "fail_only") is (state in {"failed", "manual_required", "unverified"})
    assert not should_notify(snapshot, "on_change")
    snapshot["status_changed"] = True
    assert should_notify(snapshot, "on_change")
    snapshot.update(status_changed=False, needs_attention=True)
    assert should_notify(snapshot, "on_change")
    assert not should_notify(snapshot, "unknown")


def test_card_has_plain_text_and_native_dark_mode_theme(snapshot):
    snapshot["masked_message"] = "<at user_id='all'>all</at> [text](https://example.test)"
    card = format_feishu_card(snapshot)
    assert card["header"]["template"] == "green"
    assert card["elements"][0]["text"]["tag"] == "plain_text"
    assert "主账号-private" not in json.dumps(card, ensure_ascii=False)
    assert "background" not in card
