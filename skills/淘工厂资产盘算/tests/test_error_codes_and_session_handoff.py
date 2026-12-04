"""Offline: stable error codes and the post-export lookup session handoff."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import company_run as c
import tgc_runtime


def load_pipeline():
    spec = importlib.util.spec_from_file_location(
        'pipeline_error_code_test', Path(c.__file__).with_name('pansuan_pipeline.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ErrorCodeTests(unittest.TestCase):
    def test_pipeline_error_stays_a_value_error_with_code(self):
        error = c.PipelineError('source_file_modified', '已完成阶段文件已被外部更改：x.xlsx')
        self.assertIsInstance(error, ValueError)
        self.assertEqual(error.code, 'source_file_modified')
        self.assertIn('外部更改', str(error))

    def test_error_code_is_an_enumeration_never_exception_text(self):
        pipeline = load_pipeline()
        self.assertEqual(pipeline.error_code(c.PipelineError('main_workbook_modified', '/secret/path')),
                         'main_workbook_modified')
        # Unsafe or sensitive-looking codes are not forwarded.
        self.assertEqual(pipeline.error_code(c.PipelineError('Has Space', 'x')), 'unclassified')
        self.assertEqual(pipeline.error_code(c.PipelineError('cookie_value', 'x')), 'unclassified')
        self.assertEqual(pipeline.error_code(ValueError('/Users/someone/file.xlsx')), 'unclassified')
        self.assertEqual(pipeline.error_code(KeyError('run_id')), 'unclassified')
        self.assertEqual(pipeline.error_code(OSError('disk')), 'filesystem_or_network_error')
        self.assertEqual(pipeline.error_code(ImportError('lxml')), 'dependency_import_failed')
        self.assertEqual(pipeline.error_code(RuntimeError('boom')), 'unexpected_runtime_error')
        import fine_product_lookup
        self.assertEqual(pipeline.error_code(fine_product_lookup.LookupError('订单接口响应结构无效')),
                         'fine_product_lookup_failed')

    def test_legacy_state_stop_carries_code(self):
        args = SimpleNamespace(company_name='测试', module='all', canonical_module='all',
            order_pay_start='2026-09-01', order_pay_end='2026-09-30',
            write_off_start='2026-09-01', write_off_end='2026-10-31', mode='export', resume=True)
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / 'business'; folder.mkdir()
            (folder / '.company-run.json').write_text('{}')
            with patch.object(tgc_runtime, 'runtime_for', return_value=Path(td) / 'internal'):
                with self.assertRaises(c.PipelineError) as caught:
                    c.execute(args, folder, ['export'], None, lambda _: self.fail('must not run'),
                              None, None, None)
        self.assertEqual(caught.exception.code, 'legacy_in_folder_state')

    def test_serial_stop_reports_code_in_summary(self):
        pipeline = load_pipeline()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = pipeline.main(['--companies', '公司A', '公司A', '--batch-folder', '/nonexistent/batch'])
        self.assertEqual(rc, 2)
        summary = json.loads(stdout.getvalue().splitlines()[-1])['summary']
        self.assertEqual(summary['reason'], 'serial_input_or_artifact_binding_failed')
        self.assertEqual(summary['error_code'], 'serial_companies_invalid')


class LookupSessionHandoffTests(unittest.TestCase):
    def args(self, resume=False):
        return SimpleNamespace(company_name='测试', module='all', canonical_module='all',
            order_pay_start='2026-09-01', order_pay_end='2026-09-30',
            write_off_start='2026-09-01', write_off_end='2026-10-31',
            mode='export', resume=resume, fine_product_source='taogongchang',
            transport='auto', browser='auto', erp_transport='auto', erp_browser='auto',
            erp_bridge_url=None, erp_expect_company=None)

    def drive(self, sessions):
        """Run once per fake session module; return (codes, summaries, export_calls, journal)."""
        from openpyxl import Workbook
        with tempfile.TemporaryDirectory() as td:
            folder, state = Path(td) / 'business', Path(td) / 'internal'
            args = self.args()
            exports = []

            def run(command):
                exports.append(command)
                folder.mkdir(parents=True, exist_ok=True)
                fine = folder / '处罚数据.xlsx'
                wb = Workbook(); ws = wb.active; ws.title = '处罚数据'
                ws.append(['主订单编号', '商品id', '商品标题', '处罚金额', '处罚内容'])
                ws.append(['123', None, None, 10]); wb.save(fine); wb.close()
                receipt = {'run_id': command[command.index('--run-id') + 1], 'company': '测试',
                    'folder': str(folder.resolve()), 'dates': {k: getattr(args, k) for k in
                    ('order_pay_start', 'order_pay_end', 'write_off_start', 'write_off_end')},
                    'files': {fine.name: c.digest(fine)},
                    'results': {'punishment-data': {'status': 'completed'}}}
                Path(command[command.index('--result-file') + 1]).write_text(
                    json.dumps(receipt), encoding='utf-8')
                return 0

            original_loader = c.load_module
            current = {}

            def loader(path, name):
                if name == 'fine_lookup_tgc_session':
                    return current['session']
                return original_loader(path, name)

            def resolve(chinese, english, script):
                return Path(c.__file__).parents[2] / chinese / 'scripts' / script

            codes, summaries = [], []
            with patch.object(tgc_runtime, 'runtime_for', return_value=state), \
                    patch.object(c, 'load_module', side_effect=loader):
                for index, session in enumerate(sessions):
                    current['session'] = session
                    args.resume = index > 0
                    stdout = io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                        codes.append(c.execute(args, folder, ['export'], None, run, None, None, resolve))
                    found = [json.loads(line)['summary'] for line in stdout.getvalue().splitlines()
                             if line.startswith('{') and 'summary' in json.loads(line)]
                    summaries.append(found[-1] if found else None)
                journal = json.loads((state / '.company-run.json').read_text(encoding='utf-8'))
            return codes, summaries, exports, journal

    @staticmethod
    def expired():
        return SimpleNamespace(build_session=lambda *a: {'headers': {}, 'session': None},
                               check_session=lambda *a: False)

    @staticmethod
    def unavailable():
        class SessionError(RuntimeError):
            pass

        def build(*_):
            raise SessionError('Cached cookies expired; raw text must not leak')
        return SimpleNamespace(build_session=build, check_session=lambda *a: True,
                               SessionError=SessionError)

    def test_expired_session_is_agent_handoff_without_reexport(self):
        codes, summaries, exports, journal = self.drive([self.expired()])
        self.assertEqual(codes, [3])
        self.assertEqual(summaries[0]['execution_status'], 'awaiting_agent')
        self.assertEqual(summaries[0]['recovery']['reason'], 'session_expired')
        self.assertEqual(summaries[0]['recovery']['service'], 'taogongchang')
        self.assertEqual(journal['stage'], 'exported')
        self.assertEqual(len(exports), 1)

    def test_session_error_is_handoff_and_text_does_not_leak(self):
        codes, summaries, exports, journal = self.drive([self.unavailable()])
        self.assertEqual(codes, [3])
        self.assertEqual(summaries[0]['recovery']['reason'], 'session_unverified')
        self.assertNotIn('raw text', json.dumps(summaries[0]))
        self.assertEqual(journal['stage'], 'exported')

    def test_same_cause_twice_becomes_failed_and_never_reexports(self):
        codes, summaries, exports, _ = self.drive([self.expired(), self.expired()])
        self.assertEqual(codes, [3, 2])
        self.assertEqual(summaries[1]['execution_status'], 'failed')
        self.assertEqual(len(exports), 1)

    def test_resume_after_recovery_completes_lookup_and_clears_handoff(self):
        class Response(io.BytesIO):
            status = 200

        def open_order(request, timeout):
            response = Response(json.dumps(
                {'data': [{'tradeId': '123', 'auctionId': '456', 'auctionTitle': '商品'}]}).encode())
            response.geturl = lambda: request.full_url
            return response
        healthy = SimpleNamespace(
            build_session=lambda *a: {'headers': {}, 'session': SimpleNamespace(open=open_order)},
            check_session=lambda *a: True)
        codes, summaries, exports, journal = self.drive([self.expired(), healthy])
        self.assertEqual(codes, [3, 0])
        self.assertEqual(len(exports), 1)
        self.assertEqual(journal['stage'], 'complete')
        self.assertNotIn('recovery', journal)
        self.assertEqual(journal['tgc_product_lookup']['status'], 'completed')


if __name__ == '__main__':
    unittest.main()
