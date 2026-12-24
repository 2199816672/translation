#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把项目打包成免安装的 Windows 程序目录（onedir）。

用法：
    python build_exe.py
    python build_exe.py --distpath dist/staging_xxx   # 构建安装程序时用独立暂存目录

输出：
    <distpath>/TranslationTool/TranslationTool.exe

说明：
- 用户数据（user_config.json / screenshots / models / user_libs）一律放在
  exe 同目录，不进入安装清单，覆盖升级不会丢；
- 体积很大的可选后端（torch / easyocr / CUDA 等）全部排除，OCR 默认使用
  Windows 系统自带引擎；faster-whisper、soundcard 等随包附带；
- 但 pip 本身随包附带：安装版可通过设置页在线安装可选组件，装到用户数据
  目录 user_libs（不进安装清单，升级后不用重装），见 main.py 的 worker 模式。
"""
import argparse
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "TranslationTool"

# 运行时由 importlib / 字符串动态导入的模块，必须显式告诉 PyInstaller
HIDDEN_IMPORTS = [
    # 项目自身模块（含设置页反向导入主窗口等动态路径）
    "app", "app_paths", "updater", "check_update", "update_dialog",
    "subprocess_util", "config", "theme", "widgets", "hotkeys",
    "ai_polish", "free_translator", "translator", "ocr_recognizer",
    "speech_recognizer", "live_caption", "realtime_translate",
    "screenshot_overlay", "subtitle_overlay", "subtitle", "text_segment",
    "format_convert", "doc_parser", "office_bridge", "convert_libs",
    "auto_deps",
    "resize_util", "batch_transcribe", "batch_dialog", "flow_layout",
    "pages", "pages.home_page", "pages.doc_page",
    "pages.av_page", "pages.settings_page", "pages.ocr_model_dialog",
    "pages.image_page", "image_processing",
    "user_messages", "cancelable",
    "ocr_models", "ocr_model_download", "diagnostics", "status_bus",
    "task_center", "ui_theme",
    "ui_feedback", "onboarding", "command_palette", "window_snapper",
    "result_cache",
    # 第三方
    "keyboard", "winrt", "winrt.windows.media.ocr",
    "winrt.windows.globalization", "winrt.windows.graphics.imaging",
    "winrt.windows.storage.streams", "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "faster_whisper", "ctranslate2", "av", "huggingface_hub",
    "tokenizers", "sounddevice", "soundcard", "zhconv",
    "deep_translator", "requests", "PIL.Image", "cv2", "numpy",
    "pdfplumber", "pdfminer", "docx", "pptx", "fitz", "openpyxl",
    "pdf2docx", "reportlab", "docx2pdf", "fontTools",
    # EasyOCR / torch / scipy 是用户在设置页点「安装」后才装进 user_libs 的，
    # PyInstaller 分析入口脚本时根本看不到它们，于是这些包运行时才会 import
    # 的标准库模块不会被收进 PYZ。实测缺 graphlib 时 torch 2.15 直接抛
    # ModuleNotFoundError，表现就是「组件明明装好了，状态一直说还差引擎」，
    # 连重启都救不回来。tkinter 在 EXCLUDES 里，组件不会在导入路径上用它。
    "graphlib", "cProfile", "pstats", "modulefinder", "pickletools",
]

# 内置包里被 PyInstaller hook「只收了入口用到的几个子模块」的，必须整包
# 收集子模块。实测内置 Pillow 收了 81 个却漏了 ImageEnhance / ImageStat /
# ImageGrab，而在线装进 user_libs 的 torchvision / skimage 恰好要 import
# 它们；PIL 包已在 PYZ 里抢先加载，user_libs 那份完整 Pillow 完全看不到，
# 报 "cannot import name 'ImageStat' from 'PIL'"，用户以为组件没装好。
# 这些全是纯 Python 子模块，体积可忽略。
COLLECT_SUBMODULES = ("PIL",)

# 打包前必须逐项校验的第三方库（module -> pip 包名）。
# PyInstaller 对构建环境里缺失的包会静默跳过，结果打出的安装包打开
# PDF→Word 才报「请先安装依赖」，而安装版用户机器上根本没有 pip。
# 这里 fail fast，绝不静默产出缺组件的残包。
REQUIRED_MODULES = {
    "pdf2docx": "pdf2docx",
    "reportlab": "reportlab",
    "docx2pdf": "docx2pdf",
    "fitz": "PyMuPDF",
    "pdfplumber": "pdfplumber",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "openpyxl": "openpyxl",
    "cv2": "opencv-python-headless",
    "numpy": "numpy",
    "PIL": "Pillow",
    "sounddevice": "sounddevice",
    "soundcard": "soundcard",
    "faster_whisper": "faster-whisper",
    "av": "av",
    "ctranslate2": "ctranslate2",
    "zhconv": "zhconv",
    "deep_translator": "deep-translator",
    "keyboard": "keyboard",
    "requests": "requests",
}


def check_build_deps():
    """返回缺失的 (module, package) 列表；空列表表示打包环境完整。"""
    missing = []
    for module, package in REQUIRED_MODULES.items():
        try:
            if importlib.util.find_spec(module) is None:
                missing.append((module, package))
        except (ImportError, ValueError):
            missing.append((module, package))
    return missing


# 体积以 GB 计的可选后端 / 开发依赖
EXCLUDES = [
    "torch", "torchvision", "torchaudio", "easyocr", "scipy", "pandas",
    "matplotlib", "numba", "llvmlite", "paddle", "paddleocr", "paddlex",
    "paddlepaddle", "openvino", "tensorrt", "triton", "tkinter", "pytest",
    "sphinx", "IPython", "notebook", "jupyter", "jupyter_client",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="打包翻译工具免安装程序目录")
    parser.add_argument("--distpath", default=None,
                        help="PyInstaller 输出父目录（构建安装程序时用独立暂存目录）")
    parser.add_argument("--workpath", default=None,
                        help="PyInstaller 中间产物目录")
    args = parser.parse_args()

    icon = ROOT / "assets" / "app_icon.ico"
    if not icon.is_file():
        print("缺少 assets/app_icon.ico；请先由 app_icon.png 生成")
        return 1

    missing = check_build_deps()
    if missing:
        print("打包环境缺少以下必需组件，已中止打包（避免生成残缺安装包）：",
              file=sys.stderr)
        for module, package in missing:
            print(f"  - {package}（import {module}）", file=sys.stderr)
        print("请先在当前 Python 环境执行：python -m pip install -r requirements.txt",
              file=sys.stderr)
        return 1

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--windowed",
        "--name", APP_NAME,
        "--icon", str(icon),
        # 只收这两个静态资源目录：models / screenshots / user_libs 全是
        # 运行时生成的用户数据，绝不进包。OCR 只内置 Windows 系统自带引擎
        # （0 MB 模型文件），其它模型一律按需下载，避免打包体积与时间失控。
        "--add-data", "assets;assets",
        "--add-data", "pages;pages",
    ]
    for module in HIDDEN_IMPORTS:
        cmd += ["--hidden-import", module]
    # pip 的子模块大量通过字符串 / importlib 动态导入，必须整包收集（含
    # pip._vendor 里的 CA 证书等数据），否则 worker 模式装组件时 SSL 或
    # 依赖解析会失败。体积只有几 MB，换来安装版可在线装组件。
    cmd += ["--collect-all", "pip",
            "--hidden-import", "pip._internal.cli.main"]
    for module in COLLECT_SUBMODULES:
        cmd += ["--collect-submodules", module]
    for module in ("certifi", "truststore"):
        cmd += ["--hidden-import", module]
    for module in EXCLUDES:
        cmd += ["--exclude-module", module]
    # sounddevice 是单文件模块，collect-binaries 会告警，PyInstaller 的
    # hook 已能自动带上 PortAudio DLL。
    for module in ("ctranslate2", "av"):
        cmd += ["--collect-binaries", module]

    if args.distpath:
        cmd += ["--distpath", str(Path(args.distpath).resolve())]
    if args.workpath:
        cmd += ["--workpath", str(Path(args.workpath).resolve())]
    cmd.append("main.py")

    print("正在用 PyInstaller 打包，请稍候……", flush=True)
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        print("打包失败。", file=sys.stderr)
        return result.returncode

    dist_root = Path(args.distpath).resolve() if args.distpath else ROOT / "dist"
    exe = dist_root / APP_NAME / f"{APP_NAME}.exe"
    if not exe.is_file():
        print(f"打包结束但没有找到 {exe}", file=sys.stderr)
        return 1

    guide = ROOT / "packaging" / "使用说明.txt"
    if guide.is_file():
        shutil.copy2(guide, exe.parent / "使用说明.txt")
    print(f"打包完成：{exe}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
