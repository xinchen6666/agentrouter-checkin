"""Check site health via authenticated Web requests with a fake upstream only."""
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
from sqlmodel import select

from checkin_app.core.site_health import SiteHealthService
from checkin_app.infra.models import RunLogModel, NotificationOutboxModel
from test_web_frontend import Elements
from test_web_routes import PRIVATE, post, web  # noqa: F401


PATH = '/sites/agentrouter/health'


def test_sites_read_is_offline_and_manual_post_returns_only_its_health_fragment(web):
    calls = []
    async def respond(request):
        calls.append(request)
        return httpx.Response(200, json={'data': {'system_name': PRIVATE, 'quota_per_unit': 10}})
    now = datetime(2026, 12, 11, 19, 3, 23, tzinfo=UTC)
    web.services.site_health = SiteHealthService(web.factory, web.box, clock=lambda: now, transport=httpx.MockTransport(respond))
    page = web.client.get('/sites')
    assert '仅手动检测' in page.text and '尚未检测' in page.text and not calls
    form, = [form for form in Elements(page.text).forms if form['attrs'].get('action') == PATH]
    assert form['attrs']['hx-target'] == '#site-health-agentrouter'
    assert [field['name'] for field in form['inputs']] == ['csrf_token']
    assert web.client.get(PATH).status_code == 405
    assert web.client.post(PATH).status_code == 403
    assert post(web, PATH, **{'X-Admin-Token': 'wrong'}).status_code == 401
    assert post(web, PATH, Origin='https://other.invalid').status_code == 403
    assert post(web, '/sites/missing/health').status_code == 404
    assert not calls
    result = post(web, PATH, {'url': 'https://ignored.invalid'})
    assert result.status_code == 200 and 'id="site-health-agentrouter"' in result.text
    assert 'site-list' not in result.text and '可达' in result.text and 'HTTP 200' in result.text
    assert '2026-12-12 03:03:23' in result.text and '换算与本地配置不一致' in result.text
    assert PRIVATE not in result.text and len(calls) == 1
    assert calls[0].method == 'GET' and calls[0].url.path == '/api/status' and calls[0].url.host != 'ignored.invalid'
    assert 'cookie' not in calls[0].headers and 'authorization' not in calls[0].headers
    assert '换算与本地配置不一致' in web.client.get('/sites').text
    redirect = web.client.post(PATH, data={'csrf_token': web.client.cookies['checkin_csrf']}, follow_redirects=False)
    assert redirect.status_code == 303 and redirect.headers['location'] == '/sites'
    web.sites.update_site_runtime('agentrouter', enabled=False)
    assert '已停用，不检测' in web.client.get('/sites').text
    assert post(web, PATH).status_code == 422 and len(calls) == 1
    web.provider.assert_not_called()
    with web.factory() as session:
        for model in (RunLogModel, NotificationOutboxModel):
            assert not session.exec(select(model)).all()


def test_sites_show_stale_failure_and_only_whitelisted_data(web):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    snapshot = dict(status='upstream_error', checked_at=now, http_status=502, latency_ms=65,
                    last_success_at=now, consecutive_failures=2, quota_mismatch=False, stale=True, detail=PRIVATE)
    health = web.services.site_health = Mock()
    health.list_results.return_value = {'agentrouter': snapshot}
    health.check = AsyncMock(side_effect=RuntimeError(PRIVATE))
    web.settings.site_health_enabled = True
    page = web.client.get('/sites')
    assert all(text in page.text for text in ['每 30 分钟自动检测', '服务端异常', '结果已过期', '65 ms',
                                                 'HTTP 502', '连续异常 2 次', '上次可达'])
    assert PRIVATE not in page.text
    health.list_results.assert_called_once()
    health.check.assert_not_called()
    failed = post(web, PATH)
    assert failed.status_code == 503 and PRIVATE not in failed.text
    health.check.assert_awaited_once_with('agentrouter')
    web.provider.assert_not_called()
