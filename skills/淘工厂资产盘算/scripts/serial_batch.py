"""Strictly serial, credential-free input binding over the fixed company pipeline.

The manifest is NOT a progress journal. Company journals and final summaries remain
execution authority. No browser control, automatic recovery, task creation or retries.
"""
from __future__ import annotations
import contextlib
import io
import json
from pathlib import Path
from unicodedata import normalize
from company_run import export_support, locked, save, PipelineError
from switch_session import probe
from tgc_paths import company_path_component
from tgc_runtime import runtime_for
from context_recovery import split_source_refs, source_record, load_context, recovery_plan, RUNTIME_OPTIONS

# Deliberately allowlist CLI options: never forward a password, cookie or token.
VALUES = {'--mode', '--module', '--order-pay-start', '--order-pay-end',
          '--write-off-start', '--write-off-end', '--settlement-date', '--export-root',
          '--batch-folder', '--output-dir', '--login-wait', '--browser', '--transport',
          '--erp-transport', '--erp-browser', '--erp-expect-company', '--fine-product-source', '--heartbeat-interval'}
FLAGS = {'--resume', '--dry-run', '--record-logout', '--erp-proven-partner-consent'}
FLAGS.add('--amount-audit')
RECOVERY = {'--recover-hosting-task-id', '--erp-scope-approval-file'}


def parse(argv):
    companies, options = [], []
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag == '--companies':
            i += 1
            while i < len(argv) and not argv[i].startswith('--'):
                companies.append(argv[i]); i += 1
            continue
        if flag in VALUES | RECOVERY:
            if i + 1 >= len(argv):
                raise PipelineError('serial_option_value_missing', 'missing option value')
            options += [flag, argv[i + 1]]; i += 2
        elif flag in FLAGS or flag == '--recover-hosting-legacy-mtime':
            options.append(flag); i += 1
        else:
            raise PipelineError('serial_option_unsupported', 'unsupported serial option; credentials and fetch input are not accepted')
    if not companies or len(set(companies)) != len(companies):
        raise PipelineError('serial_companies_invalid', 'ordered companies must be nonempty and unique')
    if len([x for x in options if x == '--batch-folder']) != 1:
        raise PipelineError('serial_batch_folder_required', 'serial entry requires one fixed --batch-folder')
    # Reject duplicate options rather than binding one value while executing another.
    keys = [x for x in options if x.startswith('--')]
    if len(keys) != len(set(keys)):
        raise PipelineError('serial_option_duplicate', 'duplicate serial option')
    safe_names = [normalize('NFC', company_path_component(name, '')).casefold()
                  for name in companies]
    if len(set(safe_names)) != len(safe_names):
        raise PipelineError('serial_company_folder_collision', 'company folder names collide')
    return companies, options


def canonical_binding(bound):
    if not isinstance(bound, dict) or not isinstance(bound.get('inputs'), dict):
        raise ValueError('invalid serial input binding')
    values = bound['inputs'].copy()
    if not isinstance(values.get('--module'), str) or not isinstance(values.get('--settlement-date', ''), str):
        raise ValueError('invalid serial input binding')
    export_support()
    from taogongchang_export import MODULE_ALIASES
    module = values['--module'].strip()
    values['--module'] = MODULE_ALIASES.get(module, module)
    if '--settlement-date' in values:
        values['--settlement-date'] = values['--settlement-date'].strip().replace('~', '_')
    return {**bound, 'inputs': values}


def binding(companies, options):
    values = {}
    for flag in VALUES:
        if flag in options:
            values[flag] = options[options.index(flag) + 1]
    for flag in ('--batch-folder', '--export-root', '--output-dir'):
        if flag in values:
            values[flag] = str(Path(values[flag]).expanduser().resolve())
    for flag, default in (('--mode', 'full'), ('--module', 'all')):
        values.setdefault(flag, default)
    # Operational transport/wait options may change during connection repair.
    immutable = {k: v for k, v in values.items() if k not in {
        '--login-wait', '--heartbeat-interval', '--browser', '--transport',
        '--erp-browser', '--erp-transport'}}
    immutable['--erp-proven-partner-consent'] = '--erp-proven-partner-consent' in options
    if '--amount-audit' in options:
        immutable['--amount-audit'] = True
    return canonical_binding({'version': 1, 'companies': companies, 'inputs': immutable})


def company_paths(company, bound):
    inputs = bound['inputs']
    date_key = '--write-off' if '--write-off-start' in inputs else '--order-pay'
    period = inputs[date_key + '-start'] + '_' + inputs[date_key + '-end']
    folder = Path(inputs['--batch-folder']) / company_path_component(company, period)
    return folder, runtime_for(folder) / '.company-run.json'


def is_completed(company, bound):
    # The company pipeline revalidates completed journals and artifacts.
    _, path = company_paths(company, bound)
    return path.exists() and json.loads(path.read_text(encoding='utf-8')).get('stage') == 'complete'


def handoff(results, companies, index, reason, action, context=None):
    target = companies[index]
    print(json.dumps({'summary': {'execution_status': 'awaiting_agent',
        'companies': results, 'current_company': companies[index - 1] if index else None,
        'remaining_companies': companies[index:], 'next_company': target,
        'context_recovery': context() if context else None,
        'recovery': {'service': 'taogongchang', 'reason': reason,
            'target_company': target, 'execution_status': 'awaiting_agent',
            'recovery_kind': 'company_switch', 'next_action': action,
            'resume_required': True, 'python_controls_browser': False,
            'validation_required': 'server_signed_out_then_signed_in'}}}, ensure_ascii=False))
    return 3


def execute(argv, company_main):
    argv, requested_refs = split_source_refs(argv)
    companies, options = parse(argv)
    bound = binding(companies, options)
    runtime_options = {key: options[options.index(key) + 1] for key in RUNTIME_OPTIONS if key in options}
    record_logout = '--record-logout' in options
    root = runtime_for(Path(bound['inputs']['--batch-folder']))
    manifest = root / 'serial-inputs.json'
    if record_logout and ('--resume' not in options or '--dry-run' in options):
        raise PipelineError('record_logout_requires_resume', 'record logout requires a real serial resume')
    if '--resume' in options:
        if manifest.exists():
            original = json.loads(manifest.read_text(encoding='utf-8'))
            if canonical_binding(original) != bound:
                raise PipelineError('serial_resume_inputs_mismatch', 'serial resume requires identical ordered companies and inputs')
            # Context records authenticate the original spelling, including legacy aliases.
            bound = original
        stored = load_context(root / 'serial-context.json', bound)
        for key, value in stored['runtime_options'].items():
            if key not in runtime_options:
                options.extend([key, value])
                runtime_options[key] = value
    def option(flag):
        return options[options.index(flag) + 1] if flag in options else 'auto'
    browser, transport = option('--browser'), option('--transport')
    if len(companies) > 1 and transport == 'cookie':
        raise PipelineError('serial_transport_unsupported', 'multi-company requires execution-scoped Playwright transport')
    # Let the fixed entry validate every company's names/dates/dependencies first;
    # dry-run has no network, credentials, journals or directory writes.
    clean = [x for x in options if x not in ('--resume', '--record-logout')]
    for flag in RECOVERY:
        if flag in clean:
            at = clean.index(flag); del clean[at:at + 2]
    clean = [x for x in clean if x != '--recover-hosting-legacy-mtime']
    if '--dry-run' not in clean:
        clean.append('--dry-run')
    for company in companies:
        with contextlib.redirect_stdout(io.StringIO()) as checks:
            rc = company_main(['--company-name', company, *clean])
        if rc:
            print(checks.getvalue(), end='')
            return rc
    folders = [company_paths(company, bound)[0] for company in companies]
    resolved = {normalize('NFC', str(path.resolve())).casefold() for path in folders}
    if len(resolved) != len(folders):
        raise PipelineError('serial_company_folder_collision', 'company folder names collide')
    if '--dry-run' in options:
        print(json.dumps({'dry_run': True, 'company_count': len(companies), 'serial': True}))
        return 0
    root.mkdir(parents=True, exist_ok=True)
    with locked(root / '.serial-batch.lock'):
        context_file = root / 'serial-context.json'
        if manifest.exists():
            if '--resume' not in options or json.loads(manifest.read_text(encoding='utf-8')) != bound:
                raise PipelineError('serial_resume_inputs_mismatch', 'serial resume requires identical ordered companies and inputs')
            stored_context = load_context(context_file, bound)
            stored_refs = stored_context['source_message_refs']
            if stored_refs and requested_refs and stored_refs != requested_refs:
                raise PipelineError('serial_source_ref_conflict', 'source message references conflict with this batch')
            refs = stored_refs or requested_refs
        elif '--resume' in options:
            raise PipelineError('serial_binding_missing', 'no serial input binding; do not adopt an old batch')
        else:
            batch = Path(bound['inputs']['--batch-folder'])
            if batch.exists() and any(batch.iterdir()):
                raise PipelineError('serial_batch_not_empty', 'new serial run requires an empty batch')
            if any(company_paths(company, bound)[1].exists() for company in companies):
                raise PipelineError('serial_company_journal_exists', 'new serial run cannot adopt an existing company journal')
            refs = requested_refs
            # Store references first so a crash cannot lose them after input binding.
            if refs or runtime_options:
                save(context_file, source_record(bound, refs, runtime_options))
            save(manifest, bound)
        metadata = source_record(bound, refs, runtime_options)
        if (refs or runtime_options) and any(not is_completed(company, bound) for company in companies):
            if not context_file.exists() or json.loads(context_file.read_text(encoding='utf-8')) != metadata:
                save(context_file, metadata)
        context = lambda: recovery_plan(bound, refs, company_paths, runtime_options)
        checkpoint = root / 'serial-switch.json'
        results = []
        # The first company was authenticated in Magpie before this entrypoint.
        # The company pipeline performs the mandatory server check_session gate.
        # Only later company switches need a signed-out checkpoint.
        for index, company in enumerate(companies):
            completed = is_completed(company, bound)
            current = [x for x in options if x != '--record-logout']
            # Explicit recovery is scoped only to the first unresolved company.
            if completed:
                for flag in RECOVERY:
                    if flag in current:
                        at = current.index(flag); del current[at:at + 2]
                current = [x for x in current if x != '--recover-hosting-legacy-mtime']
            capture = io.StringIO()
            start_checkpoint = None
            try:
                with contextlib.ExitStack() as stack:
                    if not completed and index > 0:
                        predecessor = json.loads(company_paths(companies[index - 1], bound)[1].read_text(encoding='utf-8'))
                        expected = {'version': 1, 'target': company,
                                    'previous_run': predecessor['run_id'],
                                    'browser': browser, 'transport': transport, 'phase': 'signed_out'}
                        checkpoint_state = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.is_file() else {}
                        needs_clean_login = (checkpoint_state.get('target') != company or
                                              checkpoint_state.get('phase') not in {'consumed', 'company_started'})
                        if record_logout:
                            if not needs_clean_login:
                                raise PipelineError('no_pending_company_switch', 'current company already started')
                            with probe(browser, transport, signed_out=True) as verified:
                                if not verified:
                                    return handoff(results, companies, index, 'switch_logout_unverified',
                                                   'verify_signed_out_before_recording_logout', context)
                                save(checkpoint, expected)
                            return handoff(results, companies, index, 'switch_logout_verified',
                                           'login_target_company_then_resume', context)
                        if needs_clean_login:
                            if not checkpoint.is_file() or checkpoint_state != expected:
                                return handoff(results, companies, index, 'switch_logout_required',
                                               'inspect_own_magpie_tab_logout_if_signed_in_then_resume_with_record_logout', context)
                            if not stack.enter_context(probe(browser, transport, signed_out=False)):
                                return handoff(results, companies, index, 'switch_login_unverified',
                                               'login_target_company_then_resume', context)
                            folder, company_journal = company_paths(company, bound)
                            if (not company_journal.exists() and not folder.exists()
                                    and not any(flag in current for flag in RECOVERY)):
                                # Only an untouched company after a verified switch can start fresh.
                                current.remove('--resume')
                            start_checkpoint = (company_journal, {**expected, 'phase': 'company_started'})
                    with contextlib.redirect_stdout(capture):
                        rc = company_main(['--company-name', company, *current])
            except (KeyboardInterrupt, SystemExit):
                rc = 2
            finally:
                if start_checkpoint and start_checkpoint[0].is_file():
                    save(checkpoint, start_checkpoint[1])
            summary = None
            for line in capture.getvalue().splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get('summary'), dict):
                    summary = record['summary']
            if summary is None:
                summary = {'company': company, 'execution_status': 'failed',
                           'conclusion': '流程未完成，需要处理后续跑', 'resume_required': True}
            results.append(summary)
            status = summary.get('execution_status')
            if rc or status != 'completed':
                # A nonzero process result cannot certify a completed operation.
                if status not in {'awaiting_agent', 'awaiting_user', 'failed'}:
                    summary['execution_status'] = 'failed'
                    summary['conclusion'] = '流程未完成，需要处理后续跑'
                    summary['reason'] = 'process_status_mismatch'
                print(json.dumps({'summary': {'execution_status': summary['execution_status'],
                    'companies': results, 'current_company': company,
                    'remaining_companies': companies[index + 1:], 'recovery': summary.get('recovery'),
                    'context_recovery': context()}}, ensure_ascii=False))
                return 3 if summary['execution_status'] in {'awaiting_agent', 'awaiting_user'} else 2
            if not completed and index + 1 < len(companies):
                return handoff(results, companies, index + 1, 'planned_company_switch',
                               'inspect_own_magpie_tab_logout_if_signed_in_then_resume_with_record_logout', context)
        if record_logout:
            raise PipelineError('no_pending_company_switch', 'no pending company switch')
        print(json.dumps({'summary': {'execution_status': 'completed', 'companies': results}}, ensure_ascii=False))
        return 0
