#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 30 轮：全项目复查中发现的「静默用错 / 白下载」问题。

锁住四件事，都不依赖网络：
1. 自动语言粘性不能永久固定引擎：先日文后中文必须切回主引擎；
2. EasyOCR 自动回退不能连续 3 次失败就永久停用；
3. Windows 引擎下不能宣称本地模型「已可离线识别」，下载窗口必须提醒
   并给出一键切换，设置页信息条也要如实提示；
4. 测试不得依赖用户本机 user_config.json（否则换台机器就莫名挂）。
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

import ocr_recognizer as ocr


def _src(name):
    return (ROOT / name).read_text(encoding='utf-8')


def _detect(directory, langs=('ch_sim', 'en')):
    return {
        'ready': True, 'resolved_dir': str(directory),
        'files': {'craft_mlt_25k.pth': 1, 'zh_sim_g2.pth': 1},
        'missing': [], 'optional_missing': [],
        'available_languages': list(langs), 'split_files': [],
        'legacy_files': {}, 'own_files': {}, 'misnamed_files': [],
        'total_bytes': 130 * 1024 * 1024, 'has_detection': True,
        'can_use_offline': True, 'other_dir': '', 'custom_dir': '',
        'custom_configured': '',
    }


class AutoLanguageRecheckTests(unittest.TestCase):
    """自动识别的粘性只许提速，不许把用户后面的截图认错。"""

    def _recognizer(self):
        r = ocr.WindowsOCRRecognizer.__new__(ocr.WindowsOCRRecognizer)
        r.auto_language = True
        r._auto_code = None
        r._auto_settled = False
        r._auto_settled_at = 0.0
        r._lang_codes = ['zh-cn']
        self.zh, self.ja = object(), object()
        r._alt_engine = lambda code: {'ja': self.ja}.get(code)
        return r

    def _lines(self, image, engine):
        if image == 'japanese':
            text = ('今日も一緒に頑張ろうね' if engine is self.ja
                    else '今日一緒頑張！')
        else:
            text = '今天天气很好'
        return [{'text': text}]

    def test_japanese_then_chinese_switches_back_to_primary(self):
        r = self._recognizer()
        with mock.patch.object(ocr, 'alternative_language_codes',
                               return_value=['ja']):
            lines1, eng1 = r._auto_language_lines(
                self._lines('japanese', self.zh), 'japanese', self.zh,
                self._lines)
            self.assertIn('頑張ろうね', lines1[0]['text'])
            self.assertIs(eng1, self.ja)
            self.assertEqual(r._auto_code, 'ja')
            # 第二张图初始识别用的还是粘性日文引擎
            lines2, eng2 = r._auto_language_lines(
                self._lines('chinese', self.ja), 'chinese', self.zh,
                self._lines)
        self.assertEqual(lines2[0]['text'], '今天天气很好')
        self.assertIs(eng2, self.zh, '中文截图必须切回中文主引擎')
        self.assertIsNone(r._auto_code, '粘性必须被复核推翻，不能粘到会话结束')

    def test_matching_language_keeps_sticky_without_extra_scan(self):
        r = self._recognizer()
        r._auto_code = 'ja'
        r._auto_settled = True
        r._auto_settled_at = time.monotonic()
        calls = []

        def recognize(image, engine):
            calls.append(engine)
            return self._lines(image, engine)

        lines, engine = r._auto_language_lines(
            self._lines('japanese', self.ja), 'japanese', self.zh, recognize)
        self.assertEqual(lines[0]['text'], '今日も一緒に頑張ろうね')
        self.assertIs(engine, self.ja)
        self.assertEqual(calls, [], '结果符合粘性语言时别重复跑 OCR')
        self.assertEqual(r._auto_code, 'ja')

    def test_sticky_expires_and_is_rechecked(self):
        r = self._recognizer()
        r._auto_code = 'ja'
        r._auto_settled = True
        r._auto_settled_at = time.monotonic() - 999
        calls = []
        with mock.patch.object(ocr, 'alternative_language_codes',
                               return_value=['ja']):
            def recognize(image, engine):
                calls.append(engine)
                return self._lines(image, engine)
            r._auto_language_lines(
                self._lines('japanese', self.ja), 'japanese', self.zh,
                recognize)
        self.assertTrue(calls, '过期后必须重新择优，不能永久固定')

    def test_primary_sticky_uses_short_ttl(self):
        """主引擎没挑出候选语言时，粘性只保 2 秒。

        否则「先截中文、20 秒内再截日文」会一直用中文引擎，日文假名悄悄
        丢掉，用户看不到任何提示——这正是之前那类静默认错 bug 的残留口子。
        """
        fn = ocr.auto_result_needs_recheck
        self.assertTrue(fn('今天天气很好', None, 'zh-cn', elapsed=3, ttl=2))
        self.assertFalse(fn('今天天气很好', None, 'zh-cn', elapsed=3, ttl=20))
        self.assertFalse(fn('今天天气很好', None, 'zh-cn', elapsed=1, ttl=2))

        # 主引擎粘性 3 秒后必须重新择优
        r = self._recognizer()
        r._auto_settled = True
        r._auto_settled_at = time.monotonic() - 3.0
        calls = []
        with mock.patch.object(ocr, 'alternative_language_codes',
                               return_value=['ja']):
            def recognize(image, engine):
                calls.append(engine)
                return self._lines(image, engine)

            r._auto_language_lines(
                self._lines('chinese', self.zh), 'chinese', self.zh,
                recognize)
        self.assertIn(self.ja, calls,
                      '主引擎粘性超过 2 秒必须重新择优，否则换语种会漏检')

        # 2 秒内的连续实时帧仍然复用，不额外跑 OCR
        fresh = self._recognizer()
        fresh._auto_settled = True
        fresh._auto_settled_at = time.monotonic()
        fresh_calls = []
        with mock.patch.object(ocr, 'alternative_language_codes',
                               return_value=['ja']):
            def recognize_fresh(image, engine):
                fresh_calls.append(engine)
                return self._lines(image, engine)

            fresh._auto_language_lines(
                self._lines('chinese', self.zh), 'chinese', self.zh,
                recognize_fresh)
        self.assertEqual(fresh_calls, [], '实时连续帧别每帧都重复识别')

    def test_recheck_heuristics(self):
        fn = ocr.auto_result_needs_recheck
        self.assertFalse(fn('https://a.com/?x=1&y=2', None, 'zh-cn'),
                         '网址里的 = & % 不该被当成换语言信号')
        self.assertFalse(fn('今日も一緒に頑張ろうね', 'ja', 'zh-cn'))
        self.assertTrue(fn('今日一緒頑張', 'ja', 'zh-cn'),
                        '日文引擎认出无假名文本，说明换语种了')
        self.assertTrue(fn('Hello World', 'ja', 'zh-cn'))
        self.assertTrue(fn('今日も一緒', None, 'zh-cn'),
                        '主引擎结果冒出假名，说明这张图是日文')
        self.assertTrue(fn('#35妆', None, 'zh-cn'))
        self.assertTrue(fn('', None, 'zh-cn'))
        self.assertTrue(fn('今日も一緒', 'ja', 'zh-cn', elapsed=999))
        self.assertFalse(fn('Привет', 'ru', 'zh-cn'),
                         '西里尔文是俄文引擎的正常结果，别判成换语种')

    def test_easyocr_fallback_rearms_after_cooldown(self):
        r = ocr.EasyOCRRecognizer.__new__(ocr.EasyOCRRecognizer)
        r._auto_fallback_misses = 3
        r._auto_fallback_at = time.monotonic() - 999
        r._auto_fallback_code = 'ja'
        r._reader_langs = ['ch_sim']
        with mock.patch.object(ocr, 'windows_has_language',
                               return_value=False):
            best = r._auto_language_fallback(
                'x.png', [{'text': '#35妆'}])
        self.assertEqual(best[0]['text'], '#35妆')
        self.assertLess(r._auto_fallback_misses, 3,
                        '连续失败不能把这个兜底永久关掉')
        self.assertIsNone(r._auto_fallback_code,
                          '没借到语言包时要放开粘性，下一张图重新全量探测')


class ExportContractTests(unittest.TestCase):
    """「原文绝不能冒充译文」是红线，不能只靠调用方自觉。"""

    def test_compose_target_never_echoes_source(self):
        import subtitle
        entries = [{'start': 0, 'end': 1, 'text': 'Hello'},
                   {'start': 1, 'end': 2, 'text': 'World'}]
        self.assertEqual(
            [e['text'] for e in subtitle.compose_entries(
                entries, ['你好', '世界'], 'target')],
            ['你好', '世界'])
        # 任一译文缺失 → 整份退回原文，而不是把 World 写成「译文」
        partial = subtitle.compose_entries(entries, ['你好'], 'target')
        self.assertEqual([e['text'] for e in partial],
                         ['Hello', 'World'])
        both = subtitle.compose_entries(entries, ['你好'], 'both')
        self.assertEqual(both[1]['text'], 'World',
                         '双语模式下缺译文只保留一行原文，不出现重复双语')

    def test_batch_export_guards_target_mode(self):
        src = _src('subtitle.py')
        self.assertIn('if missing:', src)
        self.assertIn('mode = \'source\'', src)


class SourceContractTests(unittest.TestCase):
    def test_settings_tests_do_not_depend_on_user_config(self):
        src = _src('tests/test_ux_round21.py')
        self.assertIn("page._cfg['ocr_engine'] = 'easy'", src)
        self.assertIn('SUPPORTED_OCR_ENGINES', src)

    def test_primary_sticky_ttl_is_short(self):
        src = _src('ocr_recognizer.py')
        self.assertIn('ttl=_AUTO_STICKY_TTL_SEC', src)
        self.assertIn('ttl = _AUTO_STICKY_TTL_SEC if sticky else 2.0', src)

    def test_engine_aware_status_and_switch_are_wired(self):
        settings = _src('pages/settings_page.py')
        dialog = _src('pages/ocr_model_dialog.py')
        recognizer = _src('ocr_recognizer.py')
        for token in ('def _current_ocr_engine(self):',
                      'def _switch_ocr_engine_to_easy(self):',
                      'def _on_download_dialog_engine_change(self):',
                      'if engine != \'easy\':',
                      '不会读取这些 .pth',
                      'dlg.sync_engine_notice()'):
            with self.subTest(token=token):
                self.assertIn(token, settings)
        for token in ('engine_changed = Signal()',
                      'def sync_engine_notice(self):',
                      '切换到 EasyOCR 引擎'):
            with self.subTest(token=token):
                self.assertIn(token, dialog)
        for token in ('def auto_result_needs_recheck(',
                      '_AUTO_STICKY_TTL_SEC',
                      'def _auto_language_lines(self,'):
            with self.subTest(token=token):
                self.assertIn(token, recognizer)


try:
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication, QMessageBox
    import qfluentwidgets, numpy  # noqa: F401  半装依赖的解释器要整体跳过
    HAS_QT = True
except Exception:
    HAS_QT = False


@unittest.skipUnless(HAS_QT, '真实 PySide6 仅在 Python 3.11 可用')
class QtSmokeTests(unittest.TestCase):
    """离屏真实构造：状态文案、下载提示与一键切换闭环。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from pages.settings_page import SettingsPage
        with mock.patch('pages.settings_page.save_user_config',
                        return_value=True), \
             mock.patch.object(QMessageBox, 'question',
                               return_value=QMessageBox.StandardButton.No), \
             mock.patch.object(QMessageBox, 'information',
                               return_value=None):
            return SettingsPage()

    def _set_engine(self, page, key):
        from config import SUPPORTED_OCR_ENGINES
        index = page.ocr_engine_combo.findText(SUPPORTED_OCR_ENGINES[key])
        self.assertGreaterEqual(index, 0)
        page.ocr_engine_combo.setCurrentIndex(index)
        page._cfg['ocr_engine'] = key

    def test_windows_engine_does_not_claim_offline_recognition(self):
        import ocr_models
        page = self._page()
        self.addCleanup(page.close)
        self._set_engine(page, 'windows')
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(ocr_models, 'detect_local_models',
                                  return_value=_detect(directory)):
            page._refresh_ocr_models()
        text = page.ocr_model_label.text()
        self.assertNotIn('已可离线识别', text)
        self.assertIn('不会读取', text)
        self.assertIn('不会读取', page.ocr_model_label.toolTip())

    def test_easy_engine_status_is_not_duplicated(self):
        import ocr_models
        page = self._page()
        self.addCleanup(page.close)
        self._set_engine(page, 'easy')
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(ocr_models, 'detect_local_models',
                                  return_value=_detect(directory)):
            page._refresh_ocr_models()
        text = page.ocr_model_label.text()
        self.assertIn('已可离线识别', text)
        self.assertLessEqual(text.count('已可离线识别'), 1,
                             '前缀和统计各说一遍，别复读机')

    def test_windows_engine_warns_about_missing_language_pack(self):
        import ocr_models
        page = self._page()
        self.addCleanup(page.close)
        self._set_engine(page, 'windows')
        page._cfg['ocr_language'] = 'ja'
        with mock.patch('ocr_recognizer.check_engine_available',
                        return_value=True), \
             mock.patch('ocr_recognizer.engine_check_error',
                        return_value=''), \
             mock.patch('ocr_recognizer.windows_has_language',
                        return_value=False), \
             mock.patch.object(ocr_models, 'detect_local_models',
                               return_value={'ready': True}):
            page._refresh_ocr_status()
        self.assertIn('系统未安装', page.ocr_status_label.text())
        self.assertIn('日语', page.ocr_status_label.text())

    def test_dialog_warns_only_when_engine_dormant(self):
        from pages.ocr_model_dialog import OCRModelDownloadDialog
        dlg = OCRModelDownloadDialog({'ocr_engine': 'windows',
                                      'ocr_language': 'ja'})
        self.addCleanup(dlg.close)
        dlg.show()          # 父窗口没显示时 isVisible() 恒为 False
        self.assertTrue(dlg.engine_notice.isVisible())
        self.assertTrue(dlg.switch_engine_btn.isVisible())
        emitted = []
        dlg.engine_changed.connect(lambda: emitted.append(1))
        dlg.switch_engine_btn.click()
        self.assertEqual(emitted, [1])
        dlg._cfg['ocr_engine'] = 'easy'
        dlg.sync_engine_notice()
        self.assertFalse(dlg.engine_notice.isVisible())
        self.assertFalse(dlg.switch_engine_btn.isVisible())

    def test_switch_helper_saves_once_and_rebuilds(self):
        page = self._page()
        self.addCleanup(page.close)
        self._set_engine(page, 'windows')
        saved, changed = [], []
        page.saved.connect(lambda: saved.append(1))
        page.ocr_models_changed.connect(lambda: changed.append(1))
        cfg = dict(page._cfg)
        cfg['ocr_engine'] = 'easy'
        with mock.patch('pages.settings_page.save_user_config',
                        return_value=True) as write, \
             mock.patch('pages.settings_page.load_user_config',
                        return_value=cfg), \
             mock.patch('ocr_recognizer.reset_ocr_instance'), \
             mock.patch('ocr_recognizer.check_engine_available',
                        return_value=True), \
             mock.patch('qfluentwidgets.InfoBar.success'), \
             mock.patch('qfluentwidgets.InfoBar.warning'):
            page._switch_ocr_engine_to_easy()
        self.assertEqual(write.call_args_list,
                         [mock.call({'ocr_engine': 'easy'})])
        self.assertEqual(page._current_ocr_engine(), 'easy')
        self.assertEqual(saved, [1])
        self.assertEqual(changed, [], '同一次切换不该让主窗口重建两次')

    @staticmethod
    def _fake_bar():
        """InfoBar 的替身必须是真 QWidget，按钮才能以它为 parent。"""
        from PySide6.QtWidgets import QFrame

        class _Bar(QFrame):
            def __init__(self):
                super().__init__()
                self.widgets = []

            def addWidget(self, widget):
                self.widgets.append(widget)

        return _Bar()

    def test_download_finished_warns_when_engine_dormant(self):
        import ocr_models
        page = self._page()
        self.addCleanup(page.close)
        self._set_engine(page, 'windows')
        with mock.patch('ocr_recognizer.reset_ocr_instance'), \
             mock.patch.object(page, '_after_ocr_model_change'), \
             mock.patch.object(page, '_suggest_language_key',
                               return_value=None), \
             mock.patch.object(ocr_models, 'installed_languages',
                               return_value=[]), \
             mock.patch.object(ocr_models, 'detect_local_models',
                               return_value={'resolved_dir': ''}), \
             mock.patch('qfluentwidgets.InfoBar.success',
                         return_value=self._fake_bar()) as success, \
             mock.patch('qfluentwidgets.InfoBar.warning',
                        return_value=self._fake_bar()) as warning:
            page._on_ocr_models_downloaded(['japanese_g2.pth'])
        self.assertTrue(warning.called)
        self.assertFalse(success.called,
                         'Windows 引擎下弹「已就绪」就是骗用户')


if __name__ == '__main__':
    unittest.main()
