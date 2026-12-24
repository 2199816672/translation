#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 32 轮：去水印效果升级、文档/照片水印、添加水印与现代工作台回归。

真实造图做像素断言 + 离屏真实构造点击；不依赖网络、不写用户目录。
裸解释器缺 numpy / Pillow / PySide6 时精确跳过，不假报红。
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
    from PIL import Image, ImageDraw, ImageFont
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


def _font(size):
    for path in ('C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simhei.ttf',
                 'C:/Windows/Fonts/arial.ttf'):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _tiled_text(size, text, fill, step, font_sz, angle):
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    tile = Image.new('RGBA', (len(text) * font_sz // 2 + 60, font_sz * 2),
                     (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((20, 10), text, font=_font(font_sz), fill=fill)
    tile = tile.rotate(angle, expand=True)
    for y in range(-tile.height, size[1] + tile.height, step[1]):
        for x in range(-tile.width, size[0] + tile.width, step[0]):
            layer.alpha_composite(tile, (x, y))
    return layer


def _document():
    """白纸 + 黑正文 + 斜向大字 + 平铺浅蓝小字 + 红章，并给出干净底图。"""
    clean = Image.new('RGB', (600, 420), (252, 252, 250))
    d = ImageDraw.Draw(clean)
    for i in range(9):
        d.text((40, 30 + i * 40),
               'Important document body line %d with normal black text' % i,
               fill=(22, 22, 24))
    marked = Image.alpha_composite(
        clean.convert('RGBA'),
        _tiled_text((600, 420), 'CONFIDENTIAL', (170, 170, 175, 150),
                    (300, 200), 54, 30)).convert('RGB')
    marked = Image.alpha_composite(
        marked.convert('RGBA'),
        _tiled_text((600, 420), 'DRAFT 2026', (200, 215, 235, 110),
                    (170, 120), 22, -20)).convert('RGB')
    d = ImageDraw.Draw(marked)
    d.ellipse((450, 300, 560, 405), outline=(200, 45, 45), width=6)
    d.text((470, 340), 'SEAL', fill=(200, 45, 45))
    return clean, marked


def _photo():
    bg = np.zeros((300, 480, 3), np.uint8)
    for y in range(300):
        bg[y, :, :] = (60 + y // 4, 90 + y // 5, 140 + y // 7)
    photo = Image.fromarray(bg, 'RGB')
    layer = Image.new('RGBA', photo.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((60, 120), 'SAMPLE', font=_font(52),
                               fill=(255, 255, 255, 210))
    return bg, Image.alpha_composite(photo.convert('RGBA'), layer).convert('RGB')


@unittest.skipUnless(HAS_IMG, '需要 numpy + Pillow；裸解释器不假报红')
class SmartWatermarkAlgorithmTests(unittest.TestCase):

    def setUp(self):
        self.clean, self.marked = _document()
        self.base = np.asarray(self.clean, dtype=np.float32)
        self.src = np.asarray(self.marked, dtype=np.float32)
        self.wm = ((np.abs(self.src - self.base).max(axis=2) > 6)
                   & (np.abs(self.src - self.base).max(axis=2) < 90))
        self.body = self.base.min(axis=2) < 80

    def test_document_watermark_removed_with_zero_body_damage(self):
        out = np.asarray(ip.remove_document_watermark(self.marked),
                         dtype=np.float32)
        self.assertGreater(int(self.wm.sum()), 5000)
        self.assertLess(np.abs(out - self.base)[self.wm].mean(), 8,
                        '斜向大字 / 平铺浅字要被清掉')
        self.assertLess(np.abs(self.src - out)[self.body].mean(), 0.6,
                        '黑色正文一个像素都不该被洗掉')
        self.assertLess(np.abs(out - self.base).mean(), 1.5)

    def test_local_background_does_not_whiten_yellowed_paper(self):
        paper = np.zeros((200, 300, 3), np.float32)
        for y in range(200):
            paper[y, :, :] = (248 - y // 20, 244 - y // 18, 226 - y // 16)
        img = ip._image(paper)
        lum = np.array([.299, .587, .114], np.float32)
        old = np.asarray(ip.remove_light_watermark(img), dtype=np.float32)
        new = np.asarray(ip.remove_document_watermark(img), dtype=np.float32)
        self.assertGreater(float(((old - paper) @ lum).mean()), 3,
                           '旧版确实会把发黄渐变纸整体洗白')
        self.assertLess(abs(float(((new - paper) @ lum).mean())), 1.5)

    def test_colored_watermark_and_blue_stamp(self):
        blue = self.clean.copy()
        ImageDraw.Draw(blue).text((300, 200), 'APPROVED', font=_font(40),
                                 fill=(80, 110, 210))
        b = np.asarray(blue, dtype=np.float32)
        out = np.asarray(ip.remove_document_watermark(blue), dtype=np.float32)
        roi = (slice(195, 245), slice(295, 520))
        self.assertGreater(np.abs(b[roi] - self.base[roi]).mean(), 15)
        self.assertLess(np.abs(out[roi] - self.base[roi]).mean(), 3,
                        '蓝色文字水印也要能识别并修复')

    def test_region_only_never_touches_outside_box(self):
        box = (300, 280, 580, 410)
        out = np.asarray(ip.remove_document_watermark(self.marked, box=box),
                         dtype=np.float32)
        outside = np.ones(out.shape[:2], bool)
        outside[280:410, 300:580] = False
        np.testing.assert_array_equal(out[outside], self.src[outside])
        self.assertGreater(np.abs(self.src - out)[280:410, 300:580].mean(), 0.5)

    def test_dispatch_includes_new_operations(self):
        self.assertEqual(ip.apply_operation(
            self.marked, 'doc_watermark').size, self.marked.size)
        out = ip.apply_operation(self.clean, 'add_watermark',
                                 watermark={'text': '机密'})
        self.assertEqual(out.size, self.clean.size)
        with self.assertRaises(ValueError):
            ip.apply_operation(self.clean, 'add_watermark',
                               watermark={'text': ''})
        # 未知参数键不能把核心函数打崩
        ip.apply_operation(self.clean, 'add_watermark',
                           watermark={'text': 'X', 'bogus_key': 1})


@unittest.skipUnless(HAS_IMG, '需要 numpy + Pillow')
class AddWatermarkTests(unittest.TestCase):

    def setUp(self):
        self.clean, _ = _document()
        self.base = np.asarray(self.clean, dtype=np.float32)

    def _changed(self, img):
        return np.abs(np.asarray(img, dtype=np.float32) - self.base).max(axis=2) > 5

    def test_auto_color_makes_watermark_visible_on_white_paper(self):
        tiled = ip.add_text_watermark(self.clean, '内部资料 禁止外传',
                                       font_size=52, opacity=.35, tile=True)
        ch = self._changed(tiled)
        self.assertGreater(ch.mean(), 0.03,
                           '自动对比色必须让白纸上的中文水印真的看得见')
        self.assertGreater(ch[:100, :100].mean(), 0.001)
        self.assertGreater(ch[-100:, -100:].mean(), 0.001,
                           '平铺要覆盖到对角')
        self.assertEqual(self.clean.size, tiled.size)
        self.assertLess(np.abs(np.asarray(self.clean, dtype=np.float32)
                              - self.base).max(), 0.01, '原图对象不许被改')

    def test_position_and_opacity(self):
        single = ip.add_text_watermark(self.clean, '机密 CONFIDENTIAL',
                                       font_size=60, opacity=.4,
                                       tile=False, position='bottom-right')
        ys, xs = np.where(self._changed(single))
        self.assertGreater(xs.min(), 250)
        self.assertGreater(ys.min(), 180)
        weak = ip.add_text_watermark(self.clean, '机密', opacity=.08, tile=True)
        strong = ip.add_text_watermark(self.clean, '机密', opacity=.7, tile=True)
        d = lambda im: np.abs(np.asarray(im, dtype=np.float32) - self.base).mean()
        self.assertGreater(d(strong), d(weak) * 3)

    def test_angles_and_no_text(self):
        for angle in (0, -30, -45, 30, -90):
            self.assertEqual(ip.add_text_watermark(
                self.clean, 'TEST', angle=angle, tile=True).size,
                self.clean.size)
        with self.assertRaises(ValueError):
            ip.add_text_watermark(self.clean, '   ')

    def test_font_lookup_works(self):
        f = ip._text_font(42)
        self.assertGreater(f.getbbox('中文')[2], 20)


@unittest.skipUnless(HAS_IMG, '需要 numpy + Pillow')
class InpaintUpgradeTests(unittest.TestCase):

    def setUp(self):
        self.bg, self.photo = _photo()
        self.a = np.asarray(self.photo, dtype=np.float32)

    def test_accurate_box_rebuilds_gradient_almost_exactly(self):
        box = (40, 100, 270, 200)
        out = np.asarray(ip.inpaint_region(self.photo, box), dtype=np.float32)
        x0, y0, x1, y1 = box
        truth = self.bg[y0:y1, x0:x1].astype(np.float32)
        self.assertLess(np.abs(out[y0:y1, x0:x1] - truth).mean(), 1.0)
        outside = np.ones(self.a.shape[:2], bool)
        outside[y0:y1, x0:x1] = False
        np.testing.assert_array_equal(out[outside], self.a[outside])

    def test_slightly_small_box_leaves_no_white_streak(self):
        box = (45, 108, 250, 190)
        out = np.asarray(ip.inpaint_region(self.photo, box), dtype=np.float32)
        x0, y0, x1, y1 = box
        inside = out[y0:y1, x0:x1]
        self.assertLess((inside.min(axis=2) > 240).mean(), 0.02)
        self.assertLess(np.abs(inside - self.bg[y0:y1, x0:x1]).mean(), 6)


class GroupContractTests(unittest.TestCase):
    """零依赖契约：分组、主题、打包、核心依赖不回退。"""

    @unittest.skipUnless(HAS_IMG, '分组清单需要 import 核心模块')
    def test_three_groups_cover_all_operations(self):
        keys = [k for g, _ in ip.OPERATION_GROUPS for k in ip.operations_in_group(g)]
        self.assertEqual(sorted(keys), sorted(ip.OPERATIONS))
        self.assertEqual([g for g, _ in ip.OPERATION_GROUPS],
                         ['remove', 'add', 'tools'])
        for key, meta in ip.OPERATIONS.items():
            self.assertIn(meta['group'], [g for g, _ in ip.OPERATION_GROUPS])

    def test_theme_and_packaging(self):
        theme = _src('theme.py')
        self.assertIn('#imagePage', theme)
        self.assertIn('QFrame#subPanel', theme)
        self.assertIn('QSlider::groove:horizontal', theme)
        self.assertIn('"pages.image_page"', _src('build_exe.py'))

    def test_core_keeps_constraints(self):
        core = _src('image_processing.py')
        for banned in ('import cv2', 'import scipy', 'import skimage',
                       'import reportlab'):
            self.assertNotIn(banned, core)
        for needed in ('Image.preinit()', 'remove_document_watermark',
                       'add_text_watermark', '_harmonic_fill',
                       'OPERATION_GROUPS'):
            self.assertIn(needed, core)
        page = _src('pages/image_page.py')
        for needed in ('set_result_image', '_silent_key', '_schedule_preview',
                      'ip.scale_box', 'ip.output_name'):
            self.assertIn(needed, page)


@unittest.skipUnless(HAS_QT, '真实 PySide6 仅在 Python 3.11 可用')
class ModernWorkbenchQtTests(unittest.TestCase):
    """离屏真实构造与点击：分段、自动预览、批量、滑动对比。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        from theme import apply_theme
        apply_theme(cls.app)

    def _page(self):
        from pages.image_page import ImagePage
        page = ImagePage()
        page.resize(1200, 780)
        page.show()
        self.addCleanup(page.close)
        return page

    @staticmethod
    def _wait(predicate, sec=12):
        end = time.time() + sec
        while time.time() < end:
            QTest.qWait(20)
            if predicate():
                return True
        return False

    def _ready(self):
        page = self._page()
        self.tmp = tempfile.mkdtemp(prefix='tt_img32_qt_')
        self.clean, marked = _document()
        p = os.path.join(self.tmp, 'doc.png')
        marked.save(p)
        page._load_files([p])
        self.assertTrue(self._wait(lambda: page._original is not None))
        return page

    def _files(self, page):
        d = page._out_dir or ''
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def test_group_switch_and_watermark_panel(self):
        page = self._page()
        self.assertEqual(page._current_operation(), 'doc_watermark')
        self.assertFalse(page.wm_panel.isVisible())
        page.group_buttons['add'].click()
        self.assertEqual(page._current_operation(), 'add_watermark')
        self.assertTrue(page.wm_panel.isVisible())
        self.assertFalse(page.strength_row.isVisible())
        params = page._params()['watermark']
        self.assertEqual(params['text'], '仅供内部使用')
        self.assertEqual(params['tile'], True)
        self.assertIsNone(params['color'])
        page.group_buttons['tools'].click()
        self.assertIn('enhance', page._op_keys)
        self.assertFalse(page.wm_panel.isVisible())

    def test_live_preview_does_not_block_batch_export(self):
        page = self._ready()
        with mock.patch('ui_feedback.show_info_bar'), \
                mock.patch('ui_feedback.show_error_bar'):
            page.group_buttons['add'].click()
            self.assertTrue(self._wait(lambda: page._result is not None))
            page.wm_text.setText('内部资料 禁止外传')
            page.wm_opacity.setValue(55)
            QTest.qWait(400)
            self.assertTrue(page.batch_btn.isEnabled(),
                            '自动预览不得禁用批量按钮导致点击丢失')
            self.assertFalse(page._busy)
            page.batch_btn.click()
            self.assertTrue(self._wait(
                lambda: 'doc_processed.png' in self._files(page) and not page._busy,
                sec=15))
            out = Image.open(os.path.join(page._out_dir, 'doc_processed.png'))
            self.assertEqual(out.size, page._original.size)
            delta = np.abs(np.asarray(out, dtype=np.float32)
                           - np.asarray(page._original, dtype=np.float32)).mean()
            self.assertGreater(delta, 0.5, '导出的图片必须真的带水印')

    def test_compare_mode_and_drag_split(self):
        page = self._ready()
        with mock.patch('ui_feedback.show_info_bar'), \
                mock.patch('ui_feedback.show_error_bar'):
            page.group_buttons['add'].click()
            self.assertTrue(self._wait(lambda: page._result is not None))
            page.compare_btn.click()
            self.assertTrue(page._compare_mode)
            self.assertTrue(page.preview._compare)
            self.assertIn('滑动对比', page.preview_label.text())
            r = page.preview._display_rect()

            def ev(pos, buttons=None):
                e = mock.MagicMock()
                e.position.return_value = pos
                e.button.return_value = Qt.MouseButton.LeftButton
                if buttons is not None:
                    e.buttons.return_value = buttons
                return e
            page.preview.mousePressEvent(ev(QPointF(r.center().x(), r.center().y())))
            page.preview.mouseMoveEvent(
                ev(QPointF(r.left() + 20, r.center().y()), Qt.MouseButton.LeftButton))
            self.assertLess(page.preview._split, 0.3)
            # 对比模式下鼠标归分割线，不该产生框选
            page.preview.mousePressEvent(ev(QPointF(r.left() + 50, r.top() + 50)))
            page.preview.mouseReleaseEvent(ev(QPointF(r.left() + 90, r.top() + 90)))
            self.assertIsNone(page._box)
            page.grab()
            page.compare_btn.click()
            self.assertFalse(page._compare_mode)

    def test_region_option_only_on_document_watermark(self):
        page = self._page()
        self.assertTrue(page.region_only_cb.isVisible())
        page.op_combo.setCurrentIndex(page._op_keys.index('inpaint_region'))
        self.assertFalse(page.region_only_cb.isVisible())
        page.op_combo.setCurrentIndex(page._op_keys.index('doc_watermark'))
        self.assertTrue(page.region_only_cb.isVisible())
        self.assertFalse(page._params()['region_only'])

    def test_missing_watermark_text_warns(self):
        page = self._ready()
        errors = []
        with mock.patch('ui_feedback.show_error_bar',
                        side_effect=lambda *a, **k: errors.append(a[1])):
            page.group_buttons['add'].click()
            QTest.qWait(400)
            page.wm_text.setText('')
            page.preview_btn.click()
        self.assertIn('还没有水印文字', errors)


if __name__ == '__main__':
    unittest.main()
