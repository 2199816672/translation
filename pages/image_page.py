#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图片文档处理页：去除水印 / 添加水印 / 文档工具，三段式现代工作台。

后台线程只做 Pillow / numpy 运算，结果一律经 Qt 信号回主线程；导出始终
生成新文件，绝不覆盖用户原图。参数改动会延迟自动预览，用户不必反复点按钮。
"""
import os
import threading

from PySide6.QtCore import Qt, Signal, QRect, QPoint, QSize, QTimer, QUrl
from PySide6.QtGui import (
    QColor, QDragEnterEvent, QDropEvent, QIcon, QImage, QKeySequence,
    QPainter, QPen, QPixmap, QDesktopServices, QShortcut,
)
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QProgressBar, QPushButton,
    QSlider, QVBoxLayout, QWidget,
)

from theme import Palette
from flow_layout import FlowLayout
import image_processing as ip
import ui_feedback
from hotkeys import display_hotkey, get_local_hotkeys, qt_key_sequence_text


class _HistoryEntry:
    """一步撤销/重做。橡皮擦只存笔刷覆盖的小块像素，避免整图快照吃内存。"""

    __slots__ = ('before', 'after', 'box', 'was_none')

    def __init__(self, before, after, box=None, was_none=False):
        self.before = before      # PIL.Image 或 None
        self.after = after        # PIL.Image 或 None
        self.box = box            # None 表示整图
        self.was_none = was_none  # 操作前没有结果图，撤销应回到原图

    @property
    def nbytes(self):
        def size(img):
            return img.width * img.height * 3 if img is not None else 0
        return size(self.before) + size(self.after)


class ImagePreview(QWidget):
    """等比预览 + 鼠标拖框 + 左原图/右结果滑动对比。

    选区坐标可换算回原图像素坐标；对比模式下鼠标改分割线，不再拖框，
    两种交互不会互相抢鼠标。
    """

    selectionChanged = Signal(object)
    brushStrokeFinished = Signal(list, int)   # (原图坐标点列表, 原图笔刷半径)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("imagePreview")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMinimumSize(360, 260)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)  # 让 Ctrl+Z 只在这里生效
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._image = None          # QImage，底层数据由 self._raw 持有
        self._raw = None            # QImage(bytes) 不复制内存，必须留引用
        self._pixmap = None
        self._original_size = None
        self._result_image = None
        self._result_raw = None
        self._sel = None            # QRect（显示坐标）
        self._drag_start = None
        self._dragging = False
        self._compare = False
        self._split = 0.5
        self._selection_enabled = True
        self._brush_mode = False
        self._brush_radius = 24           # 原图像素半径
        self._stroke = []                 # 显示坐标 QPoint
        self._cursor_pos = None

    def set_image(self, img):
        """接收 PIL.Image（RGB）；保留当前选区，便于切原图/结果后继续擦除。"""
        if img is None:
            self.clear()
            return
        rgb = img.convert('RGB')
        # QImage(bytes) 借用内存不复制：先落 self._raw，再替换旧图，
        # 否则 set_image 返回后底层 buffer 被回收，预览会花屏甚至崩溃。
        self._raw = rgb.tobytes()
        self._pixmap = QImage(self._raw, rgb.width, rgb.height,
                              rgb.width * 3, QImage.Format.Format_RGB888)
        self._image = self._pixmap
        self._original_size = rgb.size
        self.update()

    def set_result_image(self, img):
        self._result_image = None
        self._result_raw = None
        if img is not None:
            rgb = img.convert('RGB')
            self._result_raw = rgb.tobytes()
            self._result_image = QImage(
                self._result_raw, rgb.width, rgb.height, rgb.width * 3,
                QImage.Format.Format_RGB888)
        self.update()

    def set_compare_mode(self, enabled):
        self._compare = bool(enabled) and self._result_image is not None
        self._selection_enabled = not self._compare
        self._stroke = []
        self._dragging = False
        self._sync_cursor()
        self.update()

    def set_selection_enabled(self, enabled):
        self._selection_enabled = bool(enabled) and not self._compare
        self._sync_cursor()
        if not self._selection_enabled and not self._brush_mode:
            self._dragging = False
        self.update()

    def set_brush_mode(self, enabled):
        """开启后鼠标改为涂抹：拖框让位给笔刷，系统光标换成圆形笔刷。"""
        self._brush_mode = bool(enabled) and not self._compare
        self._dragging = False
        self._stroke = []
        self._cursor_pos = None
        if self._brush_mode:
            self._sel = None
            self.selectionChanged.emit(None)
        self._sync_cursor()
        self.update()

    def set_brush_radius(self, radius):
        try:
            self._brush_radius = int(max(2, min(400, int(radius))))
        except (TypeError, ValueError):
            self._brush_radius = 24
        self.update()

    def _display_radius(self):
        r = self._display_rect()
        if r.isEmpty() or not self._original_size:
            return float(self._brush_radius)
        return max(3.0, self._brush_radius * r.width()
                   / max(1, self._original_size[0]))

    def _stroke_points(self):
        """把显示坐标换算回原图坐标，供后台擦除与批量导出共用。"""
        r = self._display_rect()
        if r.isEmpty() or not self._original_size:
            return []
        sx = self._original_size[0] / r.width()
        sy = self._original_size[1] / r.height()
        return [((p.x() - r.left()) * sx, (p.y() - r.top()) * sy)
                for p in self._stroke]

    def _sync_cursor(self):
        if self._compare:
            self.setCursor(Qt.CursorShape.SplitHCursor)
        elif self._brush_mode:
            self.setCursor(Qt.CursorShape.BlankCursor)  # 画可见的圆形笔刷
        elif self._selection_enabled:
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def clear(self):
        self._image = None
        self._pixmap = None
        self._raw = None
        self._result_image = None
        self._result_raw = None
        self._original_size = None
        self._sel = None
        self._drag_start = None
        self._compare = False
        self._stroke = []
        self._dragging = False
        self._cursor_pos = None
        self.selectionChanged.emit(None)
        self.update()

    def _display_rect(self):
        if self._pixmap is None:
            return QRect()
        pw, ph = self._pixmap.width(), self._pixmap.height()
        if not pw or not ph:
            return QRect()
        scale = min(self.width() / pw, self.height() / ph)
        dw, dh = max(1, int(pw * scale)), max(1, int(ph * scale))
        return QRect((self.width() - dw) // 2, (self.height() - dh) // 2,
                     dw, dh)

    def original_box(self):
        """返回原图坐标 (x0, y0, x1, y1)，没有有效选区时返回 None。"""
        r = self._display_rect()
        if self._sel is None or r.isEmpty() or self._original_size is None:
            return None
        sel = self._sel.normalized().intersected(r)
        if sel.width() < 4 or sel.height() < 4:
            return None
        sx = self._original_size[0] / r.width()
        sy = self._original_size[1] / r.height()
        return ((sel.left() - r.left()) * sx, (sel.top() - r.top()) * sy,
                (sel.right() - r.left()) * sx, (sel.bottom() - r.top()) * sy)

    def clear_selection(self):
        self._sel = None
        self.selectionChanged.emit(None)
        self.update()

    def _draw_scaled(self, p, image, rect):
        scaled = image.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
        p.drawImage(QPoint(rect.left(), rect.top()), scaled)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(Palette.BG_INPUT))
        if self._pixmap is None:
            p.setPen(QColor(Palette.TEXT_DISABLED))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                       "导入图片后在这里预览，可直接拖框选中水印")
            p.end()
            return
        r = self._display_rect()
        if self._compare and self._result_image is not None:
            self._draw_scaled(p, self._result_image, r)
            cut = r.left() + int(r.width() * self._split)
            p.setClipRect(QRect(r.left(), r.top(), cut - r.left(), r.height()))
            self._draw_scaled(p, self._pixmap, r)
            p.setClipping(False)
            p.setPen(QPen(QColor(Palette.PRIMARY), 2))
            p.drawLine(cut, r.top(), cut, r.bottom())
            p.setBrush(QColor(Palette.SURFACE))
            p.setPen(QPen(QColor(Palette.PRIMARY), 1))
            cy = r.center().y()
            p.drawRoundedRect(cut - 13, cy - 17, 26, 34, 8, 8)
            p.setPen(QColor(Palette.TEXT_MUTED))
            p.drawText(QRect(cut - 13, cy - 12, 26, 24),
                       Qt.AlignmentFlag.AlignCenter, "⇄")
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QColor(Palette.TEXT_MUTED))
            p.drawText(QRect(r.left() + 8, r.top() + 8, 120, 22),
                       Qt.AlignmentFlag.AlignLeft, "原图")
            p.drawText(QRect(r.right() - 68, r.top() + 8, 60, 22),
                       Qt.AlignmentFlag.AlignRight, "结果")
            p.end()
            return
        self._draw_scaled(p, self._pixmap, r)
        if self._sel is not None and self._selection_enabled and not self._brush_mode:
            sel = self._sel.normalized().intersected(r)
            p.fillRect(sel, QColor(96, 165, 250, 55))
            p.setPen(QPen(QColor(96, 165, 250), 2))
            p.drawRect(sel)
        if self._brush_mode:
            dr = self._display_radius()
            # 已涂抹的轨迹：半透明圆头线，用户能立刻看清擦到了哪里
            if len(self._stroke) > 1:
                p.setPen(QPen(QColor(96, 165, 250, 105), int(max(2, dr * 2)),
                              Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                for a, b in zip(self._stroke, self._stroke[1:]):
                    p.drawLine(a, b)
            elif self._stroke:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(96, 165, 250, 70))
                p.drawEllipse(self._stroke[0], int(dr), int(dr))
            # 跟随鼠标的空心圆形笔刷；离开预览区就不画
            if self._cursor_pos is not None and r.contains(self._cursor_pos):
                p.setBrush(QColor(96, 165, 250, 38))
                p.setPen(QPen(QColor(Palette.PRIMARY), 1.5))
                p.drawEllipse(self._cursor_pos, int(dr), int(dr))
                p.setBrush(Qt.BrushStyle.NoBrush)
        p.end()

    def mousePressEvent(self, event):
        if self._pixmap is None or event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        if self._compare:
            r = self._display_rect()
            if r.width() > 0:
                self._split = float(min(1.0, max(0.0, (pos.x() - r.left()) / r.width())))
                self.update()
            return
        if self._brush_mode:
            self.setFocus()              # 确保松开后 Ctrl+Z 立刻可用
            self._stroke = [pos]
            self._dragging = True
            self.update()
            return
        if not self._selection_enabled:
            return
        self._drag_start = pos
        self._dragging = True
        self._sel = QRect(self._drag_start, self._drag_start)

    def mouseMoveEvent(self, event):
        if self._compare:
            if event.buttons() & Qt.MouseButton.LeftButton:
                r = self._display_rect()
                pos = event.position().toPoint()
                if r.width() > 0:
                    self._split = float(min(1.0, max(0.0, (pos.x() - r.left()) / r.width())))
                    self.update()
            return
        if self._brush_mode:
            pos = event.position().toPoint()
            self._cursor_pos = pos
            # 鼠标在窗口外松开时这里收不到 release：下一次只是移进来不能
            # 继续画，否则会把一段幽灵轨迹混进下一次笔画。
            if self._dragging and not (event.buttons()
                                       & Qt.MouseButton.LeftButton):
                self._dragging = False
                self._stroke = []
            if self._dragging:
                last = self._stroke[-1] if self._stroke else None
                step = max(3.0, self._display_radius() * 0.35)
                if last is None or (pos - last).manhattanLength() >= step:
                    self._stroke.append(pos)
                self.update()
            return
        if not self._dragging:
            return
        self._sel = QRect(self._drag_start, event.position().toPoint())
        self.update()

    def leaveEvent(self, event):
        if self._cursor_pos is not None:
            self._cursor_pos = None
            self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if (self._compare or not self._dragging
                or event.button() != Qt.MouseButton.LeftButton):
            return
        if self._brush_mode:
            self._dragging = False
            points = self._stroke_points()
            self._stroke = []
            self.update()
            if points:
                self.brushStrokeFinished.emit(points, self._brush_radius)
            return
        self._dragging = False
        self._sel = QRect(self._drag_start, event.position().toPoint()).normalized()
        box = self.original_box()
        if box is None:
            self.clear_selection()
        else:
            self.selectionChanged.emit(ip.clamp_box(box, self._original_size))
        self.update()


class ImagePage(QWidget):
    _sig_loaded = Signal(str, object)             # (路径, PIL.Image)
    _sig_preview_done = Signal(object, str, bool)  # (PIL.Image, 描述, 静默预览)
    # (擦除结果, 擦除前小块, 小块坐标, 操作前是否有结果图, 加载代号)
    _sig_erase_done = Signal(object, object, object, bool, int)
    _sig_batch_done = Signal(list, str)            # (输出路径列表, 目录)
    _sig_pdf_done = Signal(str)
    _sig_progress = Signal(int, int, str)
    _sig_failed = Signal(str, str)

    WM_COLORS = {
        '自动（按画面明暗）': None, '深灰': (75, 88, 115),
        '白色': (255, 255, 255), '红色': (200, 60, 60), '蓝色': (60, 110, 210),
    }
    WM_POSITIONS = ('center', 'center', 'top-right', 'bottom-right',
                   'top-left', 'bottom-left')
    WM_ANGLES = (-30, 0, -45, 30, -90)
    STRENGTHS = (0.6, 1.0, 1.4)
    ROTATIONS = (90, 180, -90, 5)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("imagePage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAcceptDrops(True)
        self._files = []
        self._current = None
        self._original = None
        self._result = None
        self._box = None
        self._show_result = False
        self._compare_mode = False
        self._out_dir = None
        self._busy = False
        self._silent_key = None
        self._brush_mode = False
        self._stroke_points = []
        self._undo_stack = []               # 每项 _HistoryEntry
        self._redo_stack = []
        self._history_limit = 30
        self._history_budget = 160 * 1024 * 1024  # 全局历史内存上限
        self._load_gen = 0                  # 切图/清空时让在途擦除结果作废
        self._undo_shortcut = None
        self._redo_shortcut = None
        self._group = ip.OPERATION_GROUPS[0][0]
        self._op_keys = ip.operations_in_group(self._group)
        self._sig_loaded.connect(self._on_loaded)
        self._sig_preview_done.connect(self._on_preview_done)
        self._sig_erase_done.connect(self._on_erase_done)
        self._sig_batch_done.connect(self._on_batch_done)
        self._sig_pdf_done.connect(self._on_pdf_done)
        self._sig_progress.connect(self._on_progress)
        self._sig_failed.connect(self._on_failed)
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(280)
        self._preview_timer.timeout.connect(self._auto_preview)
        self._build_ui()

    # ── UI ──────────────────────────────────────────────────

    def _btn(self, text, kind=None, parent=None):
        b = QPushButton(text, parent or self)
        if kind:
            b.setProperty("kind", kind)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        return b

    def _card(self, parent=None):
        f = QFrame(parent or self)
        f.setObjectName("card")
        return f

    def _label(self, text, parent=None, name="fieldLabel"):
        lab = QLabel(text, parent or self)
        lab.setObjectName(name)
        return lab

    def set_status(self, text, color=None):
        self.status_label.setText(text)
        if color:
            self.status_dot.setStyleSheet(f"color: {color}; font-size: 12px;")

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(26, 20, 26, 18)
        root.setSpacing(12)

        # 标题区：标题 + 副标题 + 状态胶囊
        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = self._label("图片文档处理", self, "pageTitle")
        subtitle = self._label("去水印 · 加水印 · 文档工具，导出永不覆盖原图",
                               self, "caption")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles)
        header.addStretch(1)
        pill = QFrame(self)
        pill.setObjectName("statusPill")
        pl = QHBoxLayout(pill)
        pl.setContentsMargins(10, 2, 12, 2)
        pl.setSpacing(6)
        self.status_dot = QLabel("●", pill)
        self.status_dot.setStyleSheet(f"color: {Palette.STOPPED}; font-size: 12px;")
        self.status_label = QLabel("等待图片", pill)
        self.status_label.setObjectName("statusPill")
        pl.addWidget(self.status_dot)
        pl.addWidget(self.status_label)
        header.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # 工具栏：导入 / 分段导航
        tool = self._card()
        bar = FlowLayout(tool, spacing=10, vspacing=8)
        bar.setContentsMargins(16, 12, 16, 12)
        self.select_btn = self._btn("选择图片", kind="primary")
        self.select_btn.clicked.connect(self._open_file_dialog)
        bar.addWidget(self.select_btn)
        self.clear_btn = self._btn("清空", kind="ghost")
        self.clear_btn.clicked.connect(self._on_clear)
        bar.addWidget(self.clear_btn)
        segment = QFrame(tool)
        segment.setObjectName("segmented")
        sr = QHBoxLayout(segment)
        sr.setContentsMargins(3, 3, 3, 3)
        sr.setSpacing(2)
        self.group_buttons = {}
        for key, name in ip.OPERATION_GROUPS:
            b = QPushButton(name, segment)
            b.setObjectName("segment")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c, k=key: self._on_group(k))
            sr.addWidget(b)
            self.group_buttons[key] = b
        self.group_buttons[self._group].setChecked(True)
        bar.addWidget(segment)
        bar.addStretch(1)
        bar.addWidget(self._label("可多选 / 拖拽导入 · PNG JPG BMP WEBP TIFF",
                                  tool, "caption"))
        root.addWidget(tool)

        body = QHBoxLayout()
        body.setSpacing(12)

        # 左：图片列表（带缩略图）
        list_card = self._card()
        list_card.setFixedWidth(188)
        lv = QVBoxLayout(list_card)
        lv.setContentsMargins(12, 12, 12, 12)
        lv.setSpacing(8)
        lv.addWidget(self._label("图片列表", list_card, "sectionTitle"))
        self.file_list = QListWidget(list_card)
        self.file_list.setIconSize(QSize(52, 52))
        self.file_list.setSpacing(4)
        self.file_list.currentRowChanged.connect(self._on_row_changed)
        lv.addWidget(self.file_list, 1)
        self.count_label = self._label("尚未导入图片", list_card, "caption")
        lv.addWidget(self.count_label)
        body.addWidget(list_card)

        # 中：预览 + 对比工具条
        preview_card = self._card()
        pv = QVBoxLayout(preview_card)
        pv.setContentsMargins(14, 12, 14, 12)
        pv.setSpacing(8)
        top_row = QHBoxLayout()
        self.preview_label = self._label("原图预览", preview_card, "sectionTitle")
        top_row.addWidget(self.preview_label)
        top_row.addStretch(1)
        self.file_info = self._label("—", preview_card, "caption")
        top_row.addWidget(self.file_info)
        pv.addLayout(top_row)
        self.preview = ImagePreview(preview_card)
        self.preview.selectionChanged.connect(self._on_selection)
        self.preview.brushStrokeFinished.connect(self._on_brush_stroke)
        pv.addWidget(self.preview, 1)

        toggle = QHBoxLayout()
        toggle.setSpacing(8)
        self.original_btn = self._btn("原图")
        self.original_btn.clicked.connect(lambda: self._toggle(False))
        toggle.addWidget(self.original_btn)
        self.result_btn = self._btn("结果")
        self.result_btn.clicked.connect(lambda: self._toggle(True))
        self.result_btn.setEnabled(False)
        toggle.addWidget(self.result_btn)
        self.compare_btn = self._btn("滑动对比", kind="ghost")
        self.compare_btn.clicked.connect(self._on_compare)
        self.compare_btn.setEnabled(False)
        toggle.addWidget(self.compare_btn)
        self.eraser_btn = self._btn("橡皮擦", kind="ghost")
        self.eraser_btn.setObjectName("eraserTool")
        self.eraser_btn.setCheckable(True)
        self.eraser_btn.setToolTip("像橡皮擦一样在图上涂抹水印；松开自动擦除")
        self.eraser_btn.clicked.connect(self._on_eraser_toggle)
        toggle.addWidget(self.eraser_btn)
        toggle.addStretch(1)
        self.undo_btn = self._btn("撤销", kind="ghost")
        self.undo_btn.setEnabled(False)
        self.undo_btn.clicked.connect(
            lambda: (self.undo(), self.preview.setFocus()))
        toggle.addWidget(self.undo_btn)
        self.redo_btn = self._btn("重做", kind="ghost")
        self.redo_btn.setEnabled(False)
        self.redo_btn.clicked.connect(
            lambda: (self.redo(), self.preview.setFocus()))
        toggle.addWidget(self.redo_btn)
        self.clear_sel_btn = self._btn("清除框选", kind="ghost")
        self.clear_sel_btn.clicked.connect(self.preview.clear_selection)
        toggle.addWidget(self.clear_sel_btn)
        pv.addLayout(toggle)
        self.progress = QProgressBar(preview_card)
        self.progress.setObjectName("thinBar")
        self.progress.setVisible(False)
        pv.addWidget(self.progress)
        body.addWidget(preview_card, 1)

        # 右：操作与参数
        ops = self._card()
        ops.setFixedWidth(306)
        ov = QVBoxLayout(ops)
        ov.setContentsMargins(14, 14, 14, 14)
        ov.setSpacing(9)
        ov.addWidget(self._label("处理操作", ops, "sectionTitle"))
        self.op_combo = QComboBox(ops)
        self.op_combo.setMaxVisibleItems(12)
        self.op_combo.currentIndexChanged.connect(self._sync_options)
        ov.addWidget(self.op_combo)
        self.op_hint = self._label("", ops, "caption")
        self.op_hint.setWordWrap(True)
        ov.addWidget(self.op_hint)

        self.strength_row = self._row(ops, "强度")
        self.strength_combo = QComboBox(self.strength_row)
        self.strength_combo.addItems(["轻柔", "标准（推荐）", "强力"])
        self.strength_combo.setCurrentIndex(1)
        self.strength_row.layout().addWidget(self.strength_combo, 1)
        ov.addWidget(self.strength_row)

        self.brush_panel = QFrame(ops)
        self.brush_panel.setObjectName("subPanel")
        bl = QVBoxLayout(self.brush_panel)
        bl.setContentsMargins(12, 8, 12, 8)
        bl.setSpacing(5)
        self.brush_hint = self._label(
            "按住鼠标在预览上涂抹水印，松开自动擦除；擦错可撤销",
            self.brush_panel, "caption")
        self.brush_hint.setWordWrap(True)
        bl.addWidget(self.brush_hint)
        brush_row = QWidget(self.brush_panel)
        br = QHBoxLayout(brush_row)
        br.setContentsMargins(0, 0, 0, 0)
        br.setSpacing(8)
        br.addWidget(self._label("笔刷大小", brush_row, "caption"))
        self.brush_size = QSlider(Qt.Orientation.Horizontal, brush_row)
        self.brush_size.setRange(8, 80)
        self.brush_size.setValue(24)
        self.brush_value = self._label("24 px", brush_row, "caption")
        self.brush_value.setFixedWidth(46)
        br.addWidget(self.brush_size, 1)
        br.addWidget(self.brush_value)
        bl.addWidget(brush_row)
        self.brush_size.valueChanged.connect(self._on_brush_size)
        self.brush_panel.setVisible(False)
        ov.addWidget(self.brush_panel)

        self.angle_row = self._row(ops, "角度")
        self.angle_combo = QComboBox(self.angle_row)
        self.angle_combo.addItems(["顺时针 90°", "180°", "逆时针 90°", "顺时针 5°"])
        self.angle_row.layout().addWidget(self.angle_combo, 1)
        ov.addWidget(self.angle_row)

        self.format_row = self._row(ops, "输出格式")
        self.format_combo = QComboBox(self.format_row)
        self.format_combo.addItems(["PNG", "JPG", "WEBP"])
        self.format_row.layout().addWidget(self.format_combo, 1)
        ov.addWidget(self.format_row)

        # 框选参数
        self.region_row = QWidget(ops)
        rv = QVBoxLayout(self.region_row)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(5)
        self.box_label = self._label("尚未框选水印区域", self.region_row, "caption")
        self.box_label.setWordWrap(True)
        rv.addWidget(self.box_label)
        self.region_only_cb = QCheckBox("只处理框选区域（水印只在一角）", self.region_row)
        rv.addWidget(self.region_only_cb)
        ov.addWidget(self.region_row)

        # 加水印参数面板
        self.wm_panel = QFrame(ops)
        self.wm_panel.setObjectName("subPanel")
        wv = QVBoxLayout(self.wm_panel)
        wv.setContentsMargins(12, 10, 12, 10)
        wv.setSpacing(7)
        wv.addWidget(self._label("水印内容", self.wm_panel, "caption"))
        self.wm_text = QLineEdit("仅供内部使用", self.wm_panel)
        self.wm_text.setPlaceholderText("输入水印文字，支持中文")
        self.wm_text.textChanged.connect(self._schedule_preview)
        wv.addWidget(self.wm_text)
        self.wm_layout = QComboBox(self.wm_panel)
        self.wm_layout.addItems(["平铺满版", "居中", "右上角", "右下角",
                                "左上角", "左下角"])
        self.wm_layout.currentIndexChanged.connect(self._schedule_preview)
        wv.addWidget(self.wm_layout)
        self.wm_color = QComboBox(self.wm_panel)
        self.wm_color.addItems(list(self.WM_COLORS))
        self.wm_color.currentIndexChanged.connect(self._schedule_preview)
        wv.addWidget(self.wm_color)
        self.wm_angle = QComboBox(self.wm_panel)
        self.wm_angle.addItems(["斜向 -30°", "水平", "斜向 -45°", "斜向 30°", "竖向"])
        self.wm_angle.currentIndexChanged.connect(self._schedule_preview)
        wv.addWidget(self.wm_angle)

        self.wm_size, self.wm_size_value = self._slider_row(
            wv, self.wm_panel, "字号", 16, 160, 48, " px")
        self.wm_opacity, self.wm_opacity_value = self._slider_row(
            wv, self.wm_panel, "不透明度", 5, 80, 28, "%")
        ov.addWidget(self.wm_panel)

        self.preview_btn = self._btn("预览效果", kind="primary", parent=ops)
        self.preview_btn.clicked.connect(self._on_preview)
        ov.addWidget(self.preview_btn)
        self.batch_btn = self._btn("批量处理并导出", kind="success", parent=ops)
        self.batch_btn.clicked.connect(self._on_batch)
        ov.addWidget(self.batch_btn)
        extra = FlowLayout(spacing=8, vspacing=6)
        self.save_btn = self._btn("保存当前结果", parent=ops)
        self.save_btn.clicked.connect(self._on_save_result)
        extra.addWidget(self.save_btn)
        self.pdf_btn = self._btn("合并为 PDF", kind="ghost", parent=ops)
        self.pdf_btn.clicked.connect(self._on_pdf)
        extra.addWidget(self.pdf_btn)
        self.open_dir_btn = self._btn("打开输出文件夹", kind="ghost", parent=ops)
        self.open_dir_btn.clicked.connect(self._on_open_dir)
        self.open_dir_btn.setEnabled(False)
        extra.addWidget(self.open_dir_btn)
        ov.addLayout(extra)
        ov.addStretch(1)
        body.addWidget(ops)
        root.addLayout(body, 1)

        footer = self._label(
            "推荐用「橡皮擦」：在预览上按住鼠标涂抹水印，松开即擦除，笔刷大小可调；"
            "擦错了按 Ctrl+Z 或点「撤销」，Ctrl+Y 重做。智能文档去水印仍会保护黑色正文。"
            "导出一律生成 _processed 新文件，原图永远不会被覆盖。", self, "caption")
        footer.setWordWrap(True)
        root.addWidget(footer)

        self._fill_op_combo()
        self._sync_options()
        self._sync_buttons()
        self.refresh_shortcuts()

    def _row(self, parent, title):
        w = QWidget(parent)
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        lay.addWidget(self._label(title, w))
        return w

    def _slider_row(self, container, parent, title, low, high, value, suffix):
        row = QWidget(parent)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        lay.addWidget(self._label(title, row, "caption"))
        slider = QSlider(Qt.Orientation.Horizontal, row)
        slider.setRange(low, high)
        slider.setValue(value)
        value_label = self._label(f"{value}{suffix}", row, "caption")
        value_label.setFixedWidth(46)
        lay.addWidget(slider, 1)
        lay.addWidget(value_label)
        slider.valueChanged.connect(
            lambda v, lab=value_label, s=suffix: lab.setText(f"{v}{s}"))
        slider.valueChanged.connect(self._schedule_preview)
        container.addWidget(row)
        return slider, value_label

    def _fill_op_combo(self):
        self.op_combo.blockSignals(True)
        self.op_combo.clear()
        self.op_combo.addItems([ip.OPERATIONS[k]['label'] for k in self._op_keys])
        self.op_combo.blockSignals(False)

    # ── 分段导航 / 参数联动 ─────────────────────────────────

    def _on_group(self, key):
        if key == self._group:
            self.group_buttons[key].setChecked(True)
            return
        self._group = key
        for k, b in self.group_buttons.items():
            b.setChecked(k == key)
        self._op_keys = ip.operations_in_group(key)
        self._fill_op_combo()
        if key != 'remove' and self.eraser_btn.isChecked():
            self.eraser_btn.setChecked(False)
            self._brush_mode = False
            self.brush_panel.setVisible(False)
            self.preview.set_brush_mode(False)
        self._sync_options()
        if key == 'add':
            self._schedule_preview()

    def _sync_buttons(self):
        has = self._original is not None
        for b in (self.preview_btn, self.batch_btn, self.pdf_btn,
                  self.clear_btn, self.clear_sel_btn):
            b.setEnabled(has and not self._busy)
        self.result_btn.setEnabled(self._result is not None)
        self.compare_btn.setEnabled(self._result is not None)
        self.save_btn.setEnabled(self._result is not None and not self._busy)
        self.open_dir_btn.setEnabled(bool(self._out_dir and
                                          os.path.isdir(self._out_dir)))
        self.undo_btn.setEnabled(bool(self._undo_stack) and not self._busy)
        self.redo_btn.setEnabled(bool(self._redo_stack) and not self._busy)
        self.eraser_btn.setEnabled(has and not self._busy)
        if not has:
            self.set_status("等待图片", Palette.STOPPED)

    def _sync_options(self, _index=None):
        meta = ip.OPERATIONS[self._current_operation()]
        self.op_hint.setText(meta['hint'])
        self.strength_row.setVisible(bool(meta.get('needs_strength')))
        self.angle_row.setVisible(bool(meta.get('needs_angle')))
        self.format_row.setVisible(bool(meta.get('needs_format')))
        self.region_row.setVisible(bool(meta.get('needs_region')))
        self.wm_panel.setVisible(bool(meta.get('needs_watermark')))
        self.region_only_cb.setVisible(bool(meta.get('region_optional')))
        self.preview.set_selection_enabled(bool(meta.get('needs_region')))

    def _schedule_preview(self, *_args):
        if self._group == 'add' and self._original is not None:
            self._preview_timer.start()

    def _auto_preview(self):
        if (self._group == 'add' and self._original is not None
                and not self._busy and self._current_operation() == 'add_watermark'
                and self.wm_text.text().strip()):
            self._on_preview(silent=True)

    # ── 橡皮擦 / 撤销重做 ───────────────────────────────────

    def _on_eraser_toggle(self, _checked=False):
        active = bool(self.eraser_btn.isChecked())
        self._brush_mode = active
        self.brush_panel.setVisible(active)
        self.preview.set_brush_mode(active)
        self.preview.set_brush_radius(self.brush_size.value())
        if active:
            self._compare_mode = False
            self.preview.set_compare_mode(False)
            if 'brush_erase' in self._op_keys:
                idx = self._op_keys.index('brush_erase')
                self.op_combo.blockSignals(True)
                self.op_combo.setCurrentIndex(idx)
                self.op_combo.blockSignals(False)
            self._sync_options()
            self.preview.setFocus()
            self.set_status("橡皮擦已开启：涂抹水印后松开自动擦除",
                            Palette.RUNNING)
        else:
            self._sync_options()
            self.set_status("橡皮擦已关闭", Palette.STOPPED)

    def _on_brush_size(self, value):
        self.brush_value.setText(f"{int(value)} px")
        self.preview.set_brush_radius(value)

    def _visible_image(self):
        """橡皮擦作用于用户当前看到的图，而不是偷偷回到磁盘原图。"""
        return self._result if self._show_result else self._original

    def _push_history(self, before, after, box=None, was_none=False):
        entry = _HistoryEntry(before, after, box, was_none)
        self._undo_stack.append(entry)

        def total(stack):
            return sum(e.nbytes for e in stack)

        # 旧版每步保存整张 4000×3000 图（36 MB），十几步就上 GB 直接崩；
        # 橡皮擦现在只存笔刷小块，仍给总内存兜底，超了就丢最早的历史。
        while (len(self._undo_stack) > self._history_limit
               or (total(self._undo_stack) > self._history_budget
                   and len(self._undo_stack) > 1)):
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _history_patch(self, current, part, box):
        """把历史小块贴回当前结果；整图步骤直接返回快照副本。"""
        if box is None:
            return part.copy() if part is not None else None
        base = current if current is not None else self._original
        if base is None or part is None:
            return None
        out = base.copy()
        out.paste(part, (box[0], box[1]))
        return out

    def _on_brush_stroke(self, points, radius):
        if not self._brush_mode or self._busy:
            return
        base = self._visible_image()
        if base is None:
            return
        self._stroke_points = [(float(x), float(y)) for x, y in points]
        box = ip.stroke_bbox(points, radius, base.size, pad=6)
        before = base.crop(box) if box else base.copy()
        was_none = self._result is None
        gen = self._load_gen
        strength = self.STRENGTHS[self.strength_combo.currentIndex()]
        self._busy = True
        self._sync_buttons()
        self.set_status("橡皮擦除中…", Palette.RUNNING)

        def run():
            try:
                out = ip.erase_stroke(base, points, radius=int(radius),
                                      strength=strength)
                self._sig_erase_done.emit(out, before, box, was_none, gen)
            except Exception as exc:
                self._sig_failed.emit("擦除失败", str(exc))

        threading.Thread(target=run, daemon=True).start()

    def _on_erase_done(self, img, before, box, was_none, gen):
        self._busy = False
        if gen != self._load_gen:
            # 期间用户切了图或清空：丢弃过期结果，别把旧图贴到新图上
            self._sync_buttons()
            return
        after = img.crop(box) if box else img.copy()
        self._push_history(before, after, box, was_none)
        self._result = img
        self.preview.set_result_image(img)
        self._show_result = True
        self._toggle(True)
        self.set_status("已擦除 · 撤销 Ctrl+Z / 重做 Ctrl+Y", Palette.RUNNING)
        self._sync_buttons()

    def _apply_history(self, img):
        self._result = img
        self.preview.set_result_image(img)
        self._show_result = img is not None
        self._toggle(self._show_result)
        self._sync_buttons()

    def undo(self):
        if self._busy or not self._undo_stack:
            return False
        entry = self._undo_stack.pop()
        current = self._result
        cur_patch = current.crop(entry.box) if (current is not None
                                               and entry.box) else current
        self._redo_stack.append(
            _HistoryEntry(cur_patch, entry.before, entry.box, entry.was_none))
        restored = None if entry.was_none else self._history_patch(
            current, entry.before, entry.box)
        self._apply_history(restored)
        self.set_status("已撤销上一步", Palette.STOPPED)
        return True

    def redo(self):
        if self._busy or not self._redo_stack:
            return False
        entry = self._redo_stack.pop()
        current = self._result
        cur_patch = current.crop(entry.box) if (current is not None
                                               and entry.box) else current
        self._undo_stack.append(
            _HistoryEntry(cur_patch, entry.after, entry.box, entry.was_none))
        restored = self._history_patch(current, entry.after, entry.box)
        self._apply_history(restored)
        self.set_status("已重做", Palette.RUNNING)
        return True

    def refresh_shortcuts(self):
        """按设置页保存的组合重建图片页快捷键，保存后立即生效。"""
        if not hasattr(self, 'preview'):
            return
        for attr, action, slot, button in (
                ('_undo_shortcut', 'image_undo', self.undo, self.undo_btn),
                ('_redo_shortcut', 'image_redo', self.redo, self.redo_btn)):
            old = getattr(self, attr)
            if old is not None:
                old.setEnabled(False)
                old.deleteLater()
                setattr(self, attr, None)
            combo = get_local_hotkeys().get(action, '')
            label = display_hotkey(combo)
            verb = '撤销' if action == 'image_undo' else '重做'
            seq = QKeySequence(qt_key_sequence_text(combo)) if combo else QKeySequence()
            if combo and not seq.isEmpty():
                # WidgetShortcut + 预览区 ClickFocus：只有图片预览有焦点时才
                # 拦截，绝不会抢走水印输入框或设置页搜索框里的 Ctrl+Z。
                shortcut = QShortcut(seq, self.preview)
                shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
                shortcut.activated.connect(slot)
                setattr(self, attr, shortcut)
                button.setToolTip(f"{verb}上一步（{label}）")
            else:
                button.setToolTip(
                    f"{verb}上一步（未设置快捷键，可在设置 → 快捷键里改）"
                    if not combo else f"{verb}上一步（快捷键 {label} 无效）")

    # ── 导入 ────────────────────────────────────────────────

    def _open_file_dialog(self):
        exts = " ".join("*" + e for e in ip.IMAGE_EXTENSIONS)
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择图片（可多选）", "", f"图片文件 ({exts})")
        if paths:
            self._load_files(paths)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        paths = [u.toLocalFile() for u in event.mimeData().urls()
                 if u.isLocalFile() and ip.is_image_file(u.toLocalFile())]
        if paths:
            self._load_files(paths)
            event.acceptProposedAction()

    def _load_files(self, paths):
        added = 0
        for p in paths:
            if os.path.isfile(p) and ip.is_image_file(p) and p not in self._files:
                self._files.append(p)
                item = QListWidgetItem(os.path.basename(p), self.file_list)
                thumb = QPixmap(p)
                if not thumb.isNull():
                    item.setIcon(QIcon(thumb.scaled(
                        52, 52, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)))
                added += 1
        if not added:
            return
        self._out_dir = self._out_dir or self._default_out_dir()
        self.count_label.setText(f"共 {len(self._files)} 张 · 双击切换")
        self.set_status(f"已导入 {len(self._files)} 张图片", Palette.RUNNING)
        if self.file_list.currentRow() < 0:
            self.file_list.setCurrentRow(0)
        self._sync_buttons()

    def _default_out_dir(self):
        if not self._files:
            return None
        return os.path.join(os.path.dirname(self._files[0]),
                            "TranslationTool-图片输出")

    def _on_row_changed(self, row):
        if row < 0 or row >= len(self._files):
            return
        path = self._files[row]
        if path == self._current and self._original is not None:
            return
        self._current = path
        self._load_gen += 1
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._stroke_points = []
        self._original = None
        self._result = None
        self._show_result = False
        self._compare_mode = False
        self.preview.set_result_image(None)
        self.preview.clear_selection()
        self.preview.clear()
        self.set_status("正在读取图片…", Palette.RUNNING)

        def run():
            try:
                img = ip.load_image(path)
                self._sig_loaded.emit(path, img)
            except Exception as exc:
                self._sig_failed.emit("读取失败", f"{os.path.basename(path)}：{exc}")

        threading.Thread(target=run, daemon=True).start()

    def _on_loaded(self, path, img):
        if path != self._current:   # 期间用户又切了图，丢掉过期结果
            return
        self._original = img
        self._result = None
        self._show_result = False
        self.preview.set_result_image(None)
        self._toggle(False)
        self.file_info.setText(f"{img.width} × {img.height} · {os.path.basename(path)}")
        self.set_status(f"{os.path.basename(path)} · {img.width}×{img.height}",
                        Palette.RUNNING)
        self._sync_buttons()
        if self._group == 'add':
            self._schedule_preview()

    def _on_clear(self):
        self._files.clear()
        self.file_list.clear()
        self._load_gen += 1
        self._current = None
        self._original = None
        self._result = None
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._stroke_points = []
        self._box = None
        self._out_dir = None
        self._show_result = False
        self._compare_mode = False
        self.file_info.setText("—")
        self.count_label.setText("尚未导入图片")
        self.preview.clear()
        self._sync_buttons()

    def _toggle(self, show_result):
        if show_result and self._result is None:
            return
        self._compare_mode = False
        self.preview.set_compare_mode(False)
        self._show_result = bool(show_result)
        img = self._result if self._show_result else self._original
        self.preview.set_image(img)
        self.preview_label.setText("处理结果（预览）" if self._show_result else "原图预览")

    def _on_compare(self):
        if self._result is None:
            return
        if self._compare_mode:
            self._compare_mode = False
            self.preview.set_compare_mode(False)
            self._toggle(True)
            return
        self._compare_mode = True
        self.preview.set_image(self._original)
        self.preview.set_result_image(self._result)
        self.preview.set_compare_mode(True)
        self.preview_label.setText("滑动对比：拖动分割线看原图 / 结果")
        self._sync_options()

    def _on_selection(self, box):
        self._box = box
        if box is None:
            self.box_label.setText("尚未框选水印区域")
        else:
            self.box_label.setText(
                "已框选: (%d, %d) → (%d, %d)" % tuple(int(v) for v in box))

    # ── 参数 ────────────────────────────────────────────────

    def _current_operation(self):
        idx = self.op_combo.currentIndex()
        return self._op_keys[idx] if 0 <= idx < len(self._op_keys) else self._op_keys[0]

    def _params(self):
        return {
            'strength': self.STRENGTHS[self.strength_combo.currentIndex()],
            'points': list(self._stroke_points),
            'radius': self.brush_size.value(),
            'box': self._box,
            'angle': self.ROTATIONS[self.angle_combo.currentIndex()],
            'target_format': self.format_combo.currentText(),
            'region_only': bool(self.region_only_cb.isChecked()
                                 and self._box is not None),
            'watermark': {
                'text': self.wm_text.text().strip(),
                'font_size': self.wm_size.value(),
                'opacity': self.wm_opacity.value() / 100.0,
                'color': self.WM_COLORS.get(self.wm_color.currentText()),
                'angle': self.WM_ANGLES[self.wm_angle.currentIndex()],
                'tile': self.wm_layout.currentIndex() == 0,
                'position': self.WM_POSITIONS[self.wm_layout.currentIndex()],
                'density': 1.0,
            },
        }

    def _validate(self, op, params, batch=False):
        if not self._files:
            self._on_failed("还没有图片", "请先点「选择图片」或把图片拖进窗口")
            return False
        if op == 'add_watermark' and not params['watermark']['text']:
            self._on_failed("还没有水印文字", "请在右侧「水印内容」里输入文字")
            return False
        if op == 'inpaint_region' and params['box'] is None:
            self._on_failed("先框选水印",
                            "请在预览图上按住鼠标拖出一个框，框要比水印稍大一点")
            return False
        if op == 'brush_erase' and not params['points']:
            self._on_failed("还没有涂抹",
                            "请开启「橡皮擦」，在预览图上按住鼠标划过水印再松开")
            return False
        if params.get('region_only') and params['box'] is None:
            self._on_failed("先框选区域", "勾选「只处理框选区域」后，需要先拖框选中")
            return False
        if batch:
            return True
        if self._original is None:
            self._on_failed("图片还没读入", "稍等图片加载完成再试一次")
            return False
        return True

    # ── 处理 ────────────────────────────────────────────────

    def _on_preview(self, silent=False):
        # clicked 信号会把 bool 传进来；静默预览由参数定时器显式传入
        silent = bool(silent) if isinstance(silent, bool) else False
        op, params = self._current_operation(), self._params()
        if not self._validate(op, params):
            return
        img = self._original
        # 静默自动预览不占用 busy：否则用户改完参数紧接着点「批量导出」时
        # 按钮正被自动预览禁用，这一次点击会静默丢失。它也不改状态栏，
        # 只在后台把结果准备好，参数又变了就丢弃过期结果。
        self._silent_key = repr(params['watermark']) if silent else None
        if not silent:
            self._busy = True
            self._sync_buttons()
            self.set_status("正在处理…", Palette.RUNNING)

        def run():
            try:
                out = ip.apply_operation(img, op, **params)
                self._sig_preview_done.emit(out, ip.OPERATIONS[op]['label'], silent)
            except Exception as exc:
                self._sig_failed.emit("处理失败", str(exc))

        threading.Thread(target=run, daemon=True).start()

    def _on_preview_done(self, img, label, silent=False):
        if silent:
            if (self._silent_key is not None
                    and repr(self._params()['watermark']) != self._silent_key):
                return   # 参数已再改，等下一次自动预览
            self._result = img
            self.preview.set_result_image(img)
            if self._compare_mode:
                self.preview.set_image(self._original)
                self.preview.set_compare_mode(True)
            elif self._show_result:
                self.preview.set_image(img)
            self.result_btn.setEnabled(True)
            self.compare_btn.setEnabled(True)
            self.save_btn.setEnabled(True)
            return
        self._busy = False
        previous = self._result
        # 手动处理也能被 Ctrl+Z 撤回；整图步骤仍受总内存上限约束
        self._push_history(previous, img, None, previous is None)
        self._result = img
        self.preview.set_result_image(img)
        if self._compare_mode:
            self.preview.set_image(self._original)
            self.preview.set_compare_mode(True)
        else:
            self._toggle(True)
        self.set_status(f"{label} · 可切换原图对比", Palette.RUNNING)
        self._sync_buttons()
        if not silent:
            ui_feedback.show_info_bar(self, "处理完成",
                                      "已生成预览，确认效果后再批量处理或保存")

    def _on_batch(self):
        op, params = self._current_operation(), self._params()
        if not self._validate(op, params, batch=True):
            return
        files = list(self._files)
        out_dir = self._out_dir or self._default_out_dir()
        base_img = self._visible_image()
        base_size = base_img.size if base_img is not None else None
        fmt = params['target_format'] if op == 'convert' else None
        self._busy = True
        self._sync_buttons()
        self.progress.setRange(0, len(files))
        self.progress.setValue(0)
        self.progress.setVisible(True)

        def run():
            outputs = []
            try:
                for i, path in enumerate(files):
                    self._sig_progress.emit(i, len(files), os.path.basename(path))
                    src = ip.load_image(path)
                    p = dict(params)
                    if p['box'] is not None and base_size:
                        p['box'] = ip.scale_box(p['box'], base_size, src.size)
                    if op == 'brush_erase' and p.get('points') and base_size:
                        sx, sy = src.width / base_size[0], src.height / base_size[1]
                        p['points'] = [(x * sx, y * sy) for x, y in p['points']]
                        p['radius'] = p['radius'] * (sx + sy) / 2
                    out = ip.apply_operation(src, op, **p)
                    dest = os.path.join(out_dir, ip.output_name(path, fmt))
                    # 同名不同源图也不互相覆盖
                    stem, ext = os.path.splitext(dest)
                    n = 2
                    while os.path.exists(dest):
                        dest = f'{stem}_{n}{ext}'
                        n += 1
                    ip.save_image(out, dest, fmt)
                    outputs.append(dest)
                self._sig_batch_done.emit(outputs, out_dir)
            except Exception as exc:
                self._sig_failed.emit("批量处理失败", str(exc))

        threading.Thread(target=run, daemon=True).start()

    def _on_batch_done(self, outputs, out_dir):
        self._busy = False
        self._out_dir = out_dir
        self.progress.setVisible(False)
        self.set_status(f"已导出 {len(outputs)} 个文件", Palette.RUNNING)
        self._sync_buttons()
        ui_feedback.show_info_bar(
            self, "导出完成", f"{len(outputs)} 个文件已保存到 {out_dir}")

    def _on_save_result(self):
        if self._result is None:
            return
        default = os.path.join(self._out_dir or '',
                               ip.output_name(self._current or 'image.png'))
        path, _ = QFileDialog.getSaveFileName(
            self, "保存处理结果", default,
            "PNG 图片 (*.png);;JPG 图片 (*.jpg);;WEBP 图片 (*.webp)")
        if not path:
            return
        try:
            ip.save_image(self._result, path)
            self._out_dir = os.path.dirname(path)
            self.set_status(f"已保存 {os.path.basename(path)}", Palette.RUNNING)
            self._sync_buttons()
            ui_feedback.show_info_bar(self, "已保存", path)
        except Exception as exc:
            self._on_failed("保存失败", str(exc))

    def _on_pdf(self):
        if not self._files:
            self._on_failed("还没有图片", "请先导入图片再合并为 PDF")
            return
        files = list(self._files)
        out_dir = self._out_dir or self._default_out_dir()
        out_path = os.path.join(out_dir, "图片合并.pdf")
        use_result = self._result is not None and self._current in files
        self._busy = True
        self._sync_buttons()

        def run():
            try:
                pages = []
                for p in files:
                    if use_result and p == self._current:
                        pages.append(self._result)
                    else:
                        pages.append(ip.load_image(p))
                ip.images_to_pdf(pages, out_path)
                self._sig_pdf_done.emit(out_path)
            except Exception as exc:
                self._sig_failed.emit("合并 PDF 失败", str(exc))

        threading.Thread(target=run, daemon=True).start()

    def _on_pdf_done(self, path):
        self._busy = False
        self._out_dir = os.path.dirname(path)
        self.set_status("PDF 已生成", Palette.RUNNING)
        self._sync_buttons()
        ui_feedback.show_info_bar(self, "PDF 已生成", path)

    def _on_open_dir(self):
        if self._out_dir and os.path.isdir(self._out_dir):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._out_dir))

    def _on_progress(self, done, total, name):
        self.progress.setRange(0, total)
        self.progress.setValue(done)
        self.set_status(f"正在处理 {done + 1}/{total}：{name}", Palette.RUNNING)

    def _on_failed(self, title, text):
        self._busy = False
        self.progress.setVisible(False)
        self._sync_buttons()
        self.set_status(text[:60], Palette.DANGER)
        ui_feedback.show_error_bar(self, title, text, source="图片文档处理")
