#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 34 轮：文档转换组件缺失导致的死路报错与打包漏件回归。

真实复现：v1.5.8 安装包里没有 pdf2docx / reportlab，PDF→Word 报
「请先安装依赖: pip install pdf2docx」，而安装版用户没有 pip。
修复三处：
1. build_exe.py 打包前校验必需依赖，绝不静默打残包；
2. office_bridge.py 用 convert_libs.missing_component() 给冻结版可走通的文案；
3. 文档页加「安装转换组件」按钮，走程序内 pip worker 装到 user_libs 并自动重试。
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

try:
    import build_exe
    import office_bridge
    import convert_libs
    HAS_CORE = True
except Exception:
    HAS_CORE = False

try:
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    import qfluentwidgets  # noqa: F401  半装依赖解释器必须一起判
    from pages.doc_page import DocPage
    HAS_QT = True
except Exception:
    HAS_QT = False


def _make_pdf(path):
    from PIL import Image, ImageDraw
    im = Image.new('RGB', (600, 420), 'white')
    ImageDraw.Draw(im).text((60, 60), 'PDF to Word Sample', fill='black')
    im.save(path, 'PDF')


@unittest.skipUnless(HAS_CORE, '核心模块不可用')
class DocDepsCoreTests(unittest.TestCase):
    def test_hidden_imports_include_doc_conversion_packages(self):
        for name in ('pdf2docx', 'reportlab', 'docx2pdf', 'fontTools',
                     'auto_deps'):
            self.assertIn(name, build_exe.HIDDEN_IMPORTS)

    def test_build_deps_check_detects_missing_package(self):
        # 裸解释器（如 3.13）本来就缺依赖，只校验返回结构与检出能力
        for module, package in build_exe.check_build_deps():
            self.assertIn(module, build_exe.REQUIRED_MODULES)
            self.assertEqual(build_exe.REQUIRED_MODULES[module], package)
        with mock.patch('importlib.util.find_spec', return_value=None):
            missing = dict(build_exe.check_build_deps())
        self.assertEqual(missing['pdf2docx'], 'pdf2docx')
        self.assertEqual(missing['reportlab'], 'reportlab')
        self.assertIn('PyMuPDF', missing.values())

    def test_missing_doc_deps_reports_expected_packages(self):
        self.assertIsInstance(office_bridge.missing_doc_deps(), list)
        with mock.patch('importlib.util.find_spec', return_value=None):
            missing = office_bridge.missing_doc_deps()
        self.assertIn('pdf2docx', missing)
        self.assertTrue(any(p.startswith('reportlab') for p in missing))

    def test_frozen_pdf_to_docx_error_is_not_a_dead_end(self):
        with mock.patch.dict(sys.modules, {'pdf2docx': None}):
            with mock.patch.object(sys, 'frozen', True, create=True):
                with self.assertRaises(RuntimeError) as cm:
                    office_bridge.pdf_to_docx_bytes('unused.pdf')
                text = str(cm.exception)
            self.assertNotIn('pip install', text)
            self.assertIn('安装', text)
            self.assertIn('重试安装组件', text)
            with mock.patch.object(sys, 'frozen', False, create=True):
                with self.assertRaises(RuntimeError) as cm:
                    office_bridge.pdf_to_docx_bytes('unused.pdf')
                self.assertIn('pip install pdf2docx', str(cm.exception))

    def test_real_pdf_to_docx_and_txt_to_pdf(self):
        try:
            from pdf2docx import Converter  # noqa: F401
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest('构建环境未安装 pdf2docx / reportlab')
        from convert_libs import convert_bytes
        d = tempfile.mkdtemp(prefix='tt_doc34_')
        pdf = os.path.join(d, 'sample.pdf')
        _make_pdf(pdf)
        name, data = convert_bytes(pdf, 'docx')[0]
        self.assertTrue(name.endswith('_converted.docx'))
        self.assertEqual(data[:2], b'PK')
        txt = os.path.join(d, 'note.txt')
        Path(txt).write_text('中文测试 Hello\n第二行', encoding='utf-8')
        pdf_name, pdf_data = convert_bytes(txt, 'pdf')[0]
        self.assertTrue(pdf_name.endswith('_converted.pdf'))
        self.assertEqual(pdf_data[:4], b'%PDF')


@unittest.skipUnless(HAS_QT, 'PySide6 / qfluentwidgets 不可用')
class DocDepsPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.page = DocPage()
        self.page.resize(1120, 760)
        self.page.show()
        self.app.processEvents()

    def tearDown(self):
        self.page.close()
        self.app.processEvents()

    @staticmethod
    def _wait(predicate, sec=12):
        end = time.time() + sec
        while time.time() < end:
            time.sleep(0.01)
            QTest.qWait(20)
            if predicate():
                return True
        return False

    def test_retry_button_only_after_auto_install_failure(self):
        self.page._auto_failed_pkgs.clear()
        self.page._refresh_doc_deps_button()
        self.assertFalse(self.page.install_deps_btn.isVisible())
        self.page._auto_failed_pkgs.add('pdf2docx')
        self.page._refresh_doc_deps_button()
        self.assertTrue(self.page.install_deps_btn.isVisible())
        self.assertEqual(self.page.install_deps_btn.text(), '重试安装组件')
        self.page._auto_failed_pkgs.clear()
        self.page._refresh_doc_deps_button()
        self.assertFalse(self.page.install_deps_btn.isVisible())

    def test_click_install_runs_pip_worker_and_refreshes(self):
        self.page._auto_failed_pkgs.add('pdf2docx')
        self.page._refresh_doc_deps_button()
        self.assertTrue(self.page.install_deps_btn.isVisible())
        with mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(True, '安装成功')) as pip_mock, \
             mock.patch('app_paths.refresh_user_libs') as refresh_mock:
            self.page.install_deps_btn.click()
            self.assertTrue(self._wait(
                lambda: not self.page._installing_deps))
        pip_mock.assert_called_once()
        self.assertIn('pdf2docx', pip_mock.call_args.args[0])
        refresh_mock.assert_called()
        self.assertFalse(self.page.install_deps_btn.isVisible())

    def test_convert_error_auto_installs_and_retries_without_click(self):
        d = tempfile.mkdtemp(prefix='tt_page34_')
        pdf = os.path.join(d, 'sample.pdf')
        _make_pdf(pdf)
        self.page._load_file(pdf)
        self.assertTrue(self._wait(lambda: '提取完成' in self.page.status_label.text()))
        self.page.convert_combo.setCurrentIndex(
            self.page.convert_combo.findData('docx'))
        with mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(True, '安装成功')) as pip_mock, \
             mock.patch.object(self.page, '_do_convert') as retry:
            self.page._on_convert_error(
                convert_libs.missing_component('pdf2docx'))
            self.assertTrue(self._wait(lambda: retry.called))
            self.assertTrue(self._wait(
                lambda: not self.page._installing_deps))
        pip_mock.assert_called_once()
        self.assertIn('pdf2docx', pip_mock.call_args.args[0])
        retry.assert_called_once_with('docx')
        self.assertIsNone(self.page._pending_action)

    def test_install_failure_keeps_retry_button(self):
        self.page._auto_failed_pkgs.add('pdf2docx')
        self.page._refresh_doc_deps_button()
        with mock.patch('subprocess_util.pip_install_with_mirrors',
                        return_value=(False, '安装失败（三个源均失败）')):
            self.page.install_deps_btn.click()
            self.assertTrue(self._wait(
                lambda: not self.page._installing_deps))
        self.assertEqual(self.page.install_deps_btn.text(), '重试安装组件')
        self.assertTrue(self.page.install_deps_btn.isVisible())
        self.assertIn('安装失败', self.page.status_label.text())


if __name__ == '__main__':
    unittest.main()
