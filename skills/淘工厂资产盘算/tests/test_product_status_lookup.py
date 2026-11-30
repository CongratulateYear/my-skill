import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fine_product_lookup as lookup


class ProductStatusLookupTests(unittest.TestCase):
    def test_queries_each_counted_status_scene(self):
        calls=[]
        pid='660571570285784550'
        scenes=[('onlineStatusCount','ON_LINE'),('offlineStatusCount','DOWNSHELF'),
                ('auditingStatusCount','PRODUCT_AUDITING'),('rejectStatusCount','REJECT'),
                ('draftStatusCount','DRAFT'),('invalidStatusCount','REMOVE')]
        counts={key:1 for key,_ in scenes}
        class Reply:
            status=200
            def __init__(self,url,payload):self.url,self.payload=url,payload
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def geturl(self):return self.url
            def read(self,limit):return json.dumps(self.payload).encode()
        class Session:
            def open(self,request,timeout):
                body=json.loads(request.data);calls.append((request.full_url,body))
                if request.full_url==lookup.GLOBAL_COUNT_URL:payload={'success':True,'data':counts}
                else:
                    row={'productId':pid,'productTitle':'商品标题','channelItemList':[{'itemId':1234567890123}]}
                    payload={'success':True,'data':{'dataList':[row],
                        'paginator':{'page':1,'itemsPerPage':10,'items':1}}}
                return Reply(request.full_url,payload)
        products=lookup.fetch_draft_products(Session(),[pid],{})
        self.assertEqual(calls[0],(lookup.GLOBAL_COUNT_URL,{'globalQueryParam':{'searchContent':pid}}))
        self.assertEqual([body['scene'] for _,body in calls[1:]],[scene for _,scene in scenes])
        self.assertEqual(products,{pid:{('1234567890123','商品标题')}})

    def test_queries_only_returned_rows_despite_stale_status_counts(self):
        pid='660571570285784550'
        counts={'onlineStatusCount':0,'offlineStatusCount':2,'auditingStatusCount':0,
                'rejectStatusCount':0,'draftStatusCount':0,'invalidStatusCount':0}
        class Reply:
            status=200
            def __init__(self,url,payload):self.url,self.payload=url,payload
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def geturl(self):return self.url
            def read(self,limit):return json.dumps(self.payload).encode()
        class Session:
            def open(self,request,timeout):
                body=json.loads(request.data)
                if request.full_url==lookup.GLOBAL_COUNT_URL:payload={'success':True,'data':counts}
                else:
                    row={'productId':pid,'productTitle':'标题','channelItemList':[{'itemId':1234567890123}]}
                    payload={'success':True,'data':{'dataList':[row],
                        'paginator':{'page':1,'itemsPerPage':10,'items':1}}}
                return Reply(request.full_url,payload)
        self.assertEqual(lookup.fetch_draft_products(Session(),[pid],{}),
                         {pid:{('1234567890123','标题')}})

    def test_pagination_integrity_still_fails_closed(self):
        pid='660571570285784550'
        counts={'onlineStatusCount':0,'offlineStatusCount':1,'auditingStatusCount':0,
                'rejectStatusCount':0,'draftStatusCount':0,'invalidStatusCount':0}
        class Reply:
            status=200
            def __init__(self,url,payload):self.url,self.payload=url,payload
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def geturl(self):return self.url
            def read(self,limit):return json.dumps(self.payload).encode()
        class Session:
            def open(self,request,timeout):
                body=json.loads(request.data)
                payload=({'success':True,'data':counts} if request.full_url==lookup.GLOBAL_COUNT_URL
                    else {'success':True,'data':{'dataList':[],
                        'paginator':{'page':1,'itemsPerPage':10,'items':1}}})
                return Reply(request.full_url,payload)
        with self.assertRaisesRegex(lookup.LookupError,'商品接口分页不一致'):
            lookup.fetch_draft_products(Session(),[pid],{})

    def test_skips_zero_status(self):
        pid='660571570285784550'
        counts={'onlineStatusCount':0,'offlineStatusCount':2,'auditingStatusCount':0,
                'rejectStatusCount':0,'draftStatusCount':0,'invalidStatusCount':0}
        calls=[]
        class Reply:
            status=200
            def __init__(self,url,payload):self.url,self.payload=url,payload
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def geturl(self):return self.url
            def read(self,limit):return json.dumps(self.payload).encode()
        class Session:
            def open(self,request,timeout):
                body=json.loads(request.data);calls.append((request.full_url,body))
                if request.full_url==lookup.GLOBAL_COUNT_URL:payload={'success':True,'data':counts}
                else:
                    payload={'success':True,'data':{'dataList':[{'productId':pid,
                        'productTitle':'标题','channelItemList':[{'itemId':1234567890123}]}],
                        'paginator':{'page':1,'itemsPerPage':10,'items':1}}}
                return Reply(request.full_url,payload)
        self.assertEqual(lookup.fetch_draft_products(Session(),[pid],{}),
                         {pid:{('1234567890123','标题')}})
        self.assertEqual([url for url,_ in calls],[lookup.GLOBAL_COUNT_URL,lookup.DRAFT_URL])
        self.assertEqual(calls[1][1]['scene'],'DOWNSHELF')

    def test_enrich_workbook_aggregates_review_amount_known_and_unknown_rows(self):
        import tempfile
        from openpyxl import Workbook
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '淘工厂聚水潭' / 'scripts'))
        import jst_match as matcher
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fine = root / '处罚数据.xlsx'
            wb = Workbook(); ws = wb.active; ws.title = '处罚数据'
            ws.append(['主订单编号', '商品id', '商品标题', '处罚金额（元）'])
            ws.append(['123', None, None, 99])
            ws.append([None, None, None, 0])
            ws.append([None, None, None, '8.50'])
            ws.append(['456', None, None, '=1+2'])
            wb.save(fine); wb.close()
            result = lookup.enrich_workbook(fine, {'123': {('789', '已匹配')}}, matcher, root / 'backup')
            self.assertEqual(result['review_rows'], 3)
            self.assertEqual(result['review_amount'], '8.50')
            self.assertEqual(result['review_amount_known_rows'], 2)
            self.assertEqual(result['review_amount_unknown_rows'], 1)
            self.assertEqual([r.get('amount') for r in result['report']], ['0', '8.50', None])
