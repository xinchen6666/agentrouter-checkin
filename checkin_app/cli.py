"""命令行入口：``python -m checkin_app doctor``。

``doctor`` 是整个应用唯一"不依赖 Web 进程也能回答'现在到底能不能签到'"的入口，
因此它固定为只读：不登录、不写库、不触发批次。退出码与参考实现的
``diagnose`` 保持一致，方便接 cron/监控：

* ``0`` 正常；
* ``1`` 有告警（站点可达但有 WAF 挑战/配额换算漂移等）；
* ``2`` 需要处理（配置、数据库、密钥或站点网络不可用）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from typing import Sequence

from checkin_app import __version__
from checkin_app.diagnostics import run_doctor


def _positive_float(text: str) -> float:
    """Reject NaN/inf and unreasonable values before they reach the transport."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是数字") from None
    if not math.isfinite(value) or not 1.0 <= value <= 120.0:
        raise argparse.ArgumentTypeError("超时必须在 1–120 秒之间")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="checkin", description="agentrouter-checkin 运维入口")
    parser.add_argument("--version", action="version", version=f"agentrouter-checkin {__version__}")
    commands = parser.add_subparsers(dest="command")
    doctor = commands.add_parser("doctor", help="只读体检：配置、数据库、密钥与站点连通性")
    doctor.add_argument("--json", action="store_true", help="只输出一行 JSON（便于监控采集）")
    doctor.add_argument("--timeout", type=_positive_float, default=15.0, help="单个站点探测超时秒数，1–120（默认 15）")
    doctor.add_argument("--skip-network", action="store_true", help="只检查本地配置/数据库/密钥，不联网")
    doctor.add_argument("--include-disabled", action="store_true", help="同时探测已停用的站点")
    doctor.add_argument("--site", action="append", default=[], metavar="KEY", help="只探测指定站点，可重复")
    commands.add_parser("version", help="打印版本号")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "version":
        print(f"agentrouter-checkin {__version__}")
        return 0
    if args.command != "doctor":
        parser.print_help()
        return 2
    try:
        report = asyncio.run(
            run_doctor(
                timeout=float(args.timeout),
                skip_network=bool(args.skip_network),
                include_disabled=bool(args.include_disabled),
                only_sites=tuple(item.strip() for item in (args.site or ()) if item.strip()),
            )
        )
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # 体检本身失败也要给出稳定结论，不抛栈污染监控
        if args.json:
            print(json.dumps({"schema_version": 1, "result": "fail", "error": type(exc).__name__}, ensure_ascii=False))
        else:
            print(f"doctor 执行失败（{type(exc).__name__}），请加 --json 或查看容器日志。", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, separators=(",", ":")))
    else:
        print(report.as_text())
    return report.exit_code
