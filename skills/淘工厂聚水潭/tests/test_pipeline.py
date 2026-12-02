import io,sys,tempfile,unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import jushuitan as j
from openpyxl import Workbook
class PipelineTests(unittest.TestCase):
    def test_dry_no_session_no_writes(self):
        with tempfile.TemporaryDirectory() as root:
            dest=Path(root)/'absent'
            with patch.object(j,'build_session',side_effect=AssertionError('network')),redirect_stdout(io.StringIO()):
                self.assertEqual(j.main(['--order-ids','3316359723289024286,5127637320970018707','--shop-name','测试','--output-dir',str(dest),'--dry-run']),0)
            self.assertFalse(dest.exists())
    def test_trigger_requires_fine(self):
        with self.assertRaises(SystemExit):j.main(['--order-ids','1','--shop-name','测试','--trigger','fine-export'])
    def test_plain_export_no_match(self):
        with tempfile.TemporaryDirectory() as root,patch.object(j,'build_session',return_value={'session':None,'headers':{}}),patch.object(j,'run_export',return_value={}),patch.object(j,'match_fines',side_effect=AssertionError('unexpected')),redirect_stdout(io.StringIO()):
            self.assertEqual(j.main(['--order-ids','1','--shop-name','测试','--output-dir',root]),0)
    def test_fine_explicit_calls_match(self):
        with tempfile.TemporaryDirectory() as root:
            fine=Path(root)/'fine.xlsx';wb=Workbook();wb.active.append(['主订单编号']);wb.active.append(['3316359723289024286']);wb.save(fine)
            with patch.object(j,'build_session',return_value={'session':None,'headers':{}}),patch.object(j,'run_export',return_value={'output':'new.xlsx'}),patch.object(j,'unpack_export',return_value=['new.xlsx']),patch.object(j,'publish_orders',return_value=[Path('new.xlsx')]),patch.object(j,'match_fines',return_value={'counts':{}}) as m,redirect_stdout(io.StringIO()):
                self.assertEqual(j.main(['--fine-file',str(fine),'--shop-name','测试','--trigger','fine-export']),0)
                self.assertEqual(m.call_args.args[3],'fine-export')
    def test_resume_and_partial_options(self):
        with tempfile.TemporaryDirectory() as root,patch.object(j,'build_session',return_value={'session':None,'headers':{}}),patch.object(j,'run_export',return_value={'complete':False,'missing_ids':['2']}) as e,redirect_stdout(io.StringIO()):
            self.assertEqual(j.main(['--order-ids','1,2','--shop-name','测试','--output-dir',root,'--resume']),0)
            self.assertTrue(e.call_args.kwargs['resume']);self.assertTrue(e.call_args.kwargs['allow_missing'])
    def test_fine_download_separate_and_backup_passed(self):
        with tempfile.TemporaryDirectory() as root:
            fine=Path(root)/'处罚数据.xlsx';w=Workbook();w.active.append(['主订单号']);w.active.append(['123']);w.save(fine)
            with patch.object(j,'build_session',return_value={'session':None,'headers':{}}),patch.object(j,'run_export',return_value={'output':'new.xlsx'}) as e,patch.object(j,'unpack_export',return_value=['new.xlsx']),patch.object(j,'publish_orders',return_value=[Path('new.xlsx')]),patch.object(j,'match_fines',return_value={}) as m,redirect_stdout(io.StringIO()):
                self.assertEqual(j.main(['--fine-file',str(fine),'--shop-name','测试','--trigger','fine-export','--backup-dir',str(Path(root).parent/'backups')]),0)
                self.assertEqual(e.call_args.args[3].parent,j.runtime_for(fine.parent/'聚水潭订单'/'测试_聚水潭订单'));self.assertIn('backup_dir',m.call_args.kwargs)
    def test_zip_shards_publish_only_excel_and_resume(self):
        import zipfile
        with tempfile.TemporaryDirectory() as root:
            root=Path(root);internal=root/'internal';internal.mkdir();dest=root/'business'/'店铺_聚水潭订单'
            books=[]
            for index in range(2):
                path=internal/('part'+str(index)+'.xlsx');w=Workbook();w.active.append(['原始线上订单号']);w.active.append([str(index+1)]);w.save(path);books.append(path)
            bundle=internal/'orders.zip'
            with zipfile.ZipFile(bundle,'w') as z:
                for path in books:z.write(path,path.name)
            outputs=j.publish_orders(j.unpack_export(bundle),dest)
            self.assertEqual([p.name for p in outputs],['店铺_聚水潭订单.xlsx','店铺_聚水潭订单_2.xlsx'])
            self.assertTrue(all(p.suffix=='.xlsx' for p in dest.parent.iterdir()))
            self.assertEqual(j.publish_orders(books,dest,True),outputs)
            outputs[1].write_bytes(b'external edit')
            with self.assertRaises(ValueError):j.publish_orders(books,dest,True)

    def test_dotted_shop_shards_preserve_names_contents_and_resume(self):
        for shop in ('acme.shop', 'acme.shop.cn'):
            with self.subTest(shop=shop), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                sources = []
                for index in range(3):
                    source = root / ('part' + str(index) + '.xlsx')
                    source.write_bytes(('shard ' + str(index)).encode())
                    sources.append(source)
                target = root / 'business' / (shop + '_聚水潭订单')
                outputs = j.publish_orders(sources, target)
                expected = [target.parent / (target.name + suffix + '.xlsx')
                            for suffix in ('', '_2', '_3')]
                self.assertEqual(outputs, expected)
                self.assertEqual(len(set(outputs)), 3)
                self.assertEqual([path.read_bytes() for path in outputs],
                                 [path.read_bytes() for path in sources])
                self.assertEqual(j.publish_orders(sources, target, resume=True), outputs)
                with self.assertRaises(ValueError):
                    j.publish_orders(sources, target)
                outputs[2].write_bytes(b'external edit')
                with self.assertRaises(ValueError):
                    j.publish_orders(sources, target, resume=True)
                self.assertEqual(outputs[2].read_bytes(), b'external edit')

    def test_dotted_shop_existing_outputs_block_before_session(self):
        for extension in ('.xlsx', '.zip'):
            with self.subTest(extension=extension), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                existing = root / ('acme.shop_聚水潭订单' + extension)
                existing.write_bytes(b'existing export')
                with patch.object(j, 'build_session', side_effect=AssertionError('no session')), \
                     patch.object(j, 'runtime_for', side_effect=AssertionError('no runtime')), \
                     patch.object(j, 'run_export', side_effect=AssertionError('no export')), \
                     redirect_stdout(io.StringIO()):
                    code = j.main(['--order-ids', '123', '--shop-name', 'acme.shop',
                                   '--output-dir', str(root)])
                self.assertEqual(code, 2)
                self.assertEqual(existing.read_bytes(), b'existing export')

    def test_dotted_shop_cli_matches_and_receipts_all_published_shards(self):
        import hashlib
        import json
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            fine = root / 'input' / 'fine.xlsx'
            fine.parent.mkdir()
            wb = Workbook()
            wb.active.append(['主订单编号'])
            wb.active.append(['123'])
            wb.save(fine)
            wb.close()
            sources = [root / 'part1.xlsx', root / 'part2.xlsx']
            for index, source in enumerate(sources):
                source.write_bytes(('shard ' + str(index)).encode())
            business = root / 'business'
            result = root / 'result.json'
            target = business / 'acme.shop_聚水潭订单'
            expected = [business / 'acme.shop_聚水潭订单.xlsx',
                        business / 'acme.shop_聚水潭订单_2.xlsx']
            args = ['--fine-file', str(fine), '--shop-name', 'acme.shop',
                    '--trigger', 'fine-export', '--output-dir', str(business),
                    '--result-file', str(result)]
            for resume in (False, True):
                with patch.object(j, 'runtime_for', return_value=root / 'internal') as runtime, \
                     patch.object(j, 'can_resume_offline', return_value=True), \
                     patch.object(j, 'build_session', return_value={'session': None, 'headers': {}}), \
                     patch.object(j, 'run_export', return_value={'output': 'synthetic.zip'}), \
                     patch.object(j, 'unpack_export', return_value=sources), \
                     patch.object(j, 'match_fines', return_value={'counts': {}}) as match, \
                     redirect_stdout(io.StringIO()):
                    self.assertEqual(j.main(args + (['--resume'] if resume else [])), 0)
                self.assertTrue(all(call.args == (target.resolve(),) for call in runtime.call_args_list))
                self.assertEqual(match.call_args.args[1], expected)
                report = json.loads(result.read_text(encoding='utf-8'))
                self.assertEqual(report['output'], str(expected[0]))
                self.assertEqual(report['outputs'], [str(path) for path in expected])
                self.assertEqual(report['receipt']['outputs_sha256'],
                                 {str(path): hashlib.sha256(source.read_bytes()).hexdigest()
                                  for path, source in zip(expected, sources)})

if __name__=='__main__':unittest.main()
