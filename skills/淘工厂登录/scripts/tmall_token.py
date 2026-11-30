#!/usr/bin/env python3
"""Secret-safe session diagnostic. Never outputs cookies, headers or XSRF.
Use tmall_session.build_session() in process for actual authenticated requests.
Legacy --with-headers is rejected; CLI output is status metadata only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tmall_session  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEED_LOGIN = 3


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - non-fatal convenience
                pass

    parser = argparse.ArgumentParser(description="获取当前浏览器天猫会话的 XSRF token（不落盘）")
    parser.add_argument("--browser", default="auto", choices=[*tmall_session.BROWSERS, "auto"])
    parser.add_argument("--domain", default=tmall_session.DEFAULT_DOMAIN)
    parser.add_argument("--transport", default="auto", choices=tmall_session.TRANSPORTS,
                        help="auto/playwright=官方扩展内存复用；cookie=显式原生库；bridge=兼容别名")
    parser.add_argument("--bridge-url", default="", help="已弃用，不连接旧页面桥")
    parser.add_argument("--expect-account", default="",
                        help="已弃用兼容参数；不执行账号或手机号匹配判断")
    parser.add_argument("--expect-company", default="",
                        help="已弃用兼容参数；不执行公司名称匹配判断")
    parser.add_argument("--wait", type=float, default=0.0,
                        help="刚点完登录时最多等这么多秒让 cookie 落库")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--with-headers", action="store_true",
                        help="JSON 里附带完整请求头（含 cookie，仅限调用方内存中使用）")
    args = parser.parse_args(argv)

    started = time.monotonic()

    def fetch() -> tuple[bool, str, dict, Any]:
        try:
            built = tmall_session.build_session(
                args.transport, args.browser, args.domain, args.bridge_url or None)
        except tmall_session.BridgeSessionError as exc:
            return False, f"no-session: {str(exc).splitlines()[0]}", {}, None
        except tmall_session.SessionError as exc:
            return False, f"no-cookie: {str(exc).splitlines()[0]}", {}, None
        headers = built["headers"]
        if not tmall_session.check_session(headers, built["session"]):
            return False, "expired", headers, built["session"]
        return True, "logged-in", headers, built["session"]

    try:
        ok, reason, headers, _session = fetch()
        deadline = started + max(args.wait, 0.0)
        while not ok and time.monotonic() < deadline:
            time.sleep(max(min(args.interval, 5.0), 0.5))
            ok, reason, headers, _session = fetch()
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "reason": "error",
            "detail": f"{type(exc).__name__}: {exc}",
            "waitedSeconds": round(time.monotonic() - started, 1),
        }, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    if not ok:
        payload = {
            "ok": False,
            "reason": reason,
            "accountHint": tmall_session.account_hint(headers) if headers else "",
            "loginUrl": "https://tgcwork.tmall.com/login",
            "action": "先按「淘工厂登录」skill 的登录流程用 magpie-browser 登录，再重跑本命令。",
            "waitedSeconds": round(time.monotonic() - started, 1),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"需要登录（{reason}）", file=sys.stderr)
        return EXIT_NEED_LOGIN

    payload = {
        "ok": True,
        "reason": "logged-in",
        "accountHint": tmall_session.account_hint(headers),
        "cookieCount": len(headers.get("cookie", "").split("; ")),
        "hasXsrf": bool(headers.get("x-xsrf-token", "")),
        "waitedSeconds": round(time.monotonic() - started, 1),
    }
    if args.with_headers:
        print(json.dumps({"ok": False, "reason": "secret-output-disabled",
                          "action": "Use tmall_session.build_session in process; CLI never prints cookies or tokens."}))
        return EXIT_ERROR
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"token 已获取：{payload['accountHint']}", file=sys.stderr)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
