#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 31 轮：图片文档处理（去水印 + 扫描件工具）回归。

真实造图验证像素行为，离屏真实构造页面点完整链路；不依赖网络、不写用户
目录。裸解释器缺 numpy / Pillow / PySide6 时精确跳过，不假报红。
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


def _src(name):
    return (ROOT / name).read_text(encoding='utf-8')


try:
    import numpy as np
    from PIL import Image, ImageDraw
    import image_processing as ip
    HAS_IMG = True
except Exception:
    HAS_IMG = False

try:
    if HAS_IMG:
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from PySide6.QtTest import QTest
        from PySide6.QtCore import Qt, QPointF
        HAS_QT = True
    else:
        HAS_QT = False
except Exception:
    HAS_QT = False


def _samples(directory):
    """白纸 + 浅灰水印 + 黑字 + 红章；渐变照片 + 白色水印文字。"""
    doc = Image.new('RGB', (400, 260), 'white')
    d = ImageDraw.Draw(doc)
    d.text((60, 110), 'DRAFT COPY', fill=(214, 214, 214))
    d.text((30, 30), 'Important body text', fill=(25, 25, 25))
    d.text((30, 55), 'Second line', fill=(30, 30, 30))
    d.ellipse((300, 180, 380, 250), outline=(205, 40, 40), width=4)
    d.text((310, 205), 'SEAL', fill=(205, 40, 40))
    p1 = os.path.join(directory, 'doc.png')
    doc.save(p1)

    bg = np.zeros((200, 320, 3), np.uint8)
    for y in range(200):
        bg[y, :, :] = (60 + y // 3, 90 + y // 4, 140 + y // 6)
    photo = Image.fromarray(bg, 'RGB')
    ImageDraw.Draw(photo).text((50, 80), 'WATERMARK', fill=(250, 250, 250))
    p2 = os.path.join(directory, 'photo.png')
    photo.save(p2)
    return doc, photo, bg, p1, p2


@unittest.skipUnless(HAS_IMG, '需要 numpy + Pillow；裸解释器不假报红')
class ImageAlgorithmTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='tt_img31_')
        self.addCleanup(self.tmp.cleanup)
        self.doc, self.photo, self.bg, self.p1, self.p2 = _samples(self.tmp.name)

    def test_light_watermark_removed_but_body_preserved(self):
        a = np.asarray(self.doc, dtype=np.float32)
        out = np.asarray(ip.remove_light_watermark(self.doc), dtype=np.float32)
        lum = a @ np.array([.299, .587, .114], np.float32)
        wm = (lum > 190) & (lum < 240)         # 浅灰水印文字
        body = (slice(25, 80), slice(25, 260))
        self.assertGreater(wm.sum(), 100)
        self.assertGreater(out[wm].mean(), a[wm].mean() + 25)
        self.assertLess(np.abs(a[body] - out[body]).mean(), 3,
                        '黑色正文不能被当成水印洗掉')

    def test_red_stamp_removed(self):
        def redness(arr):
            return (arr[..., 0] - np.maximum(arr[..., 1], arr[..., 2]))[
                175:255, 295:385].mean()
        before = redness(np.asarray(self.doc, dtype=np.float32))
        after = redness(np.asarray(ip.remove_light_watermark(self.doc),
                                   dtype=np.float32))
        self.assertGreater(before, 5)
        self.assertLess(after, 1)

    def test_inpaint_only_touches_selected_box(self):
        box = (40, 70, 220, 110)
        orig = np.asarray(self.photo, dtype=np.float32)
        out = np.asarray(ip.inpaint_region(self.photo, box), dtype=np.float32)
        outside = np.ones(orig.shape[:2], bool)
        outside[70:110, 40:220] = False
        self.assertLess(np.abs(orig - out)[outside].mean(), 0.01,
                        '框选之外的像素一个都不许动')
        inside = out[70:110, 40:220]
        self.assertLess((inside.min(axis=2) > 240).mean(), 0.02)
        self.assertLess(
            np.abs(inside - self.bg[70:110, 40:220].astype(np.float32)).mean(), 12,
            '填充结果要接近原本的渐变背景')

    def test_inpaint_invalid_box_is_noop(self):
        out = ip.apply_operation(self.photo, 'inpaint_region', box=(1, 1, 2, 2))
        self.assertEqual(out.size, self.photo.size)
        np.testing.assert_array_equal(np.asarray(out), np.asarray(self.photo))

    def test_clamp_and_scale_box(self):
        self.assertEqual(ip.clamp_box((-10, -10, 999, 999), (100, 80)),
                         (0, 0, 100, 80))
        self.assertIsNone(ip.clamp_box((1, 1, 2, 2), (100, 80)))
        self.assertEqual(ip.scale_box((10, 20, 50, 60), (100, 100), (200, 300)),
                         (20, 60, 100, 180))
        self.assertIsNone(ip.scale_box(None, (1, 1), (2, 2)))

    def test_enhance_grayscale_autocrop_rotate(self):
        gray = np.asarray(self.doc.convert('L'))
        enhanced = np.asarray(ip.enhance_document(self.doc).convert('L'))
        self.assertGreater(enhanced.std(), gray.std())
        bw = np.asarray(ip.to_grayscale(self.doc, binary=True))
        self.assertEqual(set(np.unique(bw[:, :, 0])).issubset({0, 255}), True)
        cropped = ip.autocrop_borders(self.doc)
        self.assertLess(cropped.width, self.doc.width)
        self.assertLess(cropped.height, self.doc.height)
        rot = ip.rotate_image(self.doc, 90)
        self.assertEqual((rot.width, rot.height),
                         (self.doc.height, self.doc.width))
        # 满屏照片不该被 autocrop 当成白边裁掉
        self.assertEqual(ip.autocrop_borders(self.photo).size, self.photo.size)

    def test_dispatch_errors_and_param_visibility(self):
        for key, meta in ip.OPERATIONS.items():
            self.assertIn('label', meta)
            self.assertIn('hint', meta)
        self.assertEqual(ip.apply_operation(self.doc, 'convert').size,
                         self.doc.size)
        with self.assertRaises(ValueError):
            ip.apply_operation(self.doc, 'no_such_op')
        with self.assertRaises(ValueError):
            ip.apply_operation(self.doc, 'inpaint_region')
        self.assertGreater(len(ip.OPERATIONS), 5, '去水印之外要有实用工具')

    def test_export_never_overwrites_source(self):
        name = ip.output_name(self.p1)
        self.assertNotEqual(name, os.path.basename(self.p1))
        self.assertTrue(name.endswith('_processed.png'))
        self.assertEqual(ip.output_name('/x/a.png', 'JPG'), 'a_processed.jpg')
        out = ip.save_image(self.doc, os.path.join(self.tmp.name, 'out.jpg'),
                            'JPG', 80)
        self.assertTrue(os.path.isfile(out))
        self.assertTrue(os.path.isfile(self.p1))
        with open(out, 'rb') as fh:
            self.assertEqual(fh.read(3), b'\xff\xd8\xff')
        pdf = ip.images_to_pdf([self.doc, self.photo],
                              os.path.join(self.tmp.name, 'merged.pdf'))
        with open(pdf, 'rb') as fh:
            self.assertTrue(fh.read(4).startswith(b'%PDF'))
        with self.assertRaises(ValueError):
            ip.images_to_pdf([], os.path.join(self.tmp.name, 'empty.pdf'))

    def test_core_has_no_runtime_only_deps_and_warms_pillow(self):
        src = _src('image_processing.py')
        for banned in ('import cv2', 'import scipy', 'import skimage',
                       'import reportlab'):
            self.assertNotIn(banned, src)
        self.assertIn('Image.preinit()', src)
        self.assertIn('Image.init()', src)
        self.assertGreaterEqual(getattr(Image, '_initialized', 0), 2,
                                '插件预热必须真的执行')


class WiringContractTests(unittest.TestCase):
    """零依赖源码契约：新页面必须进导航、进冻结包、进引导。"""

    def test_main_window_registers_image_page(self):
        src = _src('main_window.py')
        self.assertIn('from pages.image_page import ImagePage', src)
        self.assertIn('self.images = ImagePage(self)', src)
        self.assertIn('self.addSubInterface(self.images, FluentIcon.PHOTO,', src)

    def test_build_exe_collects_new_modules(self):
        src = _src('build_exe.py')
        self.assertIn('"pages.image_page"', src)
        self.assertIn('"image_processing"', src)

    def test_onboarding_mentions_new_page(self):
        self.assertIn('图片处理', _src('onboarding.py'))

    def test_page_never_writes_back_to_source(self):
        src = _src('pages/image_page.py')
        self.assertIn('ip.output_name', src)
        self.assertIn('ip.save_image', src)
        self.assertIn('_sig_loaded', src)
        self.assertIn('threading.Thread', src, '处理要走后台线程')
        self.assertIn('scale_box', src, '批量擦除要按图片尺寸映射选区')


@unittest.skipUnless(HAS_QT, '真实 PySide6 仅在 Python 3.11 可用')
class ImagePageQtTests(unittest.TestCase):
    """离屏真实构造与点击：预览、框选、批量、PDF、清空。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from pages.image_page import ImagePage
        page = ImagePage()
        page.show()
        self.addCleanup(page.close)
        return page

    @staticmethod
    def _wait(predicate, sec=20):
        # 离屏 qWait 每 20ms 抢一次 GIL，后台线程里 Pillow 读图会被放大
        # 几百倍；新版批量还多了局部背景估计，别用旧版 8 秒硬卡。
        end = time.time() + sec
        while time.time() < end:
            QTest.qWait(20)
            if predicate():
                return True
        return False

    def _ready_page(self):
        page = self._page()
        self.doc, self.photo, self.bg, self.p1, self.p2 = _samples(
            tempfile.mkdtemp(prefix='tt_img31_qt_'))
        page._load_files([self.p1, self.p2])
        self.assertTrue(self._wait(lambda: page._original is not None))
        return page

    def test_construct_syncs_options_and_buttons(self):
        page = self._page()
        # 分段导航后，默认落在「去除水印」组的智能文档去水印
        self.assertEqual(page._current_operation(), 'doc_watermark')
        self.assertFalse(page.angle_row.isVisible())
        self.assertFalse(page.format_row.isVisible())
        self.assertTrue(page.strength_row.isVisible())
        self.assertFalse(page.preview_btn.isEnabled())
        self.assertFalse(page.result_btn.isEnabled())
        page.group_buttons['tools'].click()
        page.op_combo.setCurrentIndex(page._op_keys.index('rotate'))
        self.assertTrue(page.angle_row.isVisible())
        self.assertFalse(page.format_row.isVisible())
        page.op_combo.setCurrentIndex(page._op_keys.index('convert'))
        self.assertTrue(page.format_row.isVisible())
        self.assertFalse(page.strength_row.isVisible())
        self.assertEqual(page._params()['target_format'], 'PNG')
        page.group_buttons['remove'].click()
        page.op_combo.setCurrentIndex(page._op_keys.index('inpaint_region'))
        self.assertTrue(page.box_label.isVisible())

    def test_preview_toggle_and_drag_selection(self):
        page = self._ready_page()
        with mock.patch('ui_feedback.show_info_bar'), \
                mock.patch('ui_feedback.show_error_bar'):
            page.preview_btn.click()
            self.assertTrue(self._wait(lambda: page._result is not None))
            self.assertTrue(page._show_result)
            self.assertIn('处理结果', page.preview_label.text())
            page.original_btn.click()
            self.assertFalse(page._show_result)
            page.result_btn.click()
            self.assertTrue(page._show_result)
            page.grab()   # 强制触发 paintEvent，抓 QImage 悬垂 / 绘制异常

            page.op_combo.setCurrentIndex(page._op_keys.index('inpaint_region'))
            r = page.preview._display_rect()
            a = QPointF(r.left() + 20, r.top() + 20)
            b = QPointF(r.left() + 120, r.top() + 60)

            def ev(pos):
                e = mock.MagicMock()
                e.position.return_value = pos
                e.button.return_value = Qt.MouseButton.LeftButton
                return e
            page.preview.mousePressEvent(ev(a))
            page.preview.mouseMoveEvent(ev(b))
            page.preview.mouseReleaseEvent(ev(b))
            page.grab()
            self.assertIsNotNone(page._box)
            self.assertIn('已框选', page.box_label.text())
            page.clear_sel_btn.click()
            self.assertIsNone(page._box)

    def test_full_export_flow_and_clear(self):
        page = self._ready_page()
        out_dir = page._out_dir
        with mock.patch('ui_feedback.show_info_bar'), \
                mock.patch('ui_feedback.show_error_bar'):
            page.pdf_btn.click()
            self.assertTrue(self._wait(lambda: page._busy is False))
            self.assertTrue(os.path.isfile(os.path.join(out_dir, '图片合并.pdf')))
            page.batch_btn.click()
            self.assertTrue(self._wait(lambda: page._busy is False))
            names = sorted(os.listdir(out_dir))
            self.assertIn('doc_processed.png', names)
            self.assertIn('photo_processed.png', names)
            # 原图必须还在，且没被覆盖
            self.assertTrue(os.path.isfile(self.p1))
            self.assertTrue(os.path.isfile(self.p2))
            save_to = os.path.join(out_dir, 'single.png')
            with mock.patch('pages.image_page.QFileDialog.getSaveFileName',
                            return_value=(save_to, '')):
                page.preview_btn.click()
                self.assertTrue(self._wait(lambda: page._result is not None))
                page.save_btn.click()
            self.assertTrue(os.path.isfile(save_to))
            page.clear_btn.click()
            self.assertEqual(page.file_list.count(), 0)
            self.assertIsNone(page._original)
            self.assertIsNone(page._result)


if __name__ == '__main__':
    unittest.main()
