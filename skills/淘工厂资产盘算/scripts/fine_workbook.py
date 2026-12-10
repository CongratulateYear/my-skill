"""Shared fine-workbook I/O, bundled with both independently installable skills."""
from __future__ import annotations

import hashlib
import io
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
import zipfile

from openpyxl import load_workbook


class MatchError(ValueError):
    """Unsafe or ambiguous input; original workbook is not replaced."""


FINE_ID = ('主订单编号', '主订单号')
TITLE = ('商品标题',)
PRODUCT = ('商品id', '商品ID')
SCI = re.compile(r'^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$')
SPLIT = re.compile(r'[,，;；\r\n]+')


def _empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _label(value):
    return value.strip() if isinstance(value, str) else value


def _select(wb, groups, sheet=None, preferred=None):
    matches = []
    if sheet is not None and sheet not in wb.sheetnames:
        raise MatchError(f'Sheet not found: {sheet}')
    for ws in ([wb[sheet]] if sheet else wb.worksheets):
        candidates = []
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 50)):
            positions = {}
            for cell in row:
                positions.setdefault(_label(cell.value), []).append(cell.column)
            if all(any(alias in positions for alias in group) for group in groups):
                cols = []
                for group in groups:
                    found = [col for alias in group for col in positions.get(alias, [])]
                    if len(found) != 1:
                        raise MatchError(f'Ambiguous headers in {ws.title}, row {row[0].row}: {group}')
                    cols.append(found[0])
                candidates.append((ws, row[0].row, cols))
        if len(candidates) > 1:
            raise MatchError(f'Multiple header rows in {ws.title}')
        matches.extend(candidates)
    if preferred and not sheet:
        preferred_matches = [item for item in matches if item[0].title == preferred]
        if preferred_matches:
            return preferred_matches[0]
    if len(matches) != 1:
        raise MatchError('Expected one matching sheet/header; specify sheet explicitly')
    return matches[0]


def _ids(cell):
    value = cell.value
    where = f'{cell.parent.title}!{cell.coordinate}'
    if _empty(value):
        return []
    if cell.data_type == 'f':
        raise MatchError(f'Formula order ID rejected: {where}')
    if isinstance(value, bool):
        raise MatchError(f'Boolean order ID rejected: {where}')
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or int(value) != value:
            raise MatchError(f'Noninteger order ID rejected: {where}')
        if len(str(abs(int(value)))) > 15:
            raise MatchError(f'Numeric order ID exceeds 15 digits (precision loss): {where}')
        if re.search(r'[eE][+-]?0', cell.number_format):
            raise MatchError(f'Scientific order ID rejected: {where}')
        if value < 0:
            raise MatchError(f'Negative order ID rejected: {where}')
        return [str(int(value))]
    if not isinstance(value, str):
        raise MatchError(f'Unsupported order ID type: {where}')
    result = []
    for token in SPLIT.split(value):
        token = token.strip()
        if not token:
            continue
        if SCI.fullmatch(token):
            raise MatchError(f'Scientific order ID rejected: {where}')
        if token.startswith(('=', '+', '-', '@')) or any(c.isspace() for c in token):
            raise MatchError(f'Unsafe or malformed order ID rejected: {where}')
        if token not in result:
            result.append(token)
    return result


def extract_order_ids(path, sheet=None):
    """Read fine main-order IDs as exact strings; fail closed on lossy inputs."""
    wb = load_workbook(path, data_only=False)
    try:
        ws, header, cols = _select(wb, [FINE_ID], sheet, '处罚数据')
        result = {}
        for row in ws.iter_rows(min_row=header + 1):
            for value in _ids(row[cols[0] - 1]):
                result.setdefault(value, None)
        return list(result)
    finally:
        wb.close()


def inspect_fine_quality(path, sheet=None):
    """Return bounded preflight counts before any product lookup mutates the file."""
    wb = load_workbook(path, data_only=False)
    try:
        ws, header, cols = _select(wb, [FINE_ID], sheet, '处罚数据')
        total_rows = no_order_id_rows = 0
        for row in ws.iter_rows(min_row=header + 1):
            if all(_empty(cell.value) for cell in row):
                continue
            total_rows += 1
            if not _ids(row[cols[0] - 1]):
                no_order_id_rows += 1
        return {'total_rows': total_rows, 'no_order_id_rows': no_order_id_rows,
                'status': 'warning' if no_order_id_rows else 'ready'}
    finally:
        wb.close()


def _sheet_member(archive, title):
    ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    book = ET.fromstring(archive.read('xl/workbook.xml'))
    rels = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
    sheet = next(s for s in book.find('m:sheets', ns) if s.attrib['name'] == title)
    rel_id = sheet.attrib['{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id']
    target = next(r.attrib['Target'] for r in rels if r.attrib['Id'] == rel_id)
    import posixpath
    return posixpath.normpath(target.lstrip('/') if target.startswith('/') else 'xl/' + target)


def _patch_sheet(data, changes):
    """Replace only target cell XML; other bytes (including formulas) stay exact."""
    text = data.decode('utf-8')
    # Standard OOXML uses an unprefixed default worksheet namespace. Fail closed
    # on unusual prefixed worksheets rather than risking an unrelated mutation.
    if not re.search(r'<worksheet\b', text):
        raise MatchError('Unsupported worksheet XML namespace prefix')
    for coord, value in changes.items():
        pattern = re.compile(r'<c\b(?=[^>]*\br="' + re.escape(coord) + r'")[^>]*(?:/>|>.*?</c>)', re.S)
        found = list(pattern.finditer(text))
        if len(found) > 1:
            raise MatchError(f'Duplicate worksheet cell: {coord}')
        attrs = f' r="{coord}"'
        if found:
            opening = found[0].group().split('>', 1)[0]
            attrs = opening[2:].rstrip('/')
            attrs = re.sub(r'\s+t="[^"]*"', '', attrs)
        replacement = '<c' + attrs + ' t="inlineStr"><is><t xml:space="preserve">' + escape(value).replace('\r', '&#13;') + '</t></is></c>'
        if found:
            text = text[:found[0].start()] + replacement + text[found[0].end():]
        else:
            row_number = re.search(r'\d+$', coord).group()
            row_pattern = re.compile(r'(<row\b(?=[^>]*\br="' + row_number + r'")[^>]*>)(.*?)(</row>)', re.S)
            row = row_pattern.search(text)
            if row is None:
                raise MatchError(f'Missing worksheet row for {coord}')
            from openpyxl.utils.cell import coordinate_from_string, column_index_from_string
            col = column_index_from_string(coordinate_from_string(coord)[0])
            body = row.group(2)
            insertion = len(body)
            for cell in re.finditer(r'<c\b[^>]*\br="([A-Z]+)\d+"', body):
                if column_index_from_string(cell.group(1)) > col:
                    insertion = cell.start()
                    break
            body = body[:insertion] + replacement + body[insertion:]
            text = text[:row.start(2)] + body + text[row.end(2):]
    return text.encode('utf-8')


def _lock_output(lock):
    """Hold a kernel advisory lock; a crash leaves only a reusable inert file.

    Never unlink this inode: removing it while another opener waits could let
    two writers lock distinct files under the same path.
    """
    if lock.is_symlink():
        raise MatchError(f'Symlink output lock rejected: {lock}')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(lock, flags, 0o600)
    except OSError as exc:
        raise MatchError(f'Cannot open output lock: {lock}') from exc
    stream = os.fdopen(fd, 'r+b', buffering=0)
    try:
        opened = os.fstat(fd)
        current = lock.lstat()
        if (not stat.S_ISREG(opened.st_mode) or stat.S_ISLNK(current.st_mode)
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise MatchError(f'Unsafe output lock: {lock}')
        if os.name == 'nt':
            import msvcrt
            if opened.st_size == 0:
                stream.write(b'0')
            stream.seek(0)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except BaseException as exc:
        stream.close()
        if isinstance(exc, OSError):
            raise MatchError(f'Output locked: {lock}') from exc
        raise


def _unlock_output(stream):
    try:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


def _publish(original_bytes, destination, sheet, changes, backup_dir):
    from tgc_runtime import runtime_for
    lock = runtime_for(destination) / 'match.lock'
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock_stream = _lock_output(lock)
    temp = None
    try:
        if destination.is_symlink() or destination.read_bytes() != original_bytes:
            raise MatchError('Original workbook changed during matching')
        fd, name = tempfile.mkstemp(prefix='.' + destination.stem + '-', suffix='.xlsx', dir=destination.parent.parent)
        os.close(fd)
        temp = Path(name)
        with zipfile.ZipFile(io.BytesIO(original_bytes)) as source, zipfile.ZipFile(temp, 'w') as target:
            if len(source.namelist()) != len(set(source.namelist())):
                raise MatchError('Duplicate ZIP entries rejected')
            member = _sheet_member(source, sheet)
            for info in source.infolist():
                data = source.read(info.filename)
                target.writestr(info, _patch_sheet(data, changes) if info.filename == member else data)
            target.comment = source.comment
        # Validate complete workbook, all non-target archive entries, and targets.
        with zipfile.ZipFile(io.BytesIO(original_bytes)) as source, zipfile.ZipFile(temp) as target:
            if target.namelist() != source.namelist() or target.testzip() is not None:
                raise MatchError('Validation failed: workbook archive changed')
            for name in source.namelist():
                if name != member and source.read(name) != target.read(name):
                    raise MatchError(f'Validation failed: original member changed: {name}')
        check = load_workbook(temp, data_only=False)
        try:
            for coord, value in changes.items():
                if check[sheet][coord].value != value or check[sheet][coord].data_type != 's':
                    raise MatchError(f'Validation failed: target value: {coord}')
        finally:
            check.close()
        with temp.open('r+b') as handle:
            os.fsync(handle.fileno())
        backup_dir.mkdir(parents=True, exist_ok=True)
        # A content-addressed backup is reused only after exact byte validation.
        digest = hashlib.sha256(original_bytes).hexdigest()
        backup = backup_dir / f'{destination.stem}-{digest}.xlsx'
        try:
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if backup.is_symlink() or not backup.is_file() or backup.read_bytes() != original_bytes:
                raise MatchError(f'Unsafe or conflicting backup exists: {backup}')
        else:
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(original_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
        if destination.is_symlink() or destination.read_bytes() != original_bytes:
            raise MatchError('Original workbook changed during save')
        os.chmod(temp, stat.S_IMODE(destination.stat().st_mode))
        os.replace(temp, destination)
        temp = None
        return str(backup)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
        _unlock_output(lock_stream)
