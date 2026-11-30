import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import URLError

scripts = Path(__file__).resolve().parents[1] / 'scripts'
login_scripts = scripts.parents[1] / '淘工厂登录' / 'scripts'
sys.path.insert(0, str(scripts))
sys.path.insert(0, str(login_scripts))
import playwright_session as adapter
import switch_session
import tmall_session


class SwitchProbeTests(unittest.TestCase):
    def test_logged_out_requires_an_explicit_server_false(self):
        with patch.object(adapter, 'read_tmall_logout_snapshot', return_value={
                'cookies': [], 'userAgent': 'offline test'}), patch.object(adapter, 'scoped_opener') as opener:
            result = opener.return_value.open.return_value.__enter__.return_value
            for payload, expected in [({'data': False}, True), ({'data': True}, False),
                                      ({'data': None}, False), ({'data': 'false'}, False)]:
                result.read.return_value = json.dumps(payload).encode()
                with switch_session.probe('auto', 'auto', signed_out=True) as verified:
                    self.assertIs(verified, expected)
            opener.return_value.open.side_effect = URLError('offline')
            with switch_session.probe('auto', 'auto', signed_out=True) as verified:
                self.assertFalse(verified)

    def test_child_uses_the_snapshot_validated_by_the_switch_gate(self):
        payload = {'userAgent': 'offline test', 'cookies': [{'name': 'session',
                   'value': 'test-fixture', 'domain': 'scm.tmall.com', 'path': '/', 'secure': True}]}
        child = ('import playwright_session as p; '
                 'assert p.acquire_cookies(p.TMALL_URLS)["cookies"][0]["value"] == "test-fixture"')
        with patch.object(adapter, '_provider', return_value=payload) as provider, patch(
                'company_run.load_module', return_value=tmall_session), patch.object(
                tmall_session, 'login_status', return_value=True) as status:
            with switch_session.probe('auto', 'auto', signed_out=False) as verified:
                self.assertTrue(verified)
                subprocess.run([sys.executable, '-c', child], cwd=login_scripts, check=True)
            provider.assert_called_once()
            status.assert_called_once()
