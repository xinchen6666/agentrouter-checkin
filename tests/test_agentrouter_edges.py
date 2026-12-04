"""AgentRouter edge cases: live baseline, semantic ledger and unknown money."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import CheckinStatus, CredentialBundle, SessionState, SiteSpec

NOW = datetime(2026, 11, 29, 0, 30, tzinfo=UTC)
SITE = SiteSpec("agent-edges", "Agent", "agentrouter", "https://agent-edges.test", sign_in_path=None)
CREDS = CredentialBundle("password", username="fixture@example.test", password="fixture-credential", api_user="7")
CONTENT = "每日签到成功，增加额度 ＄25.000000 额度"


def ledger(*, day=NOW, kind=4, quota=None, content=None, uid=None):
    row = {"created_at": day.timestamp(), "type": kind}
    if quota is not None:
        row["quota"] = quota
    if content is not None:
        row["content"] = content
    if uid is not None:
        row["user_id"] = uid
    return row


async def run_fixture(*, old=False, before_status=200, before_id=7, before_quota=125_000_000,
                      before_used=5_000_000, login_id=7, checked=True, after_status=200,
                      after_quota=135_000_000, after_used=7_500_000, primary=None, fallback=None,
                      timeout_login=False, creds=CREDS):
    calls = []
    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == SITE.login_api_path:
            assert "session=" not in request.headers.get("cookie", "")
            assert "new-api-user" not in request.headers
            if timeout_login:
                raise httpx.ReadTimeout("fixture-credential", request=request)
            return httpx.Response(200, json={"success": True, "data": {"id": login_id, "checked_in": checked}},
                                  headers={"Set-Cookie": "session=fresh-fixture; Path=/; Secure"})
        if path == SITE.logout_api_path:
            return httpx.Response(200, json={"success": True})
        if path == SITE.user_info_path:
            baseline = old and not any(r.url.path == SITE.login_api_path for r in calls)
            status, quota, used, uid = ((before_status, before_quota, before_used, before_id) if baseline
                                       else (after_status, after_quota, after_used, login_id))
            return httpx.Response(status, json={"success": True, "data": {"id": uid, "quota": quota, "used_quota": used}})
        if path == SITE.checkin_log_path:
            assert request.method == "GET"
            assert request.url.params["page_size"] == "100"
            rows = primary if request.url.params["type"] == "4" else fallback
            return httpx.Response(200, json={"success": True, "data": {"items": rows or []}})
        raise AssertionError("Unexpected fixture request")
    state = SessionState({"session": "old-fixture"}, api_user=creds.api_user) if old else None
    async with AsyncSiteClient(SITE, transport=httpx.MockTransport(handler), backoff=0) as client:
        outcome = await AgentRouterProvider(SITE, clock=lambda: NOW).checkin(client, creds, state)
    return outcome, calls


async def test_live_old_balance_reference_does_not_become_a_reward():
    result, calls = await run_fixture(old=True, primary=[ledger(content=CONTENT)])
    assert [r.url.path for r in calls[:3]] == [SITE.user_info_path, SITE.logout_api_path, SITE.login_api_path]
    assert result.status == CheckinStatus.SUCCESS
    assert result.balance_before.quota == 250 and result.balance_before.used == 10
    assert result.balance_after.quota == 270 and result.balance_after.used == 15
    assert result.balance_delta == 25 and result.usage == 5
    assert result.extra["balance_net_delta"] == 20
    assert result.verification.balance_delta == 25
    assert result.verification.reward_confirmed == 25
    assert result.extra["reward_source"] == "ledger_content_usd"
    assert result.updated_session.verified and result.updated_session.cookies["session"] == "fresh-fixture"


@pytest.mark.parametrize("status", [401, 403, 503])
async def test_unavailable_old_session_baseline_does_not_block_fresh_login(status):
    result, calls = await run_fixture(old=True, before_status=status, primary=[ledger(quota=12_500_000)])
    assert result.status == CheckinStatus.SUCCESS and result.balance_before is None
    assert result.verification.reward_confirmed == 25
    assert result.extra["balance_before_error"]
    assert sum(r.url.path == SITE.login_api_path for r in calls) == 1


async def test_old_identity_mismatch_prevents_logout_and_login():
    result, calls = await run_fixture(old=True, before_id=999, primary=[ledger(content=CONTENT)])
    assert result.status == CheckinStatus.MANUAL_REQUIRED
    assert not result.updated_session
    assert [r.url.path for r in calls] == [SITE.user_info_path]


async def test_baseline_identity_learned_before_login_is_enforced():
    result, calls = await run_fixture(old=True, login_id=8, creds=replace(CREDS, api_user=None))
    assert result.status == CheckinStatus.MANUAL_REQUIRED and result.updated_session is None
    assert not any(r.url.path == SITE.checkin_log_path for r in calls)


@pytest.mark.parametrize("checked", [True, False, "true", 1, None])
async def test_ledger_confirmation_precedes_login_flag_and_unknown_amount(checked):
    result, _ = await run_fixture(checked=checked, primary=[ledger()])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.log_confirmed_today is True
    assert result.verification.reward_confirmed is None
    assert result.verification.login_checked_in == (checked if isinstance(checked, bool) else None)


async def test_checked_in_and_balance_increase_alone_never_prove_award():
    result, calls = await run_fixture(old=True, primary=[], fallback=[])
    assert result.status == CheckinStatus.UNVERIFIED
    assert result.balance_delta > 0 and result.verification.reward_confirmed is None
    assert [r.url.params["type"] for r in calls if r.url.path == SITE.checkin_log_path] == ["4", "0"]


@pytest.mark.parametrize("kind", [1, 3, 5])
async def test_exact_daily_award_content_supports_changed_ledger_type(kind):
    result, _ = await run_fixture(primary=[], fallback=[ledger(kind=kind, content=CONTENT)])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.business_date == NOW.astimezone(ZoneInfo(SITE.timezone)).date().isoformat()
    assert result.verification.reward_confirmed == 25
    assert result.extra["ledger_source"] == "ledger_daily_checkin_content"


@pytest.mark.parametrize("row", [
    ledger(kind=1, content="充值成功，增加额度 ＄25.000000 额度"),
    ledger(kind=1, content="邀请奖励，增加额度 ＄25.000000 额度"),
    ledger(kind=1, content="每日签到成功，增加额度 ＄NaN 额度"),
    ledger(kind=1, content="每日签到成功，增加额度 ＄-25.000000 额度"),
    ledger(kind=1, content=CONTENT + "（用户备注）"),
    ledger(kind=1, content=CONTENT, day=NOW - timedelta(days=1)),
    ledger(kind=1, content=CONTENT, uid=999),
    {"type": 1, "content": CONTENT, "created_at": True},
])
async def test_non_checkin_old_or_foreign_rows_cannot_confirm_fallback(row):
    result, _ = await run_fixture(primary=[], fallback=[row])
    assert result.status == CheckinStatus.UNVERIFIED
    assert result.verification.reward_confirmed is None


@pytest.mark.parametrize("raw", [0, "0", 0.0, "0.000000"])
@pytest.mark.parametrize("filtered", [True, False])
async def test_zero_quota_placeholder_uses_explicit_daily_award_text(raw, filtered):
    row = ledger(quota=raw, content=CONTENT, kind=4 if filtered else 1)
    result, calls = await run_fixture(primary=[row] if filtered else [], fallback=[] if filtered else [row])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.reward_confirmed == 25
    assert result.extra["reward_source"] == "ledger_content_usd"
    assert sum(r.url.path == SITE.login_api_path for r in calls) == 1


@pytest.mark.parametrize("content", [None, "充值成功，增加额度 ＄25.000000 额度", CONTENT + "（备注）"])
async def test_zero_quota_without_exact_daily_award_text_stays_zero(content):
    result, _ = await run_fixture(primary=[ledger(quota=0, content=content)])
    assert result.verification.reward_confirmed == 0
    assert result.extra["reward_source"] == "ledger_quota"


async def test_zero_quota_and_explicit_zero_award_remain_confirmed_zero():
    result, _ = await run_fixture(primary=[ledger(quota=0, content="每日签到成功，增加额度 ＄0.000000 额度")])
    assert result.verification.reward_confirmed == 0
    assert result.extra["reward_source"] == "ledger_content_usd"


async def test_positive_quota_keeps_precedence_over_text():
    result, _ = await run_fixture(primary=[ledger(quota=5_000_000, content=CONTENT)])
    assert result.verification.reward_confirmed == 10
    assert result.extra["reward_source"] == "ledger_quota"


async def test_nonfinite_explicit_text_with_zero_placeholder_is_unknown():
    huge = "每日签到成功，增加额度 ＄" + "1" + "0" * 400 + " 额度"
    result, _ = await run_fixture(primary=[ledger(quota=0, content=huge)])
    assert result.verification.reward_confirmed is None


@pytest.mark.parametrize("raw", [-500000, "NaN", "Infinity", True, False])
async def test_invalid_reward_quota_is_unknown_not_replaced_by_content(raw):
    result, _ = await run_fixture(primary=[ledger(quota=raw, content=CONTENT)])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.reward_confirmed is None


async def test_balance_outage_cannot_erase_ledger_success():
    result, _ = await run_fixture(after_status=503, primary=[ledger(content=CONTENT)])
    assert result.status == CheckinStatus.SUCCESS
    assert result.balance_after is None and result.updated_session is None
    assert result.verification.reward_confirmed == 25
    assert result.extra["balance_error"]


async def test_zero_balance_display_issue_keeps_ledger_and_real_zero_snapshot(monkeypatch):
    monkeypatch.setattr("checkin_app.providers.agentrouter.asyncio.sleep", AsyncMock())
    result, _ = await run_fixture(after_quota=0, primary=[ledger(content=CONTENT)])
    assert result.status == CheckinStatus.SUCCESS
    assert result.extra["zero_quota_unresolved"]
    assert result.balance_after.raw_quota == 0
    assert result.verification.reward_confirmed == 25


async def test_uncertain_login_is_verified_read_only_without_replay():
    result, calls = await run_fixture(timeout_login=True, fallback=[ledger(kind=1, content=CONTENT)])
    assert result.status == CheckinStatus.ALREADY and result.verification.write_uncertain
    assert result.verification.reward_confirmed == 25
    assert sum(r.method == "POST" for r in calls) == 1
    assert "fixture-credential" not in result.message + repr(result.traces)


async def test_missing_or_unhashable_ledger_fields_do_not_crash():
    result, _ = await run_fixture(primary=[ledger(content={"unexpected": "object"})])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.reward_confirmed is None


async def test_partial_known_money_is_not_reported_as_the_full_confirmed_reward():
    result, _ = await run_fixture(primary=[ledger(quota=12_500_000), ledger(day=NOW + timedelta(seconds=1))])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.reward_confirmed is None


@pytest.mark.parametrize("kind", [True, 4.9])
async def test_malformed_ledger_type_never_confirms(kind):
    result, _ = await run_fixture(primary=[ledger(kind=kind)])
    assert result.status == CheckinStatus.UNVERIFIED
    assert result.verification.reward_confirmed is None


async def test_nonfinite_total_is_unknown_even_when_individual_amounts_are_finite():
    huge = "每日签到成功，增加额度 ＄" + "1" + "0" * 308 + " 额度"
    result, _ = await run_fixture(primary=[ledger(content=huge), ledger(day=NOW + timedelta(seconds=1), content=huge)])
    assert result.status == CheckinStatus.SUCCESS
    assert result.verification.reward_confirmed is None
    assert result.extra["reward_source"] is None


@pytest.mark.parametrize("unit", [0, -500000, float("nan"), float("inf"), True])
def test_invalid_quota_conversion_cannot_confirm_a_reward_amount(unit):
    provider = AgentRouterProvider(replace(SITE, quota_per_unit=unit), clock=lambda: NOW)
    confirmed, reward = provider._ledger_evidence(
        [ledger(quota=12_500_000, content=CONTENT)],
        today=NOW.astimezone(ZoneInfo(SITE.timezone)).date(), filtered=True, api_user="7")
    assert confirmed is True and reward is None


@pytest.mark.parametrize("filtered", [True, False])
async def test_server_ignoring_page_size_cannot_expand_the_verification_window(filtered):
    rows = [ledger(day=NOW - timedelta(days=1), content=CONTENT)] * 100 + [ledger(content=CONTENT)]
    result, calls = await run_fixture(primary=rows if filtered else [], fallback=[] if filtered else rows)
    assert result.status == CheckinStatus.UNVERIFIED
    assert result.verification.reward_confirmed is None
    assert len([request for request in calls if request.url.path == SITE.checkin_log_path]) == 2
