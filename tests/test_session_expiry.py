"""Offline Session expiry metadata: fake credentials, clocks, provider and local SQLite."""
from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event, inspect
from sqlmodel import Session, select

from checkin_app.core.errors import SafeUserError
from checkin_app.core.runner import CheckinRunner, ExecutionPersistenceError
from checkin_app.core.scheduler import as_utc
from checkin_app.core.services import AccountService
from checkin_app.core.session_expiry import session_expiry
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.migrations import MigrationError
from checkin_app.infra.models import AccountModel, NotificationOutboxModel, RunLogModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.session_codec import parse_session_input
from checkin_app.providers.types import CheckinOutcome, CheckinStatus, SessionState

NOW = datetime(2026, 12, 12, 12, 1, 2, 345678, tzinfo=timezone(timedelta(hours=8)))
EXPIRY = datetime(2030, 1, 1, tzinfo=UTC)
PRIVATE = 'offline-cookie-only'


def bundle(**attrs):
    return {'auth_type': 'session', 'cookies': {'session': PRIVATE, 'waf': 'other'},
            'cookie_attributes': {'session': attrs, 'waf': {'expires': 1}}}


@pytest.fixture
def env(tmp_path):
    engine = init_db(create_db_engine(tmp_path / 'expiry.db'))
    box = SecretBox(tmp_path / 'key')
    factory = lambda: Session(engine, expire_on_commit=False)
    state = SimpleNamespace(engine=engine, box=box, factory=factory, now=NOW)
    state.accounts = AccountService(factory, box, clock=lambda: state.now)
    state.create = lambda payload: state.accounts.create_account(
        name='test', site_key='anyrouter', credentials=payload, jitter_seconds=0)
    try:
        yield state
    finally:
        engine.dispose()


def stored(env):
    with env.factory() as session:
        return session.get(AccountModel, 1)


@pytest.mark.parametrize('value,expected', [
    (0, datetime(1970, 1, 1, tzinfo=UTC)), (1893456000, EXPIRY), ('1893456000', EXPIRY),
    (1893456000.5, EXPIRY + timedelta(microseconds=500000)),
    ('Tue, 01 Jan 2030 00:00:00 GMT', EXPIRY), ('Tuesday, 01-Jan-30 00:00:00 GMT', EXPIRY),
    ('Tue Jan  1 00:00:00 2030', EXPIRY), ('Tue, 01-Jan-2030 00:00:00 GMT', EXPIRY),
    (None, None), (-1, None), (False, None), (True, None), (1893456000000, None),
    (float('inf'), None), (float('nan'), None), (10**1000, None), ([], None), ('', None),
    ('Tue, 31 Feb 2030 00:00:00 GMT', None), ('Tue, 01 Jan 2030 00:00:00', None),
    ('Tue, 01 Jan 2030 00:00:00 GMT extra', None), ('not a date', None),
])
def test_only_explicit_valid_expiry(value, expected):
    assert session_expiry('session', bundle(expires=value)) == expected


@pytest.mark.parametrize('value', ['', None, '  ', 1, False])
def test_empty_or_missing_cookie_and_other_cookies_are_not_session_proof(value):
    payload = bundle(expires=1)
    payload['cookies']['session'] = value
    assert session_expiry('session', payload) is None
    del payload['cookies']['session']
    assert session_expiry('session', payload) is None
    assert session_expiry('session', bundle()) is None
    assert session_expiry('session', {**bundle(), 'session_created_at': 1}) is None
    assert session_expiry('session', {**bundle(expires=1), 'auth_type': 'password'}) is None


@pytest.mark.parametrize('age,seconds', [('900', 900), ('0', 0), ('-42', 0)])
def test_import_and_replace_resolve_relative_age_only_once_without_broadening_scope(env, age, seconds):
    state = parse_session_input(
        f'Set-Cookie: session={PRIVATE}; Domain=anyrouter.top; Path=/api; Secure; HttpOnly; '
        f'SameSite=Lax; Expires=Tue, 01 Jan 2030 00:00:00 GMT; Max-Age={age}\n'
        'Set-Cookie: waf=other; Max-Age=5; Path=/')
    payload = dict(auth_type='session', cookies=state.cookies, cookie_attributes=state.cookie_attributes)
    original = deepcopy(payload)
    first = env.create(payload)
    for index in range(2):
        view = first if index == 0 else env.accounts.set_credentials(1, payload)
        expected = as_utc(env.now) + timedelta(seconds=seconds)
        assert view['session_expires_at'] == expected
        assert view['session_expiry'] == ('expiring' if seconds else 'expired')
        assert PRIVATE not in str(view)
        assert payload == original
        before = stored(env)
        encrypted = env.box.decrypt(before.secret_cipher)
        attrs = encrypted['cookie_attributes']
        assert attrs['session'] == {'domain': 'anyrouter.top', 'path': '/api', 'secure': True,
                                    'httponly': True, 'samesite': 'Lax', 'expires': expected.timestamp()}
        assert attrs['waf']['expires'] == env.now.timestamp() + 5
        assert 'max-age' not in attrs['waf']
        env.now += timedelta(hours=1)
        assert env.accounts.get_account(1)['session_expiry'] == 'expired'
        env.accounts.update_account(1, proxy_override='http://proxy.example:9999')
        env.accounts.update_account(1, tags='new', group_name='work')
        after = stored(env)
        assert before.session_expires_at == after.session_expires_at
        assert env.box.decrypt(after.secret_cipher)['cookie_attributes'] == attrs
    other = deepcopy(payload)
    other['cookie_attributes']['session']['domain'] = 'other.example'
    with pytest.raises(SafeUserError) as failure:
        env.accounts.set_credentials(1, other)
    assert failure.value.code == 'invalid_cookie_scope'
    assert stored(env).secret_cipher == after.secret_cipher


def test_replacement_unknown_non_session_and_public_list_never_decrypt(env, monkeypatch):
    view = env.create(bundle(expires=EXPIRY.timestamp()))
    assert view['session_expiry'] == 'known'
    assert as_utc(view['session_expires_at']) == EXPIRY
    with pytest.raises(ValueError):
        env.accounts.update_account(1, session_expires_at=EXPIRY)
    assert env.accounts.set_credentials(1, bundle())['session_expiry'] == 'unknown'
    assert stored(env).session_expires_at is None
    env.accounts.set_credentials(1, bundle(expires=0))
    for auth in ('password', 'access_token'):
        view = env.accounts.set_credentials(1, {**bundle(expires=1), 'auth_type': auth})
        assert view['session_expires_at'] is None and view['session_expiry'] == ''
    env.create(bundle(expires=EXPIRY.timestamp()))
    env.create(bundle())
    never = Mock(side_effect=AssertionError('public views must not decrypt'))
    monkeypatch.setattr(env.box, 'decrypt', never)
    env.accounts.clock = Mock(return_value=EXPIRY)
    rows = env.accounts.list_accounts(today='not_run')
    env.accounts.clock.assert_called_once_with()
    assert [row['session_expiry'] for row in rows] == ['', 'expired', 'unknown']
    assert PRIVATE not in str(rows)
    never.assert_not_called()


@pytest.mark.parametrize('auth,verified,clear', [
    ('session', True, False), ('session', True, True), ('session', False, False),
    ('password', True, False), ('access_token', True, False),
])
async def test_only_verified_rotation_replaces_session_deadline_in_result_transaction(env, auth, verified, clear):
    original = env.create({**bundle(expires=EXPIRY.timestamp()), 'auth_type': auth})
    rolling = SessionState(cookies={} if clear else {'session': 'rolled'}, verified=verified,
                           session_created_at=123, cookie_attributes={'session': {'max-age': 60, 'path': '/api'}})
    result = CheckinOutcome(CheckinStatus.SUCCESS, 'done', updated_session=rolling)
    provider = AsyncMock(return_value=result)
    runner = CheckinRunner(env.factory, env.box, clock=lambda: env.now, site_interval=(0, 0), run_checkin_fn=provider)
    await runner.execute(1)
    account = stored(env)
    expected = (env.now + timedelta(minutes=1)).astimezone(UTC)
    if not verified:
        assert as_utc(account.session_expires_at) == original['session_expires_at']
    elif auth == 'session' and not clear:
        assert as_utc(account.session_expires_at) == expected
    else:
        assert account.session_expires_at is None
    if verified and not clear:
        saved = env.box.decrypt(account.secret_cipher)
        assert saved['cookie_attributes'] == saved['session']['cookie_attributes']
        assert saved['session']['cookie_attributes']['session'] == {'expires': env.now.timestamp() + 60, 'path': '/api'}
        assert rolling.cookie_attributes['session'] == {'max-age': 60, 'path': '/api'}
    with env.factory() as session:
        outbox = session.exec(select(NotificationOutboxModel)).one()
        assert 'rolled' not in str(outbox.payload) and 'session_expires_at' not in str(outbox.payload)


async def test_rolling_failure_rolls_back_expiry_and_cipher(env):
    env.create(bundle(expires=EXPIRY.timestamp()))
    before = stored(env)
    result = CheckinOutcome(CheckinStatus.SUCCESS, 'ok', updated_session=SessionState(verified=True))
    runner = CheckinRunner(env.factory, env.box, clock=lambda: env.now, run_checkin_fn=AsyncMock(return_value=result))
    def fail(*args):
        raise RuntimeError('test interruption')
    event.listen(NotificationOutboxModel, 'before_insert', fail)
    try:
        with pytest.raises(ExecutionPersistenceError):
            await runner.execute(1)
    finally:
        event.remove(NotificationOutboxModel, 'before_insert', fail)
    row = stored(env)
    assert (row.session_expires_at, row.secret_cipher) == (before.session_expires_at, before.secret_cipher)
    with env.factory() as session:
        assert not session.exec(select(RunLogModel)).all()


def simulate_v7(env):
    with env.engine.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE accounts DROP COLUMN session_expires_at')
        conn.exec_driver_sql("UPDATE app_settings SET value='7' WHERE key='schema_version'")


def test_v7_optional_streamed_backfill_is_once_only_and_never_rewrites_or_logs(env, caplog):
    current = bundle(expires='Tue, 01 Jan 2030 00:00:00 GMT')
    legacy = [current] * 135 + [bundle(expires=42, **{'max-age': '20'}),
                               {**current, 'session': {**bundle(expires=1), 'verified': True}},
                               {**current, 'auth_type': 'password'}, {**current, 'auth_type': 'access_token'}]
    with env.factory() as session:
        for payload in legacy:
            session.add(AccountModel(name='legacy', site_key='anyrouter', auth_type=payload['auth_type'],
                                     secret_cipher=env.box.encrypt(payload)))
        session.add(AccountModel(name='damaged', site_key='anyrouter', secret_cipher=PRIVATE.encode()))
        session.commit()
        before = session.exec(select(AccountModel.secret_cipher).order_by(AccountModel.id)).all()
    simulate_v7(env)
    box = Mock(wraps=env.box)
    batches = []
    def track(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE accounts SET session_expires_at'):
            batches.append(len(parameters) if executemany else 1)
    event.listen(env.engine, 'before_cursor_execute', track)
    try:
        init_db(env.engine, box)
        init_db(env.engine, box)
    finally:
        event.remove(env.engine, 'before_cursor_execute', track)
    assert box.decrypt.call_count == len(legacy) - 2 + 1
    assert len(batches) >= 3 and max(batches) <= 64
    box.encrypt.assert_not_called()
    assert PRIVATE not in caplog.text
    with env.factory() as session:
        rows = session.exec(select(AccountModel).order_by(AccountModel.id)).all()
        assert before == [a.secret_cipher for a in rows]
        assert [as_utc(a.session_expires_at) if a.session_expires_at else None for a in rows] == [EXPIRY] * 135 + [
            None, datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC), None, None, None]
        assert session.connection().exec_driver_sql("SELECT value FROM app_settings WHERE key='schema_version'").scalar_one() == 8


@pytest.mark.parametrize('available', ['none', 'wrong'])
def test_metadata_upgrade_without_readable_key_does_not_change_old_credential_policy(env, available, tmp_path):
    env.create(bundle(expires=1))
    before = stored(env)
    simulate_v7(env)
    init_db(env.engine, None if available == 'none' else SecretBox(tmp_path / 'other.key'))
    init_db(env.engine, env.box)
    row = stored(env)
    assert row.session_expires_at is None and row.secret_cipher == before.secret_cipher


def test_v7_optional_backfill_sql_failure_rolls_back_upgrade(env):
    env.create(bundle(expires=1))
    simulate_v7(env)
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE accounts SET session_expires_at'):
            raise RuntimeError(PRIVATE)
    event.listen(env.engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(MigrationError) as error:
            init_db(env.engine, env.box)
        assert PRIVATE not in str(error.value)
    finally:
        event.remove(env.engine, 'before_cursor_execute', fail)
    with env.engine.connect() as conn:
        assert 'session_expires_at' not in {c['name'] for c in inspect(conn).get_columns('accounts')}
        assert conn.exec_driver_sql("SELECT value FROM app_settings WHERE key='schema_version'").scalar_one() == 7
    init_db(env.engine, env.box)
    assert as_utc(stored(env).session_expires_at) == datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)
