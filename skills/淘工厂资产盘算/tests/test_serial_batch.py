"""Offline end-to-end serial controller + real company journal, mocked I/O only."""
import contextlib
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
import serial_batch as b
import pansuan_pipeline as p
import tgc_runtime


class SerialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.batch = self.root / 'batch'
        self.calls = []; self.gates = []; self.readiness = {}; self.erp = False
        self.interrupt = False
        self.signed_in = True
        self.switch_probes = []
        self.switch_scope = False
        @contextlib.contextmanager
        def probe(browser, transport, *, signed_out):
            self.switch_probes.append(signed_out)
            self.switch_scope = not signed_out and self.signed_in is True
            try:
                yield self.signed_in is (not signed_out)
            finally:
                self.switch_scope = False
        mock = patch.object(b, 'probe', side_effect=probe)
        mock.start(); self.addCleanup(mock.stop)
        def runtime(path):
            import hashlib
            return self.root / 'runtime' / hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest()
        self.runtime = runtime
        for module in (b, tgc_runtime):
            mock = patch.object(module, 'runtime_for', side_effect=runtime)
            mock.start(); self.addCleanup(mock.stop)
        original = c.load_module
        def loader(path, name):
            if name == 'inventory_validation':
                return SimpleNamespace(snapshot_fine=lambda _: {}, validate_fine=lambda *a: {'ok': True})
            if name == 'chain_match':
                return SimpleNamespace(extract_order_ids=lambda _: ['123'])
            if name == 'company_erp_preflight':
                return SimpleNamespace(can_resume_offline=lambda *a: False, ExportError=ValueError)
            return original(path, name)
        mock = patch.object(c, 'load_module', side_effect=loader)
        mock.start(); self.addCleanup(mock.stop)

    def argv(self, resume=False):
        result = ['--companies', 'A', 'B', '--batch-folder', str(self.batch), '--mode', 'export']
        for key in ('order-pay-start', 'order-pay-end', 'write-off-start', 'write-off-end'):
            result += ['--' + key, '2026-09-01']
        return result + (['--resume'] if resume else [])

    def company_main(self, argv):
        if '--dry-run' in argv:
            return 0
        company = argv[argv.index('--company-name') + 1]
        if company != 'A' and (company, 'export') not in self.calls:
            self.assertTrue(self.switch_scope)
        a = SimpleNamespace(company_name=company, module='all', canonical_module='all',
            order_pay_start='2026-09-01', order_pay_end='2026-09-01',
            write_off_start='2026-09-01', write_off_end='2026-09-01', mode='export',
            resume='--resume' in argv, fine_product_source='jushuitan', transport='auto', browser='auto',
            erp_transport='playwright', erp_browser='auto', erp_bridge_url=None, erp_expect_company=None)
        folder = self.batch / (company + '_2026-09-01_2026-09-01')
        def gate(command):
            service = 'erp' if 'jst_session.py' in str(command) else 'tgc'
            self.gates.append((company, service))
            status = self.readiness.get((company, service))
            return (3, status) if status else (0, {'ok': True, 'loggedIn': True})
        def run(command):
            if '--prepare-only' in command:
                return 0
            if command[0] == 'export':
                self.calls.append((company, 'export'))
                if self.interrupt:
                    raise KeyboardInterrupt()
                fine = folder / '处罚数据.xlsx'; fine.write_bytes(b'synthetic')
                receipt = {'run_id': command[command.index('--run-id') + 1], 'company': company,
                    'folder': str(folder.resolve()), 'dates': {key: getattr(a, key) for key in
                    ('order_pay_start','order_pay_end','write_off_start','write_off_end')},
                    'files': {fine.name: c.digest(fine)},
                    'results': {'punishment-data': {'status': 'completed' if self.erp else 'zero'}}}
                Path(command[command.index('--result-file') + 1]).write_text(json.dumps(receipt))
                return 0
            self.calls.append((company, 'erp'))
            fine = folder / '处罚数据.xlsx'
            output = folder / '聚水潭订单' / 'fixture.xlsx'; output.parent.mkdir(exist_ok=True)
            output.write_bytes(b'offline ERP')
            report = {'ok': False, 'complete': False, 'matching_status': 'partial_match',
                'matching': {'counts': dict(matched=0, unmatched=1, ambiguous=0, invalid=0, conflict=0)},
                'output': str(output), 'receipt': {'shop': company, 'fine': str(fine.resolve()),
                'order_ids': ['123'], 'fine_before_sha256': c.digest(fine), 'fine_after_sha256': c.digest(fine),
                'output_sha256': c.digest(output), 'outputs_sha256': {str(output): c.digest(output)}}}
            Path(command[command.index('--result-file') + 1]).write_text(json.dumps(report))
            return 0
        return c.execute(a, folder, ['export'], None, run, gate, ['tgc'], lambda *a: self.root / 'jushuitan.py')

    def execute(self, argv=None):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            rc = b.execute(argv or self.argv(), self.company_main)
        self.text = stdout.getvalue()
        return rc, json.loads(self.text.splitlines()[-1])['summary']

    def switch_account(self, argv=None):
        self.signed_in = False
        rc, summary = self.execute((argv or self.argv(True)) + ['--record-logout'])
        self.assertEqual(rc, 3)
        self.assertEqual(summary['recovery']['reason'], 'switch_logout_verified')
        self.signed_in = True

    def start_first_company(self):
        return self.execute()

    def test_legacy_alias_binding_resumes_with_equivalent_inputs(self):
        from context_recovery import source_record
        period = '2026-09-01_2026-10-31'
        argv = self.argv() + ['--module', '所有流程', '--settlement-date', period.replace('_', '~'),
                              '--source-message-ref', 'm00123', '--browser', 'edge']
        self.assertEqual(self.execute(argv)[0], 3)
        root = self.runtime(self.batch)
        manifest = root / 'serial-inputs.json'
        metadata = root / 'serial-context.json'
        legacy = json.loads(manifest.read_text())
        self.assertEqual(legacy['inputs']['--module'], 'all')
        self.assertEqual(legacy['inputs']['--settlement-date'], period)
        legacy['inputs'].update({'--module': '所有流程', '--settlement-date': period.replace('_', '~')})
        c.save(manifest, legacy)
        c.save(metadata, source_record(legacy, ['m00123'], {'--browser': 'edge'}))
        before = (manifest.read_bytes(), metadata.read_bytes())
        for module, date in [('罚款', period), ('all', '2026-09-01_2026-10-30')]:
            with self.subTest(module=module, date=date), self.assertRaises(c.PipelineError) as rejected:
                self.execute(self.argv(True) + ['--module', module, '--settlement-date', date])
            self.assertEqual(rejected.exception.code, 'serial_resume_inputs_mismatch')
        resumed = self.argv(True) + ['--module', 'all', '--settlement-date', period]
        plan = self.execute(resumed)[1]['context_recovery']
        self.assertEqual(plan['source_message_refs'], ['m00123'])
        self.assertIn('edge', plan['resume_arguments'])
        self.switch_account(plan['resume_arguments'])
        self.assertEqual(self.execute(resumed)[0], 0)
        self.assertEqual(self.calls, [('A', 'export'), ('B', 'export')])
        self.assertEqual((manifest.read_bytes(), metadata.read_bytes()), before)


    def test_old_session_cannot_start_next_company(self):
        rc, summary = self.start_first_company()
        self.assertEqual(rc, 3)
        self.assertEqual(summary['next_company'], 'B')
        self.assertEqual(summary['remaining_companies'], ['B'])
        self.assertEqual(summary['recovery']['reason'], 'planned_company_switch')
        self.assertEqual(self.calls, [('A', 'export')])
        self.assertEqual(self.execute(self.argv(True))[1]['recovery']['reason'], 'switch_logout_required')
        for state in (True, None):
            self.signed_in = state
            rc, summary = self.execute(self.argv(True) + ['--record-logout'])
            self.assertEqual(rc, 3)
            self.assertEqual(summary['recovery']['reason'], 'switch_logout_unverified')
        self.assertEqual(self.calls, [('A', 'export')])
        self.assertNotIn(('B', 'tgc'), self.gates)
        self.switch_account()
        self.signed_in = False
        self.assertEqual(self.execute(self.argv(True))[1]['recovery']['reason'], 'switch_login_unverified')
        self.assertEqual(self.calls, [('A', 'export')])
        self.signed_in = True
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(rc, 0)
        self.assertEqual(summary['execution_status'], 'completed')
        self.assertEqual(self.calls, [('A', 'export'), ('B', 'export')])
        self.assertEqual(self.gates.count(('A', 'tgc')), 1)
        self.assertEqual(self.gates.count(('B', 'tgc')), 1)
        self.assertEqual(self.switch_probes.count(True), 3)
        self.assertEqual(self.switch_probes.count(False), 2)

    def test_first_company_already_signed_out_starts_directly(self):
        self.signed_in = False
        rc, summary = self.execute()
        self.assertEqual(rc, 3)
        self.assertEqual(summary['recovery']['reason'], 'planned_company_switch')
        self.assertEqual(self.switch_probes, [])
        self.assertEqual(self.calls, [('A', 'export')])

    def test_first_company_starts_without_logout_round_trip(self):
        rc, summary = self.execute()
        self.assertEqual(rc, 3)
        self.assertEqual(summary['current_company'], 'A')
        self.assertEqual(summary['recovery']['reason'], 'planned_company_switch')
        self.assertEqual(summary['next_company'], 'B')
        self.assertEqual(self.calls, [('A', 'export')])
        self.assertEqual(self.switch_probes, [])
        self.assertEqual(self.gates.count(('A', 'tgc')), 1)


    def test_record_logout_after_multiple_completed_companies_targets_next_pending(self):
        argv = self.argv()
        argv.insert(argv.index('--batch-folder'), 'C')
        self.assertEqual(self.execute(argv)[0], 3)
        argv.append('--resume')
        self.switch_account(argv)
        rc, summary = self.execute(argv)
        self.assertEqual(rc, 3)
        self.assertEqual(summary['current_company'], 'B')
        self.assertEqual(summary['next_company'], 'C')
        self.signed_in = False
        rc, summary = self.execute(argv + ['--record-logout'])
        self.assertEqual(rc, 3)
        self.assertEqual(len(summary['companies']), 2)
        self.assertEqual(summary['current_company'], 'B')
        self.assertEqual(summary['next_company'], 'C')
        self.assertEqual(summary['recovery']['target_company'], 'C')
        self.assertEqual(summary['remaining_companies'], ['C'])
        self.assertEqual(summary['recovery']['reason'], 'switch_logout_verified')
        self.signed_in = True
        self.assertEqual(self.execute(argv)[0], 0)
        with self.assertRaisesRegex(ValueError, 'no pending company switch'):
            self.execute(argv + ['--record-logout'])

    def test_export_done_erp_expired_resume_no_reexport_and_review_continues(self):
        self.erp = True
        self.readiness[('A', 'erp')] = {'session_status': 'session_expired'}
        rc, summary = self.execute()
        self.assertEqual(summary['recovery']['reason'], 'session_expired')
        self.assertEqual(summary['execution_status'], 'awaiting_agent')
        self.assertEqual(self.calls, [('A', 'export')])
        self.readiness.clear()
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(rc, 3)
        self.assertEqual(summary['next_company'], 'B')
        self.assertEqual(self.calls, [('A', 'export'), ('A', 'erp')])
        self.switch_account()
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [('A', 'export'), ('A', 'erp'), ('B', 'export'), ('B', 'erp')])
        self.assertEqual(summary['companies'][0]['conclusion'], '流程完成，存在待核查')

    def test_user_wait_stays_wait_and_unknown_exit_is_not_login(self):
        self.readiness[('A', 'tgc')] = {'reason': 'captcha_required'}
        rc, summary = self.execute()
        self.assertEqual(summary['recovery']['reason'], 'captcha_required')
        argv = self.argv(True)
        self.signed_in = False
        self.execute(argv + ['--record-logout'])
        self.signed_in = True
        rc, summary = self.execute(argv)
        self.assertEqual(summary['execution_status'], 'awaiting_user')
        self.assertEqual(self.calls, [])
        self.readiness[('A', 'tgc')] = {'reason': 'wrong-company'}
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(summary['execution_status'], 'awaiting_agent')
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(summary['execution_status'], 'failed')

    def test_same_cause_bounded_and_no_next_company(self):
        self.readiness[('A', 'tgc')] = {'reason': 'wrong-company'}
        self.assertEqual(self.execute()[1]['recovery']['reason'], 'wrong-company')
        result = self.execute(self.argv(True))[1]
        self.assertEqual(result['execution_status'], 'failed')
        self.assertEqual(result['recovery']['agent_attempts'], 2)
        self.assertEqual(self.calls, [])

    def test_interrupt_binding_mismatch_preserves_current_company(self):
        self.interrupt = True
        self.signed_in = False
        self.assertEqual(self.execute()[1]['execution_status'], 'failed')
        self.assertEqual(self.switch_probes, [])
        self.signed_in = True
        self.interrupt = False
        for argv in (self.argv(True)[0:1] + ['B', 'A'] + self.argv(True)[3:],
                     [x if x != '2026-09-01' else '2026-09-02' for x in self.argv(True)]):
            with self.assertRaisesRegex(ValueError, 'identical'):
                self.execute(argv)
        self.assertEqual(self.calls, [('A', 'export')])
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(rc, 3)
        self.assertEqual(summary['next_company'], 'B')
        self.assertEqual(self.calls, [('A', 'export'), ('A', 'export')])
        self.switch_account()
        rc, summary = self.execute(self.argv(True))
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls[-1], ('B', 'export'))

    def test_completed_verification_is_read_only_and_tamper_stops_next(self):
        self.assertEqual(self.start_first_company()[0], 3)
        self.switch_account()
        self.assertEqual(self.execute(self.argv(True))[0], 0)
        path = b.company_paths('A', b.binding(*b.parse(self.argv())))[1]
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(self.execute(self.argv(True))[0], 0)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(self.calls, [('A', 'export'), ('B', 'export')])
        folder, _ = b.company_paths('A', b.binding(*b.parse(self.argv())))
        (folder / '处罚数据.xlsx').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, '外部更改'):
            self.execute(self.argv(True))
        self.assertEqual(self.calls, [('A', 'export'), ('B', 'export')])

    def test_three_companies_handoff_only_after_new_completion(self):
        argv = self.argv()
        argv.insert(argv.index('--batch-folder'), 'C')
        self.signed_in = False
        rc, summary = self.execute(argv)
        self.assertEqual(summary['recovery']['reason'], 'planned_company_switch')
        self.assertEqual(self.switch_probes, [])
        argv.append('--resume')
        self.signed_in = True
        for expected_current, expected_next, remaining in (('A', 'B', ['B', 'C']), ('B', 'C', ['C'])):
            self.assertEqual(rc, 3)
            self.assertEqual(summary['current_company'], expected_current)
            self.assertEqual(summary['next_company'], expected_next)
            self.assertEqual(summary['recovery']['target_company'], expected_next)
            self.assertEqual(summary['remaining_companies'], remaining)
            self.assertNotIn((expected_next, 'tgc'), self.gates)
            if '--resume' not in argv:
                argv.append('--resume')
            self.switch_account(argv)
            rc, summary = self.execute(argv)
        self.assertEqual(rc, 0)
        calls, gates = list(self.calls), list(self.gates)
        self.assertEqual(self.execute(argv)[0], 0)
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.gates, gates)
        self.assertEqual(self.calls, [('A', 'export'), ('B', 'export'), ('C', 'export')])

    def test_recovery_flags_apply_only_to_first_unresolved_company(self):
        self.assertEqual(self.start_first_company()[0], 3)
        self.switch_account()
        self.interrupt = True
        self.assertEqual(self.execute(self.argv(True))[0], 2)
        self.interrupt = False
        recorded = []
        def company_main(argv):
            if '--dry-run' not in argv:
                recorded.append(list(argv))
            return self.company_main(argv)
        argv = self.argv(True) + ['--recover-hosting-task-id', '123', '--recover-hosting-legacy-mtime',
                                  '--erp-scope-approval-file', str(self.root / 'approval.json')]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(b.execute(argv, company_main), 0)
        self.assertEqual([args[1] for args in recorded], ['A', 'B'])
        for flag in (*b.RECOVERY, '--recover-hosting-legacy-mtime'):
            self.assertNotIn(flag, recorded[0])
            self.assertIn(flag, recorded[1])

    def test_case_unicode_and_whitespace_collisions_are_rejected(self):
        for first, second in (('Demo', 'demo'), ('Café', 'Cafe\u0301'), ('Demo Shop', 'Demo-Shop')):
            with self.subTest(first=first, second=second), self.assertRaises(c.PipelineError) as rejected:
                b.parse(['--companies', first, second, *self.argv()[3:]])
            self.assertEqual(rejected.exception.code, 'serial_company_folder_collision')

    def test_empty_business_directory_cannot_adopt_old_internal_journal(self):
        bound = b.binding(*b.parse(self.argv()))
        _, path = b.company_paths('A', bound)
        path.parent.mkdir(parents=True)
        path.write_text('{"stage":"new"}')
        with self.assertRaisesRegex(ValueError, 'cannot adopt'):
            self.execute()
        self.assertEqual(path.read_text(), '{"stage":"new"}')
        self.assertFalse((self.runtime(self.batch) / 'serial-inputs.json').exists())

    def test_process_and_summary_status_must_agree(self):
        for code, status, expected in ((1, 'completed', 2), (1, 'awaiting_agent', 3),
                                       (0, 'awaiting_user', 3), (7, 'failed', 2)):
            with self.subTest(code=code, status=status):
                def company_main(argv):
                    if '--dry-run' in argv:
                        return 0
                    print(json.dumps({'summary': {'execution_status': status}}))
                    return code
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    rc = b.execute(self.argv() + ['--resume'] if
                                   (self.runtime(self.batch) / 'serial-inputs.json').exists()
                                   else self.argv(), company_main)
                summary = json.loads(output.getvalue().splitlines()[-1])['summary']
                self.assertEqual(rc, expected)
                self.assertEqual(summary['execution_status'],
                                 'failed' if status == 'completed' else status)

    def test_cli_dry_run_and_secrets_rejected_without_writes(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(p.main(self.argv() + ['--dry-run']), 0)
        self.assertFalse(self.batch.exists())
        for flag in ('--password', '--cookie', '--fetch-file', '--expect-account'):
            with self.assertRaises(ValueError):
                b.parse(self.argv() + [flag, 'SECRET'])
        self.assertFalse((self.root / 'runtime').exists())


if __name__ == '__main__':
    unittest.main()
