"""Credential-free company journal and ordered export → ERP → strict merge.

Single writer advisory lock; local artifacts are verified before reusing stages.
Never retries a successful export merely because downstream login failed.
"""
from __future__ import annotations
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import uuid
import math
import threading
import time
from contextlib import contextmanager
from unicodedata import normalize

from tgc_paths import workbook_path


PROGRESS_STAGES = frozenset({
    'initializing', 'resume_verification', 'login', 'export', 'artifact_verification',
    'fine_verification', 'erp_prepare', 'erp_session', 'erp', 'erp_scope_authorization', 'merge',
    'inventory_validation', 'delivery_recalculation', 'publication', 'final_validation', 'delivery_key_amounts',
    'delivery_review', 'delivery_coverage', 'delivery_audit_preparation',
    'delivery_engine', 'delivery_cache_transfer', 'delivery_integrity', 'delivery_amount_audit',
})


class PipelineError(ValueError):
    """A stop with a fixed, value-free code that is safe to show in summaries.

    The message stays local (it may name paths); only ``code`` leaves the process.
    """

    def __init__(self, code, message=''):
        super().__init__(message or code)
        self.code = code


class Progress:
    """Only fixed stage names and timings leave this reporter; never business inputs."""

    def __init__(self, interval=60.0):
        self.interval = float(interval)
        if not math.isfinite(self.interval) or self.interval <= 0:
            raise PipelineError('heartbeat_interval_invalid', 'heartbeat interval must be finite and greater than zero')
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._stage = 'initializing'
        self._started = self._stage_started = time.monotonic()
        self.stage_seconds = {}
        self._stream = sys.stderr

    def _complete_stage(self):
        elapsed = time.monotonic() - self._stage_started
        self.stage_seconds[self._stage] = round(self.stage_seconds.get(self._stage, 0) + elapsed, 3)
        self._emit('stage_completed')

    def _emit(self, event):
        now = time.monotonic()
        # Do not include arguments, paths, credentials, exception messages or responses.
        record = {'type': 'pipeline_progress', 'event': event, 'stage': self._stage,
                  'elapsed_seconds': round(now - self._started, 3),
                  'stage_elapsed_seconds': round(now - self._stage_started, 3)}
        try:
            print(json.dumps(record), file=self._stream, flush=True)
        except (OSError, ValueError):
            pass  # A closed diagnostic stream must not interrupt a business operation.

    def set_stage(self, stage):
        if stage not in PROGRESS_STAGES:
            raise PipelineError('progress_stage_unknown', 'unknown progress stage')
        with self._lock:
            if stage == self._stage:
                return  # Repeated observation must not reset elapsed time.
            self._complete_stage()
            self._stage = stage
            self._stage_started = time.monotonic()
            self._emit('stage')

    def call(self, stage, function, *args, **kwargs):
        self.set_stage(stage)
        return function(*args, **kwargs)

    def _heartbeat(self):
        while not self._stop.wait(self.interval):
            with self._lock:
                self._emit('heartbeat')

    def __enter__(self):
        self._emit('stage')
        self._thread = threading.Thread(target=self._heartbeat, name='pipeline-progress', daemon=True)
        self._thread.start()
        return self

    def finish(self, event):
        self._stop.set()
        self._thread.join()
        with self._lock:
            self._complete_stage()
            self._emit(event)

    def __exit__(self, exc_type, exc, traceback):
        self.finish('failed' if exc_type or getattr(self, 'result', 0) else 'finished')


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def valid_erp_outputs(report):
    """Verify every published ERP shard, not merely the first workbook."""
    proof = report.get('receipt', {})
    outputs = proof.get('outputs_sha256')
    if not isinstance(outputs, dict) or not outputs:
        return False
    output = report.get('output')
    if output not in outputs or proof.get('output_sha256') != outputs[output]:
        return False
    return all(Path(path).is_file() and not Path(path).is_symlink()
               and Path(path).suffix.lower() == '.xlsx' and digest(path) == sha
               for path, sha in outputs.items())


def export_failure_evidence(state_root, canonical_module):
    """Read bounded failure context from the current export state only."""
    work = Path(state_root) / ('.work-' + str(canonical_module))
    states = list(work.glob('*.asset-inventory-state.json')) if work.is_dir() else []
    if len(states) != 1:
        return None
    try:
        state = json.loads(states[0].read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    details = state.get('failureDetails')
    if not isinstance(details, dict):
        return None
    allowed = ('module', 'operation', 'task_id', 'error_type', 'retry_count',
               'retry_limit', 'retry_reason_code')
    return {key: details[key] for key in allowed if key in details}


def save(path, value):
    temp = path.with_name(path.name + '.tmp-' + uuid.uuid4().hex)
    with temp.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def publish_workbook(output, candidate, expected, original):
    from tgc_runtime import runtime_for

    lock_root = runtime_for(output.parent / normalize('NFC', output.name).casefold())
    lock_root.mkdir(parents=True, exist_ok=True)
    with locked(lock_root / '.workbook-publish.lock'):
        if output.is_symlink():
            raise PipelineError('main_workbook_modified_before_publish', '发布目标是符号链接')
        current = digest(output) if output.exists() else None
        if current == expected:
            return  # Publication succeeded immediately before the journal update.
        if current != original:
            raise PipelineError('main_workbook_modified_before_publish', '发布目标已有其他文件或已被外部更改')
        output.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.delivery-', suffix='.xlsx', dir=output.parent)
        os.close(fd)
        temp = Path(name)
        try:
            shutil.copyfile(candidate, temp)
            if digest(temp) != expected:
                raise PipelineError('recalc_candidate_modified', '重算候选文件已变化；拒绝发布')
            if output.is_symlink() or (digest(output) if output.exists() else None) != current:
                raise PipelineError('main_workbook_modified_during_publish', '发布时主表被外部更改')
            os.replace(temp, output)
        finally:
            temp.unlink(missing_ok=True)


def export_support():
    scripts = Path(__file__).resolve().parents[2] / '淘工厂导出' / 'scripts'
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    return scripts


@contextmanager
def locked(path):
    export_support()
    from company_lock import locked as shared_locked
    with shared_locked(path) as ownership:
        yield ownership


def hosting_recovery(args, state_root, ownership):
    """Inspect only this company's current work; never select a remote ID.

    Called with the parent's lock held, before spawning the export child.
    """
    import argparse
    export_support()
    import recover_hosting_task as recovery
    work = state_root / ('.work-' + args.canonical_module)
    states = list(work.glob('*.asset-inventory-state.json')) if work.is_dir() else []
    explicit_id = getattr(args, 'recover_hosting_task_id', None)
    if len(states) != 1:
        if explicit_id is not None:
            raise PipelineError('hosting_recovery_state_not_unique', 'hosting recovery requires unique current export state')
        return True
    path = states[0]
    original = path.read_bytes()
    state = json.loads(original)
    entry = state.get('remoteTasks', {}).get(recovery.MODULE)
    uncertain = isinstance(entry, dict) and entry.get('phase') == 'creating'
    if not uncertain:
        if explicit_id is not None:
            raise PipelineError('hosting_recovery_not_uncertain', 'explicit hosting recovery requires uncertain creating state')
        return True
    expected_dates = {'orderPayTime': {'start': args.order_pay_start, 'end': args.order_pay_end}}
    if (state.get('scope') != args.canonical_module or state.get('shopName') != args.company_name
            or state.get('expectedCompany') != args.company_name or entry.get('dates') != expected_dates):
        raise PipelineError('hosting_recovery_identity_mismatch', 'hosting recovery company/scope/dates mismatch')
    if (explicit_id is None and entry.get('hostingFallbackAllowed') is True
            and isinstance(entry.get('hostingSnapshotTaskIds'), list)):
        # The downloader validates digest/time/snapshot and the unique remote
        # candidate under this same company lock; this is not an ID guess.
        return True
    plan = {'module': recovery.MODULE, 'bound': False, 'read_only': True,
            'state_file': str(path), 'expected_state_sha256': hashlib.sha256(original).hexdigest(),
            'company_lock': str(state_root / '.company-run.lock'),
            'attemptStartedAt': entry.get('attemptStartedAt'),
            'requestIdentitySha256': entry.get('requestIdentitySha256'),
            'legacy_mtime_optin_required': 'attemptStartedAt' not in entry,
            'next_action': 'verify_exact_remote_task_then_resume_with_explicit_id',
            'resume_arguments': ['--resume', '--recover-hosting-task-id', '<verified-task-id>'],
            'automatic_binding': False}
    if explicit_id is None:
        print(json.dumps({'stage': 'hosting_recovery_required', 'recovery': plan}, ensure_ascii=False), flush=True)
        return False
    result = recovery.recover(argparse.Namespace(
        state_file=path, expected_state_sha256=plan['expected_state_sha256'],
        expect_company=args.company_name, task_id=explicit_id, bind=True,
        company_lock=state_root / '.company-run.lock',
        allow_legacy_mtime=getattr(args, 'recover_hosting_legacy_mtime', False),
        transport=args.transport, browser=args.browser), lock_ownership=ownership)
    print(json.dumps({'stage': 'hosting_recovery_verified', 'recovery': result}, ensure_ascii=False), flush=True)
    return True


def erp_recovery_status(readiness):
    """Classify sanitized session evidence, not browser ownership or login credentials."""
    codes = {readiness.get(key) for key in ('reason', 'error_code', 'session_status')
             if isinstance(readiness.get(key), str)}
    recovery = readiness.get('recovery_action') or readiness.get('action')
    if isinstance(recovery, dict) and isinstance(recovery.get('reason'), str):
        codes.add(recovery['reason'])
    connection = {'playwright_unavailable', 'extension_not_connected', 'browser_not_running',
                  'session_broker_unavailable', 'session_cache_expired', 'unsupported_browser',
                  'playwright_timeout', 'extension_connection_required'}
    return {
        'execution_status': 'awaiting_agent',
        'recovery_kind': 'playwright_connection' if codes & connection else 'session_inspection',
        'next_action': 'recover_own_erp_tab_then_resume',
        'user_input_required': 'not_established',
        'resume_required': True,
    }


def _recovery_task_id(value):
    """Normalize only valid positive decimal string/int IDs; never coerce bools.

    This is a planning hint only. Original evidence is not rewritten: the scope
    generator requires string IDs and rechecks the full original task binding.
    """
    if type(value) is int:
        return str(value) if value > 0 else None
    if (type(value) is str and value and value.isascii() and value.isdecimal()
            and int(value) > 0):
        return value
    return None


def erp_failure_recovery(erp_result, erp_state, approval_script, order_ids):
    """Plan from this invocation's exact paths only; never scan historical runtimes.

    This is a non-authorizing hint. The offline generator still revalidates all
    six fields, pending bytes and query evidence before creating any approval.
    """
    plan = {'execution_status': 'incomplete', 'resume_required': True,
            'next_action': 'inspect_current_erp_result_then_resume',
            'evidence_file': str(erp_result), 'state_file': str(erp_state),
            'waiting_policy': 'completion_notification_first_no_repeated_polling'}
    try:
        if (Path(erp_result).is_symlink() or Path(erp_state).is_symlink()
                or Path(erp_result).stat().st_size > 2 * 1024 * 1024
                or Path(erp_state).stat().st_size > 2 * 1024 * 1024):
            return plan
        report = json.loads(Path(erp_result).read_text(encoding='utf-8'))
        state = json.loads(Path(erp_state).read_text(encoding='utf-8'))
        template = report.get('error_details', {}).get('approval_required', {})
        required = {'approved', 'task_id', 'sha256', 'output', 'requested_ids', 'extra_ids'}
        task_id = _recovery_task_id(template.get('task_id'))
        candidates = state.get('candidate_ids')
        pending = state.get('pending')
        if (report.get('error_code') != 'scope_approval_required'
                or set(template) != required or template['approved'] is not False
                or type(state.get('version')) is not int or state['version'] != 2
                or state.get('phase') != 'candidate' or task_id is None
                or not isinstance(candidates, list) or len(candidates) != 1
                or _recovery_task_id(candidates[0]) != task_id
                or not isinstance(pending, dict)
                or set(pending) != {'task_id', 'sha256', 'output', 'requested_ids'}
                or _recovery_task_id(pending['task_id']) != task_id
                or template['requested_ids'] != order_ids
                or state.get('requested_ids') != order_ids
                or template['output'] != state.get('output')
                or any(pending[key] != template[key] for key in
                    ('sha256', 'output', 'requested_ids'))):
            return plan
        approval = Path(erp_state).parent / ('scope_approval_' + task_id + '.json')
        plan.update(next_action='validate_scope_evidence_under_existing_consent_then_resume',
                    approval_file=str(approval), evidence_validation='required_by_offline_generator',
                    consent_required=True, automatic_approval=False,
                    approval_file_exists=approval.exists(),
                    approval_argv=[sys.executable, str(approval_script),
                        '--state-file', str(erp_state), '--evidence-file', str(erp_result),
                        '--approval-file', str(approval), '--human-approved'],
                    resume_arguments=['--resume', '--erp-scope-approval-file', str(approval)])
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass  # No arbitrary exception/response text may enter diagnostics.
    return plan


def resume_proven_partner(plan, command, *, consent, explicit_approval, run, progress):
    """One bounded recovery under recorded consent; generator remains authority.

    Only called after the ERP child exited. Existing authorization is never
    overwritten or implicitly reused. Failed generation leaves ERP untouched.
    """
    if (consent is not True or explicit_approval
            or plan.get('next_action') != 'validate_scope_evidence_under_existing_consent_then_resume'
            or plan.get('approval_file_exists') is not False):
        return None
    argv = plan.get('approval_argv')
    approval = plan.get('approval_file')
    if not isinstance(argv, list) or not approval:
        return None
    rc = progress.call('erp_scope_authorization', run, argv)
    if rc:
        return None
    resumed = list(command)
    if '--resume' not in resumed:
        resumed.append('--resume')
    resumed += ['--scope-approval-file', approval]
    return progress.call('erp', run, resumed)


def delivery_summary(journal, folder, main_workbook=None):
    """Read existing evidence only; never open workbooks or upgrade old journals."""
    from delivery_coverage import MODULES
    identity = journal.get('identity') or {}
    receipt = journal.get('receipt') or {}
    results = receipt.get('results') or {}
    counts = dict.fromkeys(('completed', 'zero', 'failed', 'skipped', 'not_executed', 'unknown'), 0)
    for module in MODULES:
        status = (results.get(module) or {}).get('status')
        if status is None and module in (receipt.get('skipped') or []):
            status = 'skipped'
        counts[status if status in counts else 'unknown'] += 1
    erp = journal.get('erp') or {}
    matching = erp.get('matching') or {}
    delivery = journal.get('delivery') or {}
    export_only = identity.get('mode') == 'export'

    def check(evidence):
        if export_only:
            return {'status': 'not_applicable', 'ok': None}
        ok = (evidence or {}).get('ok')
        return {'status': 'passed' if ok is True else 'failed' if ok is False else 'unknown',
                'ok': ok if type(ok) is bool else None}

    def matching_counts(key, fields):
        values = matching.get(key)
        return ({field: values[field] for field in fields if field in values}
                if isinstance(values, dict) else None)

    audit = delivery.get('audit') or {}
    recalculation = check(delivery.get('recalculation'))
    font_diagnostics = (delivery.get('recalculation') or {}).get('font_diagnostics')
    if isinstance(font_diagnostics, dict):
        recalculation['font_diagnostics'] = font_diagnostics
    row_counts = matching.get('counts') or {}
    review_keys = ('unmatched', 'ambiguous', 'invalid', 'conflict')
    def row_total(keys):
        return (sum(row_counts[key] for key in keys)
                if all(type(row_counts.get(key)) is int and row_counts[key] >= 0 for key in keys) else None)

    review_rows = row_total(review_keys)
    matching_status = erp.get('matching_status', 'unknown')
    completed = journal.get('stage') == 'complete'
    # Unknown historical evidence must never become an all-matched conclusion.
    match_complete = matching_status == 'complete_match' and review_rows == 0
    if erp.get('skipped') == 'confirmed_zero':
        match_complete = True
    elif erp.get('skipped') == 'no_order_id':
        match_complete = False
    conclusion = ('流程未完成，需要处理后续跑' if not completed else
                  '流程完成，匹配完整' if match_complete else '流程完成，存在待核查')
    return {
        'execution_status': 'completed' if completed else 'incomplete',
        'matching_status': matching_status,
        'conclusion': conclusion,
        'review_guidance': {
            'no_order_id': '核对处罚来源及主订单编号；保留原值，不猜填',
            'erp_missing': '核对ERP历史订单及查询范围；不得自动扩大范围或重建任务',
            'ambiguous': '核对订单商品对应关系；不自动任选商品',
            'tgc_missing': '核对淘工厂订单及商品字段；保留原值',
            'draft_missing': '核对处罚内容中的产品ID及商品管理记录；保留原值',
            'conflicting_fields': '原表商品与淘工厂结果不一致；保留原值',
            'invalid_fields': '核对ERP商品字段；不以空值覆盖原值',
        },
        'review_focus': {
            'review_rows': review_rows,
            'reason_counts': matching_counts('reason_counts', ('no_order_id','erp_missing','ambiguous','invalid_fields','tgc_missing','draft_missing','conflicting_fields')),
            'missing_unique_order_count': (len(set(erp['missing_ids']))
                if isinstance(erp.get('missing_ids'), list)
                and all(isinstance(item, str) for item in erp['missing_ids']) else None),
            'amount': matching.get('review_amount'),
            'amount_known_rows': matching.get('review_amount_known_rows'),
            'amount_unknown_rows': matching.get('review_amount_unknown_rows'),
            'worksheet': None if export_only else '待核查',
            'scope_expanded': False,
        },
        'company': identity.get('company'), 'dates': identity.get('dates'),
        'company_verification': receipt.get('company_verification', 'unknown'),
        'mode': identity.get('mode'), 'main_workbook': None if export_only else (str(main_workbook) if main_workbook else None),
        'source_directory': str(folder),
        'modules': {'total': len(MODULES), 'counts': counts, 'basis': 'receipt'},
        'export_failure': journal.get('export_failure'),
        **({'fine_product_lookup': journal['tgc_product_lookup']} if 'tgc_product_lookup' in journal else {}),
        'punishment_matching': {
            'status': erp.get('matching_status', 'unknown'), 'skipped': erp.get('skipped'),
            'total_rows': row_total(('matched',) + review_keys), 'review_rows': row_total(review_keys),
            'counts': matching_counts('counts', ('matched','unmatched','ambiguous','invalid','conflict','filled_cells','overwritten_cells','changed_cells')),
            'reason_counts': matching_counts('reason_counts', ('no_order_id','erp_missing','ambiguous','invalid_fields','matched')),
            'missing_ids': erp.get('missing_ids'),
            'review_amount': matching.get('review_amount'),
            'review_amount_known_rows': matching.get('review_amount_known_rows'),
            'review_amount_unknown_rows': matching.get('review_amount_unknown_rows')},
        'recalculation': recalculation,
        'structural_validation': check(journal.get('validation')),
        'key_amounts': journal.get('key_amounts'),
        'amount_audit': {'status': 'not_applicable' if export_only else audit.get('status', 'unknown'),
                         'verified': None if export_only else audit.get('verified'),
                         'blocking': None if export_only else audit.get('blocking'),
                         'counts': None if export_only else audit.get('counts')},
        'fine_data_quality': journal.get('fine_data_quality'),
    }


def record_handoff(journal, journal_path, service, diagnostic):
    """Bounded agent handoff, never login automation or authorization.

    One failed explicit resume with the same verified cause exhausts automatic
    agent recovery. User waits stay waits; new evidence must come from a gate.
    """
    from pansuan_pipeline import safe_diagnostic
    clean = safe_diagnostic(diagnostic)
    codes = {clean.get(key) for key in ('reason', 'error_code', 'session_status')}
    human = {'captcha_required', 'sms_required', 'slider_required', 'credentials_required',
             'missing_credentials', 'permission_denied', 'scope_approval_required', 'risk_check_required'}
    expected = {'wrong-company', 'wrong-account', 'company-unknown', 'no-session', 'no-cookie',
                'expired', 'wrong_company', 'not_logged_in', 'login_required', 'login-required', 'session_expired',
                'login_or_permission_required', 'session_unverified',
                'playwright_unavailable', 'extension_not_connected', 'browser_not_running',
                'session_broker_unavailable', 'session_cache_expired', 'unsupported_browser',
                'playwright_timeout', 'extension_connection_required'}
    reason = next((clean[key] for key in ('session_status', 'error_code', 'reason')
                   if clean.get(key) in human | expected), 'unclassified')
    status = 'awaiting_user' if codes & human else 'awaiting_agent' if codes & expected else 'failed'
    previous = journal.get('recovery') or {}
    attempt = previous.get('agent_attempts', 0) if previous.get('service') == service and previous.get('reason') == reason else 0
    if status == 'awaiting_agent':
        attempt += 1
        if attempt > 1:
            status = 'failed'
    recovery = {'service': service, 'reason': reason, 'execution_status': status,
                'recovery_kind': 'company_switch' if service == 'taogongchang' and reason in ('wrong-company', 'wrong_company', 'wrong-account') else 'session_inspection',
                'erp_account_switch_allowed': False,
                'next_action': 'handle_user_requirement_then_resume' if status == 'awaiting_user' else
                    'inspect_and_report_no_repeated_recovery' if status == 'failed' else
                    'recover_own_magpie_tab_then_explicit_resume',
                'resume_required': True, 'python_controls_browser': False,
                'agent_attempts': attempt, 'max_agent_attempts': 1,
                'validation_required': 'original_server_gate', 'never_recreate_uncertain_task': True}
    journal['recovery'] = recovery
    save(journal_path, journal)
    return recovery


def execute(args, folder, export_cmd, merge_cmd, run, gate, gate_cmd, resolve, *, export_run=None):
    if (getattr(args, 'recover_hosting_legacy_mtime', False) and
            getattr(args, 'recover_hosting_task_id', None) is None):
        raise PipelineError('hosting_legacy_mtime_requires_task_id', 'legacy mtime opt-in requires explicit hosting recovery task ID')
    if (getattr(args, 'recover_hosting_task_id', None) is not None or
            getattr(args, 'recover_hosting_legacy_mtime', False)) and not args.resume:
        raise PipelineError('hosting_recovery_requires_resume', 'hosting recovery requires explicit --resume')
    if getattr(args, 'erp_scope_approval_file', None) and not args.resume:
        raise PipelineError('erp_scope_approval_requires_resume', 'ERP范围授权只能显式 --resume 使用')
    with Progress(getattr(args, 'heartbeat_interval', 60.0)) as progress:
        progress.handoff = None
        options = {'export_run': export_run} if export_run is not None else {}
        result = _execute(args, folder, export_cmd, merge_cmd, run, gate, gate_cmd, resolve, progress, **options)
        progress.result = result
        if result:
            from tgc_runtime import runtime_for
            path = runtime_for(folder) / '.company-run.json'
            journal = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            summary = delivery_summary(journal, folder)
            recovery = progress.handoff or {}
            summary['execution_status'] = recovery.get('execution_status', 'failed')
            summary['conclusion'] = '流程未完成，需要处理后续跑'
            summary['recovery'] = recovery or None
            print(json.dumps({'summary': summary}, ensure_ascii=False), flush=True)
            return 3 if summary['execution_status'] in {'awaiting_agent', 'awaiting_user'} else 2
        return 0


def _execute(args, folder, export_cmd, merge_cmd, run, gate, gate_cmd, resolve, progress, *, export_run=None):
    identity = {'company': args.company_name, 'module': args.module,
                'erp_expect_company': getattr(args, 'erp_expect_company', None),
                'fine_product_source': getattr(args, 'fine_product_source', 'taogongchang'),
                'amount_audit': bool(getattr(args, 'amount_audit', False)),
                'dates': {key: getattr(args, key) for key in
                          ('order_pay_start','order_pay_end','write_off_start','write_off_end')},
                'mode': args.mode, 'merge_command': merge_cmd}
    from tgc_runtime import runtime_for
    state_root = runtime_for(folder)
    output = None
    if merge_cmd:
        settlement = args.settlement_date or f'{args.write_off_start}_{args.write_off_end}'
        destination = args.output_dir.expanduser().resolve() if args.output_dir else folder.parent
        output = workbook_path(destination, args.company_name, settlement)
    legacy = [folder / name for name in ('.company-run.json', '.company-run.lock',
              '.export-result.json', '.erp-result.json', '.work-' + args.canonical_module)]
    if any(path.exists() or path.is_symlink() for path in legacy):
        raise PipelineError('legacy_in_folder_state', '检测到旧版目录内运行状态；请核实并迁移完整状态或使用新批次，不自动重建任务')
    journal_path = state_root / '.company-run.json'
    if args.resume and not journal_path.is_file():
        raise PipelineError('resume_journal_missing', '找不到原公司的运行记录；核对原批次目录后续跑')
    state_root.mkdir(parents=True, exist_ok=True)
    with locked(state_root / '.company-run.lock') as ownership:
        progress.set_stage('resume_verification')
        if journal_path.exists():
            if not args.resume:
                raise PipelineError('journal_exists_resume_required', '已有公司运行记录；请用 --resume 或新批次目录，不覆盖旧成果')
            journal = json.loads(journal_path.read_text(encoding='utf-8'))
            old_identity = journal.get('identity') or {}
            if 'amount_audit' not in old_identity:
                old_identity = {**old_identity, 'amount_audit': False}
            # Canonicalization preserves old runs using Chinese module aliases or
            # '~' dates. An explicit source folder makes export-root irrelevant.
            from taogongchang_export import MODULE_ALIASES
            def normalized(value):
                value = dict(value)
                value['module'] = MODULE_ALIASES.get(value.get('module'), value.get('module'))
                command = value.get('merge_command')
                if isinstance(command, list):
                    command = [x for x in command if x != '--no-recalculate']
                    if '--export-folder' in command and '--export-root' in command:
                        at = command.index('--export-root'); del command[at:at + 2]
                    if '--settlement-date' in command:
                        at = command.index('--settlement-date') + 1
                        command[at] = command[at].strip().replace('~', '_')
                    value['merge_command'] = command
                return value
            compatible_identity, comparison = normalized(old_identity), normalized(identity)
            if compatible_identity != comparison or journal.get('version') != 1:
                raise PipelineError('resume_identity_mismatch', '续跑公司/日期/模式/输出位置不符')
        else:
            if args.resume:
                raise PipelineError('resume_journal_missing', '找不到原公司的运行记录；核对原批次目录后续跑')
            if any(folder.glob('*.xlsx')):
                raise PipelineError('folder_has_files_without_journal', '目录含旧账单但无公司运行记录；请使用新批次，不推断本次完成')
            if (state_root / ('.work-' + args.canonical_module)).exists() or (state_root / '.export-result.json').exists():
                raise PipelineError('export_state_without_company_journal', '发现旧导出状态；核对原批次后续跑')
            if output and (output.exists() or output.is_symlink()):
                raise PipelineError('main_workbook_exists_before_merge', '交付目录已存在同名主表；请使用本轮批次路径')
            journal = {'version': 1, 'identity': identity, 'run_id': uuid.uuid4().hex,
                       'stage': 'new'}
            save(journal_path, journal)
        folder.mkdir(parents=True, exist_ok=True)
        if getattr(args, 'recover_hosting_task_id', None) is not None and journal['stage'] != 'export_running':
            raise PipelineError('hosting_recovery_wrong_stage', 'hosting recovery only valid while resuming export_running')
        receipt_path = state_root / '.export-result.json'
        erp_result = state_root / '.erp-result.json'
        # Recover a publication that succeeded just before journal checkpoint.
        if journal['stage'] in ('new', 'export_running'):
            receipt = None
            if receipt_path.exists():
                candidate = json.loads(receipt_path.read_text(encoding='utf-8'))
                if candidate.get('run_id') == journal['run_id']:
                    receipt = candidate
            if receipt is not None and getattr(args, 'recover_hosting_task_id', None) is not None:
                raise PipelineError('hosting_recovery_already_published', 'export already published; hosting recovery not applicable')
            if receipt is None:
                if args.resume and not hosting_recovery(args, state_root, ownership):
                    return 2
                if gate_cmd:
                    rc, readiness = progress.call('login', gate, gate_cmd)
                    if rc:
                        progress.handoff = record_handoff(journal, journal_path, 'taogongchang', readiness)
                        return rc
                    journal.pop('recovery', None)
                journal['stage'] = 'export_running'; save(journal_path, journal)
                command = [c for c in export_cmd if c != '--resume']
                if args.resume and (state_root / ('.work-' + args.canonical_module)).exists():
                    command.append('--resume')
                export_command = command + ['--state-dir', str(state_root), '--result-file', str(receipt_path), '--run-id', journal['run_id']]
                rc = (progress.call('export', export_run, export_command, ownership) if export_run else
                      progress.call('export', run, export_command))
                if rc:
                    failure = export_failure_evidence(state_root, args.canonical_module)
                    if failure:
                        journal['export_failure'] = failure
                        save(journal_path, journal)
                    diagnostic = getattr(run, 'last_diagnostic', {})
                    # Only the child's sanitized service evidence can establish a
                    # login handoff; uncertain task recovery remains untouched.
                    if diagnostic:
                        progress.handoff = record_handoff(journal, journal_path, 'taogongchang', diagnostic)
                    if getattr(args, 'recover_hosting_task_id', None) is None:
                        hosting_recovery(args, state_root, ownership)
                    return rc
                receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            if (receipt.get('run_id') != journal['run_id'] or receipt.get('company') != args.company_name
                    or receipt.get('folder') != str(folder.resolve())
                    or receipt.get('dates') != identity['dates']):
                raise PipelineError('export_receipt_identity_mismatch', '本次发布凭证身份不符')
            journal['receipt'] = receipt
            journal['hashes'] = dict(receipt['files'])
            journal['stage'] = 'exported'; save(journal_path, journal)
        progress.set_stage('artifact_verification')
        receipt = journal['receipt']
        if journal.get('erp_outputs'):
            for path, sha in journal['erp_outputs'].items():
                if not Path(path).is_file() or digest(path) != sha:
                    raise PipelineError('erp_output_modified', '已交付ERP分片已被外部更改：' + path)
        if {path.name for path in folder.glob('*.xlsx') if not path.name.startswith(('.', '~$'))} != set(journal['hashes']):
            raise PipelineError('source_folder_file_set_mismatch', '公司输入目录出现非本次账单或缺少账单；不混入合并')
        fine_names = [name for name in receipt['files'] if name == '处罚数据.xlsx' or
                      name.startswith('处罚数据_') and name.endswith('.xlsx')]
        for name, sha in journal['hashes'].items():
            if Path(name).name != name:
                raise PipelineError('journal_unsafe_filename', '运行记录含不安全文件名')
            # Only an interrupted ERP may legitimately have changed product cells.
            if journal['stage'] in ('erp_running', 'tgc_product_lookup_running') and name in fine_names:
                continue
            if not (folder/name).is_file() or digest(folder/name) != sha:
                raise PipelineError('source_file_modified', '已完成阶段文件已被外部更改：' + name)
        validation = load_module(Path(__file__).with_name('inventory_validation.py'), 'inventory_validation')
        if journal['stage'] in ('exported', 'erp_running', 'tgc_product_lookup_running', 'tgc_lookup_done'):
            result = receipt.get('results', {}).get('punishment-data', {})
            # Missing/skip is not evidence of successful export.
            if result.get('status') == 'completed':
                if len(fine_names) != 1:
                    raise PipelineError('fine_workbook_not_unique', '本次罚款必须有唯一可核实Excel')
                fine = folder/fine_names[0]
                matcher = load_module(Path(__file__).with_name('fine_workbook.py'), 'chain_match')
                inspect_quality = getattr(matcher, 'inspect_fine_quality', None)
                quality = (inspect_quality(fine) if inspect_quality else
                           {'total_rows': None, 'no_order_id_rows': None, 'status': 'unavailable'})
                journal['fine_data_quality'] = {
                    **quality, 'phase': 'pre_lookup', 'company': args.company_name,
                }
                save(journal_path, journal)
                if quality.get('no_order_id_rows', 0):
                    print(json.dumps({'fine_data_quality': {
                        'company': args.company_name,
                        'phase': 'pre_lookup',
                        'total_rows': quality['total_rows'],
                        'no_order_id_rows': quality['no_order_id_rows'],
                        'action': '已统计缺少主订单号的行数，待核查行数以商品匹配结果为准',
                    }}, ensure_ascii=False), file=sys.stderr, flush=True)
                ids = progress.call('fine_verification', matcher.extract_order_ids, fine)
                enrichment_mode = getattr(args, 'fine_product_source', 'taogongchang')
                draft_ids = []
                if journal['stage'] != 'tgc_lookup_done' and enrichment_mode == 'taogongchang':
                    lookup = load_module(Path(__file__).with_name('fine_product_lookup.py'), 'fine_product_lookup')
                    draft_ids = progress.call('fine_verification', lookup.extract_draft_ids, fine, matcher)
                if journal['stage'] == 'tgc_lookup_done':
                    pass  # Preserve the previously recorded match report on resume.
                elif enrichment_mode == 'taogongchang' or ids:
                    if 'fine_snapshot' not in journal:
                        journal['fine_snapshot'] = validation.snapshot_fine(fine)
                    journal['fine_validation'] = validation.validate_fine(fine, journal['fine_snapshot'])
                    if enrichment_mode == 'taogongchang':
                        expected_fine_sha = receipt['files'][fine.name]
                        recovery_report = None
                        if journal['stage'] == 'tgc_product_lookup_running':
                            recovery_report = lookup.resume_enrichment(
                                fine, state_root/'fine-lookup-evidence.json', journal['run_id'],
                                expected_fine_sha, matcher, state_root/'fine-originals')
                            journal['fine_validation'] = validation.validate_fine(fine, journal['fine_snapshot'])
                        is_known_enrichment = recovery_report is not None
                        if digest(fine) != expected_fine_sha and not is_known_enrichment:
                            raise PipelineError('fine_modified_without_lookup_proof', '罚款已变化但无有效回填凭证；核实并恢复原文件后 --resume')
                        if is_known_enrichment:
                            matching = recovery_report
                            journal['tgc_product_lookup'] = {
                                'status':'completed','recovered_from_validated_file':True,
                                'source':'taogongchang','updated_cells':matching.get('updated_cells'),
                                'review_rows':matching.get('review_rows')}
                            journal['fine_data_quality'] = {
                                **journal.get('fine_data_quality', {}), 'phase':'completed',
                                'review_rows':matching.get('review_rows'),
                                'reason_counts':matching.get('reason_counts'),
                                'review_amount':matching.get('review_amount'),
                                'review_amount_known_rows':matching.get('review_amount_known_rows'),
                                'review_amount_unknown_rows':matching.get('review_amount_unknown_rows')}
                            journal['hashes'][fine.name] = digest(fine)
                            journal['erp'] = {'skipped':'taogongchang_selected','execution_status':'skipped',
                                'matching_status':'needs_review' if matching.get('review_rows') else 'complete_match',
                                'matching': {key:matching[key] for key in ('sheet','report','counts','reason_counts',
                                    'review_amount','review_amount_known_rows','review_amount_unknown_rows') if key in matching}}
                            journal['stage'] = 'tgc_lookup_done'
                            save(journal_path,journal)
                        else:
                            if ids or draft_ids:
                                tgc_session_path = resolve('淘工厂登录', 'taogongchang-login', 'tmall_session.py')
                                tgc_session = load_module(tgc_session_path, 'fine_lookup_tgc_session')
                                # The export may outlive the in-memory cookie snapshot.
                                # A lost session here is an agent handoff, not a failure:
                                # the stage stays 'exported', so --resume re-enters this
                                # lookup with a fresh scope and never re-exports bills.
                                session_reason = None
                                try:
                                    built = tgc_session.build_session(args.transport, args.browser)
                                    if not tgc_session.check_session(built['headers'], built['session']):
                                        session_reason = 'session_expired'
                                except (getattr(tgc_session, 'SessionError', RuntimeError), OSError):
                                    session_reason = 'session_unverified'
                                if session_reason:
                                    progress.handoff = record_handoff(
                                        journal, journal_path, 'taogongchang', {'reason': session_reason})
                                    return 3
                                journal.pop('recovery', None)
                                journal['stage'] = 'tgc_product_lookup_running'; save(journal_path, journal)
                                payloads = progress.call('fine_verification', lookup.fetch_pages, built['session'], ids, built['headers']) if ids else []
                                products = lookup.map_order_products(ids, payloads)
                                drafts = progress.call('fine_verification', lookup.fetch_draft_products, built['session'], draft_ids, built['headers']) if draft_ids else {}
                            else:
                                products, drafts = {}, {}
                            result = lookup.enrich_workbook(fine, products, matcher, state_root/'fine-originals', drafts,
                                evidence_path=state_root/'fine-lookup-evidence.json', evidence_run_id=journal['run_id'])
                            journal['fine_validation'] = validation.validate_fine(fine, journal['fine_snapshot'])
                            journal['tgc_product_lookup'] = {'status':'completed','updated_cells':result['updated_cells'],
                                'review_rows':result['review_rows'], 'source':'taogongchang'}
                            journal['fine_data_quality'] = {
                                **journal.get('fine_data_quality', {}),
                                'phase': 'completed',
                                'review_rows': result.get('review_rows'),
                                'reason_counts': result.get('reason_counts'),
                                'review_amount': result.get('review_amount'),
                                'review_amount_known_rows': result.get('review_amount_known_rows'),
                                'review_amount_unknown_rows': result.get('review_amount_unknown_rows'),
                            }
                            journal['hashes'][fine.name] = digest(fine)
                            journal['erp'] = {'skipped':'taogongchang_selected', 'execution_status':'skipped',
                                'matching_status':'needs_review' if result['review_rows'] else 'complete_match',
                                'matching': {k:result[k] for k in ('sheet','report','counts','reason_counts','review_amount','review_amount_known_rows','review_amount_unknown_rows') if k in result}}
                            journal['stage'] = 'tgc_lookup_done'; save(journal_path, journal)
                    elif enrichment_mode == 'jushuitan':
                        jst_script = resolve('淘工厂聚水潭','taogongchang-jushuitan','jushuitan.py')
                        journal['stage'] = 'erp_running'; save(journal_path, journal)
                        command = [sys.executable, str(jst_script), '--shop-name', args.company_name,
                                   '--fine-file', str(fine), '--trigger', 'fine-export',
                                   '--result-file', str(erp_result), '--transport', args.erp_transport,
                                   '--browser', args.erp_browser]
                        if getattr(args, 'erp_expect_company', None):
                            command += ['--expect-company', args.erp_expect_company]
                        if args.erp_bridge_url:
                            command += ['--bridge-url', args.erp_bridge_url]
                        erp_runtime = runtime_for(fine.parent/'聚水潭订单'/(args.company_name+'_聚水潭订单'))
                        erp_state = erp_runtime/'export.state.json'
                        if erp_state.exists():
                            command.append('--resume')
                        report = None
                        if erp_result.exists():
                            candidate = json.loads(erp_result.read_text(encoding='utf-8'))
                            proof = candidate.get('receipt', {})
                            if (proof.get('shop') == args.company_name and proof.get('fine') == str(fine.resolve())
                                    and proof.get('order_ids') == ids
                                    and proof.get('fine_before_sha256') == receipt['files'][fine.name]
                                    and proof.get('fine_after_sha256') == digest(fine)
                                    and valid_erp_outputs(candidate)): 
                                report = candidate
                        if report is None:
                            if digest(fine) != receipt['files'][fine.name]:
                                raise PipelineError('fine_modified_without_erp_proof', '罚款商品字段已变化但无有效回填凭证；恢复原文件并 --resume')
                            # Offline plan first; browser recovery belongs to the actual agent.
                            prepare = command[:]
                            result_index = prepare.index('--result-file')
                            del prepare[result_index:result_index+2]
                            rc = progress.call('erp_prepare', run, prepare + ['--prepare-only','--fine-export-succeeded'])
                            if rc:
                                return rc
                            offline_resume = False
                            if args.resume and '--resume' in command:
                                exporter = load_module(jst_script.with_name('jst_export.py'), 'company_erp_preflight')
                                try:
                                    offline_resume = exporter.can_resume_offline(erp_state, ids, erp_runtime/'orders')
                                except exporter.ExportError as exc:
                                    diagnostic = exporter.export_error_diagnostic(exc)
                                    print(json.dumps({'ok':False, 'error_code':diagnostic['code'],
                                        'export_recovery':diagnostic['recovery'],
                                        'error_details':diagnostic['details']}, ensure_ascii=False), flush=True)
                                    return 2
                            if not offline_resume:
                                session_command = [sys.executable,str(jst_script.with_name('jst_session.py')),
                                    '--transport',args.erp_transport,'--browser',args.erp_browser,'--wait','1']
                                if getattr(args,'erp_expect_company',None):
                                    session_command += ['--expect-company',args.erp_expect_company]
                                if args.erp_bridge_url:
                                    session_command += ['--bridge-url',args.erp_bridge_url]
                                rc, readiness = progress.call('erp_session', gate, session_command)
                                if rc or readiness.get('ok') is not True:
                                    progress.handoff = record_handoff(journal, journal_path, 'erp', readiness)
                                    return rc or 3
                                journal.pop('recovery', None)
                                save(journal_path, journal)
                            if getattr(args, 'erp_scope_approval_file', None):
                                command += ['--scope-approval-file', str(args.erp_scope_approval_file)]
                            rc = progress.call('erp', run, command)
                            if rc:
                                recovery = erp_failure_recovery(erp_result, erp_state,
                                    jst_script.with_name('jst_scope_approval.py'), ids)
                                recovered = resume_proven_partner(recovery, command,
                                    consent=getattr(args, 'erp_proven_partner_consent', False),
                                    explicit_approval=getattr(args, 'erp_scope_approval_file', None),
                                    run=run, progress=progress)
                                if recovered is not None:
                                    rc = recovered
                                if rc:
                                    # Re-read exact current result after the bounded attempt.
                                    recovery = erp_failure_recovery(erp_result, erp_state,
                                        jst_script.with_name('jst_scope_approval.py'), ids)
                                    diagnostic = {}
                                    if erp_result.exists():
                                        diagnostic = json.loads(erp_result.read_text(encoding='utf-8'))
                                    if diagnostic.get('error_code') == 'scope_approval_required':
                                        progress.handoff = record_handoff(journal, journal_path, 'erp', diagnostic)
                                    print(json.dumps({'company': args.company_name,
                                        'stage': 'erp_recovery_required', 'recovery': recovery},
                                        ensure_ascii=False), flush=True)
                                    print('账单完成，ERP匹配未完成；同一命令 --resume，不重导账单', file=sys.stderr)
                                    return rc
                            report = json.loads(erp_result.read_text(encoding='utf-8'))
                        proof = report.get('receipt', {})
                        if (proof.get('shop') != args.company_name or proof.get('fine') != str(fine.resolve())
                                or proof.get('order_ids') != ids
                                or proof.get('fine_after_sha256') != digest(fine)
                                or proof.get('fine_before_sha256') != receipt['files'][fine.name]
                                or not valid_erp_outputs(report)):
                            raise PipelineError('erp_receipt_mismatch', 'ERP结果凭证与本次文件不符；不进入合并')
                        journal['erp_outputs'] = proof['outputs_sha256']
                        journal['fine_validation'] = validation.validate_fine(fine, journal['fine_snapshot'])
                        # Whitelist report fields; never persist network envelopes/URLs.
                        journal['erp'] = {key: report[key] for key in
                                          ('ok','complete','execution_status','matching_status','review_summary','missing_ids','matching') if key in report}
                        journal['hashes'][fine.name] = digest(fine)
                elif enrichment_mode == 'jushuitan':
                    journal['erp'] = {'skipped': 'no_order_id','execution_status':'skipped','matching_status':'not_applicable'}
            elif result.get('status') == 'zero':
                journal['erp'] = {'skipped': 'confirmed_zero','execution_status':'skipped','matching_status':'not_applicable'}
            else:
                journal['erp'] = {'skipped': 'not_exported_this_run','execution_status':'skipped','matching_status':'not_applicable'}
            journal['stage'] = 'erp_done'; save(journal_path, journal)
        merged_candidate = state_root / 'merged.xlsx'
        if output and journal['stage'] in ('erp_done','merge_running'):
            if output.exists() or output.is_symlink():
                raise PipelineError('main_workbook_exists_before_merge', '合并前发现无已核实摘要的主表；可能合并中断或外部文件，停止以免覆盖，请核实恢复')
            journal.update(stage='merge_running', staged_merge=True)
            save(journal_path, journal)
            command = merge_cmd.copy()
            if '--output-dir' in command:
                at = command.index('--output-dir')
                del command[at:at + 2]
            with tempfile.TemporaryDirectory(prefix='merge-', dir=state_root) as attempt:
                # Build against the actual source period, then publish under the bound output label.
                source_period = f'{args.write_off_start}_{args.write_off_end}'
                if '--settlement-date' in command:
                    command[command.index('--settlement-date') + 1] = source_period
                rc = progress.call('merge', run, command + ['--output-dir', attempt])
                if rc:
                    return rc
                os.replace(workbook_path(attempt, args.company_name, source_period), merged_candidate)
            journal['merged_sha256'] = digest(merged_candidate)
            journal['stage'] = 'merged'; save(journal_path, journal)
        if output:
            merge_script = resolve('淘工厂合并','taogongchang-merge','merge_excel.py')
            template = merge_script.parent.parent/'assets'/'盘算模板.xlsx'
            if not template.exists():
                candidates = list((merge_script.parent.parent).rglob('*.xlsx'))
                if len(candidates) != 1:
                    raise PipelineError('validation_template_not_unique', '无法唯一定位校验模板')
                template = candidates[0]
            if journal['stage'] == 'complete' and digest(output) != journal.get('main_sha256'):
                raise PipelineError('main_workbook_modified', '已交付主表已被外部更改；不自动覆盖')
            if journal['stage'] == 'merged':
                merged = merged_candidate if journal.get('staged_merge') else output
                if digest(merged) != journal.get('merged_sha256'):
                    raise PipelineError('merged_workbook_modified', '合并主表无有效摘要或已被外部更改；不自动覆盖')
                journal['validation'] = progress.call('inventory_validation', validation.validate_inventory, merged,args.company_name,folder,template)
                enrichment = load_module(Path(__file__).with_name('delivery_enrichment.py'), 'delivery_enrichment')
                journal['delivery'] = progress.call('delivery_recalculation', enrichment.enrich, merged, journal.get('erp'),
                    folder/fine_names[0] if fine_names else None, state_root, receipt=receipt,
                    progress=progress.set_stage, amount_audit=getattr(args, 'amount_audit', False))
                candidate = Path(journal['delivery']['candidate'])
                try:
                    journal['key_amounts'] = progress.call('delivery_key_amounts', validation.validate_key_amounts, candidate)
                except (ValueError, KeyError) as exc:
                    raise PipelineError('key_amount_validation_failed', '关键金额来源或缓存无效') from exc
                if journal['key_amounts'].get('ok') is not True:
                    save(journal_path, journal)
                    print(json.dumps({'key_amounts': journal['key_amounts']}, ensure_ascii=False), file=sys.stderr)
                    raise PipelineError('key_amount_validation_failed', '关键金额合计与明细不一致')
                if (journal['delivery'].get('validation_profile') != 'lean'
                        or journal['validation'].get('ok') is not True):
                    journal['validation'] = progress.call('final_validation', validation.validate_inventory, candidate,args.company_name,folder,template)
                journal['candidate_sha256'] = digest(candidate)
                journal['stage'] = 'delivery_prepared'; save(journal_path, journal)
            if journal['stage'] == 'delivery_prepared':
                progress.set_stage('publication')
                expected = journal['candidate_sha256']
                original = None if journal.get('staged_merge') else journal['merged_sha256']
                publish_workbook(output, Path(journal['delivery']['candidate']), expected, original)
                journal['main_sha256'] = expected
                journal['stage'] = 'enriched'; save(journal_path, journal)
            if journal['stage'] == 'enriched' and digest(output) != journal.get('main_sha256'):
                raise PipelineError('main_workbook_modified_after_recalc', '重算后主表已被外部更改；不自动覆盖')
            # Lean deliveries reuse the pre-enrichment inventory check: cache-only
            # transfer preserves its cells and publication verifies its exact hash.
            # Legacy/interrupted journals without that evidence still get one check.
            if (journal['stage'] != 'complete' and not journal.get('key_amounts') and
                    (journal.get('delivery', {}).get('validation_profile') != 'lean'
                     or journal.get('validation', {}).get('ok') is not True)):
                journal['validation'] = progress.call('final_validation', validation.validate_inventory, output,args.company_name,folder,template)
            journal['main_sha256'] = digest(output)
        if journal['stage'] != 'complete':
            journal['stage'] = 'complete'; save(journal_path,journal)
        summary = delivery_summary(journal, folder, output if merge_cmd else None)
        erp = journal.get('erp') or {}
        matching = erp.get('matching') or {}
        print(json.dumps({'company':args.company_name,'stage':'complete',
                          'execution_status':'completed', 'conclusion':summary['conclusion'],
                          'erp':{key:erp[key] for key in ('ok','complete','execution_status','matching_status','review_summary','missing_ids','skipped') if key in erp},
                          'matching':{key:matching[key] for key in ('counts','reason_counts') if key in matching},
                          'delivery':journal.get('delivery'),
                          'validation':journal.get('validation'),
                          'summary':summary},ensure_ascii=False),flush=True)
        return 0
