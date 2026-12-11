#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EasyOCR 各语言识别模型的「软件内下载」（纯标准库，可无 PySide6 测试）。

为什么不直接让 EasyOCR 自己下：官方 Reader 只会从 github.com Releases 取
模型，国内网络经常连不上；用户又常常不知道该下哪个 .pth、放哪个目录。
这里把「下哪个文件、去哪下、怎么校验、放到哪」一次做完：

* 清单逐项对照本机 ``easyocr/config.py`` 与官方 modelhub 页面（文件名、
  URL、md5sum 都不是猜的），并远程探测过每个 zip 里的成员名；
* 官方直链在国内实测不通，实测可用的 GitHub 加速镜像优先，官方直链与
  另一个加速镜像兜底（见 :data:`MIRROR_PREFIXES` 的注释，别再加摆设接口）；
* 全程支持取消、断点续传、逐块进度；**解压后先校验官方 md5 再原子落盘**，
  坏文件绝不会冒充模型被识别器读到；
* 落盘目录用 ``ocr_models.active_model_dir()``：检测、统计、导入、识别器
  读取目录同源，用户自定义过模型目录时也不会下到用不上的地方。

模型仍然是「按需下载、不随安装包分发」：这些文件写在用户数据目录里，
覆盖升级 / 一键升级都不会删除。
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import urllib.error
import urllib.request
import zipfile

import ocr_models

OFFICIAL_BASE = "https://github.com/JaidedAI/EasyOCR/releases/download/"
# 2026-12-09 本机真实网络实测（不是文档抄来的）：
#   github.com 官方直链     → 连接超时（code=000）；
#   ghfast.top 前缀镜像     → 16 MB 日文模型 22 秒下完，md5 与官方一致，
#                             且支持 206 Range 断点续传（首选）；
#   gh-proxy.com 前缀镜像   → 能连但很慢（75 秒只下 7.5 MB，最后兜底）；
#   hf-mirror 第三方仓库    → 只有 gen2 部分模型，且同样慢，不引入。
# 官方直链保留在中间：能直连 GitHub 的网络环境下不依赖第三方。
MIRROR_PREFIXES = ("https://ghfast.top/", "https://gh-proxy.com/")

# 每项 = 一个 EasyOCR 官方模型压缩包。md5 是**解压后 .pth** 的官方值
# （easyocr/config.py 的 md5sum），size 是 zip 的 Content-Length（实测）。
# langs 用 ocr_models / config.py 里的语言代码；多个语言共用一个文件时
# 只下载一次（例如法/德/西/葡/意/越共用 latin_g2.pth）。
MODEL_FILES = (
    {
        'file': 'craft_mlt_25k.pth', 'zip': 'craft_mlt_25k.zip',
        'tag': 'pre-v1.1.6', 'md5': '2f8227d2def4037cdb3b34389dcf9ec1',
        'size': 77251756, 'title': '文字检测模型（所有语言必需）',
        'langs': (), 'required': True,
        'note': '识别任何语言都要它；缺了它 EasyOCR 会联网下模型，国内常失败',
    },
    {
        'file': 'zh_sim_g2.pth', 'zip': 'zh_sim_g2.zip',
        'tag': 'v1.3', 'md5': 'b601ce7143293387d3ec4f41a66edc07',
        'size': 20288076, 'title': '简体中文', 'langs': ('ch_sim',),
        'note': '本身含英文字母，只识别中文时不需要再下英文模型',
    },
    {
        'file': 'chinese.pth', 'zip': 'chinese.zip',
        'tag': 'pre-v1.1.6', 'md5': 'dfba8e364cd98ed4fed7ad54d71e3965',
        'size': 209821039, 'title': '繁体中文', 'langs': ('ch_tra',),
        'note': '一代模型，约 200 MB；想省流量可先用系统自带繁中语言包',
    },
    {
        'file': 'english_g2.pth', 'zip': 'english_g2.zip',
        'tag': 'v1.3', 'md5': '5864788e1821be9e454ec108d61b887d',
        'size': 14040947, 'title': '英文', 'langs': ('en',),
        'note': '纯英文截图更准；中英混排用简体中文模型即可',
    },
    {
        'file': 'japanese_g2.pth', 'zip': 'japanese_g2.zip',
        'tag': 'v1.3', 'md5': 'bad5146990ccb1272cb0908440fbe15e',
        'size': 16065475, 'title': '日文', 'langs': ('ja',),
        'note': '截图日文假名不再被中文模型吞掉；下完把「识别语言」切到日语',
    },
    {
        'file': 'korean_g2.pth', 'zip': 'korean_g2.zip',
        'tag': 'v1.3', 'md5': 'befecf7b1ca2fffb5af814a51443682d',
        'size': 14910151, 'title': '韩文', 'langs': ('ko',),
        'note': '谚文专用模型',
    },
    {
        'file': 'latin_g2.pth', 'zip': 'latin_g2.zip',
        'tag': 'v1.3', 'md5': '469869130aad1a34e8f9086f4262bc59',
        'size': 14284936, 'title': '法 / 德 / 西 / 葡 / 意 / 越（共用）',
        'langs': ('fr', 'de', 'es', 'pt', 'it', 'vi'),
        'note': '这 6 种语言共用一个官方模型，下载一次即可全部支持',
    },
    {
        'file': 'cyrillic_g2.pth', 'zip': 'cyrillic_g2.zip',
        'tag': 'v1.6.1', 'md5': '19f85f43d9128a89ac21b8d6a06973fe',
        'size': 14140353, 'title': '俄文（西里尔语系）', 'langs': ('ru',),
        'note': '俄文及同语系语言',
    },
    {
        'file': 'arabic.pth', 'zip': 'arabic.zip',
        'tag': 'pre-v1.1.6', 'md5': '993074555550e4e06a6077d55ff0449a',
        'size': 199916962, 'title': '阿拉伯文', 'langs': ('ar',),
        'note': '一代模型，约 200 MB',
    },
    {
        'file': 'thai.pth', 'zip': 'thai.zip',
        'tag': 'pre-v1.1.6', 'md5': '40a06b563a2b3d7897e2d19df20dc709',
        'size': 199881630, 'title': '泰文', 'langs': ('th',),
        'note': '一代模型，约 200 MB',
    },
)

_BY_FILE = {item['file']: item for item in MODEL_FILES}
DETECTION_FILE = MODEL_FILES[0]['file']
CHUNK = 256 * 1024
CONNECT_TIMEOUT = 12


class ModelDownloadCancelled(Exception):
    """用户点了「取消下载」：保留 .part 供下次续传，不是失败。"""


class ModelDownloadError(RuntimeError):
    """下载 / 校验失败，消息是可直接展示给用户的中文。"""


def official_url(entry):
    """EasyOCR 官方 Release 直链（与 easyocr/config.py 的 url 完全一致）。"""
    return OFFICIAL_BASE + f"{entry['tag']}/{entry['zip']}"


def download_urls(entry):
    """候选地址顺序：实测可用镜像 → 官方直链 → 备用镜像。"""
    official = official_url(entry)
    return ([MIRROR_PREFIXES[0] + official, official]
            + [prefix + official for prefix in MIRROR_PREFIXES[1:]])


def entry_for_language(code):
    """语言代码 → 需要下载的官方模型条目。"""
    for item in MODEL_FILES:
        if code in item['langs']:
            return item
    return None


def entries_for_languages(languages):
    """按语言列表给出模型清单（去重、检测模型排在最前）。"""
    wanted = []
    for code in languages or ():
        item = entry_for_language(code)
        if item and item not in wanted:
            wanted.append(item)
    detection = _BY_FILE[DETECTION_FILE]
    if wanted and detection not in wanted:
        wanted.insert(0, detection)
    return wanted


def model_rows(directory=None):
    """设置页对话框的数据源：每个可下载模型一行，含本机是否已就绪。"""
    directory = str(directory or ocr_models.active_model_dir())
    found = ocr_models.model_cache_info(directory)['models']
    ready_files = {m['name'] for m in found if m.get('ready')}
    rows = []
    for item in MODEL_FILES:
        row = dict(item)
        row['ready'] = item['file'] in ready_files
        row['url'] = official_url(item)
        rows.append(row)
    return rows


def installed_languages(directory=None):
    """当前读取目录里已经能离线识别的全部语言（不限于默认中英）。"""
    return ocr_models.installed_languages(directory)


def _friendly(exc):
    text = str(exc or '').strip()
    low = text.lower()
    if isinstance(exc, urllib.error.HTTPError):
        return f"服务器返回 {exc.code}"
    if 'timed out' in low or 'timeout' in low:
        return '连接超时'
    if 'cancel' in low:
        return '已取消'
    return (text[:120] or exc.__class__.__name__)


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise ModelDownloadCancelled()


def _fetch_zip(entry, part_path, on_progress=None, cancel=None,
               urls=None, opener=None):
    """把 zip 下载到 ``part_path``，支持断点续传与多源回退。

    服务端忽略 Range 返回 200 时从头覆盖写；返回 416 说明本地 .part 已完整。
    任何一个源中途断线都保留已完成部分，切下一个源继续 Range，不重下。
    """
    urls = list(urls if urls is not None else download_urls(entry))
    opener = opener or urllib.request.urlopen
    last_error = None
    for url in urls:
        _check_cancel(cancel)
        offset = 0
        if os.path.isfile(part_path):
            try:
                offset = os.path.getsize(part_path)
            except OSError:
                offset = 0
        headers = {'User-Agent': 'TranslationTool-OCR-Model/1.0',
                   'Accept-Encoding': 'identity'}
        if offset:
            headers['Range'] = f"bytes={offset}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener(req, timeout=CONNECT_TIMEOUT) as resp:
                status = int(getattr(resp, 'status', 0)
                             or getattr(resp, 'code', 0) or 200)
                if status == 416:
                    return part_path
                # 206 = 续传成功；200 且原本有 .part = 服务端忽略 Range
                append = bool(offset and status == 206)
                if offset and status != 206:
                    offset = 0
                # 有些代理嘴上回 206，实际却从 0（或别的起点）发包；直接
                # 追加会拼出一个永远校验不过的坏 zip，必须先对齐起点。
                if append:
                    content_range = resp.headers.get('Content-Range')
                    match = re.match(
                        r'\s*bytes\s+(\d+)\s*-\s*(\d+)\s*/',
                        str(content_range or ''))
                    if not match:
                        # HTTP 规定 206 必须带 Content-Range；没有就无从确认
                        # 续传起点，盲追加会拼出坏包，宁可从头重写。
                        append, offset = False, 0
                    else:
                        start = int(match.group(1))
                        if start == 0 or start > offset:
                            append, offset = False, 0   # 从头重写，别留缺口
                        elif start < offset:
                            with open(part_path, 'r+b') as old:
                                old.truncate(start)
                            offset = start
                try:
                    remaining = int(resp.headers.get('Content-Length') or 0)
                except (TypeError, ValueError):
                    remaining = 0
                total = offset + remaining
                done = offset
                if on_progress:
                    on_progress(done, total)
                with open(part_path, 'ab' if append else 'wb') as out:
                    while True:
                        _check_cancel(cancel)
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if on_progress:
                            on_progress(done, total)
            return part_path
        except ModelDownloadCancelled:
            raise
        except Exception as exc:                 # 换下一个源继续（保留 .part）
            last_error = exc
            continue
    raise ModelDownloadError(
        f"{entry['title']}（{entry['file']}）下载失败：{_friendly(last_error)}。"
        "可点「打开官方模型页」用浏览器下载，再点设置页「导入本地模型」；"
        "已下载的部分会保留，下次自动续传。")


def _extract_verified(entry, zip_path, target_dir, cancel=None):
    """校验官方 md5 后把 .pth 原子写入模型目录；坏文件不落盘。"""
    tmp_path = None
    try:
        with zipfile.ZipFile(zip_path) as archive:
            member = next(
                (name for name in archive.namelist()
                 if os.path.basename(name) == entry['file']), None)
            if not member:
                raise ModelDownloadError(
                    f"下载的压缩包里没有 {entry['file']}，可能拿到了错误页面；"
                    "请重试或改用官方模型页手动下载")
            tmp_path = os.path.join(target_dir, entry['file'] + '.installing')
            digest = hashlib.md5()
            with archive.open(member) as src, open(tmp_path, 'wb') as out:
                while True:
                    _check_cancel(cancel)
                    chunk = src.read(CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != entry['md5']:
                _remove_tmp(tmp_path)
                raise ModelDownloadError(
                    f"{entry['file']} 校验不通过（md5 与官方不一致），"
                    "文件已丢弃，请重新下载，避免损坏的模型被识别器读到")
            _check_cancel(cancel)
            os.replace(tmp_path, os.path.join(target_dir, entry['file']))
    except (ModelDownloadCancelled, ModelDownloadError):
        _remove_tmp(tmp_path)
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        _remove_tmp(tmp_path)
        raise ModelDownloadError(
            f"{entry['file']} 解压失败：{_friendly(exc)}；"
            "可能是下载中断，重试会自动续传") from exc


def _remove_tmp(path):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _file_md5(path):
    digest = hashlib.md5()
    with open(path, 'rb') as src:
        while True:
            chunk = src.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def is_installed(entry, directory):
    """本地文件是否就是官方那个模型（md5 一致才算，0 字节不算）。"""
    path = os.path.join(directory, entry['file'])
    if not os.path.isfile(path) or not os.path.getsize(path):
        return False
    try:
        return _file_md5(path) == entry['md5']
    except OSError:
        return False


def download_models(entries, target_dir=None, on_progress=None,
                    on_stage=None, cancel=None, urls_for=None, opener=None,
                    ensure_detection=True):
    """批量下载并校验安装，返回 ``{'installed', 'skipped', 'target_dir'}``。

    ``on_progress(done, total, label)`` 字节进度；``on_stage(i, n, label)``
    第几个文件。任一步失败抛中文 :class:`ModelDownloadError`，已完成的文件
    保留在模型目录（下次不会重下）。``urls_for`` / ``opener`` 仅供测试注入，
    ``ensure_detection`` 供单文件行为测试关掉「自动补检测模型」。
    """
    items = []
    for item in entries or ():
        if isinstance(item, str):
            item = _BY_FILE.get(item) or entry_for_language(item)
        if item and item not in items:
            items.append(item)
    if not items:
        raise ModelDownloadError("没有选中任何模型")
    directory = os.path.abspath(str(target_dir or ocr_models.active_model_dir()))
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise ModelDownloadError(
            f"无法创建模型目录：{_friendly(exc)}；"
            "可在设置页「导入本地模型… → 直接指定模型目录」换一个可写目录") from exc
    # 检测模型必需：只勾了语言模型时自动补上，否则下载完仍无法离线识别。
    detection = _BY_FILE[DETECTION_FILE]
    if (ensure_detection
            and any(it['file'] != DETECTION_FILE for it in items)
            and detection not in items
            # 目录里躺着损坏 / 0 字节的检测模型时也要补下，否则下完语言
            # 模型依旧没法离线识别。
            and not is_installed(detection, directory)):
        items.insert(0, detection)
    installed, skipped = [], []
    try:
        for index, item in enumerate(items, 1):
            _check_cancel(cancel)
            if is_installed(item, directory):
                skipped.append(item['file'])
                if on_stage:
                    on_stage(index, len(items), item['title'])
                continue
            if on_stage:
                on_stage(index, len(items), item['title'])
            part_path = os.path.join(directory, item['zip'] + '.part')
            urls = list((urls_for(item) if urls_for else None)
                        or download_urls(item))
            progress = (lambda done, total, label=item['title']:
                        on_progress(done, total, label)) if on_progress else None
            last_error = None
            for url in urls:
                _check_cancel(cancel)
                try:
                    # 一次只给一个源：网络中断时保留 .part 让下一个源续传；
                    # 内容坏了则丢弃 .part 从头重下，避免坏字节一直被追加。
                    _fetch_zip(item, part_path, on_progress=progress,
                               cancel=cancel, urls=[url], opener=opener)
                except ModelDownloadCancelled:
                    raise
                except Exception as exc:
                    last_error = exc
                    continue
                _check_cancel(cancel)
                try:
                    _extract_verified(item, part_path, directory, cancel=cancel)
                except ModelDownloadCancelled:
                    raise
                except Exception as exc:
                    # HTML 错误页 / 被篡改的包：留着会让以后每次续传都拼出
                    # 永远校验不过的坏文件，必须丢掉再换下一个源。
                    last_error = exc
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                    continue
                try:
                    os.remove(part_path)      # 校验通过、落盘成功后再清临时包
                except OSError:
                    pass
                installed.append(item['file'])
                last_error = None
                break
            if last_error is not None:
                raise last_error
    except Exception as exc:
        # 批量中途失败 / 取消时，前面已经校验落盘的模型必须让 UI 知道：
        # 设置页要刷新状态、主窗口要重建识别器，否则「下了一部分却像没生效」。
        try:
            exc.installed = list(installed)
        except (AttributeError, TypeError):
            pass
        raise
    return {'installed': installed, 'skipped': skipped,
            'target_dir': directory}


def download_languages(languages, **kwargs):
    """按语言代码下载（自动带上文字检测模型）。"""
    return download_models(entries_for_languages(languages), **kwargs)


def language_hint(languages=None):
    """给 UI 的一句话：当前识别语言需要哪些文件、是否已经就位。

    这里只读文件元数据：md5 全量校验留给真正下载前，避免每次刷新界面
    都把几百 MB 的 .pth 读一遍卡住 UI。
    """
    from config import get_ocr_languages
    langs = list(languages) if languages else list(get_ocr_languages()[0])
    items = entries_for_languages(langs)
    directory = ocr_models.active_model_dir()
    ready = {m['name'] for m in
             ocr_models.model_cache_info(directory)['models']
             if m.get('ready')}
    missing = [it['title'] for it in items if it['file'] not in ready]
    if not missing:
        return "当前识别语言所需的模型都已就位，可以直接离线识别。"
    return ("当前识别语言需要：" + "、".join(it['file'] for it in items)
            + "；还缺 " + "、".join(missing) + "。")


def cancel_event():
    """统一的取消标记（UI 按钮与后台线程各持同一个 Event）。"""
    return threading.Event()


def total_size(entries):
    return sum(int(it.get('size') or 0) for it in entries or ())


def languages_for_files(files):
    """已安装的模型文件名 → 它们支持的语言代码（去重、按清单顺序）。"""
    result = []
    for name in files or ():
        item = _BY_FILE.get(name)
        if item:
            for code in item['langs']:
                if code not in result:
                    result.append(code)
    return result


def single_language_files(files):
    """返回 ``[(文件名, 唯一语言代码)]``：可安全地建议「一键切换」的语言。

    共用模型（latin_g2.pth 等）覆盖 6 种语言，猜用户想用哪一种会切错，
    这里只把一对一的语言交给设置页做快捷切换建议。
    """
    result = []
    for name in files or ():
        item = _BY_FILE.get(name)
        if item and len(item['langs']) == 1:
            result.append((name, item['langs'][0]))
    return result


def remove_part_files(directory=None):
    """只读诊断辅助：列出遗留的 .part / .installing 半成品（不删除用户文件）。"""
    directory = str(directory or ocr_models.active_model_dir())
    try:
        return [name for name in os.listdir(directory)
                if name.endswith(('.part', '.installing'))]
    except OSError:
        return []
