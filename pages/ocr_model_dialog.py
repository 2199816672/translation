#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""设置页「下载语言模型」对话框：列出 EasyOCR 官方模型、勾选后一键下载。

只负责交互与进度，下载/校验/落盘全部交给 ``ocr_model_download``（纯标准
库），后台线程只通过 Qt 信号回主线程改 UI；下载完由 ``download_finished``
通知设置页刷新状态并重建识别器，避免「下完了却还在用旧引擎」。
"""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

import ocr_model_download
import ocr_models
from config import get_ocr_languages, load_user_config
from theme import Palette

OK_COLOR = '#4ade80'
WARN_COLOR = '#eab308'
ERR_COLOR = '#e5635f'
MUTED_COLOR = '#71717a'
MODEL_HUB_URL = 'https://www.jaided.ai/easyocr/modelhub/'


class OCRModelDownloadDialog(QDialog):
    """非模态窗口：下载中可以取消，关窗会中断后台下载并保留续传文件。"""

    _sig_progress = Signal(str, int, int)
    _sig_stage = Signal(int, int, str)
    _sig_done = Signal(bool, str, object)
    # (本次已校验落盘的模型文件, 是否全部完成)：中途失败也要通知设置页
    # 刷新并重建识别器，否则前面下好的模型看起来没生效。
    download_finished = Signal(list, bool)
    # 用户点「切换到 EasyOCR」：写盘与生效统一交给设置页，避免两处各写一次
    engine_changed = Signal()

    def __init__(self, cfg=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("下载 EasyOCR 识别模型 · 其他语言")
        self.setMinimumWidth(660)
        self.resize(700, 520)
        self.setObjectName("ocrModelDownloadDialog")
        self._cfg = cfg if cfg is not None else load_user_config()
        self._rows = []
        self._cancel = None
        self._busy = False
        self._thread = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(12)

        intro = QLabel(
            "这里直接下载 EasyOCR 官方语言模型，自动校验并放进当前读取的模型"
            "目录；模型不随安装包分发，升级也不会被删除。\n"
            "源文件来自官方 Release（国内走实测可用的加速镜像），"
            "下载中断可续传，取消不会留下损坏的模型。\n"
            "已存在的模型也能勾选：会重新按官方 md5 校验并覆盖，"
            "可用于修复手工放入的残缺文件。")
        intro.setWordWrap(True)
        intro.setObjectName("caption")
        outer.addWidget(intro)

        # 默认引擎是 Windows 系统自带 OCR，它不读 .pth：不提醒就让用户白下
        # 几百 MB。这条提示与「一键切换」按钮绑定，切换由设置页统一落盘。
        self.engine_notice = QLabel(self)
        self.engine_notice.setWordWrap(True)
        self.engine_notice.setStyleSheet(
            f"color: {WARN_COLOR}; padding: 8px 10px;"
            " border: 1px solid #6b5a1e; border-radius: 6px;")
        outer.addWidget(self.engine_notice)

        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)
        self.hint_label.setObjectName("caption")
        outer.addWidget(self.hint_label)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(
            ("下载", "模型 / 适用语言", "大小", "状态"))
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection)
        self.table.setAlternatingRowColors(True)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setColumnWidth(0, 52)
        outer.addWidget(self.table, 1)

        self.progress = QProgressBar(self)
        self.progress.setVisible(False)
        self.progress.setTextVisible(True)
        outer.addWidget(self.progress)

        self.status_label = QLabel("勾选需要的语言后点「下载所选」。")
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("caption")
        outer.addWidget(self.status_label)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.download_btn = QPushButton("下载所选", self)
        self.download_btn.setProperty("kind", "primary")
        self.download_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_btn.clicked.connect(self._on_download_clicked)
        row.addWidget(self.download_btn)
        self.page_btn = QPushButton("打开官方模型页", self)
        self.page_btn.setProperty("kind", "ghost")
        self.page_btn.setToolTip(
            "网络实在下不动时，用浏览器从官方页下载 .zip，解压出 .pth 后"
            "在设置页点「导入本地模型…」（模型目录以「打开模型文件夹」为准）")
        self.page_btn.clicked.connect(self._open_model_hub)
        row.addWidget(self.page_btn)
        self.switch_engine_btn = QPushButton("切换到 EasyOCR 引擎", self)
        self.switch_engine_btn.setProperty("kind", "primary")
        self.switch_engine_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.switch_engine_btn.setToolTip(
            "保存引擎设置并立即重建识别器；若组件未装好，设置页会提示点「安装」")
        self.switch_engine_btn.clicked.connect(
            lambda _checked=False: self.engine_changed.emit())
        row.addWidget(self.switch_engine_btn)
        row.addStretch(1)
        self.close_btn = QPushButton("关闭", self)
        self.close_btn.setProperty("kind", "ghost")
        self.close_btn.clicked.connect(self.close)
        row.addWidget(self.close_btn)
        outer.addLayout(row)

        self._sig_progress.connect(self._on_progress)
        self._sig_stage.connect(self._on_stage)
        self._sig_done.connect(self._on_done)
        self.refresh_rows()
        self.sync_engine_notice()

    # ── 数据 ────────────────────────────────────────────────

    def sync_engine_notice(self):
        """引擎不是 EasyOCR 时给出显眼提醒，别让用户下完才发现用不上。"""
        engine = str(self._cfg.get('ocr_engine') or 'windows')
        dormant = engine != 'easy'
        self.engine_notice.setVisible(dormant)
        self.switch_engine_btn.setVisible(dormant)
        if not dormant:
            self.engine_notice.setText("")
            return
        self.engine_notice.setText(
            "⚠ 当前 OCR 引擎是 Windows 系统自带，它不会读取这些 .pth 模型。"
            "下载后请点右边「切换到 EasyOCR 引擎」才会生效；若提示缺组件，"
            "再在设置页点「安装」装好引擎。也可以先切换再下载，少走一步。")

    def refresh_rows(self):
        """重新检测本机模型状态（下载完 / 用户手动放入文件后都会调用）。"""
        self._rows = ocr_model_download.model_rows()
        wanted_files = {
            item['file'] for item in
            ocr_model_download.entries_for_languages(
                get_ocr_languages(self._cfg)[0])
        }
        self.table.setRowCount(len(self._rows))
        for index, item in enumerate(self._rows):
            check = QTableWidgetItem("")
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable
                           | Qt.ItemFlag.ItemIsEnabled)
            check.setCheckState(
                Qt.CheckState.Checked
                if (not item['ready'] and item['file'] in wanted_files)
                else Qt.CheckState.Unchecked)
            self.table.setItem(index, 0, check)
            title = QTableWidgetItem(item['title'])
            title.setToolTip(self._row_tip(item))
            self.table.setItem(index, 1, title)
            self.table.setItem(
                index, 2, QTableWidgetItem(
                    ocr_models.human_size(item['size'])))
            state = QTableWidgetItem(
                "已就绪" if item['ready'] else "需下载")
            state.setToolTip(
                self._row_tip(item)
                + ("\n已在本机模型目录中" if item['ready'] else ""))
            self.table.setItem(index, 3, state)
            self.table.setRowHeight(index, 30)
        self._update_hint()

    def _row_tip(self, item):
        return (f"{item['title']}\n官方文件：{item['file']}\n"
                f"来源：{item['url']}\n{item.get('note') or ''}\n"
                "解压后会按官方 md5 校验，校验通过才放进模型目录")

    def _update_hint(self):
        try:
            text = ocr_model_download.language_hint(
                get_ocr_languages(self._cfg)[0])
        except Exception:
            text = ""
        ready = ocr_model_download.installed_languages()
        if ready:
            text += ("\n本机已下载：" + "、".join(
                ocr_models.language_label(code)
                for code in ready))
        # 明确告诉用户文件会落到哪个目录：自定义过模型目录时，避免
        # 「下完了却找不到 / 识别器读的是另一个目录」的困惑。
        text += "\n下载目录：" + str(ocr_models.active_model_dir())
        self.hint_label.setText(text)

    def selected_entries(self):
        picked = []
        for index, item in enumerate(self._rows):
            cell = self.table.item(index, 0)
            if cell is not None and cell.checkState() == Qt.CheckState.Checked:
                picked.append(item)
        return picked

    # ── 下载 ────────────────────────────────────────────────

    def _on_download_clicked(self):
        if self._busy:
            # 同一个按钮兼任「取消」：中断后 .part 保留，下次自动续传
            if self._cancel is not None:
                self._cancel.set()
            self.download_btn.setEnabled(False)
            self.download_btn.setText("正在取消…")
            self.status_label.setText("正在取消下载…已下载的部分会保留")
            return
        entries = self.selected_entries()
        if not entries:
            self.status_label.setText(
                "请先勾选要下载的模型；已就绪的模型不用重复下载。")
            self.status_label.setStyleSheet(f"color: {WARN_COLOR};")
            return
        total = sum(int(e.get('size') or 0) for e in entries)
        self._cancel = ocr_model_download.cancel_event()
        self._busy = True
        self.download_btn.setText("取消下载")
        self.download_btn.setToolTip("点这里立即中断；已下载部分下次自动续传")
        self.table.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status_label.setStyleSheet(f"color: {Palette.TEXT};")
        self.status_label.setText(
            f"准备下载 {len(entries)} 个模型，约 "
            f"{ocr_models.human_size(total)}…")
        self._thread = threading.Thread(
            target=self._work, args=(entries, self._cancel), daemon=True)
        self._thread.start()

    def _work(self, entries, cancel):
        """后台线程：只发信号，不碰任何 QWidget。"""
        sig_progress = self._sig_progress
        sig_stage = self._sig_stage
        sig_done = self._sig_done

        def emit(sig, *args):
            # 用户可能在下载中途关窗：Qt 对象销毁后 emit 会抛 RuntimeError，
            # 后台线程必须自己吞掉，不能打印一堆吓人的 traceback。
            try:
                sig.emit(*args)
            except RuntimeError:
                pass

        try:
            result = ocr_model_download.download_models(
                entries,
                on_progress=lambda done, total, label:
                    emit(sig_progress, str(label), int(done), int(total)),
                on_stage=lambda index, total, label:
                    emit(sig_stage, int(index), int(total), str(label)),
                cancel=cancel)
            emit(sig_done, True, "下载完成", result)
        except ocr_model_download.ModelDownloadCancelled as exc:
            emit(sig_done, False, "已取消下载",
                 {'installed': list(getattr(exc, 'installed', []) or [])})
        except Exception as exc:
            emit(sig_done, False, str(exc),
                 {'installed': list(getattr(exc, 'installed', []) or [])})

    @Slot(str, int, int)
    def _on_progress(self, label, done, total):
        if not self._busy:
            return
        if total > 0:
            pct = min(100, int(done) * 100 // int(total))
            self.progress.setValue(pct)
            self.status_label.setText(
                f"正在下载 {label} · "
                f"{ocr_models.human_size(done)} / "
                f"{ocr_models.human_size(total)}"
                f"（{pct}%）· 可点「取消下载」")
        else:
            self.progress.setRange(0, 0)
            self.status_label.setText(
                f"正在连接 {label} 的下载地址…（可点「取消下载」）")

    @Slot(int, int, str)
    def _on_stage(self, index, total, label):
        if not self._busy:
            return
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status_label.setText(
            f"({index}/{total}) 正在准备 {label}…")

    @Slot(bool, str, object)
    def _on_done(self, ok, message, result):
        cancelled = bool(self._cancel is not None and self._cancel.is_set())
        self._busy = False
        self._cancel = None
        # 下载期间用户可能在设置页/信息条上换过引擎；只更新引擎键，别把
        # 当前窗口的语言预设换成别的，否则刷新表格会莫名改掉默认勾选。
        try:
            self._cfg['ocr_engine'] = str(
                load_user_config().get('ocr_engine') or 'windows')
        except Exception:
            pass
        self.table.setEnabled(True)
        self.progress.setVisible(False)
        self.download_btn.setEnabled(True)
        self.download_btn.setText("下载所选")
        self.download_btn.setToolTip("")
        self.refresh_rows()
        self.sync_engine_notice()
        installed = list((result or {}).get('installed') or [])
        engine_note = (
            "；当前引擎仍是 Windows 系统自带 OCR，请点「切换到 EasyOCR 引擎」"
            "后这些模型才会被读取"
            if str(self._cfg.get('ocr_engine') or 'windows') != 'easy'
            else "；识别器会自动重建")
        if ok:
            skipped = list((result or {}).get('skipped') or [])
            self.progress.setValue(100)
            self.status_label.setStyleSheet(f"color: {OK_COLOR};")
            self.status_label.setText(
                "下载完成：" + ("、".join(installed) or "无需重新下载")
                + (f"；{len(skipped)} 个官方文件已就位，已跳过" if skipped
                   else "")
                + "。模型已放入当前读取目录" + engine_note + "。")
        elif cancelled or message == "已取消下载":
            self.status_label.setStyleSheet(f"color: {WARN_COLOR};")
            self.status_label.setText(
                "已取消下载 · 未完成的文件会保留，下次点「下载所选」自动续传；"
                + (f"本次已校验落盘 {len(installed)} 个模型{engine_note}。"
                   if installed else "没有留下损坏的模型。"))
        else:
            self.status_label.setStyleSheet(f"color: {ERR_COLOR};")
            self.status_label.setText(
                "下载失败：" + message
                + ("\n本次已校验落盘 " + "、".join(installed) + engine_note
                   + "；" if installed else "")
                + "\n可点「打开官方模型页」用浏览器下载，再在设置页点"
                  "「导入本地模型…」；已下载的部分下次会自动续传。")
            self.status_label.setToolTip(str(message))
        # 只要装了新文件就通知设置页：失败 / 取消时的部分成果同样要生效，
        # 完整成功时即使全部跳过也要刷新一次状态。
        if ok or installed:
            self.download_finished.emit(installed, bool(ok))

    def _open_model_hub(self):
        QDesktopServices.openUrl(QUrl(MODEL_HUB_URL))

    def closeEvent(self, event):
        """关窗时中断下载并短暂等后台线程退出，别让信号发给已销毁的窗口。"""
        if self._busy and self._cancel is not None:
            self._cancel.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        super().closeEvent(event)
