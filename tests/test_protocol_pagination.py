"""Offline regressions for bounded AgentRouter type=0 pagination and NewAPI reward/net-delta evidence."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import CheckinStatus, CredentialBundle, SiteSpec

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
AGENT_SITE = SiteSpec("agent-page", "Agent", "agentrouter", "https://agent-page.test", sign_in_path=None)
AGENT_CREDS = CredentialBundle("password", username="u@example.test", password="secret-pwd", api_user="7")
NEWAPI_SITE = SiteSpec("newapi-ev", "NewAPI", "newapi", "https://newapi-ev.test")
NEWAPI_CREDS = CredentialBundle("session", cookies={"session": "newapi-secret"}, api_user="7")
DAILY_CONTENT = "每日签到成功，增加额度 ＄25.000000 额度"


def _row(offset_seconds: int, *, kind: int = 2, quota=None, content: str | None = "模型消耗", uid: int | None = 7, row_id: int | None = None):
    item = {
        "created_at": (NOW - timedelta(seconds=offset_seconds)).timestamp(),
        "type": kind,
        "content": content,
    }
    if row_id is not None:
        item["id"] = row_id
    if quota is not None:
        item["quota"] = quota
    if uid is not None:
        item["user_id"] = uid
    return item


def _make_today_page(page_num: int, count: int = 100) -> list[dict]:
    """Generate monotonically descending today-only non-checkin consumption rows."""
    base = (page_num - 1) * 100
    return [_row(base + i + 1, kind=2, quota=100, row_id=10_000 - (base + i)) for i in range(count)]


async def _run_agentrouter(
    *,
    primary=None,
    pages=None,
    max_pages: int = 3,
    timeout_login: bool = False,
):
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        path = request.url.path
        if path == AGENT_SITE.login_api_path:
            if timeout_login:
                raise httpx.ReadTimeout("secret-pwd", request=request)
            return httpx.Response(
                200,
                json={"success": True, "data": {"id": 7, "checked_in": True}},
                headers={"Set-Cookie": "session=fresh-page-session; Path=/; Secure"},
            )
        if path == AGENT_SITE.user_info_path:
            return httpx.Response(200, json={"success": True, "data": {"id": 7, "quota": 50_000_000, "used_quota": 5_000_000}})
        if path == AGENT_SITE.checkin_log_path:
            assert request.method == "GET"
            assert request.url.params["page_size"] == "100"
            kind = request.url.params["type"]
            page = int(request.url.params["p"])
            if kind == "4":
                return httpx.Response(200, json={"success": True, "data": {"items": primary or []}})
            entry = (pages or {}).get(page, [])
            if isinstance(entry, int):
                return httpx.Response(entry)
            return httpx.Response(200, json={"success": True, "data": {"items": entry}})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with AsyncSiteClient(AGENT_SITE, transport=httpx.MockTransport(handler), backoff=0) as client:
        outcome = await AgentRouterProvider(AGENT_SITE, clock=lambda: NOW, max_pages=max_pages).checkin(client, AGENT_CREDS)
    log_calls = [(r.url.params["type"], int(r.url.params["p"])) for r in calls if r.url.path == AGENT_SITE.checkin_log_path]
    post_count = sum(r.method == "POST" for r in calls)
    return outcome, log_calls, post_count


@pytest.mark.parametrize("bad", [0, -1, 4, 10, True, False, "3", 2.0])
def test_agentrouter_max_pages_validation(bad):
    with pytest.raises(ValueError):
        AgentRouterProvider(AGENT_SITE, max_pages=bad)


async def test_agentrouter_prefers_type4_without_touching_type0():
    outcome, log_calls, posts = await _run_agentrouter(
        primary=[_row(10, kind=4, quota=0, content=DAILY_CONTENT, row_id=1)],
        pages={1: _make_today_page(1)},
    )
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.verification.reward_confirmed == 25.0
    assert outcome.extra["ledger_source"] == "ledger_type4"
    assert outcome.extra["reward_source"] == "ledger_content_usd"
    assert log_calls == [("4", 1)]
    assert posts == 1


async def test_agentrouter_type0_finds_award_on_page2_and_stops_early():
    page2 = _make_today_page(2, count=99) + [_row(250, kind=1, quota=0, content=DAILY_CONTENT, row_id=777)]
    outcome, log_calls, posts = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: page2, 3: _make_today_page(3)},
    )
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.verification.log_confirmed_today is True
    assert outcome.verification.reward_confirmed == 25.0
    assert outcome.verification.business_date == NOW.astimezone(ZoneInfo(AGENT_SITE.timezone)).date().isoformat()
    assert outcome.extra["ledger_source"] == "ledger_daily_checkin_content"
    assert outcome.extra["reward_source"] == "ledger_content_usd"
    assert log_calls == [("4", 1), ("0", 1), ("0", 2)]
    assert posts == 1


async def test_agentrouter_type0_finds_award_on_page3_with_positive_quota_precedence():
    page3 = _make_today_page(3, count=50) + [_row(350, kind=1, quota=5_000_000, content=DAILY_CONTENT, row_id=888)]
    outcome, log_calls, posts = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: _make_today_page(2), 3: page3},
    )
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.verification.reward_confirmed == 10.0
    assert outcome.extra["reward_source"] == "ledger_quota"
    assert log_calls == [("4", 1), ("0", 1), ("0", 2), ("0", 3)]
    assert posts == 1


async def test_agentrouter_type0_caps_at_three_pages_and_never_fetches_page4():
    page4 = [_row(450, kind=1, quota=0, content=DAILY_CONTENT, row_id=999)]
    outcome, log_calls, posts = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: _make_today_page(2), 3: _make_today_page(3), 4: page4},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    # Window exhausted at cap while oldest row is still today -> unknown (None), not false absence.
    assert outcome.verification.log_confirmed_today is None
    assert outcome.verification.reward_confirmed is None
    assert log_calls == [("4", 1), ("0", 1), ("0", 2), ("0", 3)]
    assert posts == 1


async def test_agentrouter_max_pages_one_disables_page2():
    page2 = [_row(250, kind=1, quota=0, content=DAILY_CONTENT, row_id=777)]
    outcome, log_calls, posts = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: page2},
        max_pages=1,
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is None
    assert log_calls == [("4", 1), ("0", 1)]
    assert posts == 1


async def test_agentrouter_stops_on_short_page():
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1, count=99), 2: [_row(250, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is False
    assert log_calls == [("4", 1), ("0", 1)]


async def test_agentrouter_stops_when_oldest_row_is_before_today():
    page1 = _make_today_page(1, count=99) + [_row(86400, kind=2, quota=100, row_id=50)]
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: page1, 2: [_row(250, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is False
    assert log_calls == [("4", 1), ("0", 1)]


@pytest.mark.parametrize("bad_row", [
    {"type": 2, "content": "missing-date"},
    {"type": 2, "content": "bool-date", "created_at": True},
    {"type": 2, "content": "nan-date", "created_at": "NaN"},
    "not-a-dict",
])
async def test_agentrouter_stops_on_missing_or_invalid_date(bad_row):
    page1 = _make_today_page(1, count=99) + [bad_row]
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: page1, 2: [_row(250, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is None
    assert log_calls == [("4", 1), ("0", 1)]


async def test_agentrouter_stops_on_non_monotonic_in_page_order():
    # Ascending order (older first, newer later) violates descending monotonicity.
    page1 = list(reversed(_make_today_page(1, count=100)))
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: page1, 2: [_row(250, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is None
    assert log_calls == [("4", 1), ("0", 1)]


async def test_agentrouter_stops_on_non_monotonic_cross_page_order():
    page1 = _make_today_page(1, count=100)  # offsets 1..100 (oldest = NOW - 100s)
    # Page 2 starts newer than page 1's oldest row (offset 50s > oldest -100s).
    page2 = [_row(50 + i, kind=2, quota=100, row_id=5000 - i) for i in range(100)]
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: page1, 2: page2, 3: [_row(350, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is None
    assert log_calls == [("4", 1), ("0", 1), ("0", 2)]


async def test_agentrouter_stops_on_duplicate_page_when_server_ignores_p():
    same_page = _make_today_page(1, count=100)
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: same_page, 2: same_page, 3: [_row(350, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is None
    assert log_calls == [("4", 1), ("0", 1), ("0", 2)]


async def test_agentrouter_stops_on_page2_error_without_fetching_page3():
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: 503, 3: [_row(350, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.log_confirmed_today is None
    assert log_calls == [("4", 1), ("0", 1), ("0", 2)]


async def test_agentrouter_login_timeout_verifies_across_pages_without_write_replay():
    page2 = [_row(250, kind=1, quota=0, content=DAILY_CONTENT, row_id=777)]
    outcome, log_calls, posts = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: page2},
        timeout_login=True,
    )
    assert outcome.status == CheckinStatus.ALREADY
    assert outcome.verification.write_uncertain is True
    assert outcome.verification.reward_confirmed == 25.0
    assert log_calls == [("4", 1), ("0", 1), ("0", 2)]
    assert posts == 1


async def test_agentrouter_page2_still_enforces_exact_wording_identity_and_invalid_quota():
    page2_bad = [
        _row(201, kind=1, quota=12_500_000, content="充值成功，增加额度 ＄25.000000 额度", row_id=1),
        _row(202, kind=1, quota=0, content=DAILY_CONTENT, uid=999, row_id=2),
    ]
    outcome, log_calls, _ = await _run_agentrouter(
        primary=[],
        pages={1: _make_today_page(1), 2: page2_bad, 3: [_row(350, kind=1, quota=0, content=DAILY_CONTENT)]},
    )
    assert outcome.status == CheckinStatus.UNVERIFIED
    assert outcome.verification.reward_confirmed is None
    # Foreign user row marked malformed -> stops immediately on page 2.
    assert log_calls == [("4", 1), ("0", 1), ("0", 2)]

    # Invalid negative quota on page 2 confirms presence but keeps reward unknown.
    page2_neg = [_row(203, kind=1, quota=-500_000, content=DAILY_CONTENT, uid=7, row_id=3)]
    outcome_neg, _, _ = await _run_agentrouter(primary=[], pages={1: _make_today_page(1), 2: page2_neg})
    assert outcome_neg.status == CheckinStatus.SUCCESS
    assert outcome_neg.verification.reward_confirmed is None


async def _run_newapi_checkin(
    *,
    before_quota: int = 50_000_000,
    before_used: int = 5_000_000,
    after_quota: int = 60_000_000,
    after_used: int = 7_500_000,
    after_status: int = 200,
    sign_status: int = 200,
    sign_payload=None,
    log_items=None,
    site: SiteSpec = NEWAPI_SITE,
):
    self_calls = 0

    def handler(request: httpx.Request):
        nonlocal self_calls
        if request.url.path == site.user_info_path:
            self_calls += 1
            if self_calls == 1:
                return httpx.Response(200, json={"success": True, "data": {"id": 7, "quota": before_quota, "used_quota": before_used}})
            return httpx.Response(after_status, json={"success": True, "data": {"id": 7, "quota": after_quota, "used_quota": after_used}})
        if request.url.path == site.sign_in_path:
            return httpx.Response(sign_status, json=sign_payload if sign_payload is not None else {"success": True})
        if request.url.path == site.checkin_log_path:
            payload = {"success": True, "data": {"items": log_items if log_items is not None else []}}
            return httpx.Response(200, text=json.dumps(payload, allow_nan=True), headers={"content-type": "application/json"})
        raise AssertionError(request.url)

    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler), backoff=0) as client:
        return await NewAPIProvider(site, clock=lambda: NOW).checkin(client, NEWAPI_CREDS)


@pytest.mark.parametrize("raw_zero", [0, 0.0, "0", "0.000000"])
async def test_newapi_explicit_valid_zero_quota_confirms_zero_reward(raw_zero):
    outcome = await _run_newapi_checkin(
        log_items=[{"created_at": NOW.timestamp(), "type": 4, "quota": raw_zero, "user_id": 7, "id": 1}],
    )
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.verification.log_confirmed_today is True
    assert outcome.verification.reward_confirmed == 0.0


@pytest.mark.parametrize("bad_quota", [None, -1, -500_000, "NaN", "Infinity", float("nan"), float("inf"), True, False, "invalid", {}])
async def test_newapi_missing_or_invalid_quota_remains_unknown(bad_quota):
    row = {"created_at": NOW.timestamp(), "type": 4, "user_id": 7, "id": 1}
    if bad_quota is not None:
        row["quota"] = bad_quota
    outcome = await _run_newapi_checkin(log_items=[row])
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.verification.log_confirmed_today is True
    assert outcome.verification.reward_confirmed is None


async def test_newapi_partial_unknown_dedup_and_foreign_user_rows():
    # Partial known + missing -> entire reward stays unknown.
    partial = await _run_newapi_checkin(log_items=[
        {"created_at": NOW.timestamp(), "type": 4, "quota": 500_000, "id": 1, "user_id": 7},
        {"created_at": (NOW - timedelta(seconds=1)).timestamp(), "type": 4, "id": 2, "user_id": 7},
    ])
    assert partial.status == CheckinStatus.SUCCESS
    assert partial.verification.reward_confirmed is None

    # Positive + explicit valid zero -> sum stays positive; exact duplicate row is deduplicated.
    dup_row = {"created_at": NOW.timestamp(), "type": 4, "quota": 500_000, "id": 1, "user_id": 7}
    combined = await _run_newapi_checkin(log_items=[
        dup_row,
        dict(dup_row),
        {"created_at": (NOW - timedelta(seconds=1)).timestamp(), "type": 4, "quota": 0, "id": 2, "user_id": 7},
    ])
    assert combined.status == CheckinStatus.SUCCESS
    assert combined.verification.reward_confirmed == 1.0

    # Foreign user_id row cannot confirm today's check-in.
    foreign = await _run_newapi_checkin(log_items=[
        {"created_at": NOW.timestamp(), "type": 4, "quota": 500_000, "id": 1, "user_id": 999},
    ])
    assert foreign.status == CheckinStatus.UNVERIFIED
    assert foreign.verification.log_confirmed_today is None
    assert foreign.verification.reward_confirmed is None


@pytest.mark.parametrize("bad_unit", [0, -500_000, float("nan"), float("inf"), True])
async def test_newapi_invalid_quota_per_unit_keeps_reward_unknown(bad_unit):
    site = replace(NEWAPI_SITE, quota_per_unit=bad_unit)
    async def handler(request):
        return httpx.Response(200, json={"success": True, "data": {"items": [{"created_at": NOW.timestamp(), "type": 4, "quota": 500_000}]}})
    async with AsyncSiteClient(site, transport=httpx.MockTransport(handler)) as client:
        found, reward = await NewAPIProvider(site, clock=lambda: NOW).checkin_log_evidence(client, api_user="7")
    assert found is True and reward is None


async def test_newapi_records_balance_net_delta_and_omits_when_after_missing():
    # before: quota=100, used=10 (total=110); after: quota=120, used=15 (total=135)
    # pool delta=+25, usage=5, net delta=+20
    outcome = await _run_newapi_checkin(
        before_quota=50_000_000, before_used=5_000_000,
        after_quota=60_000_000, after_used=7_500_000,
        log_items=[{"created_at": NOW.timestamp(), "type": 4, "quota": 12_500_000, "id": 1, "user_id": 7}],
    )
    assert outcome.status == CheckinStatus.SUCCESS
    assert outcome.balance_delta == 25.0
    assert outcome.verification.balance_delta == 25.0
    assert outcome.usage == 5.0
    assert outcome.extra["balance_net_delta"] == 20.0
    assert outcome.verification.reward_confirmed == 25.0

    # When balance_after fails, balance_net_delta must not be faked as 0.
    missing_after = await _run_newapi_checkin(
        after_status=503,
        log_items=[{"created_at": NOW.timestamp(), "type": 4, "quota": 500_000, "id": 1, "user_id": 7}],
    )
    assert missing_after.status == CheckinStatus.SUCCESS
    assert missing_after.balance_after is None
    assert "balance_net_delta" not in missing_after.extra

    # Positive balance_net_delta still never upgrades explicit sign-in failure.
    rejected = await _run_newapi_checkin(
        sign_payload={"success": False, "message": "拒绝"},
        log_items=[{"created_at": NOW.timestamp(), "type": 4, "quota": 500_000, "id": 1, "user_id": 7}],
    )
    assert rejected.status == CheckinStatus.FAILED
    assert rejected.extra["balance_net_delta"] == 20.0
