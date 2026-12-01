"""Strictly serial, credential-free input binding over the fixed company pipeline.

The manifest is NOT a progress journal. Company journals and final summaries remain
execution authority. No browser control, automatic recovery, task creation or retries.
"""
from __future__ import annotations
import contextlib
import io
import json
from pathlib import Path
from company_run import locked, save
from switch_session import probe
from tgc_runtime import runtime_for

# Deliberately allowlist CLI options: never forward a password, cookie or token.
VALUES = {'--mode', '--module', '--order-pay-start', '--order-pay-end',
          '--write-off-start', '--write-off-end', '--settlement-date', '--export-root',
          '--batch-folder', '--output-dir', '--login-wait', '--browser', '--transport',
          '--erp-transport', '--erp-browser', '--erp-expect-company', '--fine-product-source', '--heartbeat-interval'}
FLAGS = {'--resume', '--dry-run', '--record-logout', '--erp-proven-partner-consent'}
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
                raise ValueError('missing option value')
            options += [flag, argv[i + 1]]; i += 2
        elif flag in FLAGS or flag == '--recover-hosting-legacy-mtime':
            options.append(flag); i += 1
        else:
            raise ValueError('unsupported serial option; credentials and fetch input are not accepted')
    if not companies or len(set(companies)) != len(companies):
        raise ValueError('ordered companies must be nonempty and unique')
    if len([x for x in options if x == '--batch-folder']) != 1:
        raise ValueError('serial entry requires one fixed --batch-folder')
    # Reject duplicate options rather than binding one value while executing another.
    keys = [x for x in options if x.startswith('--')]
    if len(keys) != len(set(keys)):
        raise ValueError('duplicate serial option')
    import re
    safe_names = [re.sub(r'[\\/:*?"<>|\s]+', '-', name.strip()) for name in companies]
    if len(set(safe_names)) != len(safe_names):
        raise ValueError('company folder names collide')
    return companies, options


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
    return {'version': 1, 'companies': companies, 'inputs': immutable}


def company_paths(company, bound):
    import re
    inputs = bound['inputs']
    name = re.sub(r'[\\/:*?"<>|\s]+', '-', company.strip())
    folder = Path(inputs['--batch-folder']) / (name + '_' + inputs['--write-off-start'] + '_' + inputs['--write-off-end'])
    return folder, runtime_for(folder) / '.company-run.json'


def is_completed(company, bound):
    # The company pipeline revalidates completed journals and artifacts.
    _, path = company_paths(company, bound)
    return path.exists() and json.loads(path.read_text(encoding='utf-8')).get('stage') == 'complete'


def handoff(results, companies, index, reason, action):
    target = companies[index]
    print(json.dumps({'summary': {'execution_status': 'awaiting_agent',
        'companies': results, 'current_company': companies[index - 1] if index else None,
        'remaining_companies': companies[index:], 'next_company': target,
        'recovery': {'service': 'taogongchang', 'reason': reason,
            'target_company': target, 'execution_status': 'awaiting_agent',
            'recovery_kind': 'company_switch', 'next_action': action,
            'resume_required': True, 'python_controls_browser': False,
            'validation_required': 'server_signed_out_then_signed_in'}}}, ensure_ascii=False))
    return 3


def execute(argv, company_main):
    companies, options = parse(argv)
    bound = binding(companies, options)
    record_logout = '--record-logout' in options
    if record_logout and ('--resume' not in options or '--dry-run' in options):
        raise ValueError('record logout requires a real serial resume')
    def option(flag):
        return options[options.index(flag) + 1] if flag in options else 'auto'
    browser, transport = option('--browser'), option('--transport')
    if len(companies) > 1 and transport == 'cookie':
        raise ValueError('multi-company requires execution-scoped Playwright transport')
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
        with contextlib.redirect_stdout(io.StringIO()):
            rc = company_main(['--company-name', company, *clean])
        if rc:
            return rc
    if '--dry-run' in options:
        print(json.dumps({'dry_run': True, 'company_count': len(companies), 'serial': True}))
        return 0
    root = runtime_for(Path(bound['inputs']['--batch-folder']))
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / 'serial-inputs.json'
    with locked(root / '.serial-batch.lock'):
        if manifest.exists():
            if '--resume' not in options or json.loads(manifest.read_text(encoding='utf-8')) != bound:
                raise ValueError('serial resume requires identical ordered companies and inputs')
        elif '--resume' in options:
            raise ValueError('no serial input binding; do not adopt an old batch')
        else:
            batch = Path(bound['inputs']['--batch-folder'])
            if batch.exists() and any(batch.iterdir()):
                raise ValueError('new serial run requires an empty batch')
            if any(company_paths(company, bound)[1].exists() for company in companies):
                raise ValueError('new serial run cannot adopt an existing company journal')
            save(manifest, bound)
        checkpoint = root / 'serial-switch.json'
        results = []
        # Every unresolved company, including the first, gets a clean-session
        # checkpoint before its export pipeline can start.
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
            try:
                with contextlib.ExitStack() as stack:
                    if not completed:
                        predecessor = (json.loads(company_paths(companies[index - 1], bound)[1].read_text(encoding='utf-8'))
                                       if index else None)
                        expected = {'version': 1, 'target': company,
                                    'previous_run': predecessor['run_id'] if predecessor else None,
                                    'browser': browser, 'transport': transport, 'phase': 'signed_out'}
                        checkpoint_state = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.is_file() else {}
                        needs_clean_login = (checkpoint_state.get('target') != company or
                                              checkpoint_state.get('phase') not in {'consumed', 'company_started'})
                        if record_logout:
                            with probe(browser, transport, signed_out=True) as verified:
                                if not verified:
                                    return handoff(results, companies, index, 'switch_logout_unverified',
                                                   'verify_signed_out_before_recording_logout')
                                save(checkpoint, expected)
                            return handoff(results, companies, index, 'switch_logout_verified',
                                           'login_target_company_then_resume')
                        if needs_clean_login:
                            if not checkpoint.is_file() or checkpoint_state != expected:
                                return handoff(results, companies, index, 'switch_logout_required',
                                               'inspect_own_magpie_tab_logout_if_signed_in_then_resume_with_record_logout')
                            if not stack.enter_context(probe(browser, transport, signed_out=False)):
                                return handoff(results, companies, index, 'switch_login_unverified',
                                               'login_target_company_then_resume')
                            save(checkpoint, {**expected, 'phase': 'company_started'})
                    with contextlib.redirect_stdout(capture):
                        rc = company_main(['--company-name', company, *current])
            except (KeyboardInterrupt, SystemExit):
                rc = 2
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
            if rc or summary.get('execution_status') != 'completed':
                print(json.dumps({'summary': {'execution_status': summary['execution_status'],
                    'companies': results, 'current_company': company,
                    'remaining_companies': companies[index + 1:], 'recovery': summary.get('recovery')}}, ensure_ascii=False))
                return rc or 2
            if not completed and index + 1 < len(companies):
                return handoff(results, companies, index + 1, 'planned_company_switch',
                               'inspect_own_magpie_tab_logout_if_signed_in_then_resume_with_record_logout')
        if record_logout:
            raise ValueError('no pending company switch')
        print(json.dumps({'summary': {'execution_status': 'completed', 'companies': results}}, ensure_ascii=False))
        return 0
