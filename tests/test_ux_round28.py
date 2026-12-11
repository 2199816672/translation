#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 28 轮：修复「提取其它语言（如日语）效果非常差，翻译也跟着差」。

真实复现（本机 Windows OCR）：
  zh-cn 引擎认 "今日も一緒に頑張ろうね！" → "今 日 一 緒 頑 張 ！"（假名全丢）
  ja    引擎认同一张图            → "今 日 も 一 緒 に 頑 張 ろ う ね !"（完整）

四个叠加原因：
1. config.OCR_LANGUAGES 写死 ['ch_sim','en']，系统自带的 ja 语言包没用上；
2. EasyOCR 只有中/英模型时也硬认日文，假名变成 "#35妆"；
3. winrt 的 line.text 把 CJK 逐词用空格拼起来，翻译会把每个字当独立词；
4. MyMemory 把 from_lang='auto' 硬当成英语，日文按英语源翻译。

本轮：识别语言可配置 + 自动择优 + 缺模型回退系统 OCR + CJK 空格清理 +
源语言脚本推断。
"""
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _require_requests(ft):
    """free_translator 没加载到 requests.get 时跳过，别把环境缺依赖误报成回归。"""
    module = getattr(ft, "requests", None)
    if not hasattr(module, "get"):
        raise unittest.SkipTest("需要 requests；裸解释器缺依赖时不应假报红")
    return module


def _src(name):
    return (ROOT / name).read_text(encoding="utf-8")


class CJKSpacingTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import ocr_recognizer
        self.ocr = ocr_recognizer

    def test_japanese_word_spaces_are_removed(self):
        self.assertEqual(
            self.ocr.tighten_cjk_spaces("今 日 も 一 緒 に 頑 張 ろ う ね !"),
            "今日も一緒に頑張ろうね!")

    def test_english_word_spaces_are_kept(self):
        self.assertEqual(self.ocr.tighten_cjk_spaces("Hello World"),
                         "Hello World")
        self.assertEqual(self.ocr.tighten_cjk_spaces("中文 and English 混合"),
                         "中文 and English 混合")

    def test_already_compact_text_is_unchanged(self):
        self.assertEqual(
            self.ocr.tighten_cjk_spaces("今日も一緒に頑張ろうね！"),
            "今日も一緒に頑張ろうね！")

    def test_script_score_prefers_correct_language(self):
        broken = self.ocr.script_score("今日一緒頑張！")
        correct = self.ocr.script_score("今日も一緒に頑張ろうね!")
        garbled = self.ocr.script_score("今日#一緒に旗張35妆！")
        self.assertGreater(correct - broken, self.ocr._AUTO_PICK_MARGIN)
        self.assertLess(garbled, broken)

    def test_language_retry_only_for_cjk_or_suspect(self):
        self.assertFalse(self.ocr.needs_language_retry("Hello World 123"))
        self.assertTrue(self.ocr.needs_language_retry("今天加油"))
        self.assertTrue(self.ocr.needs_language_retry("今日も一緒に"))
        self.assertTrue(self.ocr.needs_language_retry("今日#旗張35妆"))


class AutoPickTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import ocr_recognizer
        self.ocr = ocr_recognizer

    def _lines(self, text):
        return [{"text": text, "words": []}]

    def test_clearly_better_candidate_wins(self):
        primary = self._lines("今日一緒頑張！")
        calls = []

        def japanese():
            calls.append("ja")
            return self._lines("今 日 も 一 緒 に 頑 張 ろ う ね !")

        lines, code = self.ocr.auto_pick_lines(
            primary, [("ja", japanese)])
        self.assertEqual(code, "ja")
        self.assertEqual(lines[0]["text"], "今日も一緒に頑張ろうね!")
        self.assertEqual(calls, ["ja"])

    def test_close_candidate_does_not_steal_chinese(self):
        primary = self._lines("今天也要一起加油呀！")
        lines, code = self.ocr.auto_pick_lines(
            primary, [("ja", lambda: self._lines("今天也要ー起加油呀!"))])
        self.assertIsNone(code)
        self.assertIs(lines, primary)

    def test_plain_english_skips_all_candidates(self):
        primary = self._lines("Hello World")
        calls = []
        lines, code = self.ocr.auto_pick_lines(
            primary, [("ja", lambda: (calls.append(1) or []))])
        self.assertEqual(calls, [])
        self.assertIsNone(code)
        self.assertIs(lines, primary)

    def test_failing_candidate_is_ignored(self):
        primary = self._lines("今日一緒頑張！")

        def boom():
            raise RuntimeError("engine not installed")

        lines, code = self.ocr.auto_pick_lines(primary, [("ja", boom)])
        self.assertIsNone(code)
        self.assertIs(lines, primary)

    def test_alternative_codes_use_installed_languages_only(self):
        with mock.patch.object(self.ocr, "windows_has_language",
                               side_effect=lambda c: c in ("ja", "ko")):
            codes = self.ocr.alternative_language_codes("zh-cn")
        self.assertEqual(codes, ["ja", "ko"])

    def test_windows_has_language_matches_tag_prefix(self):
        with mock.patch.object(
                self.ocr, "available_windows_ocr_languages",
                return_value={"en-us", "ja", "zh-hans-cn", "zh-hant-tw"}):
            self.assertTrue(self.ocr.windows_has_language("ja"))
            self.assertTrue(self.ocr.windows_has_language("zh-hant"))
            self.assertFalse(self.ocr.windows_has_language("ko"))


class EngineResolutionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import ocr_recognizer
        import ocr_models
        self.ocr = ocr_recognizer
        self.ocr_models = ocr_models

    def test_easyocr_without_japanese_model_falls_back_to_windows(self):
        with mock.patch.object(self.ocr_models, "available_languages",
                               return_value=["ch_sim", "en"]), \
             mock.patch.object(self.ocr, "windows_has_language",
                               return_value=True):
            got = self.ocr.resolve_ocr_engine("easy", ["ja", "en"])
        self.assertEqual(got, "windows")

    def test_easyocr_with_japanese_model_is_kept(self):
        with mock.patch.object(self.ocr_models, "available_languages",
                               return_value=["ja", "en"]):
            self.assertEqual(
                self.ocr.resolve_ocr_engine("easy", ["ja", "en"]), "easy")

    def test_chinese_and_manual_windows_are_untouched(self):
        self.assertEqual(
            self.ocr.resolve_ocr_engine("easy", ["ch_sim", "en"]), "easy")
        self.assertEqual(
            self.ocr.resolve_ocr_engine("windows", ["ja", "en"]), "windows")

    def test_no_system_language_pack_keeps_original_engine(self):
        with mock.patch.object(self.ocr_models, "available_languages",
                               return_value=["ch_sim", "en"]), \
             mock.patch.object(self.ocr, "windows_has_language",
                               return_value=False):
            self.assertEqual(
                self.ocr.resolve_ocr_engine("easy", ["ja", "en"]), "easy")

    def test_recognizers_accept_auto_language_flag(self):
        win = self.ocr.WindowsOCRRecognizer.__new__(
            self.ocr.WindowsOCRRecognizer)
        easy = self.ocr.EasyOCRRecognizer.__new__(self.ocr.EasyOCRRecognizer)
        src = _src("ocr_recognizer.py")
        self.assertIn("def __init__(self, languages=None, auto_language=False):",
                      src)
        self.assertEqual(src.count(
            "def __init__(self, languages=None, auto_language=False):"), 2)
        self.assertIsNotNone(win)
        self.assertIsNotNone(easy)


class LanguageConfigTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import config
        self.config = config

    def test_default_is_auto(self):
        langs, auto = self.config.get_ocr_languages({})
        self.assertTrue(auto)
        self.assertEqual(langs, ["ch_sim", "en"])

    def test_manual_japanese(self):
        langs, auto = self.config.get_ocr_languages({"ocr_language": "ja"})
        self.assertFalse(auto)
        self.assertEqual(langs, ["ja", "en"])

    def test_unknown_value_falls_back_to_auto(self):
        langs, auto = self.config.get_ocr_languages({"ocr_language": "xx"})
        self.assertTrue(auto)
        self.assertEqual(langs, ["ch_sim", "en"])

    def test_all_presets_are_well_formed(self):
        for key, (label, langs) in self.config.OCR_LANGUAGE_PRESETS.items():
            with self.subTest(key=key):
                self.assertTrue(label)
                self.assertTrue(langs)
                self.assertIsInstance(langs, list)


class SourceLanguageTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        try:
            import free_translator
        except ImportError as exc:
            raise unittest.SkipTest(
                "需要 free_translator 的运行依赖（requests）；"
                f"裸解释器缺依赖时不应假报红：{exc}")
        self.ft = free_translator

    def test_detect_by_script(self):
        cases = {
            "今日も一緒に頑張ろうね！": "ja",
            "안녕하세요": "ko",
            "这是中文": "zh-CN",
            "Hello World": "en",
            "Привет": "ru",
            "": "auto",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(
                    self.ft.detect_source_language(text), expected)

    def test_mymemory_uses_detected_source_not_english(self):
        reply = mock.Mock()
        reply.raise_for_status.return_value = None
        reply.json.return_value = {
            "responseData": {"translatedText": "今天也一起加油吧！"}}
        with mock.patch.object(_require_requests(self.ft), "get", return_value=reply) as get:
            out = self.ft.MyMemoryFreeTranslator().translate(
                "今日も一緒に頑張ろうね！", "auto", "zh-CN")
        self.assertEqual(out, "今天也一起加油吧！")
        self.assertEqual(get.call_args.kwargs["params"]["langpair"],
                         "ja|zh-CN")

    def test_mymemory_english_behavior_unchanged(self):
        reply = mock.Mock()
        reply.raise_for_status.return_value = None
        reply.json.return_value = {
            "responseData": {"translatedText": "你好"}}
        with mock.patch.object(_require_requests(self.ft), "get", return_value=reply) as get:
            self.ft.MyMemoryFreeTranslator().translate(
                "Hello", "auto", "zh-CN")
        self.assertEqual(get.call_args.kwargs["params"]["langpair"],
                         "en|zh-CN")

    def test_explicit_source_language_is_respected(self):
        reply = mock.Mock()
        reply.raise_for_status.return_value = None
        reply.json.return_value = {
            "responseData": {"translatedText": "译文"}}
        with mock.patch.object(_require_requests(self.ft), "get", return_value=reply) as get:
            self.ft.MyMemoryFreeTranslator().translate(
                "今日も一緒に頑張ろうね！", "ko", "zh-CN")
        self.assertEqual(get.call_args.kwargs["params"]["langpair"],
                         "ko|zh-CN")


class WiringContractTests(unittest.TestCase):
    def test_main_window_uses_configured_languages(self):
        src = _src("main_window.py")
        self.assertIn("get_ocr_languages(self.cfg)", src)
        self.assertIn("auto_language=auto_language", src)
        self.assertIn("resolve_ocr_engine(engine, languages)", src)
        self.assertIn("old_language != new_language", src)

    def test_settings_page_exposes_language_combo(self):
        src = _src("pages/settings_page.py")
        self.assertIn("self.ocr_language_combo", src)
        self.assertIn("OCR_LANGUAGE_PRESETS", src)
        self.assertIn('self._cfg["ocr_language"] = new_language', src)
        self.assertIn("findData(DEFAULT_OCR_LANGUAGE)", src)

    def test_both_scanners_call_auto_language_logic(self):
        src = _src("ocr_recognizer.py")
        # 自动择优已抽到 _auto_language_lines：粘性可复核、可切回主引擎，
        # 但仍必须由两个扫描器各自接入。
        self.assertIn("auto_pick_lines(primary_lines, alternatives)", src)
        self.assertIn("self._auto_language_lines(\n", src)
        self.assertIn("self._auto_language_fallback(image_path, out)", src)
        self.assertIn("[_tightened_line(ln)", src)


if __name__ == "__main__":
    unittest.main()
