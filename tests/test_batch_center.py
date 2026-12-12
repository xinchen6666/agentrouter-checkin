"""Read-only, bounded views of the durable batch ledger (offline)."""
from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from html import unescape

from sqlalchemy import event

from checkin_app.infra.batches import BatchItemModel, BatchRunModel
from test_web_routes import PRIVATE, add, web  # noqa: F401 -- isolated TestClient and service fixture

NOW = datetime(2026, 12, 12, 4, 1, tzinfo=UTC)
HX = {"HX-Request": "true"}


def seed(session, identifier, *, trigger="manual", status="completed", account_id=None, site_key=None):
    session.add(BatchRunModel(id=identifier, request_key=hashlib.sha256(identifier.encode()).hexdigest(),
                              status=status, trigger=trigger, created_at=NOW,
                              finished_at=NOW if status in ("completed", "interrupted") else None,
                              scope={"account_id": account_id, "site_key": site_key, "private": PRIVATE}))
    session.flush()


def item(session, job_id, account_id, result="success", *, status="completed", reward=None):
    session.add(BatchItemModel(batch_id=job_id, account_id=account_id, site_key="agentrouter", status=status,
                               started_at=NOW if status != "queued" else None,
                               finished_at=NOW if status in ("completed", "interrupted") else None,
                               result={"status": result, "message": PRIVATE, "run_id": 7777777, "private": PRIVATE,
                                       "reward": reward or 0, "reward_known": reward is not None} if result else None))


def test_empty_center_permissions_validation_and_navigation(web):
    for path in ("/batches", "/batches/missing/detail"):
        assert web.client.get(path, headers={"X-Admin-Token": "wrong"}).status_code == 401
        assert web.client.post(path).status_code == 405
    for path in ("/batches?page=0", "/batches?page=1000001", "/batches?trigger=other", "/batches?status=failed",
                 "/batches/missing/detail?page=-1"):
        assert web.client.get(path).status_code == 422
    assert not web.checkin_spy.mock_calls
    assert web.client.get("/batches/missing/detail").status_code == 404
    page = web.client.get("/batches")
    assert page.status_code == 200 and 'href="/batches" aria-current="page"' in page.text
    assert 'id="batch-filters"' in page.text and 'method="get" action="/batches"' in page.text
    assert "暂无已受理的批次" in page.text and "hx-trigger=" not in page.text
    assert web.client.get("/accounts").text.count('href="/batches"') >= 2
    assert "'unsafe-inline'" not in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    web.provider.assert_not_awaited()


def test_history_combines_filters_orders_ties_and_clamps_stale_pages(web):
    with web.factory() as session:
        for i in range(21):
            seed(session, f"job-{i:02d}", trigger="bot", site_key="agentrouter")
        seed(session, "running-bot", trigger="bot", status="running")
        seed(session, "completed-manual")
        session.commit()
    path = "/batches?status=completed&trigger=bot"
    html = web.client.get(path).text
    assert re.findall(r'data-batch-id="([^"]+)"', html) == [f"job-{i:02d}" for i in range(20, 0, -1)]
    assert 'value="bot" selected' in html and 'value="completed" selected' in html
    assert "站点 agentrouter" in html and "共 21 条" in html and "每 5 秒" not in html
    assert 'rel="prev"' not in html and 'href="/batches/job-20/detail"' in html
    link = unescape(re.search(r'rel="next" href="([^"]+)"', html).group(1))
    second = web.client.get(link, headers=HX).text
    assert "<html" not in second and 'id="batch-history"' in second and 'id="batch-filters"' not in second
    assert 'data-batch-id="job-00"' in second and second.count('data-batch-id=') == 1
    assert 'rel="next"' not in second and 'rel="prev"' in second
    assert second == web.client.get(path + "&page=100", headers=HX).text
    assert "没有匹配的批次" in web.client.get("/batches?trigger=catchup").text
    assert "无可执行账号" in web.client.get("/batches/job-00/detail").text
    web.provider.assert_not_awaited()


def test_live_polls_read_one_page_of_items_and_never_write_or_replay(web):
    with web.factory() as session:
        engine = session.get_bind()
        seed(session, "live", status="running")
        for account_id in range(102, 0, -1):
            if account_id < 101:
                item(session, "live", account_id, reward=0 if account_id == 1 else 1)
            else:
                item(session, "live", account_id, None, status="running" if account_id == 101 else "queued")
        session.commit()
    sql = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        sql.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        for path, selector in (("/batches?status=running&trigger=manual&page=1", "batch-history"),
                               ("/batches/live/detail?page=3", "batch-detail")):
            for headers in ({}, HX, HX):
                sql.clear()
                response = web.client.get(path, headers=headers)
                assert response.status_code == 200
                html = response.text
                assert f'id="{selector}"' in html and ('<html' not in html) == bool(headers)
                assert f'hx-get="{path}"' in unescape(html) and 'hx-trigger="every 5s"' in html
                assert "100 / 102" in html and 'id="batch-progress"' not in html and 'hx-post=' not in html
                assert all(query.startswith(("SELECT", "BEGIN")) for query in sql)
                assert sum(query.startswith("SELECT") for query in sql) == 3
                assert "request_key" not in " ".join(sql) and "FROM accounts" not in " ".join(sql)
                assert "GROUP BY batch_items.batch_id" in " ".join(sql)
                if selector == "batch-detail":
                    assert re.findall(r'data-batch-item="(\d+)"', html) == ["101", "102"]
                    assert 'rel="next"' not in html and '/detail?page=2' in html
                    assert "$99.00" in html and "成功 100" in html and "LIMIT" in sql[-1]
                else:
                    assert "data-batch-item" not in html and "全部可执行账号" in html
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert not web.checkins._batches._tasks
    web.checkin_spy.submit_batch.assert_not_called()
    web.checkin_spy.get_batch.assert_not_called()
    web.checkin_spy.list_batches.assert_not_called()
    web.provider.assert_not_awaited()
    # Settle only the fixture, then the next poll should automatically disarm.
    with web.factory() as session:
        session.get(BatchRunModel, "live").status = "completed"
        session.commit()
    assert "hx-trigger" not in web.client.get("/batches/live/detail?page=3", headers=HX).text
    assert "hx-trigger" not in web.client.get("/batches?status=running", headers=HX).text


def test_detail_only_returns_public_snapshot_even_after_account_id_reuse(web):
    identifier = add(web)["id"]
    with web.factory() as session:
        seed(session, "archived", status="interrupted", account_id=identifier)
        item(session, "archived", identifier, status="interrupted", result="interrupted")
        seed(session, "mixed")
        item(session, "mixed", 3, "already", reward=0)
        item(session, "mixed", 4, PRIVATE)
        item(session, "mixed", 5, "failed")
        session.commit()
    web.accounts.delete_account(identifier)
    replacement = web.accounts.create_account(name="replacement-name", site_key="anyrouter", credentials={"auth_type": "session"})
    assert replacement["id"] == identifier
    for job in ("archived", "mixed"):
        page = web.client.get(f"/batches/{job}/detail").text
        summary = web.checkins.get_batch_detail(job)
        assert "<html" in page and 'id="batch-detail"' in page and 'hx-trigger="every' not in page
        for secret in (PRIVATE, hashlib.sha256(job.encode()).hexdigest(), "7777777", "request_key", "replacement-name",
                       "anyrouter", f"/accounts/{identifier}/history"):
            assert secret not in page and secret not in repr(summary)
        if job == "archived":
            assert f"单账号 #{identifier}" in page and "agentrouter" in page
            assert "已中断" in page and "金额未确认" in page and "$0.00" not in page
        else:
            assert "$0.00" in page and "待核验" in page and "已签" in page and "失败" in page
            assert summary["job"]["reward_known"] == 1
    web.provider.assert_not_awaited()
