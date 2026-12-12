"""只读体检（doctor）：配置、数据库、凭据密钥与站点连通性。

设计边界：

* **不登录、不写库、不触发签到**。站点探测只有公开 ``GET /api/status``，
  即使站点数据里保存了代理，也只用于决定"从哪条出口去看"，不读取任何凭据。
* **不依赖应用运行时**。直接用 SQLite 只读视图 + ``AsyncSiteClient`` 观察，
  因此可以在容器启动前、启动失败后或维护窗口单独执行。
* **结论可机器读取**。``--json`` 只输出一行，包含 ``result`` / ``checks`` /
  ``sites``，退出码 0=正常、1=告警、2=需要处理，便于接监控或 CI。

站点侧重点是把"连不上"拆成可执行的判断（对齐 88lin/agentrouter-auto-signin
的 ``diagnose`` 思路）：网络不可达、TLS 异常、超时、出口 IP 被 403/风控、
WAF 挑战（可自动求解或需人工）、上游 5xx，处理动作完全不同。额外增加
本项目特有的两项体检：Fernet 主密钥与数据库是否配对、站点
``quota_per_unit`` 与本地配置是否漂移。
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from checkin_app import __version__
from checkin_app.infra.migrations import SCHEMA_VERSION, supported_schema
from checkin_app.infra.secrets import SecretBox
from checkin_app.providers.types import BUILTIN_SITES, SiteSpec
from checkin_app.web.settings import WebSettings

LEVEL_RANK = {"ok": 0, "warn": 1, "fail": 2}
LEVEL_MARK = {"ok": "✓", "warn": "!", "fail": "✗"}
LEVEL_LABEL = {"ok": "正常", "warn": "告警", "fail": "异常"}

#: 站点探测结果 → 体检等级。403 单独处理：没有携带凭据时它通常来自出口 IP
#: 风控，而不是"密码错了"，因此只告警并给出"换出口"的建议。
SITE_LEVEL = {
    "ok": "ok",
    "waf_challenge": "warn",
    "forbidden": "warn",
    "rate_limited": "warn",
    "upstream_error": "warn",
    "unexpected": "warn",
    "waf_blocked": "fail",
    "network": "fail",
    "timeout": "fail",
    "tls_error": "fail",
}

SITE_DETAIL = {
    "waf_challenge": "站点返回 JSL/acw 挑战页（运行时会自动求解）",
    "waf_blocked": "站点要求人机验证或浏览器挑战，自动签到无法通过",
    "forbidden": "HTTP 403/401：疑似出口 IP 被站点风控，或公开接口要求鉴权",
    "rate_limited": "HTTP 429：请求被限流，稍后重试",
    "upstream_error": "站点 5xx，属于上游临时故障",
    "unexpected": "站点可达但响应不符合预期",
    "network": "网络不可达（DNS/出网/代理），签到无法执行",
    "timeout": "请求超时，网络质量或出口不稳定",
    "tls_error": "TLS/证书校验失败，不要关闭校验，先修复证书链或系统时间",
}


@dataclass(frozen=True)
class Check:
    """一项体检结果；``detail`` 只包含本模块生成或脱敏后的文本。"""

    id: str
    level: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"id": self.id, "level": self.level, "detail": self.detail}


@dataclass
class SiteProbe:
    """单个站点的公开可达性观察结果。"""

    key: str
    name: str
    base_url: str
    status: str
    detail: str
    http_status: int | None = None
    domain_used: str = ""
    quota_per_unit: float | None = None
    configured_quota_per_unit: float | None = None

    @property
    def level(self) -> str:
        base = SITE_LEVEL.get(self.status, "warn")
        # A reachable site whose live quota unit differs is a warning, not a
        # success: balances and rewards would be displayed on the wrong scale.
        return "warn" if base == "ok" and self.quota_unit_differs else base

    @property
    def quota_unit_differs(self) -> bool:
        live, configured = self.quota_per_unit, self.configured_quota_per_unit
        if live is None or configured is None or configured <= 0:
            return False
        return abs(live - configured) > max(1.0, abs(configured) * 1e-6)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "base_url": self.base_url,
            "domain_used": self.domain_used or self.base_url,
            "status": self.status,
            "level": self.level,
            "detail": self.detail,
            "http_status": self.http_status,
            "quota_per_unit": self.quota_per_unit,
            "configured_quota_per_unit": self.configured_quota_per_unit,
            "quota_unit_differs": self.quota_unit_differs,
        }


@dataclass
class DoctorReport:
    """一次体检的完整结果；不包含任何凭据、Cookie 或密文。"""

    checks: list[Check] = field(default_factory=list)
    sites: list[SiteProbe] = field(default_factory=list)
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: str = __version__

    @property
    def result(self) -> str:
        levels = [check.level for check in self.checks] + [site.level for site in self.sites]
        worst = max(levels, key=lambda level: LEVEL_RANK.get(level, 1), default="ok")
        return worst

    @property
    def exit_code(self) -> int:
        return {"ok": 0, "warn": 1, "fail": 2}.get(self.result, 2)

    @property
    def hints(self) -> list[str]:
        hints: list[str] = []
        if any(site.status in {"network", "timeout", "tls_error"} for site in self.sites):
            hints.append("先确认容器/主机能访问站点：检查 DNS、出网策略、HTTPS 代理与系统时间。")
        if any(site.status == "forbidden" for site in self.sites):
            hints.append("出现 403 时先更换出口网络再排查凭据；无凭据探测被 403 通常是 IP 风控。")
        if any(site.status in {"waf_blocked", "waf_challenge"} for site in self.sites):
            hints.append("WAF 挑战可自动求解时运行不受影响；要求人机验证时需人工处理后点「立即签到」。")
        if any(site.quota_unit_differs for site in self.sites):
            hints.append("站点 quota_per_unit 与本地站点设置不一致，请更新站点换算值，否则余额显示会偏差。")
        if any(check.id == "vault" and check.level == "fail" for check in self.checks):
            hints.append("不要新建密钥覆盖：恢复与当前数据库配对的原始 credential.key。")
        return hints

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "version": self.version,
            "generated_at": self.generated_at.isoformat(),
            "result": self.result,
            "exit_code": self.exit_code,
            "checks": [check.as_dict() for check in self.checks],
            "sites": [site.as_dict() for site in self.sites],
            "hints": self.hints,
        }

    def as_text(self) -> str:
        lines = [f"agentrouter-checkin 体检 v{self.version} · {self.generated_at.strftime('%Y-%m-%d %H:%M:%S UTC')}"]
        for check in self.checks:
            lines.append(f"[{LEVEL_MARK[check.level]}] {check.id}: {check.detail}")
        if self.sites:
            lines.append("站点连通性（仅公开 GET /api/status，未登录、未写入）：")
            for site in self.sites:
                line = f"  [{LEVEL_MARK[site.level]}] {site.name} {site.base_url} — {site.detail}"
                if site.domain_used and site.domain_used.rstrip("/") != site.base_url.rstrip("/"):
                    line += f"（实际使用备域 {site.domain_used}）"
                if site.quota_unit_differs:
                    line += f"；换算单位漂移：本地 {site.configured_quota_per_unit:g} → 站点 {site.quota_per_unit:g}"
                lines.append(line)
        if self.hints:
            lines.append("建议：")
            lines.extend(f"  - {hint}" for hint in self.hints)
        lines.append(f"结论：{self.result}（{LEVEL_LABEL[self.result]}），退出码 {self.exit_code}")
        return "\n".join(lines)


def _format_validation_error(exc: Exception) -> str:
    """只暴露字段名，绝不回显环境变量或密码的值。"""
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            names = sorted({str(part) for error in errors() for part in (error.get("loc") or ()) if part != "__root__"})
        except Exception:  # pragma: no cover - pydantic 内部异常形状变化
            names = []
        if names:
            return "环境变量配置无效，请检查：" + "、".join(names[:8])
    return "环境变量配置无效，请按 docs/DEPLOYMENT.md 核对 .env。"


def _sqlite_path(db_url: str) -> Path | None:
    if not db_url.startswith("sqlite:///"):
        return None
    raw = db_url[len("sqlite:///"):]
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        return None
    return Path(raw)


def _connect(path: Path) -> sqlite3.Connection:
    """优先只读打开；WAL 边车文件缺失时退回普通连接（仍只执行读语句）。"""
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return sqlite3.connect(str(path), timeout=5)


def _database_check(path: Path | None) -> tuple[Check, dict[str, Any]]:
    if path is None:
        return Check("database", "warn", "DB_URL 不是本地 SQLite 文件路径，跳过数据库体检"), {}
    if not path.exists():
        return Check(
            "database",
            "warn",
            f"数据库文件不存在：{path}（首次启动会自动创建；若容器已在运行，检查 DB_URL 与数据卷挂载）",
        ), {}
    try:
        connection = _connect(path)
    except sqlite3.Error as exc:
        return Check("database", "fail", f"数据库无法打开（{type(exc).__name__}）"), {}
    try:
        try:
            integrity = connection.execute("PRAGMA quick_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                return Check("database", "fail", "数据库完整性检查未通过：请从备份恢复，不要继续写入"), {}
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts = {}
            for table in ("accounts", "sites", "run_logs"):
                if table in tables:
                    counts[table] = int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            version = None
            if "app_settings" in tables:
                row = connection.execute("SELECT value FROM app_settings WHERE key='schema_version'").fetchone()
                version = str(row[0]) if row else None
        except sqlite3.Error as exc:
            return Check("database", "fail", f"数据库读取失败（{type(exc).__name__}）：文件可能损坏或不是 SQLite"), {}
        meta = {"path": str(path), "schema_version": version, **counts}
        if version is None:
            return Check("database", "warn", f"{path} 尚未初始化（缺少 schema_version），启动应用后自动迁移"), meta
        if not supported_schema(version):
            return Check('database', 'fail', f'数据库版本过新或无法识别（当前代码为 schema {SCHEMA_VERSION}），请使用匹配的程序和备份，不要降级启动'), {}
        detail = (
            f"{path}（schema {version}，账号 {counts.get('accounts', 0)}，"
            f"站点 {counts.get('sites', 0)}，运行记录 {counts.get('run_logs', 0)}）"
        )
        if version != str(SCHEMA_VERSION):
            return Check("database", "warn", f"{detail}；当前代码为 schema {SCHEMA_VERSION}，启动时会自动升级"), meta
        return Check("database", "ok", detail), meta
    finally:
        connection.close()


def _sample_cipher(connection: sqlite3.Connection, table: str, column: str) -> bytes | None:
    try:
        row = connection.execute(f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL LIMIT 1').fetchone()
    except sqlite3.Error:
        return None
    if not row or row[0] is None:
        return None
    value = row[0]
    return bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else None


def _vault_check(settings: WebSettings, db_path: Path | None) -> Check:
    path = Path(settings.secret_key_path)
    accounts_present = False
    if db_path is not None and db_path.exists():
        try:
            connection = _connect(db_path)
            try:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "accounts" in tables:
                    accounts_present = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] > 0
            finally:
                connection.close()
        except sqlite3.Error:
            pass
    if not path.exists():
        if accounts_present:
            return Check("vault", "fail", "凭据密钥缺失但数据库已有账号：必须恢复配对密钥，切勿新建覆盖")
        return Check("vault", "warn", f"凭据密钥尚未创建：{path}（首次启动自动生成）")
    try:
        info = path.stat()
    except OSError as exc:
        return Check("vault", "fail", f"凭据密钥无法读取（{type(exc).__name__}）")
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o600:
        return Check("vault", "fail", f"凭据密钥权限为 {mode:04o}，必须是 0600；应用会拒绝启动")
    try:
        box = SecretBox(path, create=False)
    except (ValueError, PermissionError, OSError) as exc:
        return Check("vault", "fail", f"凭据密钥不可用（{type(exc).__name__}）：检查属主、权限与文件内容")
    if not accounts_present:
        return Check("vault", "ok", f"{path}（0600）；数据库尚无账号，跳过解密抽样")
    if db_path is None or not db_path.exists():
        return Check("vault", "ok", f"{path}（0600）；数据库不可读，跳过解密抽样")
    try:
        connection = _connect(db_path)
        try:
            cipher = _sample_cipher(connection, "accounts", "secret_cipher") or _sample_cipher(connection, "sites", "proxy_cipher")
        finally:
            connection.close()
    except sqlite3.Error:
        cipher = None
    if cipher is None:
        return Check("vault", "warn", f"{path}（0600）；未找到可抽样的密文，无法确认与数据库配对")
    try:
        box.decrypt(cipher)
    except Exception:
        return Check("vault", "fail", "密钥与数据库不匹配：当前 credential.key 无法解密已有凭据，请恢复原始密钥")
    return Check("vault", "ok", f"{path}（0600）；已抽样解密，与数据库配对正常")


def _load_sites(db_path: Path | None, box: SecretBox | None, include_disabled: bool) -> tuple[list[SiteSpec], Check]:
    if db_path is not None and db_path.exists():
        try:
            connection = _connect(db_path)
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    "SELECT key, name, kind, base_url, backup_urls, timezone, quota_per_unit, proxy_cipher, enabled "
                    "FROM sites ORDER BY key"
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            rows = []
        specs: list[SiteSpec] = []
        for row in rows:
            if not row["enabled"] and not include_disabled:
                continue
            proxy = None
            if row["proxy_cipher"] is not None and box is not None:
                try:
                    proxy = box.decrypt(row["proxy_cipher"]).get("proxy_url")
                except Exception:
                    proxy = None
            try:
                specs.append(_spec_from_row(row, proxy))
            except (TypeError, ValueError):
                continue
        if specs:
            return specs, Check("sites_source", "ok", f"从数据库读取 {len(specs)} 个启用站点")
        return [], Check("sites_source", "warn", "数据库中没有可探测的启用站点")
    return (
        list(BUILTIN_SITES.values()),
        Check("sites_source", "warn", "数据库不可用，改用内置站点种子探测"),
    )


def _backup_urls(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if isinstance(item, str) and item)
    return ()


def _spec_from_row(row: sqlite3.Row, proxy: str | None) -> SiteSpec:
    unit = row["quota_per_unit"]
    try:
        unit = float(unit) if unit is not None else 500_000.0
    except (TypeError, ValueError):
        unit = 500_000.0
    return SiteSpec(
        key=str(row["key"]),
        name=str(row["name"]),
        kind=row["kind"],
        base_url=str(row["base_url"]),
        backup_urls=_backup_urls(row["backup_urls"]),
        timezone=str(row["timezone"] or "Asia/Shanghai"),
        quota_per_unit=unit,
        proxy_url=proxy,
    )


def _network_status(error: BaseException) -> str:
    message = str(error)
    low = message.lower()
    if "timeout" in low or "timed out" in low:
        return "timeout"
    if "ssl" in low or "tls" in low or "certificate" in low:
        return "tls_error"
    return "network"


def _payload_quota(payload: dict[str, Any]) -> float | None:
    candidates = [payload.get("quota_per_unit")]
    data = payload.get("data")
    if isinstance(data, dict):
        candidates.append(data.get("quota_per_unit"))
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if number > 0 and math.isfinite(number):
            return number
    return None


def _classify_response(status: int, text: str) -> tuple[str, str, float | None]:
    """把一次公开探测映射成 ``(status, detail, live_quota_unit)``。"""
    from checkin_app.providers.browser_fallback import looks_like_browser_challenge, requires_human_verification
    from checkin_app.providers.waf.acw import looks_like_challenge

    if looks_like_challenge(text):
        if requires_human_verification(text) or looks_like_browser_challenge(text):
            return "waf_blocked", SITE_DETAIL["waf_blocked"], None
        return "waf_challenge", SITE_DETAIL["waf_challenge"], None
    if status in {401, 403}:
        return "forbidden", f"{SITE_DETAIL['forbidden']}（HTTP {status}）", None
    if status == 429:
        return "rate_limited", f"{SITE_DETAIL['rate_limited']}（HTTP {status}）", None
    if status >= 500:
        return "upstream_error", f"{SITE_DETAIL['upstream_error']}（HTTP {status}）", None
    if not 200 <= status < 300:
        return "unexpected", f"{SITE_DETAIL['unexpected']}（HTTP {status}）", None
    try:
        payload = json.loads(text)
    except ValueError:
        return "unexpected", f"{SITE_DETAIL['unexpected']}（HTTP {status} 响应不是 JSON）", None
    if not isinstance(payload, dict):
        return "unexpected", f"{SITE_DETAIL['unexpected']}（HTTP {status} JSON 结构异常）", None
    data = payload.get("data")
    name = data.get("system_name") if isinstance(data, dict) else None
    detail = f"HTTP {status}，站点可达"
    if isinstance(name, str) and name.strip():
        detail += f"（{name.strip()[:40]}）"
    return "ok", detail, _payload_quota(payload)


async def probe_site(
    spec: SiteSpec,
    *,
    timeout: float = 15.0,
    transport: Any = None,
) -> SiteProbe:
    """公开探测单个站点；不携带凭据、不求解挑战、不跟随跨域跳转。"""
    from checkin_app.providers.transport import ChallengeError, TransportError, UntrustedOriginError

    try:
        configured = float(spec.quota_per_unit)
    except (TypeError, ValueError):
        configured = 0.0
    domain = spec.base_url
    try:
        from checkin_app.providers.transport import AsyncSiteClient

        async with AsyncSiteClient(spec, timeout=timeout, retries=0, transport=transport) as client:
            response = await client.request("GET", "/api/status", handle_waf=False)
            domain = client.base_url
            status, detail, live_quota = _classify_response(response.status_code, response.text)
            return SiteProbe(
                key=spec.key,
                name=spec.name,
                base_url=spec.base_url,
                status=status,
                detail=detail,
                http_status=response.status_code,
                domain_used=domain,
                quota_per_unit=live_quota,
                configured_quota_per_unit=configured,
            )
    except ChallengeError:
        return SiteProbe(spec.key, spec.name, spec.base_url, "waf_blocked", SITE_DETAIL["waf_blocked"], configured_quota_per_unit=configured)
    except UntrustedOriginError:
        return SiteProbe(spec.key, spec.name, spec.base_url, "unexpected", "站点跳转到受信 Origin 之外，已按安全边界阻止", configured_quota_per_unit=configured)
    except TransportError as exc:
        status = _network_status(exc)
        return SiteProbe(spec.key, spec.name, spec.base_url, status, SITE_DETAIL[status], configured_quota_per_unit=configured)
    except Exception as exc:  # pragma: no cover - 防御未知 SDK 异常，仍给出可读结论
        status = _network_status(exc)
        return SiteProbe(
            spec.key, spec.name, spec.base_url, status,
            f"{SITE_DETAIL[status]}（{type(exc).__name__}）", configured_quota_per_unit=configured,
        )


async def run_doctor(
    settings: WebSettings | None = None,
    *,
    timeout: float = 15.0,
    skip_network: bool = False,
    include_disabled: bool = False,
    only_sites: tuple[str, ...] = (),
    transport: Any = None,
    now: datetime | None = None,
) -> DoctorReport:
    """执行只读体检并汇总为 :class:`DoctorReport`。"""
    report = DoctorReport(generated_at=now or datetime.now(UTC))
    try:
        config = settings or WebSettings()
    except Exception as exc:  # pydantic ValidationError 等
        report.checks.append(Check("settings", "fail", _format_validation_error(exc)))
        return report
    report.checks.append(Check("settings", "ok", "环境变量与 .env 可解析"))
    if not config.configured_token():
        report.checks.append(Check("admin_token", "warn", "未配置 ADMIN_TOKEN：Web 管理台将拒绝访问"))
    else:
        report.checks.append(Check("admin_token", "ok", "ADMIN_TOKEN 已配置（值不打印）"))
    if not config.public_base_url:
        report.checks.append(Check("public_base_url", "warn", "未配置 PUBLIC_BASE_URL：浏览器写操作会被 Origin 校验拒绝"))
    else:
        report.checks.append(Check("public_base_url", "ok", f"外部 Origin：{config.public_base_url}"))

    db_path = _sqlite_path(config.db_url)
    db_check, _ = _database_check(db_path)
    report.checks.append(db_check)
    report.checks.append(_vault_check(config, db_path))

    if skip_network:
        report.checks.append(Check("network", "ok", "已跳过站点探测（--skip-network）"))
        return report

    box = None
    try:
        if Path(config.secret_key_path).exists():
            box = SecretBox(config.secret_key_path, create=False)
    except Exception:
        box = None
    specs, source_check = _load_sites(db_path, box, include_disabled)
    report.checks.append(source_check)
    if only_sites:
        wanted = set(only_sites)
        selected = [spec for spec in specs if spec.key in wanted]
        missing = sorted(wanted - {spec.key for spec in specs})
        if missing:
            report.checks.append(Check("sites_filter", "fail", "未找到站点：" + "、".join(missing)))
        specs = selected
    if specs:
        probes = await asyncio.gather(*(probe_site(spec, timeout=timeout, transport=transport) for spec in specs))
        report.sites.extend(probes)
    return report
