#!/usr/bin/env python3
"""Single entry point for the tmall login gate (cross-platform).

Prints ONE JSON object on stdout so callers can branch on it, and exits with:

  0  LOGGED_IN    the browser's tmall cookies are usable right now
  3  NEED_LOGIN   session unavailable or expired -> follow recovery in a NEW
                  own Magpie tab in the already-open browser:
                  1) not logged in -> sign in with the task account
                  2) any existing login -> log out first, then sign in with the task account
  1  ERROR        unexpected failure (keychain / DPAPI / decrypt / cookie db)

Transport: --transport auto (default) uses official Playwright Extension and RAM scope reuse. Explicit cookie mode
retains native cookie-store compatibility without cross-process memory reuse.

This script never opens a browser window, never launches a second browser, and
never touches a password: driving the form is the agent's job (SKILL.md
「登录流程」). It only reports state, plus the concrete next `action` for the
agent, and can optionally wait for the login to land so the caller does not
race the browser. It checks login state only and does not compare logged-in
company names or phone numbers (`--expect-account` and `--expect-company` are
retained only as ignored compatibility flags).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tmall_session  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEED_LOGIN = 3

LOGIN_URL = "https://tgcwork.tmall.com/login"

# Recovery instructions only: do not change session transport or validation logic.
RECOVERY_ROUTE = (
    "固定恢复路线：用 magpie-browser 在当前已打开的浏览器中 tab_new 新建自己的 Magpie 标签页，"
    "不复用用户、其他 agent 或旧标签页，不新开浏览器或 profile。"
    "同一次恢复继续用自己新建的同一标签页，不必每步再开。"
    "打开 https://tgc.tmall.com/ds/page/supplier/home，用 snapshot 判断页面是否已登录，"
    "仅按两种情况处理：1) 页面未登录（无公司登录），直接登录用户本轮给定账号；"
    "2) 页面存在任何登录信息/已登录（无论当前是什么公司），先在自己的页真实退出，再登录用户本轮给定账号。"
    "明确进入登录表单时使用 https://tgcwork.tmall.com/login。"
    "不对比已登录公司的名称或手机号。"
    "账号登录时只使用用户本轮给定凭据；密码不落盘、不回显、不写 shell、文件或日志。"
    "工具允许代填时，先清空账号并填写本轮目标账号，再清空密码框（包括账号输入触发的自动填充）并填写本轮密码。"
    "对密码框先 click 聚焦再 type，提交前核对掩码位数未截断。验证码由用户人工完成。"
    "上下文压缩后可通过会话上下文恢复工具在内存中恢复本轮用户原始消息并使用凭据，不得恢复到文件或回显密码；"
    "仅原始消息确实无法取回或工具要求本人登录时请用户在表单登录。不得从系统凭据库读取密码。"
    "登录完成后使用官方 Playwright Extension 读取 Cookie，不启动页面桥或注入脚本。"
    "更换公司或登录恢复后须结束旧执行 scope，并开始新的内存 scope；不静默刷新旧缓存。"
    "随后重跑本命令，以服务端登录态验证通过（loggedIn=true 且退出码 0）为成功标准，"
    "页面跳转或扩展已连接均不代表成功。"
)

ACTION = {
    "loggedIn": "服务端登录态校验通过，继续原流程。",
    "no-cookie": "本机未取得可用 cookie，不据此认定浏览器未登录。" + RECOVERY_ROUTE,
    "no-session": "会话尚不可用；no-session 不等于未登录，先检查自己新建的页面。" + RECOVERY_ROUTE,
    "expired": "服务端未确认登录态有效，先检查自己新建的页面，不盲目填表。" + RECOVERY_ROUTE,
}


def probe(
    browser: str,
    domain: str,
    transport: str = "auto",
    bridge_url: str | None = None,
) -> dict[str, object]:
    try:
        built = tmall_session.build_session(transport, browser, domain, bridge_url)
    except tmall_session.BridgeSessionError as exc:
        # 保留完整多行错误清单（每条浏览器路线的死因），只截长度不砍行。
        detail = "\n".join(str(exc).splitlines())[:1200] if str(exc) else "未知原因"
        return {
            "loggedIn": False,
            "reason": "no-session",
            "detail": detail,
            "accountHint": "",
            "cookieCount": 0,
            "hasXsrf": False,
            "action": ACTION["no-session"],
        }
    except tmall_session.SessionError as exc:
        detail = str(exc).splitlines()[0] if str(exc) else "未知原因"
        return {
            "loggedIn": False,
            "reason": "no-cookie",
            "detail": detail,
            "accountHint": "",
            "cookieCount": 0,
            "hasXsrf": False,
            "action": ACTION["no-cookie"],
        }
    headers = built["headers"]
    session = built["session"]
    ok = tmall_session.check_session(headers, session)
    return {
        "loggedIn": ok,
        "reason": "logged-in" if ok else "expired",
        "detail": "",
        "transport": built["transport"],
        "accountHint": tmall_session.account_hint(headers),
        "cookieCount": len([c for c in str(headers.get("cookie", "")).split("; ") if c]),
        "hasXsrf": "x-xsrf-token" in headers,
        "action": ACTION["loggedIn"] if ok else ACTION["expired"],
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - non-fatal convenience
                pass

    parser = argparse.ArgumentParser(description="检查天猫登录态；未登录直接登录，已登录先退出再登录本轮目标账号")
    parser.add_argument("--browser", default="auto", choices=[*tmall_session.BROWSERS, "auto"])
    parser.add_argument("--domain", default=tmall_session.DEFAULT_DOMAIN)
    parser.add_argument("--transport", default="auto", choices=tmall_session.TRANSPORTS,
                        help="auto/playwright=官方扩展与执行范围内存复用；cookie=显式旧原生库；bridge=playwright兼容别名")
    parser.add_argument("--bridge-url", default="", help="已弃用；不会连接旧页面桥")
    parser.add_argument("--wait", type=float, default=0.0,
                        help="浏览器里刚点完登录时，最多等这么多秒让 cookie 落库")
    parser.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒数")
    parser.add_argument("--expect-account", default="",
                        help="已弃用兼容参数；不再比对登录账号或手机号")
    parser.add_argument("--expect-company", default="",
                        help="已弃用兼容参数；不再比对已登录公司名称")
    args = parser.parse_args(argv)

    started = time.monotonic()
    bridge_url = args.bridge_url or None

    try:
        state = probe(args.browser, args.domain, args.transport, bridge_url)
        deadline = started + max(args.wait, 0.0)
        while not state["loggedIn"] and time.monotonic() < deadline:
            time.sleep(max(min(args.interval, 5.0), 0.5))
            state = probe(args.browser, args.domain, args.transport, bridge_url)
    except Exception as exc:  # never leak a traceback into the agent's JSON
        print(json.dumps({
            "loggedIn": False,
            "reason": "error",
            "detail": f"{type(exc).__name__}: {exc}",
            "action": "登录态检查失败，请人工确认浏览器与系统凭据状态后重试。",
            "loginUrl": LOGIN_URL,
            "waitedSeconds": round(time.monotonic() - started, 1),
        }, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    state["loginUrl"] = LOGIN_URL
    state["waitedSeconds"] = round(time.monotonic() - started, 1)
    state.setdefault("action", ACTION["loggedIn"])
    print(json.dumps(state, ensure_ascii=False, indent=2))
    if state["loggedIn"]:
        suffix = f"（{state.get('company', '')}）" if state.get("company") else ""
        via = f" [via {state.get('transport', '')}]" if state.get("transport") else ""
        print(f"登录态有效：{state['accountHint']}{suffix}{via}", file=sys.stderr)
        return EXIT_OK
    print(f"需要恢复或核对（{state['reason']}）：{state['detail'] or state['accountHint']}", file=sys.stderr)
    return EXIT_NEED_LOGIN


if __name__ == "__main__":
    raise SystemExit(main())
