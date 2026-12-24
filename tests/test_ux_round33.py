#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 33 轮：橡皮擦式去水印、撤销/重做按钮与 Ctrl+Z 快捷键回归。

真实造图做像素断言 + 离屏真实鼠标/按键事件；离屏 QTest.qWait 会严重抢占
后台线程 GIL，所以等待上限按 20 秒给足，不用短超时制造假失败。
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
    import numpy as np
    from PIL import Image, ImageDraw
    import image_processing as ip
    HAS_IMG = True
except Exception:
    HAS_IMG = False

try:
    import hotkeys
    HAS_HOTKEYS = True
except Exception:
    HAS_HOTKEYS = False

try:
    if HAS_IMG:
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication, QMessageBox
        from PySide6.QtTest import QTest
        from PySide6.QtCore import Qt, QPointF
        import qfluentwidgets  # noqa: F401  半装依赖解释器必须一起判
        HAS_QT = True
    else:
        HAS_QT = False
except Exception:
    HAS_QT = False


def _gradient_with_mark(width=320, height=220):
    px = np.zeros((height, width, 3), np.float32)
    for y in range(height):
        px[y, :, 0] = 215 - y * 0.12
        px[y, :, 1] = 222 - y * 0.10
        px[y, :, 2] = 236 - y * 0.14
    base = Image.fromarray(px.astype(np.uint8), 'RGB')
    marked = base.copy()
    ImageDraw.Draw(marked).text((90, 88), 'WATERMARK', fill=(35, 40, 50))
    return base, marked


def _mask_of(points, radius):
    mask = Image.new('L', (320, 220), 0)
    draw = ImageDraw.Draw(mask)
    draw.line(points, fill=255, width=2 * radius, joint='curve')
    for x, y in points:
        draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                     fill=255)
    return np.asarray(mask) > 0


@unittest.skipUnless(HAS_IMG, '需要 numpy / Pillow')
class EraserAlgorithmTests(unittest.TestCase):
    def test_stroke_removes_watermark_and_leaves_rest_intact(self):
        base, marked = _gradient_with_mark()
        points = [(85 + i * 14, 105) for i in range(18)]
        result = ip.erase_stroke(marked, points, radius=18, strength=1.0)
        a, b, c = (np.asarray(im, np.float32)
                   for im in (base, marked, result))
        mask = _mask_of(points, 18)
        ink = (a - b).max(axis=2) > 60
        self.assertGreater(int(ink.sum()), 100, '测试图必须真的有水印笔画')
        before = float(np.abs(b[ink] - a[ink]).mean())
        after = float(np.abs(c[ink] - a[ink]).mean())
        self.assertGreater(before, 90)
        self.assertLess(after, before * 0.3,
                        f'水印没有被擦掉：{before:.1f} → {after:.1f}')
        self.assertEqual(int((np.abs(c[~mask] - b[~mask]).max(axis=1) > 0).sum()),
                         0, '笔刷只能改覆盖区，不能动选区外像素')
        self.assertIsNot(marked, result, '绝不能原地改调用方的图')

    def test_empty_or_invalid_stroke_is_noop(self):
        _, marked = _gradient_with_mark()
        before = np.asarray(marked).copy()
        out = ip.erase_stroke(marked, [])
        np.testing.assert_array_equal(np.asarray(out), before)
        out = ip.erase_stroke(marked, [(float('nan'), 3), None])
        np.testing.assert_array_equal(np.asarray(out), before)

    def test_stroke_bbox_is_clamped(self):
        box = ip.stroke_bbox([(40, 30), (90, 60)], radius=10,
                             size=(100, 80), pad=4)
        self.assertEqual(box[0], 26)
        self.assertEqual(box[1], 16)
        self.assertEqual(box[2], 100)
        self.assertEqual(box[3], 74)
        self.assertIsNone(ip.stroke_bbox([], radius=10, size=(100, 80)))

    def test_apply_operation_exposes_brush_for_batch(self):
        _, marked = _gradient_with_mark()
        with self.assertRaises(ValueError):
            ip.apply_operation(marked, 'brush_erase')
        out = ip.apply_operation(marked, 'brush_erase',
                                 points=[(100, 105), (180, 105)], radius=16)
        self.assertEqual(out.size, marked.size)
        self.assertGreater(float(np.abs(
            np.asarray(out, np.float32) - np.asarray(marked, np.float32)).mean()), 0)


@unittest.skipUnless(HAS_HOTKEYS, '需要可导入的 hotkeys 配置模块')
class EraserHotkeyConfigTests(unittest.TestCase):
    def test_defaults_can_be_configured_and_disabled(self):
        defaults = hotkeys.get_local_hotkeys({})
        self.assertEqual(defaults['image_undo'], 'ctrl+z')
        self.assertEqual(defaults['image_redo'], 'ctrl+y')
        cfg = {'hotkey_image_undo': 'Alt+Z', 'hotkey_image_redo': ''}
        self.assertEqual(hotkeys.get_local_hotkeys(cfg)['image_undo'], 'alt+z')
        self.assertEqual(hotkeys.get_local_hotkeys(cfg)['image_redo'], '')
        self.assertEqual(hotkeys.config_key('image_undo'), 'hotkey_image_undo')

    def test_undo_hotkey_takes_part_in_conflict_detection(self):
        merged = {'image_undo': 'ctrl+z', 'screenshot': 'ctrl+z'}
        conflicts = dict(hotkeys.find_conflicts(merged))
        self.assertEqual(len(conflicts['ctrl+z']), 2)
        # Ctrl+Z 已从「禁用保留键」变成正式动作，默认配置不该弹保留键警告
        self.assertEqual(hotkeys.reserved_conflicts(
            {'image_undo': 'ctrl+z', 'image_redo': 'ctrl+y'}), [])


@unittest.skipUnless(HAS_QT, '需要完整 PySide6 / qfluentwidgets / numpy')
class EraserPageTests(unittest.TestCase):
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
    def _wait(predicate, sec=20):
        # 离屏 QTest.qWait 会持续抢 GIL，把几十毫秒的 Pillow 后台运算拖成
        # 几十秒；这里用真正释放 GIL 的 sleep，只定期 processEvents 投递信号。
        end = time.time() + sec
        while time.time() < end:
            time.sleep(0.01)
            QApplication.processEvents()
            if predicate():
                return True
        return False

    def _ready(self):
        page = self._page()
        tmp = tempfile.mkdtemp(prefix='tt_img33_')
        base, marked = _gradient_with_mark()
        path = os.path.join(tmp, 'mark.png')
        marked.save(path)
        page._load_files([path])
        self.assertTrue(self._wait(lambda: page._original is not None))
        return page, base

    def _stroke(self, page, y=105):
        r = page.preview._display_rect()
        sx, sy = r.width() / page._original.width, r.height() / page._original.height
        start = QPointF(r.left() + 85 * sx, r.top() + y * sy).toPoint()
        end = QPointF(r.left() + 265 * sx, r.top() + y * sy).toPoint()
        QTest.mousePress(page.preview, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, start)
        for i in range(1, 10):
            pos = QPointF(start.x() + (end.x() - start.x()) * i / 9, start.y()).toPoint()
            QTest.mouseMove(page.preview, pos)
        QTest.mouseRelease(page.preview, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, end)

    def test_eraser_toggle_brush_preview_and_real_stroke(self):
        page, base = self._ready()
        self.assertEqual(page._current_operation(), 'doc_watermark')
        page.eraser_btn.click()
        self.assertTrue(page.eraser_btn.isChecked())
        self.assertTrue(page._brush_mode)
        self.assertTrue(page.preview._brush_mode)
        self.assertTrue(page.brush_panel.isVisible())
        self.assertEqual(page._current_operation(), 'brush_erase')
        page.brush_size.setValue(32)
        self.assertEqual(page.preview._brush_radius, 32)
        self.assertEqual(page.brush_value.text(), '32 px')
        with mock.patch('ui_feedback.show_error_bar'):
            self._stroke(page)
            self.assertTrue(self._wait(
                lambda: page._result is not None and not page._busy))
        result = np.asarray(page._result, np.float32)
        clean = np.asarray(base, np.float32)
        marked = np.asarray(page._original, np.float32)
        ink = (clean - marked).max(axis=2) > 60
        self.assertGreater(float(np.abs(marked[ink] - clean[ink]).mean()), 90)
        self.assertLess(float(np.abs(result[ink] - clean[ink]).mean()),
                        float(np.abs(marked[ink] - clean[ink]).mean()) * 0.4)
        self.assertTrue(page.undo_btn.isEnabled())
        self.assertTrue(page._undo_stack)

    def test_undo_redo_buttons_and_keyboard_shortcuts(self):
        page, _base = self._ready()
        page.eraser_btn.click()
        with mock.patch('ui_feedback.show_error_bar'):
            self._stroke(page)
            self.assertTrue(self._wait(
                lambda: page._result is not None and not page._busy))
        page.undo_btn.click()
        self.assertIsNone(page._result)
        self.assertFalse(page.undo_btn.isEnabled())
        self.assertTrue(page.redo_btn.isEnabled())
        page.preview.setFocus()
        QTest.keyClick(page.preview, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        time.sleep(0.03)
        QApplication.processEvents()
        self.assertIsNotNone(page._result, 'Ctrl+Y 必须能重做')
        self.assertTrue(page.undo_btn.isEnabled())
        QTest.keyClick(page.preview, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        time.sleep(0.03)
        QApplication.processEvents()
        self.assertIsNone(page._result, 'Ctrl+Z 必须能撤销')
        self.assertTrue(page.redo_btn.isEnabled())

    def test_history_stores_small_patches_not_full_images(self):
        page, _base = self._ready()
        page.eraser_btn.click()
        with mock.patch('ui_feedback.show_error_bar'):
            self._stroke(page)
            self.assertTrue(self._wait(
                lambda: page._result is not None and not page._busy))
        full = page._original.width * page._original.height * 3
        self.assertTrue(page._undo_stack)
        self.assertLess(page._undo_stack[-1].nbytes, full * 0.5,
                        '橡皮擦历史必须只存笔刷小块，否则大图几步就吃 GB')
        self.assertIsNotNone(page._undo_stack[-1].box)

    def test_history_budget_drops_oldest_entries(self):
        page, _base = self._ready()
        page._history_budget = 512 * 1024
        image = page._original.copy()
        for _ in range(12):
            page._push_history(image, image, None, True)
        total = sum(e.nbytes for e in page._undo_stack)
        self.assertLessEqual(total, page._history_budget + image.width * image.height * 3)
        self.assertLess(len(page._undo_stack), 12)

    def test_stale_erase_result_is_discarded(self):
        page, _base = self._ready()
        page._push_history(None, page._original.copy(), None, True)
        page._result = page._original.copy()
        expected = page._result
        page._busy = True
        page._on_erase_done(page._original.copy(), page._original.copy(),
                            None, False, page._load_gen + 1)
        self.assertIs(page._result, expected,
                      '切图/清空后，在途的旧擦除结果不能贴到新图上')
        self.assertFalse(page._busy)

    def test_text_input_keeps_native_ctrl_z(self):
        page, _base = self._ready()
        page._push_history(None, page._original.copy(), None, True)
        page._result = page._original.copy()
        page._sync_buttons()
        page.group_buttons['add'].click()
        page.wm_text.setFocus()
        depth = len(page._undo_stack)
        QTest.keyClick(page.wm_text, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        time.sleep(0.03)
        QApplication.processEvents()
        self.assertEqual(len(page._undo_stack), depth,
                         '图片页的 Ctrl+Z 不能抢走输入框的撤销')

    def test_settings_exposes_both_shortcuts(self):
        from pages.settings_page import SettingsPage
        with mock.patch('pages.settings_page.save_user_config',
                        return_value=True), \
             mock.patch.object(QMessageBox, 'question',
                               return_value=QMessageBox.StandardButton.No), \
             mock.patch.object(QMessageBox, 'information', return_value=None):
            page = SettingsPage()
        self.addCleanup(page.close)
        self.assertIn('image_undo', page._hotkey_inputs)
        self.assertIn('image_redo', page._hotkey_inputs)
        self.assertEqual(page._hotkey_inputs['image_undo'].value(), 'ctrl+z')
        self.assertEqual(page._hotkey_inputs['image_redo'].value(), 'ctrl+y')

    def test_shortcut_refresh_follows_settings(self):
        page = self._page()
        with mock.patch('pages.image_page.get_local_hotkeys',
                        return_value={'image_undo': 'alt+z',
                                      'image_redo': 'alt+r'}):
            page.refresh_shortcuts()
        self.assertIn('Alt', page.undo_btn.toolTip())
        self.assertIn('Z', page.undo_btn.toolTip())
        self.assertIsNotNone(page._undo_shortcut)
        self.assertIsNotNone(page._redo_shortcut)
        with mock.patch('pages.image_page.get_local_hotkeys',
                        return_value={'image_undo': '', 'image_redo': ''}):
            page.refresh_shortcuts()
        self.assertIsNone(page._undo_shortcut)
        self.assertIn('未设置快捷键', page.undo_btn.toolTip())


if __name__ == '__main__':
    unittest.main()
