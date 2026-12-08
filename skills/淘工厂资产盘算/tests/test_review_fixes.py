"""Offline regressions for publication crashes, canonical inputs and output paths."""
import contextlib
import ctypes
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'淘工厂资产盘算/scripts'))
import company_run as c
import fine_product_lookup as lookup
import pansuan_pipeline as pipeline
import tgc_paths
import tgc_runtime
from delivery_enrichment import _append_review


class InjectedCrash(BaseException):
    pass


class RecoveryTests(unittest.TestCase):
    def test_crash_before_or_after_fine_replace_keeps_review_report(self):
        for crash_point in ('before_replace', 'after_replace'):
            with self.subTest(crash_point=crash_point), tempfile.TemporaryDirectory() as td:
                root=Path(td); folder=root/'source'; state=root/'state'; fine=folder/'处罚数据.xlsx'
                args=SimpleNamespace(company_name='测试',module='all',canonical_module='all',
                    order_pay_start='2026-09-01',order_pay_end='2026-09-30',write_off_start='2026-09-01',
                    write_off_end='2026-10-31',mode='export',resume=False,fine_product_source='taogongchang',
                    transport='auto',browser='auto',erp_transport='auto',erp_browser='auto',
                    erp_bridge_url=None,erp_expect_company=None)
                def run(command):
                    wb=Workbook();ws=wb.active;ws.title='处罚数据'
                    ws.append(['主订单号','商品id','商品标题','处罚金额','处罚内容'])
                    ws.append(['123',None,None,10,'常规处罚']);ws.append([None,None,None,20,'无订单处罚'])
                    wb.save(fine);wb.close()
                    proof=dict(run_id=command[command.index('--run-id')+1],company='测试',folder=str(folder.resolve()),
                        dates={key:getattr(args,key) for key in ('order_pay_start','order_pay_end','write_off_start','write_off_end')},
                        files={fine.name:c.digest(fine)},results={'punishment-data':{'status':'completed'}})
                    Path(command[command.index('--result-file')+1]).write_text(json.dumps(proof),encoding='utf-8')
                    return 0
                original_loader=c.load_module
                def loader(path,name):
                    if name=='fine_lookup_tgc_session':
                        return SimpleNamespace(build_session=lambda *a:{'headers':{},'session':None},check_session=lambda *a:True)
                    if name=='fine_product_lookup':return lookup
                    module=original_loader(path,name)
                    if name=='chain_match' and crash_point=='before_replace' and not args.resume:
                        module._publish=Mock(side_effect=InjectedCrash())
                    return module
                original_save=c.save
                def save(path,data):
                    if data.get('stage')=='tgc_lookup_done' and not args.resume:
                        raise InjectedCrash()
                    return original_save(path,data)
                def resolve(chinese,english,script):return ROOT/chinese/'scripts'/script
                with patch.object(tgc_runtime,'runtime_for',return_value=state), \
                     patch.object(c,'load_module',side_effect=loader),patch.object(c,'save',side_effect=save), \
                     patch.object(lookup,'fetch_pages',return_value=[{'data':[{'tradeId':'123','auctionId':'456','auctionTitle':'商品'}]}]) as fetch, \
                     contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(InjectedCrash):
                        c.execute(args,folder,['export'],None,run,None,None,resolve)
                    self.assertTrue((state/'fine-lookup-evidence.json').is_file())
                    args.resume=True
                    self.assertEqual(c.execute(args,folder,['export'],None,
                        lambda cmd:self.fail('must not re-export'),None,None,resolve),0)
                    self.assertEqual(fetch.call_count,1)
                    journal=json.loads((state/'.company-run.json').read_text())
                    self.assertEqual(journal['erp']['matching']['reason_counts']['no_order_id'],1)
                    summary=c.delivery_summary(journal,folder)
                    self.assertEqual(summary['review_focus']['review_rows'],1)
                    self.assertEqual(summary['review_focus']['amount'],'20')
                    wb=Workbook(); result=_append_review(wb,journal['erp'],fine)
                    self.assertEqual(result['rows'],1)
                    self.assertEqual(wb['待核查']['D2'].value,'no_order_id');wb.close()

    def test_missing_review_evidence_cannot_be_reported_as_zero(self):
        wb=Workbook()
        try:
            with self.assertRaisesRegex(ValueError,'evidence missing'):
                _append_review(wb,{'matching_status':'needs_review'},None)
        finally:wb.close()


class CanonicalInputTests(unittest.TestCase):
    def test_alias_and_tilde_date_reach_pipeline_as_canonical_inputs(self):
        with tempfile.TemporaryDirectory() as td:
            argv=['--company-name','测试','--module','所有流程','--batch-folder',td,
                '--order-pay-start','2026-09-01','--order-pay-end','2026-09-30',
                '--write-off-start','2026-10-01','--write-off-end','2026-10-31',
                '--settlement-date','2026-09-01~2026-10-31']
            def execute(args,folder,export_cmd,merge_cmd,*rest,**kw):
                self.assertEqual(args.module,'all')
                self.assertEqual(args.settlement_date,'2026-09-01_2026-10-31')
                self.assertIsNotNone(merge_cmd)
                self.assertEqual(merge_cmd[merge_cmd.index('--settlement-date')+1],args.settlement_date)
                self.assertEqual(export_cmd[export_cmd.index('--module')+1],'all')
                self.assertIs(kw['export_run'],pipeline.run_export)
                return 0
            with patch.object(pipeline,'startup_preflight'),patch.object(c,'execute',side_effect=execute), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pipeline.main(argv),0)

    def test_real_export_and_merge_boundaries_publish_normalized_path_and_resume(self):
        import shutil
        from openpyxl import load_workbook
        from test_delivery_audit import cache_values
        from delivery_audit import ACCOUNT, KEY_PRODUCT_AMOUNTS
        import delivery_enrichment as delivery
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve(); batch=root/'batch'; state=root/'runtime'
            argv=['--company-name','Demo Shop','--module','所有流程','--batch-folder',str(batch),
                '--order-pay-start','2026-09-01','--order-pay-end','2026-09-30',
                '--write-off-start','2026-10-01','--write-off-end','2026-10-31',
                '--settlement-date','2026-09-01~2026-10-31']
            original_run=pipeline.run; calls=[]
            def run(command):
                if Path(command[2]).name=='tmall_bill_download.py':
                    calls.append('download')
                    work=Path(command[command.index('--output-dir')+1]); source=work/'处罚数据.xlsx'
                    template=load_workbook(ROOT/'淘工厂合并/assets/盘算模板.xlsx',read_only=True)
                    headers=[cell.value for cell in template['处罚数据'][1]];template.close()
                    wb=Workbook();wb.active.title='处罚数据';wb.active.append(headers);wb.save(source);wb.close()
                    modules=__import__('taogongchang_export').MODULE_DISPLAY_NAMES
                    results={key:{'status':'zero','publishFiles':[]} for key in modules}
                    results['punishment-data']={'status':'completed','publishFiles':[str(source)]}
                    (work/'fixture.asset-inventory-state.json').write_text(json.dumps({
                        'completedModules':list(modules),'results':results}),encoding='utf-8')
                    return 0
                calls.append('merge')
                rc = original_run(command)
                return rc or (2 if calls.count('merge') == 1 else 0)
            def recalc(source,destination,**kwargs):
                calls.append('recalc')
                if calls.count('recalc') == 1:
                    raise ValueError('simulated engine failure')
                shutil.copyfile(source,destination)
                workbook = load_workbook(destination)
                sheet = workbook['公司汇总']
                total = next(row for row in sheet.iter_rows(min_row=2) if row[0].value == '总计')
                keys = KEY_PRODUCT_AMOUNTS | set(ACCOUNT)
                values = {(workbook.index(sheet) + 1, cell.coordinate): 0 for cell in total
                          if sheet.cell(1, cell.column).value in keys}
                if calls.count('recalc') == 2:
                    revenue = next(cell for cell in total if sheet.cell(1, cell.column).value == '收入')
                    values[workbook.index(sheet) + 1, revenue.coordinate] = 1
                workbook.close()
                cache_values(destination, values)
                return {'ok':True,'test_engine':True}
            output=batch/'Demo-Shop_2026-09-01_2026-10-31.xlsx'
            with patch.object(tgc_runtime,'runtime_for',return_value=state), \
                 patch.object(pipeline,'startup_preflight'),patch.object(pipeline,'run_gate',return_value=(0,{'ok':True})), \
                 patch.object(pipeline,'run',side_effect=run),patch.object(delivery,'recalculate',side_effect=recalc), \
                 contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                # company_run loads delivery under an alias; intercept that one dependency.
                original_loader=c.load_module
                def loader(path,name):
                    return delivery if name=='delivery_enrichment' else original_loader(path,name)
                with patch.object(c,'load_module',side_effect=loader):
                    self.assertEqual(pipeline.main(argv),2)
                    self.assertFalse(output.exists())
                    self.assertEqual(pipeline.main(argv+['--resume']),2)
                    self.assertFalse(output.exists())
                    self.assertEqual(pipeline.main(argv+['--resume']),2)
                    self.assertFalse(output.exists())
                    self.assertEqual(json.loads((state/'.company-run.json').read_text())['key_amounts']['mismatches'], ['收入'])
                    self.assertEqual(pipeline.main(argv+['--resume']),0)
                    self.assertEqual(pipeline.main(argv+['--resume']),0)
            self.assertTrue(output.is_file())
            self.assertTrue((batch/'Demo-Shop_2026-10-01_2026-10-31').is_dir())
            self.assertEqual(calls,['download','merge','merge','recalc','recalc','recalc'])
            journal=json.loads((state/'.company-run.json').read_text())
            self.assertEqual(journal['stage'],'complete')
            self.assertEqual(journal['main_sha256'],c.digest(output))
            self.assertEqual(journal['receipt']['company_verification'], 'session_only')
            self.assertEqual(journal['key_amounts'], {'ok': True, 'checked': 8, 'mismatches': []})


class DownloadsTests(unittest.TestCase):
    def test_non_windows_downloads_use_home(self):
        with patch.object(tgc_paths.sys,'platform','darwin'),patch.object(tgc_paths.Path,'home',return_value=Path('/synthetic')):
            self.assertEqual(tgc_paths.default_export_root(),Path('/synthetic/Downloads/淘工厂导出'))

    def test_windows_known_folder_follows_redirect_and_frees_memory(self):
        buffer=ctypes.create_unicode_buffer(r'D:\OneDrive\下载')
        def get_folder(folder,flags,token,result):
            self.assertEqual(flags,0)
            ctypes.cast(result,ctypes.POINTER(ctypes.c_wchar_p))[0]=ctypes.cast(buffer,ctypes.c_wchar_p)
            return 0
        api=SimpleNamespace(shell32=SimpleNamespace(SHGetKnownFolderPath=Mock(side_effect=get_folder)),
                            ole32=SimpleNamespace(CoTaskMemFree=Mock()))
        with patch.object(tgc_paths.ctypes,'windll',api,create=True),patch.object(tgc_paths.sys,'platform','win32'):
            self.assertEqual(tgc_paths.default_export_root(),Path(r'D:\OneDrive\下载')/'淘工厂导出')
        api.ole32.CoTaskMemFree.assert_called_once()

    def test_windows_api_failure_does_not_guess_another_directory(self):
        api=SimpleNamespace(shell32=SimpleNamespace(SHGetKnownFolderPath=Mock(return_value=-1)),
                            ole32=SimpleNamespace(CoTaskMemFree=Mock()))
        with patch.object(tgc_paths.ctypes,'windll',api,create=True),patch.object(tgc_paths.sys,'platform','win32'):
            with self.assertRaises(OSError):tgc_paths.default_export_root()

    def test_packaged_path_helpers_are_identical(self):
        paths=[ROOT/name/'scripts/tgc_paths.py' for name in ('淘工厂导出','淘工厂资产盘算','淘工厂合并')]
        self.assertEqual(len({path.read_bytes() for path in paths}),1)


if __name__=='__main__':unittest.main()
