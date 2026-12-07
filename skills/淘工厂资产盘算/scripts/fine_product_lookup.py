"""Conservative TGC order-product enrichment for a freshly published fine workbook.

Network access is dependency-injected so unit tests remain offline.
Unknown response envelopes fail closed.
"""
from __future__ import annotations
import io
import hashlib
import json
import os
import re
import time
import uuid
import zipfile
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.request import Request
from urllib.error import URLError
from urllib.parse import urlencode

API_URL = 'https://tgc.tmall.com/ds/api/v2/orderManagement/getTradeOrderHistory'
REFERER = 'https://tgc.tmall.com/ds/page/supplier/order-manage?c2mNavigatorShellPage=1&c2mNavigatorPageOpener='


class LookupError(ValueError):
    pass


def request_params(order_ids, page_no=1, page_size=10, *, end_timestamp=None):
    if end_timestamp is None:
        end_timestamp = time.time_ns() // 1_000_000
    return {'status': 'ALL', 'pageSize': page_size, 'pageNo': page_no,
            'tradeId': ','.join(order_ids), 'sourceTradeGmtCreateEnd': end_timestamp}


def _rows(payload):
    if not isinstance(payload, dict) or ('success' in payload and payload['success'] is not True):
        raise LookupError('订单接口响应结构无效')
    # Deliberately recognize only documented/tested row containers.
    data = payload.get('data')
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get('data'), list):
        return data['data']
    if isinstance(data, dict) and isinstance(data.get('list'), list):
        return data['list']
    raise LookupError('订单接口响应结构未识别，停止回填')


def map_order_products(order_ids, payloads):
    """Map order ID to unique (auctionId, auctionTitle) records; ambiguity omitted."""
    orders = set(order_ids)
    products = {order_id: set() for order_id in orders}
    invalid = set()
    for payload in payloads:
        if not isinstance(payload, dict) or ('success' in payload and payload['success'] is not True):
            raise LookupError('订单接口响应结构无效')
        for row in _rows(payload):
            if not isinstance(row, dict):
                raise LookupError('订单行结构无效')
            nested = 'sourceTradeId' in row or 'subOrderModelList' in row
            oid = row.get('sourceTradeId') if nested else row.get('tradeId', row.get('mainOrderId'))
            if type(oid) not in (int, str) or not re.fullmatch(r'[0-9]+', str(oid)):
                raise LookupError('订单行缺少可核实的主订单号')
            oid = str(oid)
            if oid not in orders:
                queried_ids = payload.get('_tgcQueriedTradeIds') if isinstance(payload, dict) else None
                if isinstance(queried_ids, list) and len(queried_ids) == 1 and queried_ids[0] in orders:
                    # Exact single child-ID query can return its parent row.
                    # The returned nested child lines have no sub-order IDs,
                    # so API query provenance is the only safe association.
                    target_ids = {queried_ids[0]}
                else:
                    continue
            else:
                target_ids = {oid}
            lines = row.get('subOrderModelList') if nested else [row]
            if not isinstance(lines, list) or not lines:
                invalid.update(target_ids)
                continue
            for target_oid in target_ids:
                for line in lines:
                    if not isinstance(line, dict):
                        invalid.add(target_oid)
                        continue
                    aid, title = line.get('auctionId'), line.get('auctionTitle')
                    if (type(aid) not in (str, int) or not str(aid).strip() or
                            not isinstance(title, str) or not title.strip() or len(title) > 32767 or
                            len(str(aid)) > 32767 or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]', str(aid)+title)):
                        invalid.add(target_oid)
                        continue
                    products[target_oid].add((str(aid), title))
    return {oid: items for oid, items in products.items() if items and oid not in invalid}


DRAFT_URL = 'https://tgc.tmall.com/ds/api/v1/supplier/product/getSupplierDraftPdList'
GLOBAL_COUNT_URL = 'https://tgc.tmall.com/ds/api/v1/supplier/product/queryGlobalCount'
DRAFT_REFERER = 'https://tgc.tmall.com/ds/page/supplier/product-manage?c2mNavigatorShellPage=2&c2mNavigatorPageOpener='
DRAFT_SCENES = ('ON_LINE', 'DOWNSHELF', 'PRODUCT_AUDITING', 'REJECT', 'DRAFT', 'REMOVE')
GLOBAL_COUNT_KEYS = ('onlineStatusCount', 'offlineStatusCount', 'auditingStatusCount',
                     'rejectStatusCount', 'draftStatusCount', 'invalidStatusCount')
PRODUCT_IN_REASON = re.compile(r'(?:商品|产品)\s*(?:[Ii][Dd]|编号)?\s*[:：]\s*([0-9]{1,64})(?!\d|[.eE][+\-0-9])')
DRAFT_COLUMNS = [('处罚内容',), ('处罚金额',)]
AMOUNT_HEADERS = ('处罚金额（元）', '处罚金额(元)', '处罚金额', '罚款金额', '扣款金额', '金额')


def _parse_review_amount(cell):
    if cell.data_type in ('f', 'e') or isinstance(cell.value, bool):
        return None
    try:
        amount = Decimal(str(cell.value).replace(',', '').strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


def _draft_ids(reason, amount):
    if amount.data_type in ('f', 'e') or type(amount.value) not in (str, int, float):
        return set()
    try:
        value = Decimal(str(amount.value))
    except InvalidOperation:
        return set()
    if not value.is_finite() or not value or reason.data_type in ('f', 'e'):
        return set()
    return set(PRODUCT_IN_REASON.findall(reason.value)) if isinstance(reason.value, str) else set()


def extract_draft_ids(path, matcher):
    from openpyxl import load_workbook
    with path.open('rb') as f:
        wb = load_workbook(f, data_only=False)
    try:
        ws, header, (order, reason, amount) = matcher._select(
            wb, [matcher.FINE_ID, *DRAFT_COLUMNS], preferred='处罚数据')
        ids = set()
        for cells in ws.iter_rows(min_row=header+1):
            if matcher._empty(cells[order-1].value):
                found = _draft_ids(cells[reason-1], cells[amount-1])
                if len(found) == 1:
                    ids.update(found)
        return sorted(ids)
    finally:
        wb.close()


def _exact_id(value):
    return str(value) if type(value) in (str, int) and re.fullmatch(r'[0-9]{1,64}', str(value)) else None


class _Response:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload
        self._url = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return getattr(self, '_url', DRAFT_URL)

    def read(self, limit):
        return json.dumps(self._payload).encode('utf-8')


class _Session:
    def __init__(self, payload):
        self.payload = payload

    def open(self, request, timeout):
        response = _Response(self.payload)
        response._url = request.full_url
        return response


def _post_product_query(session, url, body, request_headers):
    request = Request(url, data=json.dumps(body).encode(), method='POST')
    for key, value in request_headers.items():
        request.add_unredirected_header(key, value)
    try:
        with session.open(request, timeout=30) as response:
            if response.status != 200 or response.geturl() != url:
                raise LookupError('商品接口返回异常状态或重定向')
            raw = response.read(4_000_001)
            if len(raw) > 4_000_000:
                raise LookupError('商品接口响应超过上限')
            payload = json.loads(raw)
    except LookupError:
        raise
    except Exception:
        raise LookupError('淘工厂商品查询失败；账单已保留，可原批次续跑') from None
    if not isinstance(payload, dict) or payload.get('success') is not True or not isinstance(payload.get('data'), dict):
        raise LookupError('商品接口响应结构未识别，停止回填')
    return payload['data']


def _global_status_counts(session, pid, request_headers):
    data = _post_product_query(session, GLOBAL_COUNT_URL,
        {'globalQueryParam': {'searchContent': pid}}, request_headers)
    counts = data.get('data') if isinstance(data.get('data'), dict) else data
    if not isinstance(counts, dict) or any(type(counts.get(key)) is not int or counts[key] < 0
                                             for key in GLOBAL_COUNT_KEYS):
        raise LookupError('商品状态统计响应结构未识别，停止回填')
    return counts


def fetch_draft_products(session, ids, headers, max_pages=100):
    """Use global status counts to query each applicable product-list scene."""
    request_headers = {k.capitalize():v for k,v in headers.items() if k.lower() in {
        'cookie','user-agent','x-xsrf-token','x-requested-with','accept-language','bx-v'}}
    request_headers.update({'Content-type':'application/json;charset=UTF-8',
                            'Accept':'application/json, text/plain, */*', 'Referer':DRAFT_REFERER})
    products = {}
    status_map = {'onlineStatusCount':'ON_LINE', 'offlineStatusCount':'DOWNSHELF',
                  'auditingStatusCount':'PRODUCT_AUDITING', 'rejectStatusCount':'REJECT',
                  'draftStatusCount':'DRAFT', 'invalidStatusCount':'REMOVE'}
    for pid in dict.fromkeys(ids):
        if not _exact_id(pid):
            raise LookupError('产品ID必须为精确的十进制数字')
        counts = _global_status_counts(session, pid, request_headers)
        pairs, invalid = set(), False
        for key, scene in status_map.items():
            if counts[key] == 0:
                continue
            expected = None
            for page in range(1, max_pages+1):
                data = _post_product_query(session, DRAFT_URL,
                    {'page':page, 'itemsPerPage':10, 'scene':scene,
                     'globalQueryParam':{'searchContent':pid}}, request_headers)
                rows, pager = data.get('dataList'), data.get('paginator')
                if not isinstance(rows, list) or not isinstance(pager, dict) or any(
                        type(pager.get(k)) is not int for k in ('page','itemsPerPage','items')):
                    raise LookupError('商品接口响应或分页结构未识别，停止回填')
                size, total = pager['itemsPerPage'], pager['items']
                empty_result = total == 0 and pager['page'] == 0 and not rows
                if (size <= 0 or total < 0 or (not empty_result and pager['page'] != page) or
                        expected not in (None, (size,total)) or
                        len(rows) != min(size,max(0,total-(page-1)*size))):
                    raise LookupError('商品接口分页不一致，停止回填')
                expected = (size,total)
                for row in rows:
                    if not isinstance(row, dict) or not _exact_id(row.get('productId')):
                        raise LookupError('商品接口记录缺少有效产品ID')
                    if _exact_id(row['productId']) != pid:
                        continue
                    title, items = row.get('productTitle'), row.get('channelItemList')
                    if (not isinstance(title, str) or not title.strip() or len(title) > 32767 or
                            re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]', title) or
                            not isinstance(items,list) or not items):
                        invalid = True
                        continue
                    for item in items:
                        iid = _exact_id(item.get('itemId')) if isinstance(item,dict) else None
                        if iid:
                            pairs.add((iid,title))
                        else:
                            invalid = True
                if empty_result or page * size >= total:
                    # Counts are an advisory search hint and can be stale. Only
                    # accept records explicitly carrying the requested productId;
                    # pagination itself must remain internally consistent.
                    break
            else:
                raise LookupError('商品接口分页超过安全上限')
        if pairs and not invalid:
            products[pid] = pairs
    return products


def _publication_digest(original, matcher, sheet, changes):
    if not changes:
        return hashlib.sha256(original).hexdigest()
    stream = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(stream, 'w') as target:
        if len(source.namelist()) != len(set(source.namelist())):
            raise LookupError('回填来源含重复ZIP条目')
        member = matcher._sheet_member(source, sheet)
        for info in source.infolist():
            data = source.read(info.filename)
            target.writestr(info, matcher._patch_sheet(data, changes) if info.filename == member else data)
        target.comment = source.comment
    return hashlib.sha256(stream.getvalue()).hexdigest()


def resume_enrichment(path, evidence_path, run_id, input_sha256, matcher, backup_dir):
    """Replay only the exact pre-publication plan; missing evidence proves nothing."""
    if not evidence_path.exists():
        return None
    if evidence_path.is_symlink() or path.is_symlink():
        raise LookupError('回填凭证或处罚文件不安全')
    proof = json.loads(evidence_path.read_text(encoding='utf-8'))
    if (not isinstance(proof, dict) or proof.get('version') != 1 or proof.get('run_id') != run_id
            or proof.get('filename') != path.name or proof.get('input_sha256') != input_sha256):
        raise LookupError('回填凭证与本次运行不符')
    result, changes = proof.get('result'), proof.get('changes')
    if (not isinstance(result, dict) or not isinstance(changes, dict)
            or not isinstance(result.get('report'), list)
            or result.get('review_rows') != len(result['report'])
            or result.get('updated_cells') != len(changes)
            or not isinstance(result.get('sheet'), str)
            or any(not isinstance(k, str) or not re.fullmatch(r'[A-Z]+[1-9][0-9]*', k)
                   or not isinstance(v, str) for k, v in changes.items())):
        raise LookupError('回填凭证缺少完整匹配报告')
    counts, reasons = result.get('counts'), result.get('reason_counts')
    keys = ('matched', 'unmatched', 'ambiguous', 'invalid', 'conflict')
    if (not isinstance(counts, dict) or set(counts) != set(keys)
            or any(type(counts[key]) is not int or counts[key] < 0 for key in keys)
            or not isinstance(reasons, dict)
            or any(type(value) is not int or value < 0 for value in reasons.values())
            or result['review_rows'] != sum(counts[key] for key in keys[1:])
            or sum(reasons.values()) != sum(counts.values())
            or any(not isinstance(row, dict) or type(row.get('row')) is not int
                   or row['row'] < 2 or row.get('reason_code') not in reasons
                   or row['reason_code'] == 'matched' for row in result['report'])):
        raise LookupError('回填凭证匹配统计不完整')
    actual = Counter(row['reason_code'] for row in result['report'])
    if any(actual[key] != value for key, value in reasons.items() if key != 'matched'):
        raise LookupError('回填凭证待核查明细与统计不一致')
    current = path.read_bytes()
    current_sha = hashlib.sha256(current).hexdigest()
    backup = backup_dir / f'{path.stem}-{input_sha256}{path.suffix}'
    original = current if current_sha == input_sha256 else (
        backup.read_bytes() if backup.is_file() and not backup.is_symlink() else b'')
    if (hashlib.sha256(original).hexdigest() != input_sha256
            or _publication_digest(original, matcher, result['sheet'], changes) != proof.get('output_sha256')
            or current_sha not in (input_sha256, proof['output_sha256'])):
        raise LookupError('回填文件与发布凭证不符；保留现场核实')
    if current_sha != proof['output_sha256']:
        matcher._publish(original, path, result['sheet'], changes, backup_dir)
    if hashlib.sha256(path.read_bytes()).hexdigest() != proof['output_sha256']:
        raise LookupError('回填发布结果与凭证不符')
    return result


def enrich_workbook(path, products, matcher, backup_dir, draft_products=None, *,
                    evidence_path=None, evidence_run_id=None):
    """Match a unique pair, optionally narrowed by existing line product fields."""
    from openpyxl import load_workbook
    if path.is_symlink():
        raise LookupError('处罚文件不能是符号链接')
    original = path.read_bytes()
    wb = load_workbook(io.BytesIO(original), data_only=False)
    changes, details = {}, []
    counts = dict(matched=0, unmatched=0, ambiguous=0, invalid=0, conflict=0)
    reason_counts = dict(matched=0, no_order_id=0, tgc_missing=0, draft_missing=0, ambiguous=0, conflicting_fields=0)
    try:
        groups = [matcher.FINE_ID, matcher.PRODUCT, matcher.TITLE]
        ws, header, cols = matcher._select(
            wb, groups + (DRAFT_COLUMNS if draft_products is not None else []), preferred='处罚数据')
        order, id_col, title_col = cols[:3]
        amount_columns = [col for col in range(1, ws.max_column + 1)
                          if str(ws.cell(header, col).value or '').strip() in AMOUNT_HEADERS]
        review_amount, known_amount_rows, unknown_amount_rows = Decimal('0'), 0, 0
        for cells in ws.iter_rows(min_row=header+1):
            if all(matcher._empty(cell.value) for cell in cells):
                continue
            ids = matcher._ids(cells[order-1])
            fields = [cells[id_col-1], cells[title_col-1]]
            candidates = (set.intersection(*(products[oid] for oid in ids))
                          if ids and all(oid in products for oid in ids) else set())
            pids = (_draft_ids(cells[cols[3]-1], cells[cols[4]-1])
                    if draft_products is not None and matcher._empty(cells[order-1].value) else set())
            if len(pids) == 1:
                candidates = draft_products.get(next(iter(pids)), set())
            # Some penalty exports incorrectly place the main order number in the
            # 商品id column. It is not product identity: ignore that value only
            # when it exactly equals a queried order number, then repair from the
            # unique authoritative order API pair. Never generalize this to other
            # conflicting existing values.
            order_id_placeholders = {oid for oid in ids}
            def is_placeholder(cell, index):
                if index != 0 or not ids or cell.data_type in ('f', 'e'):
                    return False
                value = str(cell.value).strip() if cell.value is not None else ''
                return value in order_id_placeholders
            compatible = {pair for pair in candidates if all(
                matcher._empty(cell.value) or is_placeholder(cell, i) or (
                    cell.data_type not in ('f', 'e') and (
                        str(cell.value) == value or (pids and i == 0 and type(cell.value) in (int, float)
                        and len(value) <= 15 and cell.value == int(value))))
                for i, (cell, value) in enumerate(zip(fields, pair)))}
            if len(compatible) == 1:
                reason, status = 'matched', 'matched'
                for i, (cell, value) in enumerate(zip(fields, next(iter(compatible)))):
                    if matcher._empty(cell.value) or is_placeholder(cell, i):
                        changes[cell.coordinate] = value
            elif len(pids) > 1:
                reason, status = 'ambiguous', 'ambiguous'
            elif pids and not candidates:
                reason, status = 'draft_missing', 'unmatched'
            elif not ids and not pids:
                reason, status = 'no_order_id', 'unmatched'
            elif not candidates:
                reason, status = 'tgc_missing', 'unmatched'
            elif not compatible:
                reason, status = 'conflicting_fields', 'conflict'
            else:
                reason, status = 'ambiguous', 'ambiguous'
            counts[status] += 1
            reason_counts[reason] += 1
            if status != 'matched':
                detail = {'row': cells[order-1].row, 'order_ids': ids, 'reason_code': reason}
                amount = _parse_review_amount(cells[amount_columns[0] - 1]) if len(amount_columns) == 1 else None
                if amount is None:
                    unknown_amount_rows += 1
                else:
                    review_amount += amount
                    known_amount_rows += 1
                    detail['amount'] = str(amount)
                details.append(detail)
        title = ws.title
    finally:
        wb.close()
    result = {'updated_cells':len(changes), 'review_rows':len(details), 'sheet':title,
              'report':details, 'counts':counts, 'reason_counts':reason_counts,
              'review_amount': str(review_amount) if known_amount_rows else None,
              'review_amount_known_rows': known_amount_rows,
              'review_amount_unknown_rows': unknown_amount_rows}
    if evidence_path is not None:
        evidence_path = Path(evidence_path)
        evidence = {
            'version': 1, 'run_id': evidence_run_id, 'filename': path.name,
            'input_sha256': hashlib.sha256(original).hexdigest(),
            'output_sha256': _publication_digest(original, matcher, title, changes),
            'changes': changes, 'result': result,
        }
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = evidence_path.with_name(evidence_path.name + '.tmp-' + uuid.uuid4().hex)
        try:
            with temporary.open('x', encoding='utf-8') as stream:
                json.dump(evidence, stream, ensure_ascii=False, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, evidence_path)
        finally:
            temporary.unlink(missing_ok=True)
    if changes:
        matcher._publish(original, path, title, changes, backup_dir)
    if evidence_path is not None and hashlib.sha256(path.read_bytes()).hexdigest() != evidence['output_sha256']:
        raise LookupError('回填发布结果与凭证不符')
    return result


def fetch_pages(session, order_ids, headers, page_size=10, max_pages=100):
    """Bound URL length and pagination; never expose transport errors or URLs."""
    if any(not re.fullmatch(r'[0-9]{1,64}', oid) for oid in order_ids):
        raise LookupError('主订单号必须为精确的十进制数字')
    request_headers = {k:v for k,v in headers.items() if k.lower() in {
        'cookie','user-agent','accept','x-xsrf-token','x-requested-with'}}
    request_headers['Referer'] = REFERER
    payloads = []
    end_timestamp = time.time_ns() // 1_000_000
    for start in range(0, len(order_ids)):
        chunk = order_ids[start:start+1]
        seen = set()
        for page_no in range(1, max_pages+1):
            params = request_params(chunk, page_no, page_size, end_timestamp=end_timestamp)
            request = Request(API_URL+'?'+urlencode(params), method='GET')
            for key, value in request_headers.items():
                request.add_unredirected_header(key.capitalize(), value)
            try:
                with session.open(request, timeout=30) as response:
                    if response.status != 200 or response.geturl() != request.full_url:
                        raise LookupError('订单接口返回异常状态或重定向')
                    payload = json.loads(response.read(4_000_001))
            except LookupError:
                raise
            except Exception:
                raise LookupError('淘工厂订单查询失败；账单已保留，可原批次续跑') from None
            rows = _rows(payload)
            if len(chunk) == 1:
                payload = dict(payload)
                payload['_tgcQueriedTradeIds'] = list(chunk)
            payloads.append(payload)
            signature = json.dumps(rows, sort_keys=True, ensure_ascii=False)
            if signature in seen:
                raise LookupError('订单接口返回重复分页，停止回填')
            seen.add(signature)
            if 'pagination' in payload:
                pagination = payload['pagination']
                if (not isinstance(pagination, dict) or
                        any(type(pagination.get(key)) is not int for key in ('pageNo', 'pageSize', 'total')) or
                        pagination['pageNo'] != page_no or pagination['pageSize'] <= 0 or pagination['total'] < 0):
                    raise LookupError('订单接口分页信息无效')
                size, total = pagination['pageSize'], pagination['total']
                if len(rows) != min(size, max(0, total - (page_no - 1) * size)):
                    raise LookupError('订单接口分页行数与总数不一致')
                if page_no * size >= total:
                    break
            elif len(rows) < page_size:
                break
        else:
            raise LookupError('订单分页超过安全上限')
    return payloads
