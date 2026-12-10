import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import pan_suan_builder as builder

TEMPLATE = ROOT / 'assets' / '盘算模板.xlsx'


class RecalculationPublicationTests(unittest.TestCase):
    def write_source(self, directory):
        template = load_workbook(TEMPLATE, read_only=True)
        headers = [cell.value for cell in template['商品货款'][1]]
        template.close()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = '商品货款'
        sheet.append(headers)
        row = [None] * len(headers)
        for key, value in {'商品ID': '123456', '商品名称': '测试商品',
                           '单据方向': '销售', '账单金额': 10, '购买件数': 1}.items():
            row[headers.index(key)] = value
        sheet.append(row)
        source = directory / '商品贷款.xlsx'
        workbook.save(source)
        workbook.close()
        return source

    def test_historical_periods_publish_separately_and_conflicts_stop_before_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outputs = []
            for period in ('2026-01-01_2026-01-31', '2026-02-01_2026-02-28'):
                folder = root / ('测试_' + period)
                folder.mkdir()
                self.write_source(folder)
                cmd = [sys.executable, str(ROOT / 'scripts/merge_excel.py'),
                       '--company-name', '测试', '--export-folder', str(folder)]
                subprocess.run(cmd, check=True, capture_output=True)
                output = root / (folder.name + '.xlsx')
                outputs.append((output, output.read_bytes()))
            conflict = subprocess.run(cmd + ['--settlement-date', '2026-01-01_2026-01-31'], capture_output=True)
            self.assertEqual(conflict.returncode, 2)
            self.assertIn('账期冲突', conflict.stderr.decode())
            for path, original in outputs:
                self.assertEqual(path.read_bytes(), original)

    def test_failed_recalculation_preserves_existing_output(self):
        for failure in (RuntimeError('Kit unavailable'), RuntimeError('cache audit failed'), False):
            with self.subTest(failure=str(failure)), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                source = self.write_source(directory)
                output = directory / '结果.xlsx'
                original = b'previous published workbook'
                output.write_bytes(original)

                def recalculate(candidate, headers):
                    self.assertNotEqual(candidate, output)
                    self.assertEqual(output.read_bytes(), original)
                    self.assertTrue(candidate.is_file())
                    if isinstance(failure, Exception):
                        raise failure
                    return failure

                with patch.object(builder, 'recalculate_with_libreoffice', side_effect=recalculate):
                    with self.assertRaises(RuntimeError):
                        builder.merge(TEMPLATE, [source], output, recalculate=True)
                self.assertEqual(output.read_bytes(), original)
                self.assertEqual(set(directory.iterdir()), {source, output})

    def test_success_publishes_only_after_recalculation(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = self.write_source(directory)
            output = directory / '结果.xlsx'

            def recalculate(candidate, headers):
                self.assertFalse(output.exists())
                workbook = load_workbook(candidate)
                workbook['公司汇总']['B2'] = '已验收'
                workbook.save(candidate)
                workbook.close()
                return True

            with patch.object(builder, 'recalculate_with_libreoffice', side_effect=recalculate):
                result = builder.merge(TEMPLATE, [source], output, recalculate=True)
            self.assertTrue(result['formula_cache_recalculated'])
            workbook = load_workbook(output)
            self.assertEqual(workbook['公司汇总']['B2'].value, '已验收')
            workbook.close()
            self.assertEqual(set(directory.iterdir()), {source, output})

    def test_invalid_recalculated_structure_raises(self):
        for missing_sheet in (True, False):
            with self.subTest(missing_sheet=missing_sheet), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                executable = directory / 'node'
                cli = directory / 'cli.js'
                executable.touch()
                cli.touch()
                output = directory / 'candidate.xlsx'
                output.write_bytes(b'original')

                def run(command, **kwargs):
                    candidate = Path(command[command.index('--output') + 1])
                    workbook = Workbook()
                    workbook.active.title = '公司汇总'
                    if not missing_sheet:
                        workbook.create_sheet('所有商品效果数据导出')
                    workbook.save(candidate)
                    workbook.close()
                    return SimpleNamespace(returncode=0)

                with patch.dict(os.environ, {'DSH_OFFICE_NODE': str(executable), 'DSH_OFFICE_CLI': str(cli)}):
                    with patch.object(builder.subprocess, 'run', side_effect=run):
                        with self.assertRaisesRegex(RuntimeError, 'recalculation/validation failed'):
                            builder.recalculate_with_libreoffice(output, ['header'] * 30)
                self.assertEqual(output.read_bytes(), b'original')


if __name__ == '__main__':
    unittest.main()
