"""D-07: five-state copy, conservative identity masking and policy filtering."""

import copy
import json

import pytest

from checkin_app.notify.formatter import format_feishu_card, format_notification, mask_account_name, should_notify


def test_same_prefix_accounts_have_stable_distinct_public_identifiers():
    first = format_notification({"account_id": 1, "account_name": "主账号A", "status": "success", "trigger": "manual"})["content"]["text"]
    second = format_notification({"account_id": 2, "account_name": "主账号B", "status": "success", "trigger": "manual"})["content"]["text"]
    assert "#1 主***" in first and "#2 主***" in second
    assert "主账号" not in first + second
    assert mask_account_name("demo", "token=private") == "d***"
    assert mask_account_name("demo", "1" * 5000) == "d***"


@pytest.mark.parametrize("source,label", [("manual", "Web 手动"), ("cron", "定时调度"), ("bot", "Bot 指令"), ("catchup", "启动补签")])
def test_trigger_time_and_balance_changes_are_separate_from_confirmed_reward(source, label):
    snapshot = {"account_id": 7, "account_name": "私人账号", "status": "success", "trigger": source,
                "timezone": "America/New_York", "finished_at": "2026-11-29T04:00:00+00:00",
                "balance_before": {"quota": 100, "used": 10}, "balance_after": {"quota": 118, "used": 17},
                "balance_delta": 25, "usage": 7, "reward": 20}
    text = format_notification(snapshot)["content"]["text"]
    assert f"触发来源：{label}" in text
    assert "2026-11-28 23:00:00 -0500 (America/New_York)" in text
    assert "余额：118.00" in text and "签到前余额：100.00" in text
    assert "可用余额净变动：+18.00" in text
    assert "总额度池变动（参考）：+25.00" in text and "期间消耗（参考）：7.00" in text
    assert "确认奖励：20.00" in text


def test_missing_balances_or_reward_are_unknown_not_fake_zero():
    text = format_notification({"status": "unverified", "trigger": "bot", "reward": 0})["content"]["text"]
    assert "余额：未知" in text and "确认奖励：未知" in text
    assert "变动" not in text and "0.00" not in text


@pytest.mark.parametrize("state", ["success", "already"])
@pytest.mark.parametrize("reward", [0, 25, None])
def test_unknown_reward_flag_never_turns_aggregate_zero_into_confirmed_reward(state, reward):
    snapshot = {"status": state, "reward": reward, "reward_known": False}
    for rendered in (format_notification(snapshot), format_feishu_card(snapshot)):
        text = json.dumps(rendered, ensure_ascii=False)
        assert "确认奖励：未知" in text and "确认奖励：0.00" not in text and "确认奖励：25.00" not in text


def test_confirmed_zero_reward_and_legacy_snapshot_remain_known():
    for flag in ({"reward_known": True}, {}):
        text = format_notification({"status": "success", "reward": 0, **flag})["content"]["text"]
        assert "确认奖励：0.00" in text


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
