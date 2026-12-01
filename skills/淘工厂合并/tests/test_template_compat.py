import sys, unittest, tempfile
from pathlib import Path
from openpyxl import load_workbook
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from template_compat import rebuild_legacy_helpers
from recalc_cache import canonical_formula, transplant_caches

TEMPLATE=Path(__file__).resolve().parents[1]/'assets'/'盘算模板.xlsx'
class CompatibilityTests(unittest.TestCase):
 def test_empty_template_clears_arrays_and_legacy_error(self):
  w=load_workbook(TEMPLATE); rebuild_legacy_helpers(w)
  self.assertFalse(any(c.data_type=='e' or hasattr(c.value,'text') for s in w for row in s for c in row))
 def test_live_dependency_refused(self):
  w=load_workbook(TEMPLATE);w['使用说明']['A18']='=中间表!B2'
  with self.assertRaisesRegex(ValueError,'真实依赖'):rebuild_legacy_helpers(w)
 def test_id_is_text_and_penalty_uses_correct_columns(self):
  w=load_workbook(TEMPLATE);w['处罚数据']['H2']='=evil';w['处罚数据']['K2']=5
  rebuild_legacy_helpers(w)
  self.assertEqual(w['中间表']['AQ2'].data_type,'s')
  self.assertIn('$K$2',w['中间表']['AR2'].value);self.assertIn('$H$2',w['中间表']['AR2'].value)
 def test_only_optional_reference_normalization(self):
  self.assertEqual(canonical_formula("SUM('商品货款'!$E$2:$E$2)"),canonical_formula('SUM(商品货款!$E$2)'))
  self.assertNotEqual(canonical_formula('SUM(A1)'),canonical_formula('-SUM(A1)'))
 def test_string_literals_not_normalized(self):
  self.assertNotEqual(canonical_formula('IF(A1="\'商品货款\'!B1",1,0)'),canonical_formula('IF(A1="商品货款!B1",1,0)'))
 def test_business_amount_change_refused(self):
  from openpyxl import Workbook
  with tempfile.TemporaryDirectory() as d:
   d=Path(d); w=Workbook();w.active['A1']=100;w.active['B1']='=SUM(A1)';w.save(d/'source.xlsx')
   w.active['A1']=200;w.save(d/'lo.xlsx')
   with self.assertRaisesRegex(ValueError,'Calculation input changed'):
    transplant_caches(d/'source.xlsx',d/'lo.xlsx',d/'result.xlsx')
 @unittest.skipUnless(Path(r'D:\deepseek\治发-兼容候选.xlsx').is_file() and Path(r'D:\deepseek\治发-兼容重算.xlsx').is_file(), 'Optional external Windows cache fixtures are not installed')
 def test_real_cache_transplant(self):
  source=Path(r'D:\deepseek\治发-兼容候选.xlsx');calc=Path(r'D:\deepseek\治发-兼容重算.xlsx')
  with tempfile.TemporaryDirectory() as d:
   result=transplant_caches(source,calc,Path(d)/'test.xlsx')
   self.assertEqual(result['formula_caches'],2417)
   self.assertEqual(result['empty_string_caches'],11)

 def test_diagnostic_rewrites_legacy_55_50000_and_accumulate_bounds(self):
  w=load_workbook(TEMPLATE)
  # Simulate an older template/workbook with $55 in B24:B26 and previously narrowed $80/$120 bounds.
  w['数据检查']['B24']='=COUNTIF(公司汇总!$C$2:$C$55,"<>")'
  w['数据检查']['B25']='=SUMPRODUCT(--(公司汇总!$C$2:$C$55<>""),--(COUNTIF(公司汇总!$C$2:$C$55,公司汇总!$C$2:$C$55)>1))'
  w['数据检查']['B26']='=COUNTIFS(公司汇总!$C$2:$C$55,"<>",公司汇总!$D$2:$D$55,"")'
  w['数据检查']['D24']='=COUNTIF(\'公司汇总\'!$C$2:$C$80,"<>")'
  w['数据检查']['D4']='=MAX(0,COUNTA(\'商品货款\'!$G$2:$G$120))'
  w['公司汇总'].cell(120,3,'100001')
  w['商品货款'].cell(60005,7,'100001')
  rebuild_legacy_helpers(w)
  for cell_ref in ('B24','D24'):
   self.assertEqual(w['数据检查'][cell_ref].value,'=COUNTIF(\'公司汇总\'!$C$2:$C$120,"<>")')
  self.assertIn('$C$2:$C$120',w['数据检查']['B25'].value)
  self.assertIn('$D$2:$D$120',w['数据检查']['B26'].value)
  self.assertEqual(w['数据检查']['D4'].value,'=MAX(0,COUNTA(\'商品货款\'!$G$2:$G$60005))')

 def test_merge_supports_more_rows_boundary_and_accumulate(self):
  import pan_suan_builder as builder
  tpl=load_workbook(TEMPLATE)
  goods_headers=[c.value for c in tpl['商品货款'][1]]
  tpl.close()
  from openpyxl import Workbook
  def write_goods(path, count, start_id=100000):
   wb=Workbook(); ws=wb.active; ws.title='商品货款'; ws.append(goods_headers)
   idx_id=goods_headers.index('商品ID'); idx_name=goods_headers.index('商品名称')
   idx_dir=goods_headers.index('单据方向'); idx_amt=goods_headers.index('账单金额'); idx_qty=goods_headers.index('购买件数')
   for i in range(count):
    row=[None]*len(goods_headers)
    row[idx_id]=str(start_id+i); row[idx_name]=f'商品{i}'; row[idx_dir]='销售'; row[idx_amt]=10; row[idx_qty]=1
    ws.append(row)
   wb.save(path); wb.close()
  with tempfile.TemporaryDirectory() as d:
   d=Path(d)
   # Exact boundary: 54 products => last_product_row=55, total_row=56 (>55)
   f54=d/'商品货款_54.xlsx'; out54=d/'out54.xlsx'
   write_goods(f54, 54)
   res54=builder.merge(TEMPLATE, [f54], out54, shop_name='测试店铺')
   self.assertEqual(res54['product_count'], 54)
   wb54=load_workbook(out54, data_only=False)
   self.assertEqual(wb54['公司汇总']['A56'].value, '总计')
   self.assertEqual(wb54['公司汇总'].max_row, 56)
   self.assertEqual(wb54['公司汇总'].auto_filter.ref, 'A1:AD55')
   tbl54=wb54['公司汇总'].tables['CompanySummaryTable']
   self.assertEqual(tbl54.ref, 'A1:AD56')
   self.assertEqual(tbl54.totalsRowCount, 1)
   self.assertTrue(tbl54.totalsRowShown)
   self.assertEqual(tbl54.autoFilter.ref, 'A1:AD55')
   self.assertEqual(wb54['数据检查']['B24'].value, '=COUNTIF(\'公司汇总\'!$C$2:$C$56,"<>")')
   self.assertIsNone(wb54['数据检查']['D24'].value)
   wb54.close()
   # Expand further via --accumulate to 120 products
   f66=d/'商品货款_66.xlsx'; out120=d/'out120.xlsx'
   write_goods(f66, 66, start_id=200000)
   res120=builder.merge(out54, [f66], out120, shop_name='测试店铺', accumulate=True)
   self.assertEqual(res120['product_count'], 120)
   wb120=load_workbook(out120, data_only=False)
   s120=wb120['公司汇总']
   self.assertEqual(s120['A122'].value, '总计')
   self.assertEqual(s120.auto_filter.ref, 'A1:AD121')
   tbl120=s120.tables['CompanySummaryTable']
   self.assertEqual(tbl120.ref, 'A1:AD122')
   self.assertEqual(tbl120.totalsRowCount, 1)
   self.assertEqual(tbl120.autoFilter.ref, 'A1:AD121')
   cf_map={str(cf.sqref): [r.formula for r in cf.rules] for cf in s120.conditional_formatting}
   self.assertIn('C2:C122', cf_map)
   self.assertEqual(cf_map['C2:C122'], [['AND($C2<>"",COUNTIF($C$2:$C$122,$C2)>1)']])
   self.assertIn('AC2:AC122', cf_map)
   self.assertIn('AD2:AD122', cf_map)
   self.assertEqual(wb120['数据检查']['B24'].value, '=COUNTIF(\'公司汇总\'!$C$2:$C$122,"<>")')
   self.assertIsNone(wb120['数据检查']['D24'].value)
   self.assertEqual(wb120['数据检查']['D4'].value, '=MAX(0,COUNTA(\'商品货款\'!$G$2:$G$121))')
   self.assertIn('C2:C5000', [str(dv.sqref) for dv in s120.data_validations.dataValidation])
   wb120.close()

 def test_template_structure_and_small_summary_table_totals_row(self):
  import pan_suan_builder as builder
  from openpyxl import Workbook
  tpl=load_workbook(TEMPLATE, data_only=False)
  self.assertEqual(tpl['处罚数据'].auto_filter.ref, 'A1:K50000')
  self.assertEqual(tpl['数据检查']['B18'].value, 'H')
  self.assertEqual(tpl['数据检查']['C18'].value, 'K')
  for coord in ('D24', 'D25', 'D26'):
   self.assertIsNone(tpl['数据检查'][coord].value)
  for sheet in dict.fromkeys(builder.TARGET_ALIASES.values()):
   if sheet in tpl.sheetnames:
    self.assertTrue(str(tpl[sheet].auto_filter.ref or '').endswith('50000'), sheet)
  goods_headers=[c.value for c in tpl['商品货款'][1]]
  tpl.close()
  with tempfile.TemporaryDirectory() as d:
   d=Path(d)
   f=d/'商品货款_10.xlsx'; out=d/'out10.xlsx'
   wb=Workbook(); ws=wb.active; ws.title='商品货款'; ws.append(goods_headers)
   idx_id=goods_headers.index('商品ID'); idx_name=goods_headers.index('商品名称')
   idx_dir=goods_headers.index('单据方向'); idx_amt=goods_headers.index('账单金额'); idx_qty=goods_headers.index('购买件数')
   for i in range(10):
    row=[None]*len(goods_headers)
    row[idx_id]=str(400000+i); row[idx_name]=f'品{i}'; row[idx_dir]='销售'; row[idx_amt]=5; row[idx_qty]=1
    ws.append(row)
   wb.save(f); wb.close()
   builder.merge(TEMPLATE, [f], out, shop_name='小店')
   wb_out=load_workbook(out, data_only=False)
   s=wb_out['公司汇总']
   self.assertEqual(s['A12'].value, '总计')
   self.assertEqual(s.auto_filter.ref, 'A1:AD11')
   tbl=s.tables['CompanySummaryTable']
   self.assertEqual(tbl.ref, 'A1:AD12')
   self.assertEqual(tbl.totalsRowCount, 1)
   self.assertTrue(tbl.totalsRowShown)
   self.assertEqual(tbl.autoFilter.ref, 'A1:AD11')
   self.assertEqual(wb_out['商品货款'].auto_filter.ref, 'A1:T50000')
   wb_out.close()

 def test_merge_supports_over_5000_summary_rows_and_row_limit_guard(self):
  import pan_suan_builder as builder
  from unittest.mock import patch
  tpl=load_workbook(TEMPLATE)
  goods_headers=[c.value for c in tpl['商品货款'][1]]
  tpl.close()
  from openpyxl import Workbook
  with tempfile.TemporaryDirectory() as d:
   d=Path(d)
   f=d/'商品货款_5100.xlsx'; out=d/'out5100.xlsx'
   wb=Workbook(write_only=True); ws=wb.create_sheet('商品货款'); ws.append(goods_headers)
   idx_id=goods_headers.index('商品ID'); idx_name=goods_headers.index('商品名称')
   idx_dir=goods_headers.index('单据方向'); idx_amt=goods_headers.index('账单金额'); idx_qty=goods_headers.index('购买件数')
   for i in range(5100):
    row=[None]*len(goods_headers)
    row[idx_id]=str(300000+i); row[idx_name]=f'品{i}'; row[idx_dir]='销售'; row[idx_amt]=1; row[idx_qty]=1
    ws.append(row)
   wb.save(f); wb.close()
   res=builder.merge(TEMPLATE, [f], out, shop_name='大店')
   self.assertEqual(res['product_count'], 5100)
   wb_out=load_workbook(out, data_only=False)
   s=wb_out['公司汇总']
   self.assertEqual(s['A5102'].value, '总计')
   self.assertEqual(s.tables['CompanySummaryTable'].ref, 'A1:AD5102')
   self.assertEqual(wb_out['数据检查']['B24'].value, '=COUNTIF(\'公司汇总\'!$C$2:$C$5102,"<>")')
   dv_sqrefs=[str(dv.sqref) for dv in s.data_validations.dataValidation]
   self.assertIn('C2:C5102', dv_sqrefs)
   wb_out.close()
   with patch.object(builder, 'EXCEL_MAX_ROW', 100):
    with self.assertRaisesRegex(ValueError, '超过 Excel 最大行数限制'):
     builder.merge(TEMPLATE, [f], d/'fail.xlsx', shop_name='大店')
if __name__=='__main__':unittest.main()
