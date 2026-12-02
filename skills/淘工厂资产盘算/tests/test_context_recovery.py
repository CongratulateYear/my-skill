"""Synthetic five-company recovery after discarding caller memory. No network."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import context_recovery as r
import serial_batch as b
import test_serial_batch as serial_fixture


class ContextRecoveryFixture:
    setUp = serial_fixture.SerialTests.setUp
    doCleanups = unittest.TestCase.doCleanups
    argv_base = serial_fixture.SerialTests.argv
    execute = serial_fixture.SerialTests.execute
    switch_account = serial_fixture.SerialTests.switch_account

    def __init__(self):
        self._case = unittest.TestCase()
        self.addCleanup = self._case.addCleanup
        self.doCleanups = self._case.doCleanups
        self.assertEqual = self._case.assertEqual

    def argv(self, resume=False):
        argv = self.argv_base(resume)
        argv[1:3] = ['合成甲公司', '合成乙公司', '合成丙公司', '合成丁公司', '合成戊公司']
        return argv

    def company_main(self, argv):
        if '--dry-run' in argv:
            return 0
        company = argv[argv.index('--company-name') + 1]
        bound = b.binding(*b.parse(self.argv()))
        _, path = b.company_paths(company, bound)
        if not path.exists():
            self.calls.append((company, 'export'))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'stage': 'complete', 'run_id': company}), encoding='utf-8')
        print(json.dumps({'summary': {'company': company, 'execution_status': 'completed'}}))
        return 0

    # Inherit fixture helpers only, not the unrelated two-company test matrix.


class RecoveryRegressionTests(unittest.TestCase):
    def setUp(self):
        self.case = ContextRecoveryFixture()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def test_five_company_memory_loss_reconstructs_exact_resume(self):
        case = self.case
        rc, summary = case.execute(case.argv() + ['--source-message-ref', 'm00123'])
        self.assertEqual(rc, 3)
        handoff = summary['context_recovery']
        self.assertEqual(handoff['first_unfinished_company'], '合成乙公司')
        self.assertEqual(handoff['source_message_refs'], ['m00123'])
        self.assertEqual(handoff['reference_status'], 'retrieval_required')
        self.assertIn('unresolvable', handoff['reference_scope'])
        # Retain only the emitted, JSON-roundtripped handoff between callers.
        resumed = json.loads(json.dumps(handoff))['resume_arguments']
        before = (case.runtime(case.batch) / 'serial-context.json').read_bytes()
        for company in case.argv()[2:6]:
            case.switch_account(resumed)
            rc, summary = case.execute(resumed)
        self.assertEqual(rc, 0)
        self.assertEqual([call[0] for call in case.calls], case.argv()[1:6])
        self.assertEqual((case.runtime(case.batch) / 'serial-context.json').read_bytes(), before)

    def test_readonly_cli_restores_without_original_arguments(self):
        case = self.case
        case.execute(case.argv() + ['--source-message-ref', 'm00123'])
        root = case.runtime(case.batch)
        before = {path: path.read_bytes() for path in root.iterdir() if path.is_file()}
        with patch('tgc_runtime.runtime_for', side_effect=case.runtime), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(r.main(['--batch-folder', str(case.batch)]), 0)
        plan = json.loads(output.getvalue())['context_recovery']
        self.assertEqual(plan['first_unfinished_company'], '合成乙公司')
        self.assertEqual(plan['inputs'], b.binding(*b.parse(case.argv())))
        self.assertEqual(before, {path: path.read_bytes() for path in root.iterdir() if path.is_file()})

    def test_strict_reference_validation_and_no_message_body(self):
        case = self.case
        for value in ('synthetic-password', 'm00123\nsynthetic-password', '{"password":"fake"}', '', 'm12'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                case.execute(case.argv() + ['--source-message-ref', value])
        self.assertFalse(case.runtime(case.batch).exists())
        case.execute(case.argv() + ['--source-message-ref', 'm00123'])
        files = list(case.runtime(case.batch).glob('*.json'))
        persisted = ''.join(path.read_text(encoding='utf-8') for path in files)
        self.assertNotIn('synthetic-password', persisted)
        self.assertEqual(json.loads((case.runtime(case.batch) / 'serial-context.json').read_text())['source_message_refs'], ['m00123'])
        with self.assertRaisesRegex(ValueError, 'references conflict'):
            case.execute(case.argv(True) + ['--source-message-ref', 'm00999'])

    def test_legacy_binding_and_unresolvable_ref_keep_parameters(self):
        case = self.case
        case.execute()
        self.assertFalse((case.runtime(case.batch) / 'serial-context.json').exists())
        plan = r.recovery_plan(b.binding(*b.parse(case.argv())), [], b.company_paths)
        self.assertEqual(plan['reference_status'], 'not_recorded')
        self.assertIn('--resume', plan['resume_arguments'])
        # A lost handle cannot invalidate reliable company/date/progress metadata.
        with_ref = r.recovery_plan(plan['inputs'], ['m00123'], b.company_paths)
        self.assertEqual(with_ref['inputs'], plan['inputs'])

    def test_tampered_binding_or_metadata_cannot_forward_secrets(self):
        case = self.case
        case.execute(case.argv() + ['--source-message-ref', 'm00123'])
        bound = b.binding(*b.parse(case.argv()))
        bound['inputs']['--password'] = 'fake-secret'
        with self.assertRaises(ValueError):
            r.resume_arguments(bound, [])
        root = case.runtime(case.batch)
        source = root / 'serial-context.json'
        record = json.loads(source.read_text())
        record['password'] = 'fake-secret'
        source.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'invalid context'):
            case.execute(case.argv(True))

    def test_runtime_options_and_late_reference_survive_next_resume(self):
        case = self.case
        case.execute()
        argv = case.argv(True) + ['--source-message-ref', 'm00123', '--browser', 'edge', '--transport', 'playwright']
        case.signed_in = False
        case.execute(argv + ['--record-logout'])
        root = case.runtime(case.batch)
        metadata = r.load_context(root / 'serial-context.json', b.binding(*b.parse(case.argv())))
        self.assertEqual(metadata['source_message_refs'], ['m00123'])
        plan = r.recovery_plan(b.binding(*b.parse(case.argv())), metadata['source_message_refs'],
                               b.company_paths, metadata['runtime_options'])
        args = plan['resume_arguments']
        self.assertEqual(args[args.index('--browser') + 1], 'edge')
        self.assertEqual(args[args.index('--transport') + 1], 'playwright')
        case.signed_in = True
        self.assertEqual(case.execute(args)[1]['next_company'], '合成丙公司')

    def test_dry_run_keeps_references_out_of_company_cli_and_writes(self):
        case = self.case
        calls = []
        def dry_company(argv):
            calls.append(argv)
            self.assertNotIn('--source-message-ref', argv)
            return 0
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(b.execute(case.argv() + ['--source-message-ref', 'm00123', '--dry-run'], dry_company), 0)
        self.assertEqual(len(calls), 5)
        self.assertFalse(case.runtime(case.batch).exists())


if __name__ == '__main__':
    unittest.main()
