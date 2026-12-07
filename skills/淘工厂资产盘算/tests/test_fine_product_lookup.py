import io
import json
import unittest
import sys
import tempfile
from pathlib import Path
from openpyxl import Workbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fine_product_lookup as lookup


class FineLookupTests(unittest.TestCase):
    def test_enrichment_receipt_recovers_publication_and_review_rows(self):
        import hashlib
        import importlib.util
        spec = importlib.util.spec_from_file_location("lookup_test_matcher", Path(__file__).resolve().parents[2]/"淘工厂聚水潭/scripts/jst_match.py")
        matcher = importlib.util.module_from_spec(spec); spec.loader.exec_module(matcher)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); path = root/'处罚数据.xlsx'
            wb = Workbook(); ws = wb.active; ws.title = '处罚数据'
            ws.append(['主订单号','商品id','商品标题','处罚金额'])
            ws.append(['123',None,None,10]); ws.append([None,None,None,20])
            wb.save(path); wb.close()
            original_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            result = lookup.enrich_workbook(path, {'123': {('456','商品甲')}}, matcher,
                root/'backups', evidence_path=root/'evidence.json', evidence_run_id='run-1')
            self.assertEqual(result['review_rows'], 1)
            self.assertNotEqual(hashlib.sha256(path.read_bytes()).hexdigest(), original_sha)
            resumed = lookup.resume_enrichment(path, root/'evidence.json', 'run-1', original_sha,
                matcher, root/'backups')
            self.assertEqual(resumed, result)
            self.assertEqual(resumed['report'][0]['reason_code'], 'no_order_id')
            self.assertIsNone(lookup.resume_enrichment(path, root/'missing.json', 'run-1',
                original_sha, matcher, root/'backups'))

    def test_enrichment_receipt_rejects_unproven_edited_workbook(self):
        import hashlib
        import importlib.util
        spec = importlib.util.spec_from_file_location("lookup_test_matcher", Path(__file__).resolve().parents[2]/"淘工厂聚水潭/scripts/jst_match.py")
        matcher = importlib.util.module_from_spec(spec); spec.loader.exec_module(matcher)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'处罚数据.xlsx'
            self._make_fine_workbook(path, None, None)
            original_sha=hashlib.sha256(path.read_bytes()).hexdigest()
            lookup.enrich_workbook(path, {}, matcher, root/'backups', evidence_path=root/'evidence.json', evidence_run_id='run-2')
            path.write_bytes(b'external modification')
            with self.assertRaisesRegex(lookup.LookupError, '不符'):
                lookup.resume_enrichment(path, root/'evidence.json', 'run-2', original_sha,
                    matcher, root/'backups')

    def test_history_requests_use_current_timestamp_for_all_pages(self):
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit

        calls = []

        class Reply:
            status = 200
            def __init__(self, url, rows, page):
                self.url, self.rows, self.page = url, rows, page
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def geturl(self): return self.url
            def read(self, limit):
                return json.dumps({'data': self.rows, 'pagination': {
                    'pageNo': self.page, 'pageSize': 1, 'total': 2}}).encode()

        class Session:
            def open(self, request, timeout):
                parts = urlsplit(request.full_url)
                params = parse_qs(parts.query)
                calls.append((parts.path, params, request.method))
                page = int(params['pageNo'][0])
                return Reply(request.full_url, [{'tradeId': params['tradeId'][0],
                    'auctionId': str(page), 'auctionTitle': '商品'}], page)

        with patch.object(lookup.time, 'time_ns', return_value=1788164304935000000):
            lookup.fetch_pages(Session(), ['123', '456'], {}, page_size=1)
        self.assertEqual(len(calls), 4)
        for path, params, method in calls:
            self.assertEqual(path, '/ds/api/v2/orderManagement/getTradeOrderHistory')
            self.assertEqual(method, 'GET')
            self.assertEqual(params['sourceTradeGmtCreateEnd'], ['1788164304935'])
            self.assertEqual(params['status'], ['ALL'])
        self.assertEqual([params['tradeId'][0] for _, params, _ in calls],
                         ['123', '123', '456', '456'])

    @staticmethod
    def _make_fine_workbook(path, product_id, title):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = '处罚数据'
        ws.append(['主订单编号', '商品id', '商品标题', '处罚内容', '处罚金额'])
        ws.append(['5127712489075126733', product_id, title, '赔付追缴退货运费', 7.9])
        wb.save(path)
        wb.close()

    def test_order_number_placeholder_in_product_id_is_repaired(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '处罚数据.xlsx'
            self._make_fine_workbook(path, '5127712489075126733', None)
            pair = ('1067536968763', '仰卧起坐辅助器家用固定脚瘦肚子拉力绳卷腹拉力器腹肌锻炼健身')
            matcher = type('Matcher', (), {})()
            matcher.FINE_ID, matcher.PRODUCT, matcher.TITLE = [('主订单编号',)], [('商品id',)], [('商品标题',)]
            @staticmethod
            def empty(value): return value is None or value == ''
            @staticmethod
            def ids(cell): return {str(cell.value)} if cell.value is not None else set()
            @staticmethod
            def select(wb, groups, preferred=None):
                ws = wb['处罚数据']; header = 1
                return ws, header, [1, 2, 3]
            @staticmethod
            def publish(original_bytes, target, sheet, changes, backup_dir):
                from openpyxl import load_workbook
                wb = load_workbook(io.BytesIO(original_bytes))
                ws = wb[sheet]
                for coordinate, value in changes.items(): ws[coordinate] = value
                wb.save(target); wb.close()
            matcher._empty, matcher._ids, matcher._select, matcher._publish = empty, ids, select, publish
            result = lookup.enrich_workbook(path, {'5127712489075126733': {pair}}, matcher, Path(tmp))
            self.assertEqual(result['updated_cells'], 2)
            from openpyxl import load_workbook
            wb = load_workbook(path, data_only=True)
            self.assertEqual(wb['处罚数据']['B2'].value, pair[0])
            self.assertEqual(wb['处罚数据']['C2'].value, pair[1])
            wb.close()

    def test_conflicting_non_placeholder_product_id_is_not_overwritten(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '处罚数据.xlsx'
            self._make_fine_workbook(path, '999999999', None)
            matcher = type('Matcher', (), {})()
            matcher.FINE_ID, matcher.PRODUCT, matcher.TITLE = [('主订单编号',)], [('商品id',)], [('商品标题',)]
            matcher._empty = staticmethod(lambda value: value is None or value == '')
            matcher._ids = staticmethod(lambda cell: {str(cell.value)} if cell.value is not None else set())
            matcher._select = staticmethod(lambda wb, groups, preferred=None: (wb['处罚数据'], 1, [1, 2, 3]))
            def publish(original, target, sheet, changes, backup_dir):
                from openpyxl import load_workbook
                wb = load_workbook(io.BytesIO(original)); ws = wb[sheet]
                for coordinate, value in changes.items(): ws[coordinate] = value
                wb.save(target); wb.close()
            matcher._publish = publish
            pair = ('1067536968763', '商品标题')
            result = lookup.enrich_workbook(path, {'5127712489075126733': {pair}}, matcher, Path(tmp))
            self.assertEqual(result['updated_cells'], 0)
            self.assertEqual(result['reason_counts']['conflicting_fields'], 1)

    def test_product_lookup_queries_each_counted_status_scene(self):
        calls = []
        pid = '660571570285784550'
        scenes = [
            ('onlineStatusCount', 'ON_LINE'),
            ('offlineStatusCount', 'DOWNSHELF'),
            ('auditingStatusCount', 'PRODUCT_AUDITING'),
            ('rejectStatusCount', 'REJECT'),
            ('draftStatusCount', 'DRAFT'),
            ('invalidStatusCount', 'REMOVE'),
        ]
        counts = {key: 1 for key, _ in scenes}
        count_payload = {'success': True, 'data': counts}

        class Reply:
            status = 200
            def __init__(self, url, payload):
                self.url, self.payload = url, payload
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def geturl(self): return self.url
            def read(self, limit): return json.dumps(self.payload).encode()

        class Session:
            def open(self, request, timeout):
                body = json.loads(request.data)
                calls.append((request.full_url, body))
                if request.full_url == lookup.GLOBAL_COUNT_URL:
                    return Reply(request.full_url, count_payload)
                scene = body['scene']
                row = {'productId': pid, 'productTitle': '商品标题',
                       'channelItemList': [{'itemId': 1234567890123}]}
                return Reply(request.full_url, {'success': True, 'data': {
                    'dataList': [row], 'paginator': {'page': 1, 'itemsPerPage': 10, 'items': 1}}})

        result = lookup.fetch_draft_products(Session(), [pid], {})
        self.assertEqual(calls[0], (lookup.GLOBAL_COUNT_URL,
                                    {'globalQueryParam': {'searchContent': pid}}))
        self.assertEqual([body['scene'] for url, body in calls[1:]], [scene for _, scene in scenes])
        self.assertEqual(result, {pid: {('1234567890123', '商品标题')}})

    def test_product_lookup_skips_zero_statuses_and_fails_closed_on_count_mismatch(self):
        pid = '660571570285784550'
        counts = {'onlineStatusCount': 0, 'offlineStatusCount': 2, 'auditingStatusCount': 0,
                  'rejectStatusCount': 0, 'draftStatusCount': 0, 'invalidStatusCount': 0}
        calls = []
        class Reply:
            status = 200
            def __init__(self, url, payload): self.url, self.payload = url, payload
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def geturl(self): return self.url
            def read(self, limit): return json.dumps(self.payload).encode()
        class Session:
            def open(self, request, timeout):
                body=json.loads(request.data); calls.append((request.full_url,body))
                if request.full_url == lookup.GLOBAL_COUNT_URL:
                    payload={'success':True,'data':counts}
                else:
                    payload={'success':True,'data':{'dataList':[{'productId':pid,
                        'productTitle':'标题','channelItemList':[{'itemId':1234567890123}]}],
                        'paginator':{'page':1,'itemsPerPage':10,'items':2}}}
                return Reply(request.full_url,payload)
        with self.assertRaisesRegex(lookup.LookupError,'商品接口分页不一致'):
            lookup.fetch_draft_products(Session(),[pid],{})
        self.assertEqual([url for url,_ in calls], [lookup.GLOBAL_COUNT_URL,lookup.DRAFT_URL])
        self.assertEqual(calls[1][1]['scene'],'DOWNSHELF')
