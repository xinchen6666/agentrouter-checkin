"""协议统一入口；D-06 单次执行，D-09 由异步传输管理主备域名。"""

from __future__ import annotations

from typing import Any

import httpx

from checkin_app.providers.agentrouter import AgentRouterProvider
from checkin_app.providers.newapi import NewAPIProvider
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import CheckinOutcome, CredentialBundle, SessionState, SiteSpec


def get_provider(site: SiteSpec) -> AgentRouterProvider | NewAPIProvider:
    """按已定稿 kind 分发；D-04 不通过站点显示名猜测协议。"""
    if site.kind == "agentrouter":
        return AgentRouterProvider(site)
    if site.kind in {"newapi", "anyrouter"}:
        return NewAPIProvider(site)
    raise ValueError(f"不支持的站点类型：{site.kind}")


async def run_checkin(
    site: SiteSpec,
    creds: CredentialBundle,
    *,
    session: SessionState | None = None,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    **client_options: Any,
) -> CheckinOutcome:
    """统一生命周期；D-03/D-06/D-09 纯数据输入，退出时关闭异步连接池。"""
    effective_proxy = proxy if proxy is not None else creds.proxy_override if creds.proxy_override is not None else site.proxy_url
    async with AsyncSiteClient(site, proxy=effective_proxy, transport=transport, **client_options) as client:
        return await get_provider(site).checkin(client, creds, session)


run_provider_checkin = run_checkin
