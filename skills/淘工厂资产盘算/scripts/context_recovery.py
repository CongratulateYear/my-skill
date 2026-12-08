"""Read-only context handoff from bound inputs and authoritative company journals.

Only message handles are stored. Original messages and credentials are never read by
this module. Message handles are session/generation scoped and may cease resolving.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from company_run import PipelineError

SOURCE_OPTION = '--source-message-ref'
SOURCE_REF_ERRORS = {
    'serial_source_ref_missing': '参数 --source-message-ref 缺少消息编号。没有可用编号时可省略该参数。',
    'serial_source_ref_invalid': '参数 --source-message-ref 格式无效。需要小写 m 加 5 至 12 位数字，如 m00123。没有可用编号时可省略该参数。',
}
RUNTIME_OPTIONS = frozenset({'--browser', '--transport', '--erp-browser', '--erp-transport',
                             '--login-wait', '--heartbeat-interval'})
STAGES = frozenset({'new', 'export_running', 'exported', 'erp_running',
                    'tgc_product_lookup_running', 'tgc_lookup_done', 'erp_done',
                    'merge_running', 'merged', 'delivery_prepared', 'enriched', 'complete'})


def split_source_refs(argv):
    """Remove repeatable, strictly typed metadata before business CLI parsing."""
    clean, refs = [], []
    index = 0
    while index < len(argv):
        if argv[index] != SOURCE_OPTION:
            clean.append(argv[index])
            index += 1
            continue
        ref = argv[index + 1] if index + 1 < len(argv) else ''
        if isinstance(ref, str) and (not ref or ref.startswith('--')):
            raise PipelineError('serial_source_ref_missing')
        if not isinstance(ref, str) or re.fullmatch(r'm[0-9]{5,12}', ref) is None:
            raise PipelineError('serial_source_ref_invalid')
        if ref not in refs:
            refs.append(ref)
        index += 2
    return clean, refs


def binding_digest(bound):
    payload = json.dumps(bound, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def source_record(bound, refs, runtime_options=None):
    # Validate even callers that do not use the command line parser.
    _, refs = split_source_refs([part for ref in refs for part in (SOURCE_OPTION, ref)])
    runtime_options = runtime_options or {}
    if not isinstance(runtime_options, dict) or any(key not in RUNTIME_OPTIONS or not isinstance(value, str)
                                                  for key, value in runtime_options.items()):
        raise ValueError('invalid context runtime options')
    return {'version': 1, 'binding_sha256': binding_digest(bound), 'source_message_refs': refs,
            'runtime_options': runtime_options}


def load_context(path, bound):
    if not path.exists():
        return source_record(bound, [])
    record = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(record, dict) or set(record) not in (
            {'version', 'binding_sha256', 'source_message_refs'},
            {'version', 'binding_sha256', 'source_message_refs', 'runtime_options'}):
        raise ValueError('invalid context recovery metadata')
    refs = record['source_message_refs']
    if record['version'] != 1 or record['binding_sha256'] != binding_digest(bound) or not isinstance(refs, list):
        raise ValueError('context recovery metadata does not match serial inputs')
    try:
        return source_record(bound, refs, record.get('runtime_options'))
    except PipelineError as exc:
        raise ValueError('invalid stored source message references') from exc


def load_source_refs(path, bound):
    return load_context(path, bound)['source_message_refs']


def resume_arguments(bound, refs, runtime_options=None):
    """Revalidate stored metadata through the normal serial allowlist before use."""
    from serial_batch import binding, canonical_binding, parse
    if not isinstance(bound, dict) or set(bound) != {'version', 'companies', 'inputs'}:
        raise ValueError('invalid serial input binding')
    if bound['version'] != 1 or not isinstance(bound['companies'], list) or not isinstance(bound['inputs'], dict):
        raise ValueError('invalid serial input binding')
    if not all(isinstance(company, str) for company in bound['companies']):
        raise ValueError('invalid serial input binding')
    argv = ['--companies', *bound['companies']]
    for key, value in sorted(bound['inputs'].items()):
        if key in ('--erp-proven-partner-consent', '--amount-audit') and type(value) is bool:
            if value:
                argv.append(key)
        elif isinstance(key, str) and isinstance(value, str):
            argv.extend([key, value])
        else:
            raise ValueError('invalid serial input binding')
    if binding(*parse(argv)) != canonical_binding(bound):
        raise ValueError('serial recovery binding is not canonical')
    metadata = source_record(bound, refs, runtime_options)
    for key, value in sorted(metadata['runtime_options'].items()):
        argv.extend([key, value])
    for ref in metadata['source_message_refs']:
        argv.extend([SOURCE_OPTION, ref])
    return [*argv, '--resume']


def recovery_plan(bound, refs, company_paths, runtime_options=None):
    argv = resume_arguments(bound, refs, runtime_options)
    progress = []
    for company in bound['companies']:
        _, journal_path = company_paths(company, bound)
        stage = 'not_started'
        if journal_path.exists():
            journal = json.loads(journal_path.read_text(encoding='utf-8'))
            stage = journal.get('stage')
            if stage not in STAGES:
                raise ValueError('unknown company journal stage during context recovery')
        progress.append({'company': company, 'stage': stage, 'state_file': str(journal_path)})
    pending = next((row['company'] for row in progress if row['stage'] != 'complete'), None)
    return {'version': 1, 'binding_sha256': binding_digest(bound),
            'inputs': bound, 'resume_arguments': argv, 'progress': progress,
            'first_unfinished_company': pending, 'source_message_refs': list(refs),
            'reference_status': 'retrieval_required' if refs else 'not_recorded',
            'reference_scope': 'session_generation_may_be_unresolvable',
            'credential_recovery': 'original_message_to_memory_only',
            'progress_validation': 'company_pipeline_required_on_resume'}


def main(argv=None):
    import argparse
    from serial_batch import company_paths
    from tgc_runtime import runtime_for
    parser = argparse.ArgumentParser(description='Read-only serial context recovery plan; no network or credentials')
    parser.add_argument('--batch-folder', required=True)
    args = parser.parse_args(argv)
    root = runtime_for(Path(args.batch_folder))
    bound = json.loads((root / 'serial-inputs.json').read_text(encoding='utf-8'))
    # Validate the manifest before accessing its paths or returning its contents.
    resume_arguments(bound, [])
    if Path(bound['inputs']['--batch-folder']).resolve() != Path(args.batch_folder).expanduser().resolve():
        raise ValueError('requested batch does not match serial inputs')
    metadata = load_context(root / 'serial-context.json', bound)
    print(json.dumps({'context_recovery': recovery_plan(bound, metadata['source_message_refs'], company_paths,
                                                       metadata['runtime_options'])}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    import sys
    from pansuan_pipeline import configure_cli_encoding
    configure_cli_encoding()
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError, TypeError):
        print(json.dumps({'context_recovery': {'status': 'failed',
                          'reason': 'context_recovery_metadata_invalid_or_unavailable'}}))
        sys.exit(2)
