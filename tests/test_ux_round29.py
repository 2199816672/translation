#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 29 轮：EasyOCR 其他语言模型的软件内下载。

覆盖三件事，全都不依赖网络：
1. 官方清单：文件名 / URL / md5 与本机 easyocr/config.py 交叉校验，所有
   支持的语言都能找到对应模型，共用模型只下一次；
2. 下载行为：本地假 zip + 假 HTTP 响应，验证 md5 校验后才原子落盘、
   断点续传、忽略 Range 时从头写、多源回退、取消保留半成品、坏包不落盘；
3. 生效链路：设置页按钮 / 对话框 / 主窗口重建信号的源码契约，加上真实
   PySide6 离屏构造与点击断言（有 Qt 时才跑）。

下载地址本身在 2026-12-09 用真实网络实测过：ghfast.top 完整下完
japanese_g2.zip 且 .pth 的 md5 与官方一致；这里不联网也能锁住逻辑。
"""
from __future__ import annotations

import hashlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as app_config
import ocr_model_download as dl
import ocr_models


def _src(name):
    return (ROOT / name).read_text(encoding='utf-8')


def _zip_bytes(filename, payload):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(filename, payload)
    return buf.getvalue()


def _entry(filename='fake.pth', payload=b'model-data' * 64,
           zip_name='fake.zip'):
    return {
        'file': filename, 'zip': zip_name, 'tag': 'v-test',
        'md5': hashlib.md5(payload).hexdigest(), 'size': 42,
        'title': '测试模型', 'langs': (), 'note': '',
    }


class _Resp:
    """最小 HTTP 响应桩：支持 with / headers / read。"""

    def __init__(self, data, status=200, extra_headers=None):
        self.buf = io.BytesIO(data)
        self.status = status
        self.headers = {'Content-Length': str(len(data))}
        self.headers.update(extra_headers or {})

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self.buf.read(size)


def _opener(data, status=200, extra_headers=None):
    return lambda _req, timeout=None: _Resp(data, status, extra_headers)


def _run(directory, entry, data, **kwargs):
    kwargs.setdefault('urls_for', lambda _e: ['https://example.invalid/fake.zip'])
    kwargs.setdefault('ensure_detection', False)
    return dl.download_models(
        [entry], target_dir=directory, opener=_opener(data), **kwargs)


class OfficialCatalogTests(unittest.TestCase):
    """清单必须和 EasyOCR 官方一致，别再出现「猜出来的文件名」。"""

    def test_every_supported_language_has_an_official_model(self):
        files = {item['file'] for item in dl.MODEL_FILES}
        for code, name in ocr_models._LANG_MODELS.items():
            with self.subTest(code=code):
                self.assertIn(name, files)
                self.assertIsNotNone(dl.entry_for_language(code))
                self.assertEqual(dl.entry_for_language(code)['file'], name)

    def test_all_official_files_are_covered(self):
        files = {item['file'] for item in dl.MODEL_FILES}
        self.assertIn(dl.DETECTION_FILE, files)
        self.assertEqual(len(files), len(dl.MODEL_FILES))
        for item in dl.MODEL_FILES:
            with self.subTest(file=item['file']):
                self.assertTrue(item['file'].endswith('.pth'))
                self.assertEqual(len(item['md5']), 32)
                self.assertTrue(dl.official_url(item).startswith(
                    'https://github.com/JaidedAI/EasyOCR/releases/download/'))
                self.assertTrue(dl.official_url(item).endswith(
                    '/' + item['zip']))
                self.assertGreater(item['size'], 0)

    def test_urls_and_md5_match_local_easyocr_config(self):
        try:
            import easyocr
            from easyocr import config as easy_config
        except Exception:
            self.skipTest('本机未安装 easyocr，跳过官方配置交叉校验')
        official = {}
        for group in ('gen1', 'gen2'):
            for item in easy_config.recognition_models[group].values():
                official[item['filename']] = item
        for item in easy_config.detection_models.values():
            official[item['filename']] = item
        for item in dl.MODEL_FILES:
            with self.subTest(file=item['file']):
                ref = official.get(item['file'])
                self.assertIsNotNone(ref, '官方配置里没有这个文件名')
                self.assertEqual(item['md5'], ref['md5sum'])
                self.assertEqual(dl.official_url(item), ref['url'])

    def test_shared_models_are_downloaded_once_and_detection_comes_first(self):
        items = dl.entries_for_languages(['fr', 'de', 'es', 'pt', 'it', 'vi'])
        self.assertEqual(items[0]['file'], dl.DETECTION_FILE)
        self.assertEqual([i['file'] for i in items],
                         [dl.DETECTION_FILE, 'latin_g2.pth'])
        ja = dl.entries_for_languages(['ja', 'en'])
        self.assertEqual([i['file'] for i in ja],
                         [dl.DETECTION_FILE, 'japanese_g2.pth',
                          'english_g2.pth'])

    def test_mirror_first_and_official_kept(self):
        urls = dl.download_urls(dl.entry_for_language('ja'))
        self.assertEqual(urls[1], dl.official_url(dl.entry_for_language('ja')))
        self.assertTrue(urls[0].startswith('https://ghfast.top/'))
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual(urls[0].replace(dl.MIRROR_PREFIXES[0], ''), urls[1])

    def test_language_helpers(self):
        self.assertEqual(dl.languages_for_files(
            ['japanese_g2.pth', 'latin_g2.pth', 'craft_mlt_25k.pth']),
            ['ja', 'fr', 'de', 'es', 'pt', 'it', 'vi'])
        self.assertIn(('japanese_g2.pth', 'ja'),
                      dl.single_language_files(['japanese_g2.pth']))
        self.assertNotIn('latin_g2.pth',
                         [name for name, _code in
                          dl.single_language_files(['latin_g2.pth'])])

    def test_every_downloadable_language_can_be_selected(self):
        langs = {code for item in dl.MODEL_FILES for code in item['langs']}
        selectable = {langs[0] for _key, (_label, langs) in
                      app_config.OCR_LANGUAGE_PRESETS.items()
                      if langs}
        for code in langs:
            with self.subTest(code=code):
                self.assertIn(code, selectable,
                              '模型能下但设置页没有对应的识别语言可选')


class DownloadBehaviorTests(unittest.TestCase):
    """本地假 zip + 假响应：不联网也能验证整套下载 / 校验 / 续传逻辑。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.payload = b'official-model-bytes' * 128
        self.entry = _entry(payload=self.payload)
        self.data = _zip_bytes(self.entry['file'], self.payload)

    def test_success_installs_verified_file_and_cleans_temp(self):
        result = _run(self.dir, self.entry, self.data)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual(result['target_dir'], os.path.abspath(self.dir))
        installed = Path(self.dir) / self.entry['file']
        self.assertEqual(installed.read_bytes(), self.payload)
        self.assertTrue(dl.is_installed(self.entry, self.dir))
        self.assertEqual(os.listdir(self.dir), [self.entry['file']])

    def test_already_verified_file_is_skipped(self):
        _run(self.dir, self.entry, self.data)
        result = _run(self.dir, self.entry, b'not even a zip')
        self.assertEqual(result['installed'], [])
        self.assertEqual(result['skipped'], [self.entry['file']])

    def test_bad_md5_never_overwrites_a_good_model(self):
        (Path(self.dir) / self.entry['file']).write_bytes(b'good' * 100)
        broken = _entry(payload=b'corrupted-model')
        broken['zip'] = self.entry['zip']
        # 官方 md5 与压缩包里的实际内容不一致：必须报错并丢弃
        data = _zip_bytes(self.entry['file'], b'totally-different-bytes')
        with self.assertRaises(dl.ModelDownloadError) as ctx:
            _run(self.dir, broken, data)
        self.assertIn('校验不通过', str(ctx.exception))
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         b'good' * 100)
        self.assertFalse(
            (Path(self.dir) / (self.entry['file'] + '.installing')).exists())

    def test_bad_zip_member_is_reported_in_chinese(self):
        data = _zip_bytes('some_other.pth', self.payload)
        with self.assertRaises(dl.ModelDownloadError) as ctx:
            _run(self.dir, self.entry, data)
        self.assertIn('压缩包里没有', str(ctx.exception))

    def test_cancel_keeps_part_file_and_does_not_install(self):
        part = Path(self.dir) / (self.entry['zip'] + '.part')
        part.write_bytes(self.data[:100])
        cancel = dl.cancel_event()
        cancel.set()
        with self.assertRaises(dl.ModelDownloadCancelled):
            dl.download_models(
                [self.entry], target_dir=self.dir,
                opener=_opener(self.data), cancel=cancel,
                urls_for=lambda _e: ['https://example.invalid/fake.zip'],
                ensure_detection=False)
        self.assertEqual(part.read_bytes(), self.data[:100])
        self.assertFalse((Path(self.dir) / self.entry['file']).exists())

    def test_range_resume_appends_only_remaining_bytes(self):
        part = Path(self.dir) / (self.entry['zip'] + '.part')
        # 用中点切分，别写死 300：假 zip 高度可压缩，写死会切出空尾巴，
        # 测试看起来过了其实根本没验证追加。
        split = len(self.data) // 2
        head = self.data[:split]
        part.write_bytes(head)
        headers = {'Content-Range':
                   f'bytes {split}-{len(self.data) - 1}/{len(self.data)}'}
        result = dl.download_models(
            [self.entry], target_dir=self.dir,
            opener=_opener(self.data[split:], status=206,
                           extra_headers=headers),
            urls_for=lambda _e: ['https://example.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         self.payload)
        self.assertFalse(part.exists())

    def test_server_ignoring_range_rewrites_from_start(self):
        part = Path(self.dir) / (self.entry['zip'] + '.part')
        part.write_bytes(b'garbage-prefix')
        result = dl.download_models(
            [self.entry], target_dir=self.dir,
            opener=_opener(self.data, status=200),
            urls_for=lambda _e: ['https://example.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         self.payload)

    def test_fake_206_from_zero_rewrites_instead_of_appending(self):
        part = Path(self.dir) / (self.entry['zip'] + '.part')
        part.write_bytes(b'garbage-prefix')
        # 代理声称 206，却从 0 开始发整个文件：按 Content-Range 对齐，
        # 不能把整包追加到旧的垃圾后面（那样 zip 永远校验不过）。
        headers = {'Content-Range':
                   f'bytes 0-{len(self.data) - 1}/{len(self.data)}'}
        result = dl.download_models(
            [self.entry], target_dir=self.dir,
            opener=_opener(self.data, status=206, extra_headers=headers),
            urls_for=lambda _e: ['https://example.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         self.payload)

    def test_206_with_earlier_start_truncates_part(self):
        part = Path(self.dir) / (self.entry['zip'] + '.part')
        split = len(self.data) // 2
        part.write_bytes(self.data[:split] + b'stray-tail')
        headers = {'Content-Range':
                   f'bytes {split}-{len(self.data) - 1}/{len(self.data)}'}
        result = dl.download_models(
            [self.entry], target_dir=self.dir,
            opener=_opener(self.data[split:], status=206,
                           extra_headers=headers),
            urls_for=lambda _e: ['https://example.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         self.payload)

    def test_partial_install_is_reported_on_failure(self):
        good = dict(self.entry)
        bad = _entry(filename='bad.pth', payload=b'bad-model')
        bad['zip'] = 'bad.zip'
        bad['md5'] = '0' * 32          # 强制 md5 校验失败
        bad_data = _zip_bytes('bad.pth', b'bad-model')

        def opener(req, timeout=None):
            return _Resp(self.data if 'fake.zip' in req.full_url else bad_data)

        with self.assertRaises(dl.ModelDownloadError) as ctx:
            dl.download_models(
                [good, bad], target_dir=self.dir, opener=opener,
                urls_for=lambda e: ['https://example.invalid/' + e['zip']],
                ensure_detection=False)
        self.assertEqual(getattr(ctx.exception, 'installed', None),
                         ['fake.pth'])
        self.assertTrue((Path(self.dir) / 'fake.pth').exists())
        self.assertFalse((Path(self.dir) / 'bad.pth').exists())

    def test_cancel_reports_partial_install(self):
        good = dict(self.entry)
        bad = _entry(filename='bad.pth', payload=b'bad-model')
        bad['zip'] = 'bad.zip'
        cancel = dl.cancel_event()

        def on_stage(index, _total, _label):
            if index == 2:
                cancel.set()

        with self.assertRaises(dl.ModelDownloadCancelled) as ctx:
            dl.download_models(
                [good, bad], target_dir=self.dir, cancel=cancel,
                opener=_opener(self.data), on_stage=on_stage,
                urls_for=lambda e: ['https://example.invalid/' + e['zip']],
                ensure_detection=False)
        self.assertEqual(getattr(ctx.exception, 'installed', None),
                         ['fake.pth'])

    def test_206_without_content_range_rewrites_from_start(self):
        part = Path(self.dir) / (self.entry['zip'] + '.part')
        part.write_bytes(b'garbage-prefix')
        result = dl.download_models(
            [self.entry], target_dir=self.dir,
            opener=_opener(self.data, status=206),
            urls_for=lambda _e: ['https://example.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         self.payload)

    def test_broken_content_falls_back_to_next_source(self):
        calls = []

        def opener(req, timeout=None):
            calls.append(req.full_url)
            return _Resp(b'<html>proxy error page</html>'
                         if 'bad' in req.full_url else self.data)

        result = dl.download_models(
            [self.entry], target_dir=self.dir, opener=opener,
            urls_for=lambda _e: ['https://bad.invalid/fake.zip',
                                 'https://good.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['installed'], [self.entry['file']])
        self.assertEqual((Path(self.dir) / self.entry['file']).read_bytes(),
                         self.payload)
        self.assertFalse(
            (Path(self.dir) / (self.entry['zip'] + '.part')).exists())

    def test_broken_content_part_is_discarded(self):
        with self.assertRaises(dl.ModelDownloadError) as ctx:
            dl.download_models(
                [self.entry], target_dir=self.dir,
                opener=_opener(b'<html>proxy error page</html>'),
                urls_for=lambda _e: ['https://bad.invalid/fake.zip'],
                ensure_detection=False)
        self.assertIn('解压失败', str(ctx.exception))
        # 留着坏 .part 会让以后每次续传往它后面追加，永远校验不过
        self.assertFalse(
            (Path(self.dir) / (self.entry['zip'] + '.part')).exists())
        self.assertFalse((Path(self.dir) / self.entry['file']).exists())

    def test_failing_source_falls_back_to_next_one(self):
        calls = []

        def opener(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise OSError('connection reset')
            return _Resp(self.data)

        result = dl.download_models(
            [self.entry], target_dir=self.dir, opener=opener,
            urls_for=lambda _e: ['https://mirror-a.invalid/fake.zip',
                                 'https://mirror-b.invalid/fake.zip'],
            ensure_detection=False)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['installed'], [self.entry['file']])

    def test_all_sources_failing_gives_actionable_chinese_error(self):
        def opener(_req, timeout=None):
            raise TimeoutError('timed out')

        with self.assertRaises(dl.ModelDownloadError) as ctx:
            dl.download_models(
                [self.entry], target_dir=self.dir, opener=opener,
                urls_for=lambda _e: ['https://mirror-a.invalid/fake.zip',
                                     'https://mirror-b.invalid/fake.zip'],
                ensure_detection=False)
        text = str(ctx.exception)
        self.assertIn('连接超时', text)
        self.assertIn('打开官方模型页', text)
        self.assertIn('自动续传', text)

    def test_batch_deduplicates_and_auto_adds_detection(self):
        # 假 zip 里的载荷不可能匹配官方 md5，因此用「文件名保持官方、
        # md5 换成假载荷」的副本；自动补检测模型时也要用同一份副本。
        japanese = dict(dl.entry_for_language('ja'))
        detection = dict(dl.MODEL_FILES[0])
        payloads = {
            japanese['file']: b'jp-model',
            detection['file']: b'detector-model',
        }
        for entry in (japanese, detection):
            entry['md5'] = hashlib.md5(payloads[entry['file']]).hexdigest()
        by_file = dict(dl._BY_FILE)
        by_file[detection['file']] = detection
        seen = []

        def opener(req, timeout=None):
            name = ('craft_mlt_25k.pth' if 'craft' in req.full_url
                    else 'japanese_g2.pth')
            seen.append(name)
            return _Resp(_zip_bytes(name, payloads[name]))

        with mock.patch.object(dl, '_BY_FILE', by_file):
            result = dl.download_models(
                [japanese, dict(japanese)], target_dir=self.dir,
                opener=opener,
                urls_for=lambda e: ['https://example.invalid/' + e['zip']],
                on_stage=lambda i, n, label: None)
        self.assertEqual(seen, ['craft_mlt_25k.pth', 'japanese_g2.pth'])
        self.assertEqual(result['installed'],
                         ['craft_mlt_25k.pth', 'japanese_g2.pth'])


class LocalStatusTests(unittest.TestCase):
    """状态显示按「本机所有已下载语言」，而不是只看默认中英预设。"""

    def test_installed_languages_and_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / dl.DETECTION_FILE).write_bytes(b'detect')
            (Path(directory) / 'japanese_g2.pth').write_bytes(b'jp')
            with mock.patch.object(ocr_models, 'active_model_dir',
                                   return_value=directory):
                self.assertEqual(ocr_models.installed_languages(directory),
                                 ['ja'])
                rows = {row['file']: row for row in dl.model_rows()}
                self.assertTrue(rows['japanese_g2.pth']['ready'])
                self.assertFalse(rows['korean_g2.pth']['ready'])
                self.assertIn('都已就位', dl.language_hint(['ja']))
                self.assertIn('还缺', dl.language_hint(['ko', 'en']))

    def test_detection_missing_means_no_language_is_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'japanese_g2.pth').write_bytes(b'jp')
            self.assertEqual(ocr_models.installed_languages(directory), [])


class SourceContractTests(unittest.TestCase):
    """下载完必须重建主窗口识别器，说明文案不能还写着「只能手动下载」。"""

    def test_settings_page_wires_download_and_rebuild(self):
        src = _src('pages/settings_page.py')
        for token in ('ocr_models_changed = Signal()',
                      'def _show_ocr_model_download(self):',
                      'OCRModelDownloadDialog(',
                      'download_finished.connect(',
                      'def _on_ocr_models_downloaded(self, installed, '
                      'completed=True):',
                      'self.ocr_models_changed.emit()',
                      'reset_ocr_instance()',
                      '下载语言模型…',
                      'def _apply_ocr_language_key(self, key):',
                      'installed_languages('):
            with self.subTest(token=token):
                self.assertIn(token, src)

    def test_main_window_rebuilds_after_model_download(self):
        src = _src('main_window.py')
        self.assertIn(
            'self.settings.ocr_models_changed.connect(self._init_ocr_async)',
            src)

    def test_frozen_build_collects_new_modules(self):
        src = _src('build_exe.py')
        self.assertIn('"ocr_model_download"', src)
        self.assertIn('"pages.ocr_model_dialog"', src)

    def test_hints_document_in_app_download(self):
        for text in (ocr_models.manual_download_hint(),
                     ocr_models.engine_catalog_text()):
            self.assertIn('下载语言模型…', text)
            self.assertIn('升级', text)
            self.assertIn('无需重新下载', text)
        self.assertIn('下载语言模型…', _src('pages/settings_page.py'))

    def test_new_presets_resolve_engine_fallback(self):
        import ocr_recognizer
        with mock.patch.object(ocr_models, 'available_languages',
                               return_value=['ch_sim', 'en']), \
             mock.patch.object(ocr_recognizer, 'windows_has_language',
                               return_value=True):
            self.assertEqual(
                ocr_recognizer.resolve_ocr_engine('easy', ['pt', 'en']),
                'windows')
        with mock.patch.object(ocr_models, 'available_languages',
                               return_value=['pt', 'en']):
            self.assertEqual(
                ocr_recognizer.resolve_ocr_engine('easy', ['pt', 'en']),
                'easy')

    def test_dialog_has_cancel_and_official_page_fallback(self):
        src = _src('pages/ocr_model_dialog.py')
        for token in ('def _on_download_clicked(self):', '取消下载',
                      'def closeEvent(self, event):', 'MODEL_HUB_URL',
                      'download_models(', 'refresh_rows()'):
            with self.subTest(token=token):
                self.assertIn(token, src)

    def test_partial_install_and_busy_guard_contract(self):
        engine = _src('ocr_model_download.py')
        dialog = _src('pages/ocr_model_dialog.py')
        settings = _src('pages/settings_page.py')
        self.assertIn('exc.installed = list(installed)', engine)
        self.assertIn('Content-Range', engine)
        self.assertIn('download_finished = Signal(list, bool)', dialog)
        self.assertIn('if ok or installed:', dialog)
        self.assertIn("getattr(dlg, '_busy', False)", settings)
        self.assertIn('def _on_ocr_models_downloaded(self, installed, '
                      'completed=True):', settings)


try:
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication, QMessageBox
    import qfluentwidgets, numpy  # noqa: F401  半装依赖的解释器要整体跳过
    HAS_QT = True
except Exception:                                # 非 3.11 / 无 PySide6 环境
    HAS_QT = False


@unittest.skipUnless(HAS_QT, '真实 PySide6 仅在 Python 3.11 可用')
class QtSmokeTests(unittest.TestCase):
    """离屏真实构造：对话框能开、默认勾选当前语言、下载完通知生效。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _dialog(self, language='ja'):
        from pages.ocr_model_dialog import OCRModelDownloadDialog
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(ocr_models, 'active_model_dir',
                                    return_value=tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        dlg = OCRModelDownloadDialog({'ocr_language': language})
        self.addCleanup(dlg.close)
        return dlg

    def test_dialog_lists_every_model_and_checks_current_language(self):
        dlg = self._dialog('ja')
        self.assertEqual(dlg.table.rowCount(), len(dl.MODEL_FILES))
        picked = {row['file'] for row in dlg.selected_entries()}
        self.assertIn('japanese_g2.pth', picked)
        self.assertIn(dl.DETECTION_FILE, picked)
        self.assertNotIn('korean_g2.pth', picked)
        self.assertIn('当前识别语言需要', dlg.hint_label.text())
        self.assertIn('下载目录：', dlg.hint_label.text())

    def test_done_emits_install_signal_and_reports_status(self):
        dlg = self._dialog('ja')
        got = []
        dlg.download_finished.connect(
            lambda files, completed: got.append((list(files), completed)))
        dlg._busy = True
        dlg._cancel = dl.cancel_event()
        dlg._on_done(True, '下载完成',
                     {'installed': ['japanese_g2.pth'], 'skipped': []})
        self.assertEqual(got, [(['japanese_g2.pth'], True)])
        self.assertIn('下载完成', dlg.status_label.text())
        self.assertFalse(dlg._busy)

    def test_partial_failure_still_notifies_settings(self):
        dlg = self._dialog('ja')
        got = []
        dlg.download_finished.connect(
            lambda files, completed: got.append((list(files), completed)))
        dlg._busy = True
        dlg._cancel = dl.cancel_event()
        dlg._on_done(False, '连接超时',
                     {'installed': ['craft_mlt_25k.pth']})
        self.assertEqual(got, [(['craft_mlt_25k.pth'], False)])
        self.assertIn('下载失败', dlg.status_label.text())
        self.assertIn('craft_mlt_25k.pth', dlg.status_label.text())
        self.assertIn('打开官方模型页', dlg.status_label.text())

    def test_failure_shows_actionable_fallback(self):
        dlg = self._dialog('ja')
        got = []
        dlg.download_finished.connect(
            lambda files, completed: got.append((list(files), completed)))
        dlg._busy = True
        dlg._cancel = dl.cancel_event()
        dlg._on_done(False, '连接超时', {})
        self.assertEqual(got, [])
        self.assertIn('下载失败', dlg.status_label.text())
        self.assertIn('打开官方模型页', dlg.status_label.text())

    def test_settings_page_has_button_and_rebuild_signal(self):
        from pages.settings_page import SettingsPage
        with mock.patch('pages.settings_page.save_user_config',
                        return_value=True), \
             mock.patch.object(QMessageBox, 'question',
                               return_value=QMessageBox.StandardButton.No), \
             mock.patch.object(QMessageBox, 'information',
                               return_value=None):
            page = SettingsPage()
        self.addCleanup(page.close)
        self.assertTrue(hasattr(page, 'ocr_lang_download_btn'))
        self.assertTrue(hasattr(page, 'ocr_models_changed'))
        with tempfile.TemporaryDirectory() as empty, \
                mock.patch.object(ocr_models, 'active_model_dir',
                                  return_value=empty):
            # 走真实按钮点击，确认入口不只是「代码里有个方法」
            page.ocr_lang_download_btn.click()
            page._show_ocr_model_download()
        dlg = getattr(page, '_ocr_model_dialog', None)
        self.assertIsNotNone(dlg)
        self.assertTrue(dlg.isVisible())
        self.assertGreater(dlg.table.rowCount(), 5)
        # 下英文模型时别把「自动识别」忽悠成纯英文；下日文才建议切过去
        page._cfg = {'ocr_language': 'auto'}
        self.assertIsNone(page._suggest_language_key(['english_g2.pth']))
        self.assertEqual(
            page._suggest_language_key(['japanese_g2.pth'])[0], 'ja')
        seen = []
        page.ocr_models_changed.connect(lambda: seen.append(1))
        with mock.patch('ocr_recognizer.reset_ocr_instance'), \
             mock.patch.object(page, '_after_ocr_model_change'), \
             mock.patch.object(page, '_suggest_language_key',
                               return_value=None), \
             mock.patch('qfluentwidgets.InfoBar.success') as bar:
            page._on_ocr_models_downloaded(['japanese_g2.pth'])
        self.assertEqual(seen, [1])


if __name__ == '__main__':
    unittest.main()
