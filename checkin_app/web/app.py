"""FastAPI/Jinja2/HTMX routes using the shared application services only."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from checkin_app.notify.formatter import status_label
from checkin_app.providers.session_codec import parse_session_input
from checkin_app.web import runtime as assembly
from checkin_app.web.runtime import InstanceLock, WebServices
from checkin_app.web.settings import WebSettings

_ROOT = Path(__file__).parent
_CSRF_COOKIE = "checkin_csrf"
_LOG = logging.getLogger(__name__)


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
            raise WebError(422, "Cookie 或 curl 格式无效，请检查后重试。") from None
        if not state.cookies:
            raise WebError(422, "未解析到 Cookie，请粘贴 Cookie 请求头或 curl 命令。")
        return {"auth_type": "session", "cookies": state.cookies, "cookie_attributes": state.cookie_attributes,
                "api_user": self.api_user.strip() or state.api_user}


class CredentialReplaceInput(CredentialInput):
    proxy_override: str = Field(default="", max_length=512, repr=False)
    clear_proxy: bool = False


class AccountInput(CredentialInput):
    name: str = Field(min_length=1, max_length=120)
    site_key: str = Field(min_length=1, max_length=64)
    cron_expr: str = Field(default="0 1 * * *", max_length=120)
    jitter_seconds: int = Field(default=1800, ge=0, le=86400)
    note: str = Field(default="", max_length=2000)
    proxy_override: str = Field(default="", max_length=512, repr=False)


class AccountEditInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    cron_expr: str = Field(max_length=120)
    jitter_seconds: int = Field(ge=0, le=86400)
    note: str = Field(default="", max_length=2000)
    proxy_override: str = Field(default="", max_length=512, repr=False)
    clear_proxy: bool = False


class BindingInput(BaseModel):
    platform: Literal["feishu", "telegram"]
    user_id: str = Field(min_length=1, max_length=256)


class ConsumeInput(BindingInput):
    code: str = Field(min_length=1, max_length=256, repr=False)
    chat_id: str = Field(min_length=1, max_length=256)
    is_admin: bool = False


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
    templates.env.globals["status_label"] = status_label
    templates.env.filters["display_time"] = lambda value: value.isoformat(sep=" ", timespec="minutes") if hasattr(value, "isoformat") else (value or "未计划")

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
            app.state.ready = True
            try:
                yield
            finally:
                app.state.ready = False
            return
        lock = InstanceLock(settings.instance_lock_path)
        lock.acquire()
        runtime = None
        try:
            runtime = assembly.build_runtime(settings)
            app.state.runtime, app.state.services = runtime, runtime.services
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

    @app.middleware("http")
    async def proxy_auth(request: Request, call_next):
        token = settings.configured_token()
        public_health = request.url.path == "/healthz" and request.method == "GET"
        supplied = request.headers.getlist("x-admin-token")
        if not public_health and not token.strip():
            response = JSONResponse({"detail": "ADMIN_TOKEN is not configured"}, status_code=503)
        elif not public_health and (len(supplied) != 1 or not _equal(supplied[0], token)):
            response = JSONResponse({"detail": "Administrator authentication required"}, status_code=401)
        else:
            old_csrf = request.cookies.get(_CSRF_COOKIE, "")
            request.state.csrf_token = old_csrf if valid_csrf(old_csrf) else signed_csrf()
            if request.method not in {"GET", "HEAD", "OPTIONS"} and len(await request.body()) > 65536:
                response = JSONResponse({"detail": "Request body is too large"}, status_code=413)
            else:
                response = await call_next(request)
            if not public_health and old_csrf != request.state.csrf_token:
                secure = bool(settings.public_base_url and settings.public_base_url.startswith("https://")) or request.url.scheme == "https"
                response.set_cookie(_CSRF_COOKIE, request.state.csrf_token, httponly=True, secure=secure, samesite="strict", path="/")
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer", "Vary": "HX-Request, Cookie",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        })
        return response

    def render(request: Request, name: str, *, status_code: int = 200, headers: dict | None = None, **context):
        return templates.TemplateResponse(request=request, name=name, context={
            "csrf_token": request.state.csrf_token, "active": request.url.path, **context,
        }, status_code=status_code, headers=headers)

    def get_services(request: Request) -> WebServices:
        result = getattr(request.app.state, "services", None)
        if result is None:
            raise WebError(503, "应用尚未就绪。")
        return result

    async def csrf(request: Request) -> None:
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise WebError(403, "请求来源无效，请刷新页面后重试。")
        origin = request.headers.get("origin")
        expected = settings.public_base_url or f"{request.url.scheme}://{request.url.netloc}"
        if origin is not None and (_origin(origin) is None or _origin(origin) != _origin(expected)):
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

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        stats = await _service(get_services(request).checkin_service.get_stats)
        return render(request, "_stats.html" if request.headers.get("hx-request") == "true" else "dashboard.html", stats=stats)

    async def account_context(request: Request, **extra):
        svc = get_services(request)
        return {"accounts": await _service(svc.account_service.list_accounts), "sites": await _service(svc.site_service.list_sites), **extra}

    async def account_row(request: Request, account: dict, message: str):
        return render(request, "_account_row.html", account=account, message=message)

    @app.get("/accounts", response_class=HTMLResponse)
    async def accounts_page(request: Request):
        context = await account_context(request)
        return render(request, "_account_rows.html" if request.headers.get("hx-request") == "true" else "accounts.html", **context)

    @app.post("/accounts", response_class=HTMLResponse)
    async def create_account(request: Request, form: Annotated[AccountInput, Form()]):
        await csrf(request)
        credentials = form.credentials()
        await _service(get_services(request).account_service.create_account, {
            "name": form.name, "site_key": form.site_key, "cron_expr": form.cron_expr,
            "jitter_seconds": form.jitter_seconds, "note": form.note,
            "proxy_override": form.proxy_override if form.proxy_override.strip() else None,
        }, credentials=credentials)
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/accounts", status_code=303)
        return render(request, "_account_rows.html", **await account_context(request), notice="账号已创建。")

    @app.post("/accounts/trigger-all", response_class=HTMLResponse)
    async def trigger_all(request: Request, site_key: Annotated[str, Form(max_length=64)] = ""):
        await csrf(request)
        results = await _service(get_services(request).checkin_service.trigger_all,
                                 site_key=site_key.strip() or None, trigger="manual")
        counts = {}
        for item in results:
            state = item.get("status")
            label = {"already_running": "正在执行中", "manual_hold": "需人工处理", "disabled": "已暂停", "site_disabled": "站点已停用"}.get(state) or status_label(state)
            counts[label] = counts.get(label, 0) + 1
        details = "，".join(f"{label} {count}" for label, count in counts.items())
        notice = f"批量签到已完成：共 {len(results)} 个账号" + (f"（{details}）。" if details else "；没有可执行的账号。")
        return render(request, "_account_rows.html", **await account_context(request), notice=notice)

    @app.get("/accounts/{account_id}/edit", response_class=HTMLResponse)
    async def edit_account(request: Request, account_id: int):
        account = await _service(get_services(request).account_service.get_account, account_id)
        if request.headers.get("hx-request") == "true":
            return render(request, "_account_editor.html", account=account)
        return render(request, "accounts.html", **await account_context(request), editing=account)

    @app.post("/accounts/{account_id}", response_class=HTMLResponse)
    async def update_account(request: Request, account_id: int, form: Annotated[AccountEditInput, Form()]):
        await csrf(request)
        values = form.model_dump(exclude={"proxy_override", "clear_proxy"})
        if form.clear_proxy:
            values["proxy_override"] = None
        elif form.proxy_override.strip():
            values["proxy_override"] = form.proxy_override
        result = await _service(get_services(request).account_service.update_account, account_id, values)
        return await account_row(request, result, "账号设置已保存。")

    @app.post("/accounts/{account_id}/credentials", response_class=HTMLResponse)
    async def credentials(request: Request, account_id: int, form: Annotated[CredentialReplaceInput, Form()]):
        await csrf(request)
        service = get_services(request).account_service
        if form.clear_proxy or form.proxy_override.strip():
            result = await _service(service.update_account, account_id, credentials=form.credentials(),
                                    proxy_override=None if form.clear_proxy else form.proxy_override)
        else:
            result = await _service(service.set_credentials, account_id, form.credentials())
        return await account_row(request, result, "凭据已加密更新；如有人工暂停，请核查后显式解除。")

    @app.post("/accounts/{account_id}/trigger", response_class=HTMLResponse)
    async def trigger(request: Request, account_id: int):
        await csrf(request)
        svc = get_services(request)
        result = await _service(svc.checkin_service.trigger_checkin, account_id, trigger="manual")
        account = await _service(svc.account_service.get_account, account_id)
        if isinstance(result, str):
            message = {"already_running": "该账号正在执行中，请稍后查看结果。", "manual_hold": "账号需人工处理，请更新凭据并显式解除人工暂停。", "disabled": "账号已暂停，请先恢复。", "site_disabled": "站点已停用。"}.get(result, "操作已处理，请查看运行历史。")
        else:
            status = result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
            message = "签到结果：" + status_label(status)
        return await account_row(request, account, message)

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
    async def history(request: Request, account_id: int):
        svc = get_services(request)
        account = await _service(svc.account_service.get_account, account_id)
        runs = await _service(svc.checkin_service.get_run_history, account_id, limit=50)
        return render(request, "_history.html" if request.headers.get("hx-request") == "true" else "history.html", account=account, runs=runs)

    @app.get("/binding", response_class=HTMLResponse)
    async def binding_page(request: Request):
        # [DECISION] GET only renders; code creation is a CSRF-protected POST.
        bindings = await _service(get_services(request).admin_gate.list_bindings)
        return render(request, "binding.html", bindings=bindings)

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

    @app.get("/sites", response_class=HTMLResponse)
    async def sites_page(request: Request):
        sites = await _service(get_services(request).site_service.list_sites)
        return render(request, "_sites.html" if request.headers.get("hx-request") == "true" else "sites.html", sites=sites)

    @app.post("/sites", response_class=HTMLResponse)
    async def create_site(request: Request, form: Annotated[SiteInput, Form()]):
        await csrf(request)
        values = form.model_dump(exclude={"backup_urls_text", "proxy_url", "clear_proxy"})
        submitted = await request.form()
        if "backup_urls_text" in submitted:
            values["backup_urls"] = [url.strip() for url in re.split(r"[,\r\n]+", form.backup_urls_text) if url.strip()]
        if form.clear_proxy:
            values["proxy_url"] = None
        elif form.proxy_url.strip():
            values["proxy_url"] = form.proxy_url
        await _service(get_services(request).site_service.upsert_custom_site, values)
        sites = await _service(get_services(request).site_service.list_sites)
        return render(request, "_sites.html", sites=sites, notice="站点配置已保存。")

    @app.post("/sites/{site_key}/runtime", response_class=HTMLResponse)
    async def update_site_runtime(request: Request, site_key: str, form: Annotated[SiteRuntimeInput, Form()]):
        await csrf(request)
        values: dict[str, object] = {"logout_method": form.logout_method, "enabled": form.enabled == "true"}
        if form.clear_proxy:
            values["proxy_url"] = None
        elif form.proxy_url.strip():
            values["proxy_url"] = form.proxy_url
        await _service(get_services(request).site_service.update_site_runtime, site_key, values)
        sites = await _service(get_services(request).site_service.list_sites)
        return render(request, "_sites.html", sites=sites, notice="站点运行设置已保存。")

    app.mount("/static", StaticFiles(directory=str(_ROOT / "static")), name="static")
    return app


app = create_app()
