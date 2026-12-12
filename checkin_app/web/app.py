"""FastAPI/Jinja2/HTMX routes using the shared application services only."""

from __future__ import annotations

import hashlib
import hmac
import html
import inspect
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Form, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from checkin_app.core.errors import SafeUserError
from checkin_app.core.issues import IssueKind
from checkin_app.core.reports import PAGE_SIZE as REPORT_PAGE_SIZE
from checkin_app.core.selection import MAX_SELECTED
from checkin_app.notify.formatter import status_label
from checkin_app.providers.session_codec import parse_session_input
from checkin_app.web import runtime as assembly
from checkin_app.web.assets import AssetURLs, IMMUTABLE_CACHE_CONTROL, StaticAssets, merge_vary
from checkin_app.web.runtime import InstanceLock, WebServices
from checkin_app.web.schedules import ScheduleInput, schedule_view
from checkin_app.web.session import (SESSION_COOKIE, AdminCredentials, LoginRateLimiter,
                                     SessionSigner)
from checkin_app.web.settings import WebSettings
from checkin_app.web.timefmt import display_schedule_time, display_time

_ROOT = Path(__file__).parent
_CSRF_COOKIE = "checkin_csrf"
TodayFilter = Literal["", "success", "failed", "unverified", "manual_required", "not_run"]
SiteFilter = Annotated[str, Query(max_length=64)]
_LOG = logging.getLogger(__name__)


def _status_tone(status: str | None) -> str:
    if status in {"success", "already"}:
        return "ok"
    if status in {"unverified", "manual_required"}:
        return "warn"
    if status == "failed":
        return "danger"
    return "neutral"


class WebError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status, self.message = status, message


class CredentialInput(BaseModel):
    auth_type: Literal["password", "session", "access_token"] = "session"
    username: str = Field(default="", max_length=512)
    password: str = Field(default="", max_length=8192, repr=False)
    cookie_input: str = Field(default="", max_length=32768, repr=False)
    api_user: str = Field(default="", max_length=128)
    access_token: str = Field(default="", max_length=8192, repr=False)

    def credentials(self) -> dict:
        if self.auth_type == "password":
            if not self.username.strip() or not self.password:
                raise WebError(422, "请输入登录用户名和密码。")
            return {"auth_type": "password", "username": self.username.strip(), "password": self.password}
        if self.auth_type == "access_token":
            if not self.access_token.strip():
                raise WebError(422, "请输入访问令牌。")
            return {"auth_type": "access_token", "access_token": self.access_token.strip()}
        try:
            state = parse_session_input(self.cookie_input)
        except (ValueError, TypeError):
            raise WebError(422, "Cookie、curl 或浏览器 JSON 格式无效，请检查后重试。") from None
        if not state.cookies:
            raise WebError(422, "未解析到 Cookie，请粘贴请求头、curl 或浏览器 JSON 导出。")
        return {"auth_type": "session", "cookies": state.cookies, "cookie_attributes": state.cookie_attributes,
                "api_user": self.api_user.strip() or state.api_user}


class CredentialReplaceInput(CredentialInput):
    expected_selection: str = Field(default="", max_length=85)
    proxy_override: str = Field(default="", max_length=512, repr=False)
    clear_proxy: bool = False


class AccountInput(CredentialInput, ScheduleInput):
    name: str = Field(min_length=1, max_length=120)
    site_key: str = Field(min_length=1, max_length=64)
    cron_expr: str = Field(default="0 1 * * *", max_length=120)
    jitter_seconds: int = Field(default=1800, ge=0, le=86400)
    note: str = Field(default="", max_length=2000)
    group_name: str = Field(default="", max_length=64)
    tags: str = Field(default="", max_length=256)
    proxy_override: str = Field(default="", max_length=512, repr=False)


class AccountEditInput(ScheduleInput):
    expected_selection: str = Field(default="", max_length=85)
    name: str = Field(min_length=1, max_length=120)
    cron_expr: str = Field(max_length=120)
    jitter_seconds: int = Field(ge=0, le=86400)
    note: str = Field(default="", max_length=2000)
    group_name: str = Field(default="", max_length=64)
    tags: str = Field(default="", max_length=256)
    proxy_override: str = Field(default="", max_length=512, repr=False)
    clear_proxy: bool = False


class BindingInput(BaseModel):
    platform: Literal["feishu", "telegram"]
    user_id: str = Field(min_length=1, max_length=256)


class ConsumeInput(BindingInput):
    code: str = Field(min_length=1, max_length=256, repr=False)
    chat_id: str = Field(min_length=1, max_length=256)
    is_admin: bool = False


class NotificationInput(BaseModel):
    name: str = Field(default="", max_length=120)
    kind: Literal["feishu_hook", "feishu_app", "telegram"]
    enabled: Literal["true", "false"] = "true"
    strategy: Literal["always", "fail_only", "on_change"] = "always"
    daily_mode: Literal["off", "extra", "only"] | None = None
    daily_time: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    app_id: str = Field(default="", max_length=256)
    chat_id: str = Field(default="", max_length=256)
    open_id: str = Field(default="", max_length=256)
    message_type: Literal["text", "interactive", "card"] = "text"
    webhook_url: str = Field(default="", max_length=8192, repr=False)
    secret: str = Field(default="", max_length=8192, repr=False)
    app_secret: str = Field(default="", max_length=8192, repr=False)
    token: str = Field(default="", max_length=8192, repr=False)
    proxy_url: str = Field(default="", max_length=512, repr=False)
    clear_fields: list[Literal["webhook_url", "secret", "app_secret", "token", "proxy_url"]] = Field(default_factory=list)
    expected_revision: str = Field(default="", max_length=64)

    def values(self) -> dict:
        fields = {"feishu_hook": ("message_type", "webhook_url", "secret"),
                  "feishu_app": ("app_id", "chat_id", "open_id", "message_type", "app_secret"),
                  "telegram": ("chat_id", "token", "proxy_url")}[self.kind]
        result = {key: getattr(self, key) for key in ("name", "kind", "strategy", *fields)}
        result.update(enabled=self.enabled == "true", clear_fields=self.clear_fields)
        if self.daily_mode is not None:
            result["daily_mode"] = self.daily_mode
        if self.daily_time is not None:
            result["daily_time"] = self.daily_time
        if self.expected_revision:
            result["expected_revision"] = self.expected_revision
        return result


class InvitationInput(BaseModel):
    platform: Literal["feishu", "telegram"]


class SiteInput(BaseModel):
    key: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["newapi", "anyrouter", "agentrouter"] = "newapi"
    base_url: str = Field(min_length=1, max_length=512)
    timezone: str = Field(default="Asia/Shanghai", max_length=120)
    backup_urls_text: str = Field(default="", max_length=8192)
    proxy_url: str = Field(default="", max_length=512, repr=False)
    clear_proxy: bool = False
    logout_method: Literal["GET", "POST"] = "GET"


class SiteRuntimeInput(BaseModel):
    proxy_url: str = Field(default="", max_length=512, repr=False)
    clear_proxy: bool = False
    logout_method: Literal["GET", "POST"] = "GET"
    enabled: Literal["true", "false"] = "true"


def _equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _origin(value: str) -> tuple | None:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            return None
        return parsed.scheme.lower(), parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)
    except (ValueError, UnicodeError):
        return None


async def _service(method, *args, **kwargs):
    try:
        if inspect.iscoroutinefunction(method):
            return await method(*args, **kwargs)
        result = await run_in_threadpool(method, *args, **kwargs)
        return await result if inspect.isawaitable(result) else result
    except SafeUserError as exc:
        raise WebError(422, exc.public_message) from None
    except LookupError:
        raise WebError(404, "未找到对应账号或站点。") from None
    except ValueError:
        raise WebError(422, "配置无效或账号正在运行，请检查字段并稍后重试。") from None
    except Exception:
        # Never echo arbitrary provider/DB/secret parsing exception messages.
        _LOG.warning("Web service operation failed")
        raise WebError(503, "操作暂时失败，请稍后重试。") from None


def create_app(settings: WebSettings | None = None, *, services: WebServices | None = None) -> FastAPI:
    """Create a side-effect-free app; own DB and background jobs in lifespan.

    Inject public service facades for isolated route tests. Production assembly
    always acquires the single-instance lock before touching the database.
    """
    settings = settings or WebSettings()
    csrf_key = secrets.token_bytes(32)
    templates = Jinja2Templates(directory=str(_ROOT / "templates"))
    asset_urls = AssetURLs(_ROOT / "static")
    templates.env.globals["static_url"] = asset_urls
    templates.env.globals["status_label"] = status_label
    templates.env.globals["status_tone"] = _status_tone
    templates.env.globals["schedule_view"] = schedule_view
    templates.env.filters["display_time"] = display_time
    templates.env.filters["display_schedule_time"] = display_schedule_time
    templates.env.globals["request_id"] = lambda: secrets.token_hex(16)
    templates.env.globals["selection_limit"] = MAX_SELECTED

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.ready = False
        if not settings.configured_token().strip():
            # [DECISION] a missing token is fail-closed, including readiness;
            # no scheduler/Bot is allowed to mutate data behind a closed UI.
            yield
            return
        if services is not None:
            app.state.services = services
            sync_admin_auth(services)
            app.state.ready = True
            try:
                yield
            finally:
                app.state.ready = False
                stop = getattr(services.checkin_service, "stop", None)
                if stop is not None:
                    await _service(stop)
            return
        lock = InstanceLock(settings.instance_lock_path)
        lock.acquire()
        runtime = None
        try:
            runtime = assembly.build_runtime(settings)
            app.state.runtime, app.state.services = runtime, runtime.services
            sync_admin_auth(runtime.services)
            if settings.background_tasks_enabled:
                await runtime.start()
            app.state.ready = True
            yield
        finally:
            app.state.ready = False
            try:
                if runtime is not None:
                    await runtime.stop()
            finally:
                lock.release()

    app = FastAPI(title="签到管理", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings, app.state.ready = settings, False
    if services is not None:
        app.state.services = services

    def signed_csrf() -> str:
        nonce = secrets.token_urlsafe(24)
        signature = hmac.new(csrf_key, nonce.encode("ascii"), hashlib.sha256).hexdigest()
        return nonce + "." + signature

    def valid_csrf(value: str) -> bool:
        if len(value) > 256 or "." not in value:
            return False
        nonce, signature = value.rsplit(".", 1)
        expected = hmac.new(csrf_key, nonce.encode("utf-8"), hashlib.sha256).hexdigest()
        return _equal(signature, expected)

    login_enabled = settings.login_enabled()
    signer = SessionSigner(csrf_key, ttl_seconds=settings.session_ttl_seconds)
    admin_auth = (AdminCredentials(settings.admin_username.strip(), settings.configured_password_hash().strip())
                  if login_enabled else None)
    limiter = LoginRateLimiter()

    def sync_admin_auth(svc: WebServices) -> None:
        if not login_enabled or admin_auth is None:
            return
        store = getattr(svc, "admin_auth_store", None)
        if store is None:
            return
        loaded_user, loaded_hash = store.load(
            settings.admin_username.strip(), settings.configured_password_hash().strip()
        )
        admin_auth.update(loaded_user, loaded_hash)
    # Login page assets only; every business route stays strictly authenticated.
    _LOGIN_PATHS = {"/login", "/logout"}
    _PUBLIC_ASSETS = {"theme.js", "login.js", "favicon.svg", "app.css"}

    def secure_cookie(request: Request) -> bool:
        return bool(settings.public_base_url and settings.public_base_url.startswith("https://")) or request.url.scheme == "https"

    def login_redirect(request: Request) -> RedirectResponse:
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        response = RedirectResponse("/login?next=" + quote(target, safe=""), status_code=303)
        return response

    @app.middleware("http")
    async def proxy_auth(request: Request, call_next):
        token = settings.configured_token()
        path = request.url.path
        public_health = path == "/healthz" and request.method == "GET"
        login_route = login_enabled and path in _LOGIN_PATHS
        login_asset = login_enabled and path.startswith("/static/") and path[len("/static/"):].split("?")[0] in _PUBLIC_ASSETS
        authenticated = False
        supplied = request.headers.getlist("x-admin-token")
        proxy_ok = len(supplied) == 1 and _equal(supplied[0], token) if token.strip() else False
        session = signer.verify(request.cookies.get(SESSION_COOKIE, "")) if login_enabled else None
        if not public_health and not token.strip():
            response = JSONResponse({"detail": "ADMIN_TOKEN is not configured"}, status_code=503)
        elif not public_health and not login_route and not login_asset and not proxy_ok and session is None:
            if login_enabled:
                # A partial HTMX swap must never embed the login page: tell the
                # client to navigate the whole window instead.
                if request.headers.get("hx-request") == "true":
                    response = Response("", status_code=401, headers={"HX-Redirect": "/login"})
                else:
                    response = login_redirect(request)
            else:
                response = JSONResponse({"detail": "Administrator authentication required"}, status_code=401)
        else:
            authenticated = not public_health and not login_route
            old_csrf = request.cookies.get(_CSRF_COOKIE, "")
            request.state.csrf_token = old_csrf if valid_csrf(old_csrf) else signed_csrf()
            request.state.identity = session.username if session else ("proxy" if proxy_ok else None)
            if request.method not in {"GET", "HEAD", "OPTIONS"} and len(await request.body()) > 65536:
                response = JSONResponse({"detail": "Request body is too large"}, status_code=413)
            else:
                response = await call_next(request)
            static_response = (request.method in {"GET", "HEAD"} and response.status_code in {200, 304}
                               and bool(getattr(request.state, "static_asset", None)))
            if not public_health and not static_response and old_csrf != request.state.csrf_token:
                response.set_cookie(_CSRF_COOKIE, request.state.csrf_token, httponly=True, secure=secure_cookie(request), samesite="strict", path="/")
        static_asset = getattr(request.state, "static_asset", None)
        real_static = (authenticated and request.method in {"GET", "HEAD"}
                       and response.status_code in {200, 304} and bool(static_asset))
        cache_control = (IMMUTABLE_CACHE_CONTROL if real_static and static_asset["version_matches"] else "no-store")
        if real_static and "set-cookie" in response.headers:
            # Cacheable assets never refresh CSRF (nor retain downstream cookies).
            del response.headers["set-cookie"]
        response.headers.update({
            "Cache-Control": cache_control, "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        })
        merge_vary(response.headers, "HX-Request", "Cookie")
        return response

    def render(request: Request, name: str, *, status_code: int = 200, headers: dict | None = None, **context):
        is_authed = bool(getattr(request.state, "identity", None))
        return templates.TemplateResponse(request=request, name=name, context={
            "csrf_token": request.state.csrf_token, "active": request.url.path,
            "admin_username": admin_auth.username if (admin_auth and is_authed) else None,
            "login_enabled": login_enabled, "login_page": name == "login.html", **context,
        }, status_code=status_code, headers=headers)

    def get_services(request: Request) -> WebServices:
        result = getattr(request.app.state, "services", None)
        if result is None:
            raise WebError(503, "应用尚未就绪。")
        return result

    async def csrf(request: Request) -> None:
        sec_fetch_site = request.headers.get("sec-fetch-site")
        if sec_fetch_site == "cross-site":
            raise WebError(403, "请求来源无效，请刷新页面后重试。")
        origin = request.headers.get("origin")
        expected = settings.public_base_url or f"{request.url.scheme}://{request.url.netloc}"
        # Some browsers/extensions send Origin: null on native same-origin form POSTs
        # (for example after a cached no-referrer response); accept null only when
        # Sec-Fetch-Site explicitly confirms same-origin, still requiring valid CSRF.
        if origin is not None and not (origin == "null" and sec_fetch_site == "same-origin"):
            if _origin(origin) is None or _origin(origin) != _origin(expected):
                raise WebError(403, "请求来源无效，请刷新页面后重试。")
        cookie = request.cookies.get(_CSRF_COOKIE, "")
        submitted = request.headers.get("x-csrf-token")
        if submitted is None:
            submitted = (await request.form()).get("csrf_token", "")
        if not isinstance(submitted, str) or not valid_csrf(cookie) or not _equal(cookie, submitted):
            raise WebError(403, "安全校验已过期，请刷新页面后重试。")

    @app.exception_handler(WebError)
    async def web_error(request: Request, exc: WebError):
        fragment = request.headers.get("hx-request") == "true"
        if not fragment and login_enabled and request.url.path == "/login":
            return render(request, "login.html", status_code=exc.status, next_path="/", login_error=exc.message)
        return render(request, "_error.html" if fragment else "error.html", status_code=exc.status,
                      headers={"HX-Retarget": "#flash", "HX-Reswap": "innerHTML"}, message=exc.message)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # FastAPI's default validation JSON includes submitted values, including
        # passwords. Return only a stable description without input/exception.
        return await web_error(request, WebError(422, "表单字段无效，请检查必填项和输入范围。"))

    @app.get("/healthz")
    async def health():
        ready = app.state.ready and bool(settings.configured_token().strip())
        return JSONResponse({"status": "ok" if ready else "unavailable"}, status_code=200 if ready else 503)

    def safe_next(value: str) -> str:
        """Only same-site absolute paths; blocks open redirects and scheme hops."""
        if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
            return "/"
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            return "/"
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: Annotated[str, Query(max_length=512)] = "/"):
        if not login_enabled:
            raise WebError(404, "未找到对应页面。")
        if signer.verify(request.cookies.get(SESSION_COOKIE, "")) is not None:
            return RedirectResponse(safe_next(next), status_code=303)
        return render(request, "login.html", next_path=safe_next(next), login_error="")

    @app.post("/login")
    async def login_submit(request: Request, username: Annotated[str, Form(max_length=256)] = "",
                           password: Annotated[str, Form(max_length=1024)] = "",
                           next: Annotated[str, Form(max_length=512)] = "/"):
        if not login_enabled:
            raise WebError(404, "未找到对应页面。")
        await csrf(request)
        client_key = request.client.host if request.client else "unknown"
        if limiter.blocked(client_key):
            return render(request, "login.html", next_path=safe_next(next), status_code=429,
                          login_error="尝试过于频繁，请稍后再试。")
        limiter.record(client_key)
        # One vague message for every failure: never reveal which half was wrong.
        if not username.strip() or not password or not admin_auth.verify(username.strip(), password):
            return render(request, "login.html", next_path=safe_next(next), status_code=401,
                          login_error="管理员账号或密码不正确。")
        limiter.reset(client_key)
        response = RedirectResponse(safe_next(next), status_code=303)
        response.set_cookie(SESSION_COOKIE, signer.issue(username.strip()), httponly=True,
                            secure=secure_cookie(request), samesite="strict", path="/",
                            max_age=settings.session_ttl_seconds)
        # A fresh session must not inherit a pre-login CSRF token.
        response.delete_cookie(_CSRF_COOKIE, path="/")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        await csrf(request)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(_CSRF_COOKIE, path="/")
        return response

    @app.post("/admin/password")
    async def change_admin_password(
        request: Request,
        current_password: Annotated[str, Form(max_length=1024)] = "",
        new_username: Annotated[str, Form(max_length=64)] = "",
        new_password: Annotated[str, Form(max_length=1024)] = "",
        confirm_password: Annotated[str, Form(max_length=1024)] = "",
    ):
        if not login_enabled or admin_auth is None:
            raise WebError(404, "未启用管理员账号登录。")
        await csrf(request)
        if not current_password or not await run_in_threadpool(admin_auth.verify, admin_auth.username, current_password):
            raise WebError(422, "当前密码不正确。")
        target_username = new_username.strip() or admin_auth.username
        if (not target_username or len(target_username) > 64 or "~" in target_username
                or any(ch.isspace() or ord(ch) < 0x20 for ch in target_username)):
            raise WebError(422, "管理员账号名不能包含空白或特殊控制字符，且长度为 1–64 位。")
        if len(new_password) < 8:
            raise WebError(422, "新密码长度至少为 8 位。")
        if not _equal(new_password, confirm_password):
            raise WebError(422, "两次输入的新密码不一致。")
        new_hash = await run_in_threadpool(admin_auth.hash_password, new_password)
        svc = get_services(request)
        store = getattr(svc, "admin_auth_store", None)
        if store is not None:
            await _service(
                store.save, target_username, new_hash,
                settings.admin_username.strip(), settings.configured_password_hash().strip(),
            )
        admin_auth.update(target_username, new_hash)
        signer.rotate_secret()
        client_key = request.client.host if request.client else "unknown"
        limiter.reset(client_key)
        request.state.csrf_token = signed_csrf()
        if request.headers.get("hx-request") == "true":
            trigger = json.dumps(
                {
                    "flash": {"message": "管理员凭据已更新，其他设备会话已失效。"},
                    "csrfRotate": {"token": request.state.csrf_token},
                },
            )
            response = HTMLResponse(html.escape(target_username), headers={"HX-Trigger": trigger})
        else:
            response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE, signer.issue(target_username), httponly=True,
            secure=secure_cookie(request), samesite="strict", path="/",
            max_age=settings.session_ttl_seconds,
        )
        return response

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        svc = get_services(request)
        stats = await _service(svc.checkin_service.get_stats)
        issues = await _service(svc.account_service.issue_summary)
        delivery = (await _service(svc.notification_service.get_delivery_summary)
                    if svc.notification_service is not None else None)
        return render(request, "_stats.html" if request.headers.get("hx-request") == "true" else "dashboard.html",
                      stats=stats, issues=issues, attention_accounts=issues['accounts'], delivery_summary=delivery)

    @app.get("/reports", response_class=HTMLResponse)
    async def reports(request: Request, month: Annotated[str, Query(max_length=7)] = "",
                      site_key: SiteFilter = "", dimension: Literal["account", "site", "group"] = "account",
                      order: Literal["reward", "reliability"] = "reward",
                      page: Annotated[int, Query(ge=1, le=1_000_000)] = 1):
        report = await _service(get_services(request).checkin_service.get_monthly_report,
                                month=month, site_key=site_key, dimension=dimension, order=order, page=page)
        current, previous = report["current"], report["previous"]
        change = None
        if current["known"] and previous["reward"] > 0:
            ratio = Decimal(str(current["reward"])) / Decimal(str(previous["reward"]))
            change = f"{(ratio - 1) * 100:+z.1f}%"
        selected = next((day["day"] for day in reversed(report["days"]) if day["days"]), report["start"])
        return render(request, "reports.html", report=report, change=change, selected=selected,
                      offset=date.fromisoformat(report["start"]).weekday(), page_size=REPORT_PAGE_SIZE)

    @app.get("/reports/export.csv", response_class=Response)
    async def report_csv(request: Request, start: Annotated[str, Query(max_length=10)],
                         end: Annotated[str, Query(max_length=10)], site_key: SiteFilter = ""):
        # Don't turn a misspelled or duplicate site filter into an all-site download.
        keys = [name for name, _ in request.query_params.multi_items()]
        if len(keys) != len(set(keys)) or set(keys) - {"start", "end", "site_key"}:
            raise WebError(422, "导出参数无效，请重新选择日期和站点。")
        content = await _service(get_services(request).checkin_service.export_report_csv,
                                 start=start, end=end, site_key=site_key)
        return Response(content, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="checkin-{start}_{end}.csv"',
        })

    @app.get("/issues", response_class=HTMLResponse)
    async def issue_center(request: Request, kind: IssueKind = "", site_key: SiteFilter = "",
                           page: Annotated[int, Query(ge=1, le=1_000_000)] = 1):
        report = await _service(get_services(request).account_service.list_issues,
                                kind=kind, site_key=site_key, page=page)
        return render(request, "issues.html", report=report)

    async def account_context(request: Request, **extra):
        svc = get_services(request)
        return {"accounts": await _service(svc.account_service.list_accounts), "sites": await _service(svc.site_service.list_sites), **extra}

    async def account_row(request: Request, account: dict, message: str):
        return render(request, "_account_row.html", account=account, message=message)

    async def account_rows(request: Request, site_key: str, today: TodayFilter):
        filters = {}
        if site_key.strip():
            filters["site_key"] = site_key.strip()
        if today:
            filters["today"] = today
        accounts = await _service(get_services(request).account_service.list_accounts, **filters)
        return {"accounts": accounts, "selected_site": site_key.strip(), "selected_today": today}

    @app.get("/accounts", response_class=HTMLResponse)
    async def accounts_page(request: Request, site_key: SiteFilter = "", today: TodayFilter = ""):
        svc = get_services(request)
        fragment = request.headers.get("hx-request") == "true"
        # Load rows AFTER the latest batch so a completed receipt already has
        # up-to-date rows on first paint, without an immediate duplicate GET.
        batches = [] if fragment else await _service(svc.checkin_service.list_batches, limit=1)
        rows = await account_rows(request, site_key, today)
        if fragment:
            return render(request, "_account_rows.html", **rows)
        sites = await _service(svc.site_service.list_sites)
        return render(request, "accounts.html", sites=sites, batches=batches, **rows)

    @app.post("/accounts", response_class=HTMLResponse)
    async def create_account(request: Request, form: Annotated[AccountInput, Form()],
                             site_key: SiteFilter = "", today: TodayFilter = ""):
        await csrf(request)
        if "auth_type" not in await request.form():
            sites = await _service(get_services(request).site_service.list_sites)
            target = next((site for site in sites if site["key"] == form.site_key), None)
            if target is not None:
                form.auth_type = target["recommended_auth_type"]
        credentials = form.credentials()
        await _service(get_services(request).account_service.create_account, {
            "name": form.name, "site_key": form.site_key, "cron_expr": form.cron_expr,
            "jitter_seconds": form.jitter_seconds, "note": form.note,
            **form.model_dump(include={"group_name", "tags"}, exclude_defaults=True),
            "proxy_override": form.proxy_override if form.proxy_override.strip() else None,
        }, credentials=credentials)
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/accounts", status_code=303)
        return render(request, "_account_rows.html", **await account_rows(request, site_key, today), notice="账号已创建。")

    @app.post("/accounts/selected/organize", response_class=HTMLResponse)
    async def organize_accounts(request: Request, selected: Annotated[list[str], Form()],
                                action: Annotated[str, Form(max_length=16)],
                                value: Annotated[str, Form(max_length=256)] = "",
                                site_key: SiteFilter = "", today: TodayFilter = ""):
        await csrf(request)
        changed = await _service(get_services(request).account_service.organize_selected, selected,
                                 action=action, value=value)
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/accounts", status_code=303)
        return render(request, "_account_rows.html", **await account_rows(request, site_key, today),
                      notice=f"已整理 {changed} 个账号的分组或标签，其余账号未变更。")

    @app.post("/accounts/selected/{operation}", response_class=HTMLResponse)
    async def selected_action(request: Request, operation: Literal["trigger", "pause", "resume"],
                              selected: Annotated[list[str], Form()],
                              request_id: Annotated[str, Form(max_length=128)] = "",
                              site_key: SiteFilter = "", today: TodayFilter = ""):
        await csrf(request)
        # This endpoint never falls back to the all-accounts or site scope.
        svc = get_services(request)
        if operation == "trigger":
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id):
                raise WebError(422, "请刷新页面获取操作编号；结果不明时不要盲目重发签到。")
            batch = await _service(svc.checkin_service.submit_batch, selection=selected,
                                   trigger="manual", request_id=request_id)
            if request.headers.get("hx-request") != "true":
                return RedirectResponse(f"/batches/{batch['id']}/detail", status_code=303)
            return render(request, "_batch_status.html", status_code=202 if batch["status"] in ("queued", "running") else 200,
                          headers={"Location": f"/batches/{batch['id']}"}, batch=batch, batch_oob=False,
                          notice=f"已受理所选 {batch['total']} 个账号；暂停、停站和需人工处理的账号不执行。")
        enabled = operation == "resume"
        changed = await _service(svc.account_service.set_selected_enabled, selected, enabled=enabled)
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/accounts", status_code=303)
        notice = (f"已为 {changed} 个账号恢复定时签到；人工暂停仍需单独解除。" if enabled else
                  f"已暂停 {changed} 个账号的定时签到；已提交的签到不会撤回。")
        return render(request, "_account_rows.html", **await account_rows(request, site_key, today), notice=notice)

    @app.post("/accounts/trigger-all", response_class=HTMLResponse)
    async def trigger_all(request: Request, site_key: Annotated[str, Form(max_length=64)] = "", request_id: Annotated[str, Form(max_length=128)] = ""):
        await csrf(request)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id):
            raise WebError(422, "请刷新页面获取操作编号；结果不明时不要盲目重发签到。")
        batch = await _service(get_services(request).checkin_service.submit_batch,
                               site_key=site_key.strip() or None, trigger="manual", request_id=request_id)
        notice = (f"批量签到已受理：共 {batch['total']} 个账号；跨站点并发、同站点按间隔排队。"
                  if batch["total"] else "没有可执行的账号。")
        return render(request, "_batch_status.html", status_code=202 if batch["total"] else 200,
                      headers={"Location": f"/batches/{batch['id']}"},
                      notice=notice, batch=batch, batch_oob=False)

    @app.get("/batches", response_class=HTMLResponse)
    async def batch_history(request: Request, page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
                            status: Literal["", "queued", "running", "completed", "interrupted"] = "",
                            trigger: Literal["", "manual", "bot", "cron", "catchup"] = ""):
        history = await _service(get_services(request).checkin_service.list_batch_history,
                                 page=page, status=status, trigger=trigger)
        fragment = request.headers.get("hx-request") == "true"
        return render(request, "_batch_history.html" if fragment else "batches.html", history=history)

    @app.get("/batches/{job_id}/detail", response_class=HTMLResponse)
    async def batch_detail(request: Request, job_id: str, page: Annotated[int, Query(ge=1, le=1_000_000)] = 1):
        try:
            detail = await _service(get_services(request).checkin_service.get_batch_detail, job_id, page=page)
        except WebError as exc:
            if exc.status == 404:
                raise WebError(404, "未找到对应批次。") from None
            raise
        fragment = request.headers.get("hx-request") == "true"
        return render(request, "_batch_detail.html" if fragment else "batches.html", detail=detail)

    @app.get("/batches/{job_id}", response_class=HTMLResponse)
    async def batch_status(request: Request, job_id: str):
        batch = await _service(get_services(request).checkin_service.get_batch, job_id)
        # This GET is strictly an observer: it never creates/retries work.
        return render(request, "_batch_status.html", batch=batch, batch_oob=False)

    @app.get("/api/batches/{job_id}")
    async def batch_json(request: Request, job_id: str):
        batch = await _service(get_services(request).checkin_service.get_batch, job_id)
        from fastapi.encoders import jsonable_encoder
        return JSONResponse(jsonable_encoder(batch))

    @app.get("/accounts/{account_id}/edit", response_class=HTMLResponse)
    async def edit_account(request: Request, account_id: int):
        account = await _service(get_services(request).account_service.get_account, account_id)
        if request.headers.get("hx-request") == "true":
            return render(request, "_account_editor.html", account=account)
        return render(request, "accounts.html", **await account_context(request), editing=account)

    @app.post("/accounts/{account_id}", response_class=HTMLResponse)
    async def update_account(request: Request, account_id: int, form: Annotated[AccountEditInput, Form()]):
        await csrf(request)
        # Old clients omitting metadata must not erase it. An explicitly
        # submitted empty field, on the other hand, clears that field.
        posted = await request.form()
        fields = {"name", "cron_expr", "jitter_seconds", "note"} | ({"group_name", "tags"} & posted.keys())
        values = form.model_dump(include=fields)
        guards = {"expected_selection": form.expected_selection} if "expected_selection" in posted else {}
        if form.clear_proxy:
            values["proxy_override"] = None
        elif form.proxy_override.strip():
            values["proxy_override"] = form.proxy_override
        result = await _service(get_services(request).account_service.update_account, account_id, values, **guards)
        return await account_row(request, result, "账号设置已保存。")

    @app.post("/accounts/{account_id}/credentials", response_class=HTMLResponse)
    async def credentials(request: Request, account_id: int, form: Annotated[CredentialReplaceInput, Form()]):
        await csrf(request)
        service = get_services(request).account_service
        changes = {}
        if "expected_selection" in await request.form():
            changes["expected_selection"] = form.expected_selection
        if form.clear_proxy or form.proxy_override.strip():
            changes["proxy_override"] = None if form.clear_proxy else form.proxy_override
        if changes:
            result = await _service(service.update_account, account_id, credentials=form.credentials(), **changes)
        else:
            result = await _service(service.set_credentials, account_id, form.credentials())
        return await account_row(request, result, "凭据已加密更新；如有人工暂停，请核查后显式解除。")

    @app.post("/accounts/{account_id}/trigger", response_class=HTMLResponse)
    async def trigger(request: Request, account_id: int, request_id: Annotated[str, Form(max_length=128)] = ""):
        await csrf(request)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id):
            raise WebError(422, "请刷新页面获取操作编号；结果不明时不要盲目重发签到。")
        batch = await _service(get_services(request).checkin_service.submit_batch,
                               account_id=account_id, trigger="manual", request_id=request_id)
        # Acceptance is independent of the HTTP request. Same request_id, polling,
        # disconnection and restart can only observe this persisted operation.
        return render(request, "_batch_status.html", status_code=202,
                      headers={"Location": f"/batches/{batch['id']}"},
                      notice="单账号签到已受理；请在此查看排队状态与最终结果。", batch=batch, batch_oob=False)

    async def change_state(request: Request, account_id: int, action: str, message: str):
        await csrf(request)
        account = await _service(getattr(get_services(request).account_service, action), account_id)
        return await account_row(request, account, message)

    @app.post("/accounts/{account_id}/pause", response_class=HTMLResponse)
    async def pause(request: Request, account_id: int):
        return await change_state(request, account_id, "pause", "定时签到已暂停。")

    @app.post("/accounts/{account_id}/resume", response_class=HTMLResponse)
    async def resume(request: Request, account_id: int):
        return await change_state(request, account_id, "resume", "定时签到已恢复；人工暂停状态需单独解除。")

    @app.post("/accounts/{account_id}/clear-hold", response_class=HTMLResponse)
    async def clear_hold(request: Request, account_id: int):
        return await change_state(request, account_id, "clear_manual_hold", "人工暂停已解除。")

    @app.post("/accounts/{account_id}/delete", response_class=HTMLResponse)
    async def delete_account(request: Request, account_id: int):
        await csrf(request)
        await _service(get_services(request).account_service.delete_account, account_id)
        return Response("", media_type="text/html", headers={"HX-Trigger": json.dumps({"flash": {"message": "账号已删除。"}}, ensure_ascii=True)})

    @app.get("/accounts/{account_id}/history", response_class=HTMLResponse)
    async def history(request: Request, account_id: int, limit: Annotated[int, Query(ge=1, le=100)] = 50,
                      offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
                      status: Annotated[str, Query(max_length=32)] = ""):
        svc = get_services(request)
        account = await _service(svc.account_service.get_account, account_id)
        page = await _service(svc.checkin_service.get_run_history_page, account_id, limit=limit, offset=offset, status=status)
        return render(request, "_history.html" if request.headers.get("hx-request") == "true" else "history.html",
                      account=account, runs=page["runs"], page=page)

    def notification_service(request: Request):
        service = get_services(request).notification_service
        if service is None:
            raise WebError(503, "通知配置服务尚未就绪。")
        return service

    async def notification_context(request: Request):
        service = notification_service(request)
        return {"channels": await _service(service.list_channels),
                "delivery_summary": await _service(service.get_delivery_summary)}

    async def notifications_result(request: Request, notice: str):
        return render(request, "_notifications.html", **await notification_context(request), notice=notice)

    @app.get("/notifications", response_class=HTMLResponse)
    async def notifications_page(request: Request):
        return render(request, "_notifications.html" if request.headers.get("hx-request") == "true" else "notifications.html",
                      **await notification_context(request))

    @app.post("/notifications", response_class=HTMLResponse)
    async def create_notification(request: Request, form: Annotated[NotificationInput, Form()]):
        await csrf(request)
        await _service(notification_service(request).create_channel, form.values())
        return await notifications_result(request, "通知渠道已加密保存；设置立即用于后续推送，无需重启。")

    @app.post("/notifications/{channel_id}", response_class=HTMLResponse)
    async def update_notification(request: Request, channel_id: int, form: Annotated[NotificationInput, Form()]):
        await csrf(request)
        if not re.fullmatch(r"[0-9a-f]{64}", form.expected_revision):
            raise WebError(422, "请刷新通知设置后再保存，避免覆盖并发修改。")
        await _service(notification_service(request).update_channel, channel_id, form.values())
        return await notifications_result(request, "通知设置已更新；空密钥输入保留原密文，策略立即生效。")

    @app.post("/notifications/{channel_id}/test", response_class=HTMLResponse)
    async def test_notification(request: Request, channel_id: int):
        await csrf(request)
        try:
            result = await _service(notification_service(request).test_channel, channel_id)
        except WebError as exc:
            if exc.status == 503:
                raise WebError(503, "测试发送结果未确认，不会自动重试。请在目标会话检查后决定是否重新测试。") from None
            raise
        return await notifications_result(request, result["message"])

    @app.post("/notifications/{channel_id}/delete", response_class=HTMLResponse)
    async def delete_notification(request: Request, channel_id: int, expected_revision: Annotated[str, Form(max_length=64)] = ""):
        await csrf(request)
        if not re.fullmatch(r"[0-9a-f]{64}", expected_revision):
            raise WebError(422, "请刷新通知设置后再删除。")
        await _service(notification_service(request).delete_channel, channel_id, expected_revision=expected_revision)
        return await notifications_result(request, "通知渠道已删除；未发送通知不会自动转投其他渠道。")

    @app.get("/binding", response_class=HTMLResponse)
    async def binding_page(request: Request):
        # [DECISION] GET only renders; code creation is a CSRF-protected POST.
        gate = get_services(request).admin_gate
        bindings = await _service(gate.list_bindings)
        pending = await _service(gate.list_binding_requests)
        return render(request, "binding.html", bindings=bindings, binding_requests=pending)

    @app.post("/binding/invite", response_class=HTMLResponse)
    async def invite_binding(request: Request, form: Annotated[InvitationInput, Form()]):
        await csrf(request)
        code = await _service(get_services(request).admin_gate.generate_invitation, form.platform, ttl_seconds=600)
        return render(request, "_binding_invitation.html", code=code, platform=form.platform)

    @app.get("/binding/requests", response_class=HTMLResponse)
    async def binding_requests(request: Request):
        pending = await _service(get_services(request).admin_gate.list_binding_requests)
        return render(request, "_binding_requests.html", binding_requests=pending)

    @app.post("/binding/requests/{request_id}/approve", response_class=HTMLResponse)
    async def approve_binding(request: Request, request_id: int, is_admin: Annotated[bool, Form()] = False):
        await csrf(request)
        gate = get_services(request).admin_gate
        await _service(gate.approve_binding_request, request_id, is_admin=is_admin)
        pending = await _service(gate.list_binding_requests)
        bindings = await _service(gate.list_bindings)
        return render(request, "_binding_requests.html", binding_requests=pending, bindings=bindings,
                      refresh_bindings=True, notice="身份已由管理员确认绑定；权限按本次显式选择授予。")

    @app.post("/binding/requests/{request_id}/reject", response_class=HTMLResponse)
    async def reject_binding(request: Request, request_id: int):
        await csrf(request)
        gate = get_services(request).admin_gate
        await _service(gate.reject_binding_request, request_id)
        pending = await _service(gate.list_binding_requests)
        return render(request, "_binding_requests.html", binding_requests=pending, notice="候选身份已拒绝；未获得任何权限。")

    @app.post("/binding/generate", response_class=HTMLResponse)
    async def generate_binding(request: Request, form: Annotated[BindingInput, Form()]):
        await csrf(request)
        if not form.user_id.strip():
            raise WebError(422, "请输入平台用户 ID。")
        code = await _service(get_services(request).admin_gate.generate_binding_code, form.platform, form.user_id.strip(), ttl_seconds=600)
        return render(request, "_binding_code.html", code=code, platform=form.platform, user_id=form.user_id.strip())

    @app.post("/binding/consume", response_class=HTMLResponse)
    async def consume_binding(request: Request, form: Annotated[ConsumeInput, Form()]):
        await csrf(request)
        if not all(value.strip() for value in (form.user_id, form.chat_id, form.code)):
            raise WebError(422, "请输入绑定码、用户 ID 和会话 ID。")
        # Unchecked keeps the existing gate default (new identities are readers).
        # Existing administrators are revoked explicitly from the identity list.
        permissions = {"is_admin": True} if form.is_admin else {}
        gate = get_services(request).admin_gate
        result = await _service(gate.consume_binding_code, form.code.strip(), form.platform,
                                form.user_id.strip(), form.chat_id.strip(), **permissions)
        if result is None:
            raise WebError(422, "绑定码无效、已使用或已过期，请重新生成。")
        bindings = await _service(gate.list_bindings)
        return render(request, "_binding_result.html", platform=form.platform, user_id=form.user_id.strip(),
                      is_admin=result.is_admin, bindings=bindings)

    async def binding_list(request: Request, message: str):
        bindings = await _service(get_services(request).admin_gate.list_bindings)
        return render(request, "_bindings_list.html", bindings=bindings, notice=message)

    async def toggle_binding(request: Request, binding_id: int, field: str):
        await csrf(request)
        gate = get_services(request).admin_gate
        bindings = await _service(gate.list_bindings)
        binding = next((item for item in bindings if item["id"] == binding_id), None)
        if binding is None:
            raise WebError(404, "未找到对应绑定身份。")
        value = not binding[field]
        method = gate.set_admin if field == "is_admin" else gate.set_enabled
        await _service(method, binding_id, value)
        message = ("管理员权限已授予。" if value else "管理员权限已撤销。") if field == "is_admin" else ("绑定已启用。" if value else "绑定已停用。")
        return await binding_list(request, message)

    @app.post("/binding/{binding_id}/admin", response_class=HTMLResponse)
    async def binding_admin(request: Request, binding_id: int):
        return await toggle_binding(request, binding_id, "is_admin")

    @app.post("/binding/{binding_id}/toggle", response_class=HTMLResponse)
    async def binding_toggle(request: Request, binding_id: int):
        return await toggle_binding(request, binding_id, "enabled")

    @app.post("/binding/{binding_id}/delete", response_class=HTMLResponse)
    async def binding_delete(request: Request, binding_id: int):
        await csrf(request)
        await _service(get_services(request).admin_gate.delete_binding, binding_id)
        return await binding_list(request, "绑定已删除。")

    async def site_context(request: Request) -> dict:
        svc = get_services(request)
        health = svc.site_health
        return {"sites": await _service(svc.site_service.list_sites),
                "health_results": await _service(health.list_results) if health is not None else {},
                "health_available": health is not None,
                "health_interval": (settings.site_health_interval_minutes if health is not None
                                    and settings.background_tasks_enabled and settings.site_health_enabled else None)}

    @app.get("/sites", response_class=HTMLResponse)
    async def sites_page(request: Request):
        return render(request, "_sites.html" if request.headers.get("hx-request") == "true" else "sites.html",
                      **await site_context(request))

    @app.post("/sites/{site_key}/health", response_class=HTMLResponse)
    async def check_site_health(request: Request, site_key: str):
        await csrf(request)
        svc = get_services(request)
        if svc.site_health is None:
            raise WebError(503, "站点检测服务尚未就绪。")
        site = await _service(svc.site_service.get_site, site_key)
        result = await _service(svc.site_health.check, site_key)
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/sites", status_code=303)
        # Refresh only the status block; do not discard other forms or drawers.
        return render(request, "_site_health.html", site=site, health=result, health_available=True)

    @app.get("/sites/{site_key}/edit", response_class=HTMLResponse)
    async def edit_site(request: Request, site_key: str):
        service = get_services(request).site_service
        site = await _service(service.get_site, site_key)
        if site["is_builtin"]:
            raise WebError(422, SafeUserError("builtin_site_protected").public_message)
        if request.headers.get("hx-request") == "true":
            return render(request, "_site_editor.html", site=site)
        return render(request, "sites.html", **await site_context(request), editing=site)

    async def site_values(request: Request, form: SiteInput) -> dict:
        values = form.model_dump(exclude={"backup_urls_text", "proxy_url", "clear_proxy"})
        if "backup_urls_text" in await request.form():
            values["backup_urls"] = [url.strip() for url in re.split(r"[,\r\n]+", form.backup_urls_text) if url.strip()]
        if form.clear_proxy:
            values["proxy_url"] = None
        elif form.proxy_url.strip():
            values["proxy_url"] = form.proxy_url
        return values

    @app.post("/sites", response_class=HTMLResponse)
    async def create_site(request: Request, form: Annotated[SiteInput, Form()]):
        await csrf(request)
        await _service(get_services(request).site_service.upsert_custom_site, await site_values(request, form))
        return render(request, "_sites.html", **await site_context(request), notice="站点配置已保存。")

    @app.post("/sites/{site_key}", response_class=HTMLResponse)
    async def update_site(request: Request, site_key: str, form: Annotated[SiteInput, Form()]):
        await csrf(request)
        if form.key != site_key:
            raise WebError(422, "编辑站点不能变更 key；如需新的目的地，请单独创建站点并绑定新凭据。")
        service = get_services(request).site_service
        site = await _service(service.get_site, site_key)
        if site["is_builtin"]:
            raise WebError(422, SafeUserError("builtin_site_protected").public_message)
        # Only submitted UI fields are merged by the service; hidden protocol
        # paths, quota conversion, WAF flags and encrypted proxy remain intact.
        await _service(service.upsert_custom_site, await site_values(request, form))
        return render(request, "_sites.html", **await site_context(request),
                      notice="自定义站点已更新；未展示的协议字段和留空代理保持原值。", clear_site_editor=True)

    @app.post("/sites/{site_key}/delete", response_class=HTMLResponse)
    async def delete_site(request: Request, site_key: str):
        await csrf(request)
        service = get_services(request).site_service
        await _service(service.delete_custom_site, site_key)
        return render(request, "_sites.html", **await site_context(request),
                      notice="无关联账号和历史记录的自定义站点已删除。", clear_site_editor=True)

    @app.post("/sites/{site_key}/runtime", response_class=HTMLResponse)
    async def update_site_runtime(request: Request, site_key: str, form: Annotated[SiteRuntimeInput, Form()]):
        await csrf(request)
        values: dict[str, object] = {"logout_method": form.logout_method, "enabled": form.enabled == "true"}
        if form.clear_proxy:
            values["proxy_url"] = None
        elif form.proxy_url.strip():
            values["proxy_url"] = form.proxy_url
        await _service(get_services(request).site_service.update_site_runtime, site_key, values)
        return render(request, "_sites.html", **await site_context(request), notice="站点运行设置已保存。")

    app.mount("/static", StaticAssets(asset_urls), name="static")
    return app


app = create_app()
