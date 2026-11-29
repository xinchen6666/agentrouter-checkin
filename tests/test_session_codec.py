"""D-03/D-07：会话导入、时间戳与统一日志脱敏回归。"""

import base64

import pytest

from checkin_app.providers.session_codec import decode_session_timestamp, parse_cookie_header, parse_curl, parse_session_input, redact, redact_data, redact_url


def test_cookie_header_separates_attributes():
    # D-03：domain/path 是属性，不能混进下一次 Cookie 请求头。
    parsed = parse_session_input("Cookie: session=abc=def; Domain=.anyrouter.top; Path=/api; Secure; HttpOnly; api_user=42; theme=dark")
    assert parsed.cookies == {"session": "abc=def", "api_user": "42", "theme": "dark"}
    assert parsed.cookie_attributes["session"] == {"domain": ".anyrouter.top", "path": "/api", "secure": True, "httponly": True}
    assert parsed.api_user == "42"
    assert parse_cookie_header("Cookie: a=1; Path=/; a=2") == {"a": "2"}


def test_curl_cookie_and_api_user():
    state = parse_curl("curl 'https://anyrouter.top/api/user/self' -H 'Cookie: session=abc; Domain=anyrouter.top; Path=/api' --header 'new-api-user: 123' -b 'acw_tc=def'")
    assert state.cookies == {"session": "abc", "acw_tc": "def"}
    assert state.api_user == "123"
    assert state.cookie_attributes["session"]["path"] == "/api"
    assert parse_session_input("curl https://anyrouter.top -b 'session=hello'").cookies == {"session": "hello"}


@pytest.mark.parametrize("value", ["1732800000|gob|signature", "1732800000%7Cgob%7Csignature", base64.urlsafe_b64encode(b"1732800000|payload|sig").decode().rstrip("=")])
def test_timestamp_known_formats(value):
    assert decode_session_timestamp(value) == 1732800000


@pytest.mark.parametrize("value", ["", "random-session", "99999999999999999999|data", "123456"])
def test_unknown_timestamp_is_none(value):
    assert decode_session_timestamp(value) is None


def test_redaction_for_json_headers_and_echoed_secrets():
    # D-07：密码和 session 不得出现在日志与 HttpTrace。
    secret = "private-passphrase"
    text = redact('{"password":"private-passphrase", "session":"session-value", "message":"echo private-passphrase"}', [secret])
    assert secret not in text
    assert "session-value" not in text
    assert redact("Cookie: session=top-secret; theme=dark") == "Cookie: ***"
    assert "abc123" not in redact("Authorization: Bearer abc123")
    assert "abc123" not in redact("session=abc123; Path=/")
    assert redact_data({"cookies": {"session": "value"}, "success": True}) == {"cookies": "***", "success": True}
    assert "oauth-code" not in redact_url("https://user:password@anyrouter.top/callback?code=oauth-code&x=ok")
    assert "user:" not in redact_url("https://user:password@anyrouter.top/")
