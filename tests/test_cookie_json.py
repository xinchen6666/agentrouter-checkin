"""Browser JSON cookies preserve scope; malformed/ambiguous imports fail closed."""
import json

import httpx
import pytest
from sqlmodel import Session

from checkin_app.core.errors import SafeUserError
from checkin_app.core.services import AccountService
from checkin_app.infra.db import create_db_engine, init_db
from checkin_app.infra.models import AccountModel
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.session_codec import parse_session_input, validate_cookie_scopes
from checkin_app.providers.transport import AsyncSiteClient
from checkin_app.providers.types import BUILTIN_SITES


COOKIE = {"name":"session", "value":"browser-only-private-value", "domain":".anyrouter.top", "path":"/api",
          "secure":True, "hostOnly":False, "httpOnly":True, "sameSite":"lax", "expirationDate":4102444800}


@pytest.mark.parametrize("wrap", [lambda cookies: cookies, lambda cookies: {"cookies":cookies},
                                 lambda cookies: {"cookies":cookies, "origins":[{"localStorage":[{"name":"token","value":"ignored"}]}]}])
def test_browser_cookie_export_containers_preserve_rfc_attributes(wrap):
    state = parse_session_input(json.dumps(wrap([COOKIE, {"name":"api_user", "value":"42", "domain":"anyrouter.top", "path":"/"}])))
    assert state.cookies["session"] == COOKIE["value"] and state.api_user == "42"
    assert state.cookie_attributes["session"] == {"domain":".anyrouter.top", "path":"/api", "secure":True,
                                                "host_only":False, "httponly":True, "samesite":"lax", "expires":4102444800.0}
    assert "token" not in state.cookies
    validate_cookie_scopes(state.cookies, state.cookie_attributes, BUILTIN_SITES["anyrouter"].trusted_origins)


def test_simple_cookie_map_and_playwright_session_expiry():
    assert parse_session_input('{"session":"value","api_user":"2"}').cookies == {"session":"value", "api_user":"2"}
    state = parse_session_input(json.dumps([{**COOKIE, "expirationDate":-1, "hostOnly":True, "domain":"anyrouter.top"}]))
    assert "expires" not in state.cookie_attributes["session"]
    assert state.cookie_attributes["session"]["host_only"] is True


@pytest.mark.parametrize("data", [
    [COOKIE, {**COOKIE, "value":"different"}], [COOKIE, {**COOKIE, "path":"/"}], [COOKIE, {**COOKIE, "domain":"other.example"}],
    [{**COOKIE, "secure":"true"}], [{**COOKIE, "hostOnly":1}], [{**COOKIE, "name":"bad name"}],
    [{**COOKIE, "value":"line\nbreak"}], [{**COOKIE, "value":"a;b=c"}], [{**COOKIE, "path":"relative"}],
    [{**COOKIE, "expirationDate":float("inf")}], [{**COOKIE, "expirationDate":True}],
    [{**COOKIE, "expirationDate":10**400}], [{**COOKIE, "expirationDate":1893456000000}],
    [{**COOKIE, "expirationDate":-0.5}], [{**COOKIE, "expirationDate":float('nan')}],
    [{"name":"session", "value":123}], {"not_cookies":123}, "not json cookies", ["not an object"],
])
def test_ambiguous_or_malformed_cookie_json_never_flattens_or_echoes_values(data):
    raw = json.dumps(data)
    with pytest.raises(ValueError) as error:
        parse_session_input(raw if raw.startswith(("[", "{")) else "[invalid")
    assert COOKIE["value"] not in str(error.value) and "different" not in str(error.value)


def test_cookie_count_and_import_size_are_bounded():
    with pytest.raises(ValueError):
        parse_session_input(json.dumps([{"name":f"cookie{index}", "value":"x"} for index in range(257)]))
    with pytest.raises(ValueError):
        parse_session_input("session=" + "x"*32768)


def test_third_party_scopes_are_rejected_before_encrypted_account_save(tmp_path):
    engine = init_db(create_db_engine(tmp_path / "import.db"))
    factory = lambda: Session(engine, expire_on_commit=False)
    box = SecretBox(tmp_path / "key")
    accounts = AccountService(factory, box)
    try:
        state = parse_session_input(json.dumps([{**COOKIE, "domain":"linux.do"}]))
        with pytest.raises(SafeUserError) as error:
            accounts.create_account(name="wrong scope", site_key="anyrouter", credentials={"auth_type":"session", "cookies":state.cookies, "cookie_attributes":state.cookie_attributes})
        assert error.value.code == "invalid_cookie_scope"
        assert COOKIE["value"] not in error.value.public_message
        with factory() as session:
            assert session.get(AccountModel, 1) is None
        state = parse_session_input(json.dumps([COOKIE]))
        account = accounts.create_account(name="valid", site_key="anyrouter", credentials={"auth_type":"session", "cookies":state.cookies, "cookie_attributes":state.cookie_attributes})
        with factory() as session:
            stored = session.get(AccountModel, account["id"])
            payload = box.decrypt(stored.secret_cipher)
            assert COOKIE["value"].encode() not in stored.secret_cipher
            assert payload["cookie_attributes"]["session"]["expires"] == 4102444800.0
        assert COOKIE["value"] not in json.dumps(accounts.list_accounts(), default=str)
    finally:
        engine.dispose()


async def test_json_cookie_runtime_path_and_secure_scope_remain_enforced():
    state = parse_session_input(json.dumps([COOKIE]))
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"success":True})
    async with AsyncSiteClient(BUILTIN_SITES["anyrouter"], cookies=state.cookies, cookie_attributes=state.cookie_attributes,
                               transport=httpx.MockTransport(respond), use_httpx=True) as client:
        await client.get_json("/api/user/self")
        await client.get_json("/login")
    assert "session=" in requests[0].headers.get("cookie", "")
    assert "session=" not in requests[1].headers.get("cookie", "")
