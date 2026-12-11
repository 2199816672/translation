#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 27 轮：修复「提取文字丢符号 / 网址识别很差」。

两处叠加的根因：
1. Windows OCR 在文字高度 <16px 时把 '.' '/' 当噪点吞掉，代码里却
   没有任何 OCR 前放大（本机 8 组字号实测：放大后完整识别率 2/8→4/8）。
2. text_segment 的词切分把 ? = & @ # % + ~ , ; ( ) 等符号当「不可点标点」
   直接丢弃，words_to_text 还会给英文词无条件补空格，于是
   "https://www.douyin.com/jingxuan" 被重建为 "https www douyin com jingxuan"。

本轮：小选区自动放大 + 坐标按倍数还原 + 残缺 URL 增强重识别；词切分
保留全部符号并附着到相邻词块；浮层「全选」直接用 OCR 原文。
"""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _require_numpy():
    """裸解释器（没装 numpy）时跳过，别把环境缺依赖误报成代码回归。"""
    try:
        import numpy
    except ImportError:
        raise unittest.SkipTest("需要 numpy；裸解释器缺依赖时不应假报红")
    return numpy


def _src(name):
    return (ROOT / name).read_text(encoding="utf-8")


class URLSymbolPreservationTests(unittest.TestCase):
    """按词点选 / 汇总时，网址与常见符号一个都不能丢。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import text_segment
        self.ts = text_segment

    def _words(self, text):
        return self.ts.blocks_to_words(
            [{"text": text, "x": 10, "y": 5, "w": 400, "h": 22}])

    def test_full_url_stays_intact(self):
        url = "https://www.douyin.com/jingxuan"
        words = self._words(url)
        # 整条网址是一个词块，不该被切成一堆碎 chip
        self.assertEqual(len(words), 1)
        self.assertEqual(self.ts.words_to_text(words), url)

    def test_url_split_into_many_ocr_words_stays_intact(self):
        """Windows OCR 会把网址拆成含纯标点的多个 word，必须拼回原文。"""
        parts = ["https", "://", "www", ".", "douyin", ".com", "/jingxuan"]
        blocks = []
        x = 0.0
        for p in parts:
            width = max(4.0, len(p) * 9)
            blocks.append({"text": p, "x": x, "y": 10,
                           "w": width, "h": 20})
            x += width + 2
        words = self.ts.blocks_to_words(blocks)
        self.assertEqual(self.ts.words_to_text(words),
                         "https://www.douyin.com/jingxuan")

    def test_query_fragment_and_misc_symbols_survive(self):
        samples = (
            "https://a.com/search?q=hello&lang=zh#top",
            "me@example.com",
            "v3.14.2-beta",
            "C:/Users/test/file.txt",
            "don't",
            "100%",
            "a=1&b=2",
            "price (USD) ~$5,000; ok?",
        )
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(
                    self.ts.words_to_text(self._words(text)), text)

    def test_single_middle_chip_has_no_leading_space(self):
        """只点选中间某个词时，复制出来的文本不该以空格开头。"""
        words = self.ts.blocks_to_words(
            [{"text": "Portrait Device Setup", "x": 0, "y": 0,
              "w": 300, "h": 24}])
        self.assertEqual(self.ts.words_to_text(words, {1}), "Device")
        self.assertEqual(self.ts.words_to_text(words, {1, 2}),
                         "Device Setup")
        self.assertEqual(self.ts.words_to_text(words),
                         "Portrait Device Setup")
        self.assertEqual(self.ts.words_to_text(words, set()), "")

    def test_chips_stay_within_source_block(self):
        for text in ("Portrait Device Setup",
                     "https://www.douyin.com/jingxuan",
                     "OK, 保存 / Cancel!",
                     "https://a.com/?x=1&y=2"):
            with self.subTest(text=text):
                words = self.ts.blocks_to_words(
                    [{"text": text, "x": 50, "y": 30, "w": 300, "h": 20}])
                self.assertTrue(words)
                for w in words:
                    self.assertGreaterEqual(w["x"], 50 - 1e-6)
                    self.assertLessEqual(w["x"] + w["w"], 350 + 1e-6)
                    self.assertEqual(w["h"], 20)

    def test_handmade_word_blocks_still_compatible(self):
        """无 row / 无附着符号的手工词块：补空格、CJK 不补、分行照旧。"""
        words = [
            {"text": "Hello", "x": 0, "y": 0, "w": 10, "h": 10, "row": 0},
            {"text": "World", "x": 20, "y": 0, "w": 10, "h": 10, "row": 0},
            {"text": "第二行", "x": 0, "y": 30, "w": 10, "h": 10, "row": 1},
        ]
        self.assertEqual(self.ts.words_to_text(words), "Hello World\n第二行")
        self.assertEqual(self.ts.words_to_text(words, {1, 2}),
                         "World\n第二行")
        cjk = [
            {"text": "这是", "x": 0, "y": 0, "w": 10, "h": 10, "row": 0},
            {"text": "一个", "x": 20, "y": 0, "w": 10, "h": 10, "row": 0},
        ]
        self.assertEqual(self.ts.words_to_text(cjk), "这是一个")


class SmallSelectionOCRTests(unittest.TestCase):
    """小选区放大 / URL 增强重试的纯函数契约（不需要真实 winrt 引擎）。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import ocr_recognizer
        self.ocr = ocr_recognizer

    def test_small_crop_is_upscaled_to_target_height(self):
        np = _require_numpy()
        img = np.zeros((40, 300, 3), dtype=np.uint8)
        out, scale = self.ocr.prepare_for_ocr(img)
        self.assertGreater(scale, 1.0)
        self.assertAlmostEqual(out.shape[0], self.ocr._OCR_TARGET_HEIGHT,
                               delta=1)
        self.assertAlmostEqual(out.shape[0], img.shape[0] * scale, delta=1)

    def test_large_screenshot_is_not_upscaled(self):
        """全屏截图原样送入，避免内存 / 耗时翻倍。"""
        np = _require_numpy()
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        out, scale = self.ocr.prepare_for_ocr(img)
        self.assertEqual(scale, 1.0)
        self.assertIs(out, img)

    def test_none_and_degenerate_images_are_safe(self):
        np = _require_numpy()
        self.assertEqual(self.ocr.prepare_for_ocr(None), (None, 1.0))
        empty = np.zeros((0, 0, 3), dtype=np.uint8)
        out, scale = self.ocr.prepare_for_ocr(empty)
        self.assertEqual(scale, 1.0)
        self.assertIs(out, empty)

    def test_scale_is_capped_and_output_pixels_bounded(self):
        np = _require_numpy()
        img = np.zeros((10, 10, 3), dtype=np.uint8)
        out, scale = self.ocr.prepare_for_ocr(img)
        self.assertLessEqual(scale, self.ocr._OCR_MAX_SCALE)
        self.assertLessEqual(out.shape[0] * out.shape[1],
                             self.ocr._OCR_MAX_SOURCE_PIXELS * 2 + 1)

    def test_binarize_keeps_size(self):
        np = _require_numpy()
        img = np.full((30, 100, 3), 20, dtype=np.uint8)
        out = self.ocr.binarize_for_ocr(img)
        self.assertEqual(out.shape[:2], img.shape[:2])

    def test_broken_url_detection(self):
        broken = self.ocr.looks_like_broken_url
        clean = self.ocr.is_clean_url
        self.assertTrue(broken("https://WWdouyincomjingxuan"))
        self.assertTrue(broken('https://www douyin.com"ingxuan'))
        self.assertFalse(broken("https://www.douyin.com/jingxuan"))
        self.assertFalse(broken("普通中文文本"))
        self.assertTrue(clean("https://www.douyin.com/jingxuan"))
        self.assertFalse(clean("https://WWdouyincomjingxuan"))
        # 非 ASCII 乱码（省略号等）不允许替换首次结果
        self.assertFalse(clean("https://www.douyin.com/jingxuan…"))

    def test_both_engines_restore_coordinates_and_retry_url(self):
        src = _src("ocr_recognizer.py")
        self.assertEqual(src.count("img, scale = prepare_for_ocr(img)"), 2)
        self.assertIn("float(r.x) / scale", src)
        self.assertIn("float(p[0]) / scale", src)
        self.assertIn("looks_like_broken_url(", src)
        self.assertIn("is_clean_url(", src)


class OverlaySelectAllTests(unittest.TestCase):
    def test_select_all_uses_raw_ocr_text(self):
        """全选语义就是「原文」，不再靠词块近似重建（会再丢一层符号）。"""
        src = _src("screenshot_overlay.py")
        body = src.split("def _on_extract_select_all", 1)[1].split(
            "\n    def ", 1)[0]
        self.assertIn("self._ocr_text", body)
        self.assertNotIn(
            "self._set_extract_text(self._selected_words_text())", body)


if __name__ == "__main__":
    unittest.main()
