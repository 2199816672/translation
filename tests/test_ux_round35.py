#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 35 轮：缺失组件自动安装保底（无需用户点安装按钮）。

真实背景：v1.5.8 安装包漏打 pdf2docx / reportlab，用户点 PDF→Word 才报
「请先安装依赖: pip install pdf2docx」。本轮把「发现缺件 → 后台自动安装 →
刷新模块缓存 → 自动重试原操作」做成运行期保底，自动失败才留手动重试按钮。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auto_deps

try:
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    import qfluentwidgets  # noqa: F401  半装依赖解释器必须一起判
    from theme import apply_theme
    from pages.doc_page import DocPage
    HAS_QT = True
except Exception:
    HAS_QT = False


def _make_pdf(path):
    from PIL import Image, ImageDraw
    im = Image.new('RGB', (500, 360), 'white')
    ImageDraw.Draw(im).text((60, 60), 'Auto Install Sample', fill='black')
    im.save(path, 'PDF')


class AutoDepsCoreTests(unittest.TestCase):
    def test_packages_from_error_matches_only_installable_components(self):
        self.assertEqual(auto_deps.packages_from_error(
            '缺少「pdf2docx」组件。程序将自动在线安装并重试'), ['pdf2docx'])
        self.assertEqual(auto_deps.packages_from_error(
            "缺少「reportlab」组件：可执行 pip install reportlab"),
            ['reportlab>=4.0,<5'])
        self.assertEqual(auto_deps.packages_from_error(
            'Word 转 PDF 需要本机安装 Microsoft Word 或 LibreOffice'), [])
        self.assertEqual(auto_deps.packages_from_error(
            '未找到可用的中文字体（msyh.ttc / simhei.ttf）'), [])
        self.assertEqual(auto_deps.packages_from_error(''), [])

    def test_missing_packages_deduplicates_and_checks_import_names(self):
        with mock.patch('app_paths.refresh_user_libs'), \
             mock.patch('importlib.util.find_spec', return_value=None):
            self.assertEqual(
                auto_deps.missing_packages(['pdf2docx', 'pdf2docx',
                                            'reportlab>=4.0,<5']),
                ['pdf2docx', 'reportlab>=4.0,<5'])
        with mock.patch('app_paths.refresh_user_libs'), \
             mock.patch('importlib.util.find_spec', return_value=object()):
            self.assertEqual(
                auto_deps.missing_packages(['pdf2docx', 'PyMuPDF']), [])

    def test_packages_for_conversion_and_export_by_path(self):
        with mock.patch('app_paths.refresh_user_libs'), \
             mock.patch('importlib.util.find_spec', return_value=None):
            self.assertEqual(
                auto_deps.packages_for_conversion('a.pdf', 'docx'),
                ['pdf2docx'])
            self.assertEqual(
                auto_deps.packages_for_conversion('a.txt', 'pdf'),
                ['reportlab>=4.0,<5'])
            self.assertEqual(
                auto_deps.packages_for_conversion('a.txt', 'docx'),
                ['python-docx'])
            self.assertEqual(
                auto_deps.packages_for_conversion('a.csv', 'xlsx'),
                ['openpyxl'])
            self.assertEqual(auto_deps.packages_for_export('pdf'),
                             ['reportlab>=4.0,<5'])
            self.assertEqual(auto_deps.packages_for_export('docx'),
                             ['python-docx'])
            self.assertEqual(auto_deps.packages_for_export('txt'), [])
            # 字幕互转不需要任何第三方包
            self.assertEqual(
                auto_deps.packages_for_conversion('a.srt', 'vtt'), [])

    def test_install_packages_refreshes_user_libs_on_success(self):
        with mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(True, 'ok')) as pip_mock, \
             mock.patch('app_paths.refresh_user_libs') as refresh:
            self.assertEqual(
                auto_deps.install_packages(['pdf2docx'], label='文档转换组件'),
                (True, 'ok'))
        pip_mock.assert_called_once()
        self.assertIn('pdf2docx', pip_mock.call_args.args[0])
        self.assertEqual(pip_mock.call_args.kwargs['label'], '文档转换组件')
        refresh.assert_called_once()
        with mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(False, 'failed')), \
             mock.patch('app_paths.refresh_user_libs') as refresh:
            self.assertEqual(auto_deps.install_packages(['pdf2docx']),
                             (False, 'failed'))
        refresh.assert_not_called()

    def test_auto_installer_runs_once_per_package_until_manual_retry(self):
        calls = []
        gate = []

        def runner(packages):
            calls.append(tuple(packages))
            ok = bool(gate)
            return ok, 'ok' if ok else '离线'

        installer = auto_deps.AutoInstaller(runner=runner)
        done = []
        self.assertTrue(installer.auto_install(['pdf2docx'],
                                               lambda *a: done.append(a)))
        self.assertTrue(self._wait(lambda: len(calls) == 1))
        self.assertEqual(done[0][0], False)
        # 同一包自动失败后不再反复起 pip
        self.assertFalse(installer.auto_install(['pdf2docx'], lambda *a: None))
        self.assertEqual(len(calls), 1)
        # 手动重试放行
        gate.append(1)
        self.assertTrue(installer.manual_install(['pdf2docx'],
                                                 lambda *a: done.append(a)))
        self.assertTrue(self._wait(lambda: len(done) == 2))
        self.assertEqual(done[1][0], True)
        self.assertEqual(len(calls), 2)

    @staticmethod
    def _wait(predicate, sec=10):
        end = time.time() + sec
        while time.time() < end:
            time.sleep(0.01)
            if predicate():
                return True
        return False


@unittest.skipUnless(HAS_QT, 'PySide6 / qfluentwidgets 不可用')
class AutoDepsPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app)

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='tt_page35_')
        self.pdf = os.path.join(self.d, 'sample.pdf')
        _make_pdf(self.pdf)
        self.page = DocPage()
        self.page.resize(1120, 760)
        self.page.show()
        self.app.processEvents()
        self.page._load_file(self.pdf)
        self.assertTrue(self._wait(
            lambda: '提取完成' in self.page.status_label.text()))
        self.page.convert_combo.setCurrentIndex(
            self.page.convert_combo.findData('docx'))

    def tearDown(self):
        self.page.close()
        self.app.processEvents()

    @staticmethod
    def _wait(predicate, sec=15):
        end = time.time() + sec
        while time.time() < end:
            time.sleep(0.01)
            QTest.qWait(20)
            if predicate():
                return True
        return False

    def test_missing_conversion_component_auto_installs_and_retries(self):
        """模拟 v1.5.8 漏打 pdf2docx：点一次转换即自动补齐并继续，无需点按钮。"""
        with mock.patch('auto_deps.packages_for_conversion',
                        return_value=['pdf2docx']), \
             mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(True, '安装成功')) as pip_mock, \
             mock.patch.object(self.page, '_do_convert') as retry:
            self.page.convert_btn.click()
            self.assertTrue(self._wait(lambda: retry.called))
            self.assertTrue(self._wait(
                lambda: not self.page._installing_deps))
        pip_mock.assert_called_once()
        self.assertIn('pdf2docx', pip_mock.call_args.args[0])
        retry.assert_called_once_with('docx')
        self.assertFalse(self.page.install_deps_btn.isVisible())
        self.assertIsNone(self.page._pending_action)

    def test_auto_install_failure_shows_manual_retry_and_resumes(self):
        with mock.patch('auto_deps.packages_for_conversion',
                        return_value=['pdf2docx']), \
             mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(False, '网络不可用')):
            self.page.convert_btn.click()
            self.assertTrue(self._wait(
                lambda: not self.page._installing_deps))
        self.assertTrue(self.page.install_deps_btn.isVisible())
        self.assertEqual(self.page.install_deps_btn.text(), '重试安装组件')
        self.assertIn('自动安装失败', self.page.status_label.text())
        # 不自动反复尝试
        with mock.patch('subprocess_util.pip_install_with_mirrors') as pip_mock:
            self.page.convert_btn.click()
            self.app.processEvents()
            pip_mock.assert_not_called()
        with mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(True, '安装成功')) as pip_mock, \
             mock.patch.object(self.page, '_do_convert') as retry:
            self.page.install_deps_btn.click()
            self.assertTrue(self._wait(lambda: retry.called))
        pip_mock.assert_called_once()
        retry.assert_called_once_with('docx')
        self.assertFalse(self.page.install_deps_btn.isVisible())

    def test_export_auto_installs_reportlab_and_retries(self):
        txt = os.path.join(self.d, 'note.txt')
        Path(txt).write_text('中文测试', encoding='utf-8')
        self.page._load_file(txt)
        self.assertTrue(self._wait(
            lambda: '提取完成' in self.page.status_label.text()))
        self.page.set_translated_text('Translated')
        real_check = auto_deps.packages_for_export
        checks = {'n': 0}

        def fake_check(target):
            checks['n'] += 1
            return (['reportlab>=4.0,<5'] if checks['n'] == 1
                    else real_check(target))

        with mock.patch('auto_deps.packages_for_export',
                        side_effect=fake_check), \
             mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(True, '安装成功')) as pip_mock:
            self.page._do_export('pdf')
            self.assertTrue(self._wait(
                lambda: '已导出' in self.page.status_label.text()))
        pip_mock.assert_called_once()
        self.assertTrue(any('reportlab' in p
                            for p in pip_mock.call_args.args[0]))
        self.assertGreaterEqual(checks['n'], 2)
        self.assertTrue(os.path.isfile(os.path.join(self.d, 'note_译文.pdf')))

    def test_word_or_libreoffice_error_does_not_trigger_auto_install(self):
        with mock.patch('subprocess_util.pip_install_with_mirrors') as pip_mock:
            self.page._on_convert_error(
                'Word 转 PDF 需要本机安装 Microsoft Word 或 LibreOffice，'
                '检测到两者均不可用')
            self.app.processEvents()
            pip_mock.assert_not_called()
        self.assertIn('转换失败', self.page.status_label.text())
        self.assertFalse(self.page.install_deps_btn.isVisible())


if __name__ == '__main__':
    unittest.main()
