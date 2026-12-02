"""Offline regression tests: recovery guidance and existing gate semantics.

No real browser, credentials, cookie database or remote service is accessed.
Run: python -B -m unittest discover -s <skill>/scripts -p test_recovery_prompts.py -v
"""
import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import browser_bridge
import ensure_login
import tmall_session


class RecoveryPromptTests(unittest.TestCase):
    def test_recovery_actions_use_fixed_route(self):
        for reason in ("no-cookie", "no-session", "expired"):
            with self.subTest(reason=reason):
                text = ensure_login.ACTION[reason]
                for word in ("tab_new", "自己的 Magpie", "Playwright Extension", "不对比已登录公司的名称或手机号"):
                    self.assertIn(word, text)
                self.assertNotIn("wrong-account", text)
                self.assertNotIn("服务端公司验证", text)
                self.assertNotIn("--expect-company", text)

    def test_ensure_login_ignores_company_and_account_and_skips_fetch_company(self):
        built = {"headers": {"cookie": "tracknick=other-hint", "x-xsrf-token": "xsrf"},
                 "session": None, "transport": "playwright"}
        with patch.object(tmall_session, "build_session", return_value=built), \
             patch.object(tmall_session, "check_session", return_value=True), \
             patch.object(tmall_session, "fetch_company", side_effect=AssertionError("must not query accountInfo")):
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                code = ensure_login.main(["--expect-account", "13800000000", "--expect-company", "目标公司"])
        self.assertEqual(code, 0)
        result = json.loads(output.getvalue())
        self.assertTrue(result["loggedIn"])
        self.assertEqual(result["reason"], "logged-in")
        self.assertNotIn("company", result)
        self.assertNotIn("erpMobile", result)

    def test_no_session_is_not_logged_out(self):
        self.assertIn("no-session 不等于未登录", ensure_login.ACTION["no-session"])

    def test_form_guidance_uses_two_login_cases_without_company_or_phone_check(self):
        for word in ("页面未登录（无公司登录），直接登录用户本轮给定账号",
                     "页面存在任何登录信息/已登录（无论当前是什么公司），先在自己的页真实退出，再登录用户本轮给定账号",
                     "不对比已登录公司的名称或手机号"):
            self.assertIn(word, ensure_login.RECOVERY_ROUTE)
        for word in ("用户本轮给定凭据", "先清空账号", "再清空密码框", "账号输入触发的自动填充",
                     "在内存中恢复本轮用户原始消息", "不得恢复到文件或回显密码", "先 click 聚焦再 type",
                     "掩码位数未截断", "验证码由用户人工完成", "https://tgcwork.tmall.com/login"):
            self.assertIn(word, ensure_login.RECOVERY_ROUTE)
        self.assertNotIn("保留自动填充", ensure_login.RECOVERY_ROUTE)
        self.assertNotIn("不得从历史会话恢复凭据", ensure_login.RECOVERY_ROUTE)
        self.assertNotIn("--expect-company", ensure_login.RECOVERY_ROUTE)
        self.assertNotIn("erpMobile", ensure_login.RECOVERY_ROUTE)

    def test_bridge_prompt_uses_owned_tab_and_source(self):
        text = browser_bridge.AGENT_HINT
        for word in ("不等于未登录", "tab_new", "read", "evaluate", "服务端登录态验证", "不复用用户",
                     "存在任何登录信息/已登录", "先真实退出再登录"):
            self.assertIn(word, text)
        self.assertNotIn("即成功", text)
        self.assertNotIn("--expect-company", text)

    def test_cookie_unavailable_does_not_assert_logged_out(self):
        with patch.object(tmall_session, "cookie_files", return_value=[]):
            with self.assertRaises(tmall_session.SessionError) as caught:
                tmall_session.build_headers()
        text = str(caught.exception)
        for word in ("不代表浏览器未登录", "Magpie", "Playwright Extension", "凭据"):
            self.assertIn(word, text)
        self.assertNotIn("复用已有标签", text)

    def test_v20_guidance_keeps_security_settings(self):
        with self.assertRaises(tmall_session.SessionError) as caught:
            tmall_session._decrypt(b"v20fake", b"unused", "tgc.tmall.com")
        self.assertIn("不更改浏览器加密设置", str(caught.exception))
        self.assertNotIn("关闭应用绑定加密", str(caught.exception))

    def test_bridge_error_still_yields_no_session(self):
        with patch.object(tmall_session, "build_session", side_effect=tmall_session.BridgeSessionError("offline")):
            state = ensure_login.probe("auto", tmall_session.DEFAULT_DOMAIN)
        self.assertFalse(state["loggedIn"])
        self.assertEqual(state["reason"], "no-session")
        self.assertEqual(state["action"], ensure_login.ACTION["no-session"])

    def test_scope_recovery_explicit(self):
        self.assertIn("新的内存 scope", ensure_login.RECOVERY_ROUTE)
        self.assertNotIn("bridge_agent.js", ensure_login.RECOVERY_ROUTE)


if __name__ == "__main__":
    unittest.main()
