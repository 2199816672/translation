#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行期缺失组件的自动补齐保底。

打包前 build_exe.check_build_deps() 是第一道防线；这一层是第二道：
即使某个版本的安装包漏打了 pdf2docx / reportlab 等组件，用户点「转换」
或「导出」时程序也会自动在线安装并重试，不需要用户打开设置页、更不需要
用户自己执行 pip install（安装版机器通常没有 Python / pip）。

设计约束：
- 只在真正用到该组件的操作上按需触发，不在应用启动时无谓联网；
- 后台单飞，同一进程每个包只自动尝试一次，失败不自动反复重试，避免
  离线时每次点击都卡在多个 pip 源上；
- 安装失败保留「重试安装组件」入口，由用户主动决定何时再试；
- 装完调用 app_paths.refresh_user_libs()，同进程立刻可见，无需重启。
"""
import importlib.util
import os
import re
import threading

# 可由程序在线补齐的组件：pip 包要求 -> 用于判定是否就绪的导入名（任一命中即可）
PACKAGE_MODULES = {
    'pdf2docx': ('pdf2docx',),
    'reportlab>=4.0,<5': ('reportlab',),
    'reportlab': ('reportlab',),
    'docx2pdf': ('docx2pdf',),
    'PyMuPDF': ('pymupdf', 'fitz'),
    'pdfplumber': ('pdfplumber',),
    'python-docx': ('docx',),
    'python-pptx': ('pptx',),
    'openpyxl': ('openpyxl',),
    'Pillow': ('PIL',),
    'fonttools': ('fontTools',),
}

# 异常文案（convert_libs.missing_component）里出现的名字 -> 规范 pip 包要求
_PIP_ALIASES = {
    'pdf2docx': 'pdf2docx',
    'reportlab': 'reportlab>=4.0,<5',
    'docx2pdf': 'docx2pdf',
    'PyMuPDF': 'PyMuPDF',
    'pymupdf': 'PyMuPDF',
    'fitz': 'PyMuPDF',
    'pdfplumber': 'pdfplumber',
    'python-docx': 'python-docx',
    'docx': 'python-docx',
    'python-pptx': 'python-pptx',
    'pptx': 'python-pptx',
    'openpyxl': 'openpyxl',
    'Pillow': 'Pillow',
    'PIL': 'Pillow',
    'fonttools': 'fonttools',
    'fontTools': 'fonttools',
}

# 精确匹配「缺少「xxx」组件」，避免把「需要本机安装 Word / LibreOffice」
# 这种无法用 pip 解决的提示误判成可自动安装组件。
_MISSING_RE = re.compile(r'缺少[「"\']?([A-Za-z0-9_.\-]+)[」"\']?\s*组件')

# 文档转换组件兜底包（转换栏手动重试入口使用）
DOC_BUNDLE = ('pdf2docx', 'reportlab>=4.0,<5')


def _dedup(packages):
    return list(dict.fromkeys(str(p) for p in packages if p))


def missing_packages(packages):
    """返回当前进程导入不到的 pip 包要求（去重保序）。"""
    from app_paths import refresh_user_libs
    refresh_user_libs()
    missing = []
    for pkg in _dedup(packages):
        modules = PACKAGE_MODULES.get(pkg)
        if not modules:
            continue
        ok = False
        for module in modules:
            try:
                if importlib.util.find_spec(module) is not None:
                    ok = True
                    break
            except (ImportError, ValueError):
                continue
        if not ok:
            missing.append(pkg)
    return missing


def packages_from_error(text):
    """从失败文案中识别可自动安装的缺失组件。"""
    if not text:
        return []
    found = []
    for match in _MISSING_RE.finditer(str(text)):
        pkg = _PIP_ALIASES.get(match.group(1))
        if pkg and pkg not in found:
            found.append(pkg)
    return found


def packages_for_conversion(src, target):
    """按转换路径预检所需组件；返回当前确实缺失的包列表。"""
    ext = os.path.splitext(str(src or ''))[1].lower()
    target = str(target or '').lower()
    need = []
    if ext == '.pdf' and target == 'docx':
        need.append('pdf2docx')
    elif ext == '.pdf' and target in ('png', 'jpg'):
        need.append('PyMuPDF')
    elif ext == '.txt' and target == 'docx':
        need.append('python-docx')
    elif ext == '.txt' and target == 'pdf':
        need.append('reportlab>=4.0,<5')
    elif ext == '.xlsx' and target == 'csv':
        need.append('openpyxl')
    elif ext == '.csv' and target == 'xlsx':
        need.append('openpyxl')
    elif ext in ('.png', '.jpg', '.jpeg', '.bmp', '.gif') and target == 'pdf':
        need.append('Pillow')
    return missing_packages(need)


def packages_for_export(target):
    """按译文导出格式预检所需组件。"""
    target = str(target or '').lower()
    if target == 'docx':
        return missing_packages(['python-docx'])
    if target == 'pdf':
        return missing_packages(['reportlab>=4.0,<5'])
    return []


def install_packages(packages, label='组件'):
    """后台执行 pip 多源安装，成功后刷新本进程模块缓存。"""
    from subprocess_util import pip_install_with_mirrors
    ok, msg = pip_install_with_mirrors(_dedup(packages), label=label)
    if ok:
        from app_paths import refresh_user_libs
        refresh_user_libs()
    return ok, msg


class AutoInstaller:
    """后台单飞安装器：自动安装每个包每次进程仅尝试一次，失败留手动重试。"""

    def __init__(self, runner=None):
        self._lock = threading.Lock()
        self._running = False
        self._auto_attempted = set()
        self._queue = []
        self._runner = runner or install_packages

    def is_running(self):
        with self._lock:
            return self._running

    def auto_install(self, packages, callback):
        """自动补齐；返回 True 表示已受理，False 表示该包本进程已自动尝试过。"""
        packages = _dedup(packages)
        if not packages:
            return False
        with self._lock:
            if any(p in self._auto_attempted for p in packages):
                return False
            self._auto_attempted.update(packages)
            self._queue.append((packages, callback))
            if self._running:
                return True
            self._running = True
        self._start_next()
        return True

    def manual_install(self, packages, callback):
        """手动重试：清除这些包的自动尝试记录，允许再次安装。"""
        packages = _dedup(packages)
        if not packages:
            return False
        with self._lock:
            for pkg in packages:
                self._auto_attempted.discard(pkg)
            self._queue.append((packages, callback))
            if self._running:
                return True
            self._running = True
        self._start_next()
        return True

    def _start_next(self):
        with self._lock:
            if not self._queue:
                self._running = False
                return
            packages, callback = self._queue.pop(0)

        def work():
            try:
                ok, msg = self._runner(packages)
            except Exception as exc:
                ok, msg = False, f"安装失败：{exc}"
            try:
                callback(ok, msg, packages)
            finally:
                self._start_next()

        threading.Thread(target=work, daemon=True).start()
