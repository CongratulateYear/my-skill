"""Exercise real Python and PowerShell process boundaries with offline fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
POWERSHELL = shutil.which('pwsh') or shutil.which('powershell')


class EntryPointTests(unittest.TestCase):
    def test_python_cli_overrides_legacy_output_encoding(self):
        env = dict(os.environ, PYTHONIOENCODING='ascii', PYTHONUTF8='0')
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / 'pansuan_pipeline.py'), '--help'],
            capture_output=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertIn('淘工厂资产盘算', result.stdout.decode('utf-8'))
        self.assertEqual(result.stderr, b'')

    def test_all_module_chinese_alias_keeps_merge_in_dry_run(self):
        with tempfile.TemporaryDirectory(prefix='tgc-alias-dry-run-') as td:
            batch = Path(td)/'must-not-exist'
            result = subprocess.run([sys.executable, str(SCRIPTS / 'pansuan_pipeline.py'),
                '--company-name','测试','--module','所有流程','--order-pay-start','2026-09-01',
                '--order-pay-end','2026-09-30','--write-off-start','2026-10-01',
                '--write-off-end','2026-10-31','--batch-folder',str(batch),'--dry-run'],
                capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8'))
            self.assertIn(b'strict merge', result.stdout)
            self.assertNotIn('跳过合并'.encode(), result.stdout)
            self.assertFalse(batch.exists())

    def test_python_invalid_arguments_keep_exit_two(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / 'pansuan_pipeline.py')],
            capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        result.stderr.decode('utf-8')

    def test_serial_source_ref_reports_safe_startup_diagnostics(self):
        with tempfile.TemporaryDirectory(prefix='tgc-source-ref-') as td:
            batch = Path(td) / 'must-not-exist'
            command = [sys.executable, str(SCRIPTS / 'pansuan_pipeline.py'),
                       '--companies', '合成甲', '合成乙', '--batch-folder', str(batch),
                       '--order-pay-start', '2026-09-01', '--order-pay-end', '2026-09-30',
                       '--write-off-start', '2026-09-01', '--write-off-end', '2026-10-31']
            for arguments, code, detail in (
                (['--source-message-ref'], 'serial_source_ref_missing', '缺少消息编号'),
                (['--source-message-ref', '--dry-run'], 'serial_source_ref_missing', '缺少消息编号'),
                (['--source-message-ref', 'current-turn'], 'serial_source_ref_invalid', '格式无效'),
            ):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(command + arguments, capture_output=True,
                                            encoding='utf-8', timeout=30)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    summary = json.loads(result.stdout)['summary']
                    self.assertEqual(summary['error_code'], code)
                    self.assertIn('--source-message-ref', summary['error_detail'])
                    self.assertIn(detail, summary['error_detail'])
                    self.assertIn(summary['error_detail'], result.stderr)
                    self.assertNotIn('current-turn', result.stdout + result.stderr)
                    self.assertFalse(batch.exists())
            for arguments in ([], ['--source-message-ref', 'm00123']):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(command + ['--dry-run', *arguments], capture_output=True,
                                            encoding='utf-8', timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(json.loads(result.stdout)['dry_run'])
                    self.assertFalse(batch.exists())

    def test_missing_dependency_keeps_exit_two_and_utf8(self):
        code = (
            "import sys; from pathlib import Path; "
            "sys.path.insert(0, sys.argv[1]); import pansuan_pipeline as pipeline; "
            "pipeline.configure_cli_encoding(); "
            "pipeline.DEPENDENCIES = [('合成依赖', Path('missing-fixture.py'))]; "
            "pipeline.check_dependencies()"
        )
        result = subprocess.run(
            [sys.executable, '-c', code, str(SCRIPTS)],
            capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn('缺少依赖', result.stderr.decode('utf-8'))

    def run_launcher(self, script, *args):
        return subprocess.run(
            [POWERSHELL, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script), '-Python', sys.executable, *args],
            capture_output=True, timeout=30)

    @unittest.skipUnless(POWERSHELL, 'PowerShell is unavailable')
    def test_launcher_preserves_exit_codes_unicode_and_arguments(self):
        with tempfile.TemporaryDirectory(prefix='tgc-entry-') as folder:
            root = Path(folder)
            launcher = root / 'run_pipeline.ps1'
            shutil.copyfile(SCRIPTS / launcher.name, launcher)
            (root / 'pansuan_pipeline.py').write_text(
                "import json, os, sys\n"
                "print(json.dumps({'text': '中文罚款', 'args': sys.argv[2:], "
                "'encoding': os.environ['PYTHONIOENCODING']}, ensure_ascii=False))\n"
                "print('中文诊断', file=sys.stderr)\n"
                "sys.exit(int(sys.argv[1]))\n", encoding='utf-8')
            for code in (0, 2, 3):
                with self.subTest(code=code):
                    result = self.run_launcher(launcher, str(code), '--companies', '公司 A',
                                               '公司乙', '--resume', '--record-logout')
                    self.assertEqual(result.returncode, code, result.stderr.decode('utf-8'))
                    payload = json.loads(result.stdout.decode('utf-8-sig'))
                    self.assertEqual(payload['text'], '中文罚款')
                    self.assertEqual(payload['encoding'], 'utf-8')
                    self.assertEqual(payload['args'], ['--companies', '公司 A', '公司乙',
                                                       '--resume', '--record-logout'])
                    self.assertIn('中文诊断', result.stderr.decode('utf-8'))

    @unittest.skipUnless(POWERSHELL, 'PowerShell is unavailable')
    def test_real_launcher_serial_dry_run_has_no_business_writes(self):
        with tempfile.TemporaryDirectory(prefix='tgc-cli-') as folder:
            batch = Path(folder) / '新批次'
            result = self.run_launcher(SCRIPTS / 'run_pipeline.ps1', '--companies',
                                       '合成公司甲', '合成公司乙', '--batch-folder', str(batch),
                                       '--mode', 'export', '--module', '罚款',
                                       '--order-pay-start', '2026-11-01', '--order-pay-end', '2026-11-30',
                                       '--write-off-start', '2026-11-01', '--write-off-end', '2026-11-30',
                                       '--dry-run')
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8'))
            self.assertTrue(json.loads(result.stdout.decode('utf-8-sig'))['dry_run'])
            self.assertFalse(batch.exists())

    @unittest.skipUnless(POWERSHELL, 'PowerShell is unavailable')
    def test_launcher_rejects_missing_executable(self):
        result = subprocess.run(
            [POWERSHELL, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(SCRIPTS / 'run_pipeline.ps1'),
             '-Python', str(SCRIPTS / 'missing-python.exe')],
            capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b'Pipeline launcher failed', result.stderr)


if __name__ == '__main__':
    unittest.main()
