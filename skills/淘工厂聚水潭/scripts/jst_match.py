#!/usr/bin/env python3
"""Explicit fine-export enrichment, in place, with an external immutable backup.

Only existing 商品id/商品标题 cells are updated. ERP 商品名称 is the title,
not 颜色及规格. Unique, complete, valid ERP product pairs are authoritative.
Other workbook XML/ZIP entries are preserved, including formula caches/styles.
No report sheet, extra columns or result workbook is generated; reports are JSON.
"""
from __future__ import annotations

import argparse
import io
import json
import math
from pathlib import Path
import stat
from typing import Iterable

from openpyxl import load_workbook
from fine_workbook import (FINE_ID, PRODUCT, TITLE, MatchError, _empty, _ids,
                           _lock_output, _patch_sheet, _publish, _select, _sheet_member,
                           _unlock_output, extract_order_ids, inspect_fine_quality)

ORDER_ID = ('原始线上订单号',)
ORDER_TITLE = ('商品名称',)
ORDER_PRODUCT = ('店铺款式编码',)


def _product_text(cell):
    value = cell.value
    if cell.data_type in ('f', 'e') or isinstance(value, bool):
        raise MatchError(f'Invalid ERP product field: {cell.coordinate}')
    if _empty(value):
        raise MatchError(f'Empty ERP product field: {cell.coordinate}')
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or int(value) != value or len(str(abs(int(value)))) > 15:
            raise MatchError(f'Unsafe numeric product field: {cell.coordinate}; export as text')
        value = str(int(value))
    elif not isinstance(value, str):
        raise MatchError(f'Invalid ERP product type: {cell.coordinate}')
    if len(value) > 32767 or any(ord(c) < 32 and c not in '\t\n\r' for c in value):
        raise MatchError(f'Invalid ERP product text: {cell.coordinate}')
    return value


def _shop_name(name):
    if (not isinstance(name, str) or not name.strip() or name != name.strip()
            or name in ('.', '..') or any(c in name for c in '/\\:*?"<>|')
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or name.endswith(('.', ' '))):
        raise MatchError('Unsafe shop_name: use a plain filename component, no paths')
    return name


def _source_path(path):
    path = Path(path).expanduser().absolute()
    for part in [path, *path.parents]:
        if part.is_symlink() and str(part) not in ('/tmp', '/var'):
            raise MatchError(f'Symlink workbook path rejected: {part}')
    path = path.resolve()
    if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
        raise MatchError(f'Expected regular workbook: {path}')
    return path


def _backup_directory(fine_path, backup_dir):
    # Sibling of the merge input directory, never a child of that directory.
    directory = (Path(backup_dir).expanduser().absolute() if backup_dir is not None
                 else __import__('tgc_runtime').runtime_for(fine_path) / 'backups')
    # Canonicalize the platform's /tmp alias, but reject user-controlled symlinks.
    for part in [directory, *directory.parents]:
        if part.is_symlink() and str(part) not in ('/tmp', '/var'):
            raise MatchError(f'Symlink backup directory rejected: {part}')
    directory = directory.resolve()
    if directory == fine_path.parent or fine_path.parent in directory.parents:
        raise MatchError('backup_dir must be outside the fine input directory tree')
    return directory


def match_fines(fine_path, order_paths: Iterable, shop_name, trigger, *, sheet=None,
                order_sheet=None, output=None, backup_dir=None):
    """Update the original fine workbook; return JSON-ready counts/row report.

    output is retained for API compatibility but must name fine_path, if supplied.
    Incomplete/invalid ERP pairs preserve both originals; duplicate identical
    pairs are unambiguous. Missing coverage or different pairs never guess.
    """
    if trigger != 'fine-export':
        raise MatchError("Matching requires explicit trigger='fine-export'")
    _shop_name(shop_name)
    fine_path = _source_path(fine_path)
    if fine_path.suffix.lower() != '.xlsx':
        raise MatchError('Fine workbook must be .xlsx')
    if output is not None:
        candidate = Path(output).expanduser().absolute()
        if candidate.is_symlink() or candidate.resolve() != fine_path:
            raise MatchError('Matching is in-place only; output must equal fine_path')
    backup_directory = _backup_directory(fine_path, backup_dir)
    if isinstance(order_paths, (str, Path)):
        order_paths = [order_paths]
    paths = [_source_path(p) for p in order_paths]
    if not paths or fine_path in paths:
        raise MatchError('At least one separate freshly downloaded order workbook is required')
    index, invalid, erp_issues = {}, {}, []
    for path in paths:
        orders = load_workbook(path, data_only=False)
        try:
            ws, header, cols = _select(orders, [ORDER_ID, ORDER_TITLE, ORDER_PRODUCT], order_sheet)
            for row in ws.iter_rows(min_row=header + 1):
                ids = _ids(row[cols[0] - 1])
                if not ids:
                    continue
                try:
                    pair = tuple(_product_text(row[col - 1]) for col in cols[1:])
                except MatchError as exc:
                    erp_issues.append({'file': str(path), 'sheet': ws.title, 'row': row[0].row,
                                       'reason': str(exc), 'reason_code': 'invalid_fields'})
                    for order_id in ids:
                        invalid.setdefault(order_id, []).append(str(exc))
                    continue
                for order_id in ids:
                    index.setdefault(order_id, set()).add(pair)
        finally:
            orders.close()
    original_bytes = fine_path.read_bytes()
    wb = load_workbook(io.BytesIO(original_bytes), data_only=False)
    try:
        ws, header, cols = _select(wb, [FINE_ID, TITLE, PRODUCT], sheet, '处罚数据')
        changes = {}
        counts = dict(matched=0, unmatched=0, ambiguous=0, invalid=0, conflict=0,
                      filled_cells=0, overwritten_cells=0, changed_cells=0)
        details = []
        # Only explicit amount headers; formulas/unparseable values remain unknown.
        from decimal import Decimal, InvalidOperation
        amount_columns = [col for col in range(1, ws.max_column + 1)
                          if str(ws.cell(header, col).value or '').strip() in
                          ('罚款金额', '处罚金额', '扣款金额', '金额')]
        review_amount, known_amount_rows, unknown_amount_rows = Decimal('0'), 0, 0
        reason_counts = dict(no_order_id=0, erp_missing=0, ambiguous=0,
                             invalid_fields=0, matched=0)
        for row_no in range(header + 1, ws.max_row + 1):
            if all(_empty(ws.cell(row_no, col).value) for col in range(1, ws.max_column + 1)):
                continue
            ids = _ids(ws.cell(row_no, cols[0]))
            candidates = set().union(*(index.get(order_id, set()) for order_id in ids)) if ids else set()
            status, reason = 'unmatched', 'No order ID or one/more IDs absent from export; originals preserved'
            reason_code = 'erp_missing' if ids else 'no_order_id'
            if any(order_id in invalid for order_id in ids):
                status, reason = 'invalid', 'Empty/invalid ERP product field; both originals preserved'
                reason_code = 'invalid_fields'
            elif ids and all(order_id in index for order_id in ids):
                if len(candidates) != 1:
                    status, reason = 'ambiguous', 'Multiple distinct ERP product pairs; originals preserved'
                    reason_code = 'ambiguous'
                else:
                    status, reason = 'matched', 'Unique valid ERP product pair is authoritative for both fields'
                    reason_code = 'matched'
                    title, product = next(iter(candidates))
                    for col, value in zip((cols[1], cols[2]), (title, product)):
                        cell = ws.cell(row_no, col)
                        if cell.value != value or cell.data_type != 's':
                            changes[cell.coordinate] = value
                            counts['changed_cells'] += 1
                            counts['filled_cells' if _empty(cell.value) else 'overwritten_cells'] += 1
            counts[status] += 1
            reason_counts[reason_code] += 1
            detail = {'row': row_no, 'order_ids': ids, 'status': status,
                      'reason': reason, 'reason_code': reason_code,
                      'candidate_pairs': len(candidates)}
            if status != 'matched':
                amount = None
                if len(amount_columns) == 1:
                    cell = ws.cell(row_no, amount_columns[0])
                    if cell.data_type not in ('f', 'e') and not isinstance(cell.value, bool):
                        try:
                            amount = Decimal(str(cell.value).replace(',', '').strip())
                            if not amount.is_finite(): amount = None
                        except (InvalidOperation, ValueError):
                            pass
                if amount is None:
                    unknown_amount_rows += 1
                else:
                    review_amount += amount
                    known_amount_rows += 1
                    detail['amount'] = str(amount)
            details.append(detail)
        backup = (_publish(original_bytes, fine_path, ws.title, changes, backup_directory)
                  if changes else None)
        return {'output': str(fine_path), 'counts': counts, 'sheet': ws.title,
                'backup': backup, 'changed': bool(changes), 'report': details,
                'reason_counts': reason_counts,
                'review_amount': str(review_amount) if known_amount_rows else None,
                'review_amount_known_rows': known_amount_rows,
                'review_amount_unknown_rows': unknown_amount_rows,
                'erp_issues': erp_issues, 'report_sheet': None, 'added_columns': []}
    finally:
        wb.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    extract = commands.add_parser('extract', help='Extract exact fine order IDs as JSON')
    extract.add_argument('fine_path')
    extract.add_argument('--sheet')
    match = commands.add_parser('match', help='Match in place only after fine-export')
    match.add_argument('--fine', required=True)
    match.add_argument('--orders', nargs='+', required=True)
    match.add_argument('--shop-name', required=True)
    match.add_argument('--trigger', choices=['fine-export'], required=True)
    match.add_argument('--sheet')
    match.add_argument('--order-sheet')
    match.add_argument('--output', help='Compatibility alias; must equal --fine')
    match.add_argument('--backup-dir', help='Backup directory outside the fine input folder tree')
    args = parser.parse_args(argv)
    try:
        result = (extract_order_ids(args.fine_path, args.sheet) if args.command == 'extract' else
                  match_fines(args.fine, args.orders, args.shop_name, args.trigger,
                              sheet=args.sheet, order_sheet=args.order_sheet, output=args.output,
                              backup_dir=args.backup_dir))
    except (MatchError, OSError, KeyError) as exc:
        parser.exit(2, f'Error: {exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
