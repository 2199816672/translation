"""
OCR文字识别模块 - 支持 Windows 系统自带 和 EasyOCR 双引擎
"""
import copy
import hashlib
import os
import re
import subprocess
import sys
import threading
import time
import warnings

from pathlib import Path

from subprocess_util import pip_cmd, pip_process
from result_cache import get_cache, make_key


def _silence_third_party_warnings():
    """只静默 EasyOCR / torch 在 CPU 上必定刷出的两条无害 UserWarning。

    这两条来自 torch 自身（量化 API 弃用提示、无 GPU 时 pin_memory 无效），
    既不是本程序报错，也不影响识别结果，但每次启动都会在控制台刷屏，
    容易让用户误以为出错了。其它 warning / 错误一律原样保留；
    设环境变量 TT_SHOW_LIB_NOTICES=1 可关闭过滤。
    """
    if os.environ.get("TT_SHOW_LIB_NOTICES") == "1":
        return
    warnings.filterwarnings(
        "ignore", message=r"torch\.quantize_per_tensor.*deprecated",
        category=UserWarning)
    warnings.filterwarnings(
        "ignore",
        message=r"'pin_memory' argument is set as true but no accelerator is found",
        category=UserWarning)


_silence_third_party_warnings()


# 最近一次自检的真实异常，供设置页 tooltip / 诊断展示。以前只捕 ImportError，
# 遇到 OSError(WinError 126，DLL 找不到) 之类会被上层 except Exception 静默
# 吞成「未安装」，用户完全不知道组件其实已经装好了。
_LAST_CHECK_ERROR = {}

# 组件是否真的落盘：与「本进程能否 import」分开判定。pip 在子进程里装完
# 后，主进程可能因 torch 等原生 DLL 半加载状态暂时导不进来；这时候应该提示
# 重启，而不是谎报「还差引擎」让用户无限重装。
_ENGINE_MARKERS = {
    'easy': ('easyocr/__init__.py', 'easyocr-*.dist-info'),
    # pip 会把 wheel 名里的点和连字符归一化成下划线：实际目录是
    # winrt_windows_media_ocr-<ver>.dist-info，`winrt-*.dist-info` 恒不命中，
    # 导致装好后仍误判「未安装」、反复重装。用宽松匹配覆盖 2.x/3.x 命名。
    'windows': (None, 'winrt*ocr*.dist-info'),
}


def engine_check_error(engine):
    """返回最近一次 ``check_engine_available`` 捕获到的真实异常文本。"""
    return _LAST_CHECK_ERROR.get(engine, '')


def engine_files_installed(engine):
    """只查 user_libs 里的包文件，不受本次运行的 import 状态影响。"""
    marker = _ENGINE_MARKERS.get(engine)
    if not marker:
        return False
    try:
        from app_paths import user_libs_dir
        root = Path(str(user_libs_dir()))
        if not root.is_dir():
            return False
        pkg_file, dist_glob = marker
        if pkg_file and not (root / pkg_file).is_file():
            return False
        if dist_glob and not any(p.is_dir() for p in root.glob(dist_glob)):
            return False
        return True
    except Exception:
        return False


def check_engine_available(engine):
    """检查指定 OCR 引擎在**本次进程**能否导入，并记下真实失败原因。

    注意捕获所有 Exception：torch / scipy 的 DLL 加载失败抛的是 OSError，
    不是 ImportError；漏掉它就会把「已装好但需重启」误报成「未安装」。
    """
    # 设置页刚在线装完组件时，主进程的目录缓存 / DLL 目录可能还没刷新
    from app_paths import refresh_user_libs
    refresh_user_libs()
    _LAST_CHECK_ERROR.pop(engine, None)
    if engine == 'windows':
        try:
            import winrt.windows.media.ocr
            return True
        except Exception as exc:
            _LAST_CHECK_ERROR[engine] = f"{type(exc).__name__}: {exc}"
            return False
    elif engine == 'easy':
        try:
            import easyocr
            return True
        except Exception as exc:
            _LAST_CHECK_ERROR[engine] = f"{type(exc).__name__}: {exc}"
            return False
    return False


def _imread_unicode(path):
    """cv2.imread 在 Windows 走 ANSI fopen，中文路径会直接返回 None。"""
    import cv2
    import numpy as np
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except (OSError, ValueError):
        return None


# ── 小选区 OCR 前处理：小字里的 '.' '/' 会被引擎当噪点吞掉 ──────
# 本机实测（segoeui 深色底白字，8 组字号）：文字高度 12~14px 时 Windows OCR
# 会把 "https://www.douyin.com/jingxuan" 认成 "https:/Aw.w.douyin.com/…"、
# "https://www douyin.com\"ingxuan"，16px 以上才稳定。把小选区放大到短边
# ~160px 后完整识别率从 2/8 提升到 4/8，且不会把原本正确的结果改坏。
# 放大只作用于小选区；全屏截图原样送入，避免内存 / 耗时翻倍。
_OCR_TARGET_HEIGHT = 160.0
_OCR_MAX_SCALE = 4.0
_OCR_MAX_SOURCE_PIXELS = 2_000_000


def prepare_for_ocr(img):
    """返回 (供 OCR 的图, 放大倍数)。

    调用方【必须】把引擎返回的坐标除以这个倍数还原到原图，否则截图翻译
    的译文框 / 词点选框会整体偏移。
    """
    if img is None:
        return img, 1.0
    try:
        h, w = img.shape[:2]
    except (AttributeError, IndexError, ValueError):
        return img, 1.0
    if h <= 0 or w <= 0 or w * h > _OCR_MAX_SOURCE_PIXELS:
        return img, 1.0
    scale = min(_OCR_MAX_SCALE, max(1.0, _OCR_TARGET_HEIGHT / float(h)))
    max_out = _OCR_MAX_SOURCE_PIXELS * 2
    if w * h * scale * scale > max_out:
        scale = min(scale, (max_out / (w * h)) ** 0.5)
    if scale < 1.15:
        return img, 1.0
    import cv2
    out = cv2.resize(img, None, fx=scale, fy=scale,
                     interpolation=cv2.INTER_LANCZOS4)
    return out, scale


def binarize_for_ocr(img):
    """URL 二次识别用：Otsu 二值化并保证白底黑字，尺寸 / 坐标不变。"""
    import cv2
    import numpy as np
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    _, bw = cv2.threshold(gray, 0, 255,
                          cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if float(np.mean(bw)) < 127:      # 黑底白字 → 反相成白底黑字
        bw = cv2.bitwise_not(bw)
    return cv2.cvtColor(bw, cv2.COLOR_GRAY2BGR)


_URL_HEAD_RE = re.compile(r"^\s*https?\b", re.I)
_URL_GOOD_RE = re.compile(r"^\s*https?://[^\s/]+\.[^\s/]+", re.I)


def looks_like_broken_url(text):
    """识别结果以 http(s) 开头，但协议或域名残缺（点被吞了）→ 值得重试。"""
    t = str(text or "")
    return bool(_URL_HEAD_RE.match(t)) and not _URL_GOOD_RE.match(t)


def is_clean_url(text):
    """增强结果确实像完整网址且没有 OCR 乱码，才允许替换首次结果。"""
    t = str(text or "").strip()
    if not _URL_GOOD_RE.match(t):
        return False
    return not any(ord(ch) > 127 and not ("\u3400" <= ch <= "\u9fff")
                   for ch in t)


# ── 多语言 OCR：脚本特征 / CJK 词间空格 / 系统语言包 ──────────────
# Windows OCR 用中文引擎认日文时，平假名会被整批丢掉（实测
# "今日も一緒に頑張ろうね！" → "今 日 一 緒 頑 張 ！"）；改用系统自带的
# ja 引擎就能完整认出。EasyOCR 只装了中/英模型时也会把假名认成 "#35妆"。
# 因此「自动」模式在结果可疑时，用系统其它语言引擎重识别并择优。
_CJK_CLASS = (r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af"
              r"\u3000-\u303f\uff00-\uffef]")
# lookbehind / lookahead 都是单字符类（定长），一次 sub 即可去掉整串
_CJK_SPACE_RE = re.compile(
    r"(?<=" + _CJK_CLASS + r")[ \t]+(?=" + _CJK_CLASS + r")")
_CJK_PUNCT_SPACE_RE = re.compile(
    r"(?<=" + _CJK_CLASS + r")[ \t]+(?=[,.!?;:，。！？；：、])")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_HAN_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
# CJK 文本里冒出 # 35 妆 这类字符，基本就是「语言不对」的错认
_SUSPECT_RE = re.compile(r"[#$%&*+=~<>|`^@0-9]")
# 自动语言「粘性」复核用：只挑真正像 OCR 乱码的符号，别把网址里的
# ? = & % + 也当成换语言信号，否则每张带 URL 的截图都要重跑一堆引擎。
_AUTO_SUSPECT_RE = re.compile(r"[$*~<>|`^]|#\s*\d*\s*[\u3400-\u9fff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
# 粘性最多持续这么久：即使脚本特征没变化，也要定期重新择优，避免
# 「先截日文、再截中文」后一直到重启都在用日文引擎。
_AUTO_STICKY_TTL_SEC = 20.0


def tighten_cjk_spaces(text):
    """清掉 winrt 逐词拼接产生的 CJK 字间空格，保留英文词间空格。

    '今 日 も 一 緒 に 頑 張 ろ う ね !' → '今日も一緒に頑張ろうね!'，
    否则识别文本一堆空格、翻译会把每个字当成独立词。'Hello World' 不变。
    """
    out = str(text or "")
    for _ in range(4):
        prev = out
        out = _CJK_SPACE_RE.sub("", out)
        out = _CJK_PUNCT_SPACE_RE.sub("", out)
        if out == prev:
            break
    return out


def script_score(text):
    """给识别结果打「语言匹配度」分：假名/谚文是语种对了的最强证据，
    CJK 里夹杂的可疑符号 / 数字是错认信号，重罚。"""
    t = str(text or "")
    return (len(_KANA_RE.findall(t)) * 4.0
            + len(_HANGUL_RE.findall(t)) * 4.0
            + len(_HAN_RE.findall(t))
            + len(_LATIN_RE.findall(t)) * 0.5
            - len(_SUSPECT_RE.findall(t)) * 6.0
            - t.count(" ") * 0.5)


def needs_language_retry(text):
    """只有结果里有汉字 / 假名 / 谚文，或「非 ASCII 文本里混进可疑符号」
    时才值得换语言重试。纯英文数字（'Hello World 123'）里的数字是正常
    内容，不能因为 _SUSPECT_RE 含 0-9 就白白多跑几遍 OCR。"""
    t = str(text or "")
    if (_HAN_RE.search(t) or _KANA_RE.search(t)
            or _HANGUL_RE.search(t)):
        return True
    return bool(_SUSPECT_RE.search(t)
                and re.search(r"[^\x00-\x7f]", t))


def auto_result_needs_recheck(text, code, primary_code="", elapsed=0.0,
                              ttl=_AUTO_STICKY_TTL_SEC):
    """粘性语言结果是否明显不对 / 已过期，需要重新跑一次语言择优。

    以前「自动识别」探测一次就把引擎永久固定：先截日文再截中文，中文会
    一直被日文引擎识别，用户看到错字却没有任何提示。这里只做廉价的文本
    判定 + 定时过期，实时翻译绝大多数帧仍然复用粘性引擎，不增加耗时。

    ``ttl`` 由调用方按粘性状态给：粘在某个候选语言上可以久一点，粘在主
    引擎上时短一点，否则「先中文、20 秒内再来日文」会漏检。
    """
    t = str(text or "")
    if elapsed > ttl or not t.strip():
        return True
    if _AUTO_SUSPECT_RE.search(t):
        return True
    # 日文几乎必有假名；韩文必有谚文；繁中必有汉字。缺了就说明换语种了。
    if code == 'ja':
        return not bool(_KANA_RE.search(t))
    if code == 'ko':
        return not bool(_HANGUL_RE.search(t))
    if code == 'zh-hant':
        return not bool(_HAN_RE.search(t))
    if code:
        return not bool(_LATIN_RE.search(t) or _CYRILLIC_RE.search(t))
    # 粘在主引擎时：结果里冒出假名 / 谚文，说明这张图其实是日 / 韩文
    if primary_code in ('zh-cn', 'en'):
        return bool(_KANA_RE.search(t) or _HANGUL_RE.search(t))
    return False


_WIN_OCR_LANGS_CACHE = None


def available_windows_ocr_languages():
    """系统已安装的 Windows OCR 语言包 BCP-47 tag（小写集合）。"""
    global _WIN_OCR_LANGS_CACHE
    if _WIN_OCR_LANGS_CACHE is None:
        tags = set()
        try:
            import winrt.windows.media.ocr as wocr
            for lang in wocr.OcrEngine.available_recognizer_languages:
                tags.add(str(lang.language_tag).lower())
        except Exception:
            pass
        _WIN_OCR_LANGS_CACHE = tags
    return set(_WIN_OCR_LANGS_CACHE)


def windows_has_language(code):
    """code 形如 'ja' / 'zh-hant'；按 tag 前缀判断语言包是否已装。"""
    tags = available_windows_ocr_languages()
    return any(t == code or t.startswith(code + "-") for t in tags)


# 自动择优的候选语言序：先覆盖最容易和中文混淆的日/韩/繁中
_ALT_LANGUAGE_CODES = ("ja", "ko", "zh-hant", "fr", "de", "es", "ru")
_AUTO_PICK_MARGIN = 8.0


def alternative_language_codes(primary_code="", limit=3):
    """系统已装、且不同于主引擎的候选语言 code（最多 limit 个，控制耗时）。"""
    out = []
    for code in _ALT_LANGUAGE_CODES:
        if code == primary_code:
            continue
        if windows_has_language(code):
            out.append(code)
        if len(out) >= limit:
            break
    return out


def _tightened_line(line):
    out = dict(line)
    out["text"] = tighten_cjk_spaces(out.get("text") or "")
    return out


def auto_pick_lines(primary_lines, alternatives):
    """按脚本评分在多个语言引擎的结果里择优，返回 (lines, 胜出的 code)。

    alternatives: [(code, callable)]，callable() -> lines（与 primary 同结构）。
    只有「明显更优」才替换，中文截图不会因为 ja 引擎多认一个字就被抢走。
    """
    def _join(lines):
        return " ".join(str(ln.get("text") or "") for ln in lines)

    best = primary_lines
    best_code = None
    primary_text = _join(primary_lines)
    best_score = script_score(primary_text)
    if not needs_language_retry(primary_text):
        return best, best_code
    for code, recognize in alternatives:
        try:
            cand = recognize()
        except Exception:
            continue
        if not cand:
            continue
        cand = [_tightened_line(ln) for ln in cand]
        score = script_score(_join(cand))
        if score > best_score + _AUTO_PICK_MARGIN:
            best, best_score, best_code = cand, score, code
    return best, best_code


def _block_to_pts(block):
    """行块矩形转成 EasyOCR 的四点格式（坐标都已是原图像素）。"""
    x = float(block.get("x", 0) or 0)
    y = float(block.get("y", 0) or 0)
    w = float(block.get("w", 1) or 1)
    h = float(block.get("h", 1) or 1)
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def _image_digest(image_path):
    """按文件内容算指纹：同一张图（哪怕路径不同）只识别一次。

    分块读避免把几十 MB 的截图整个读进内存；哈希耗时远小于一次 OCR 推理。
    """
    try:
        digest = hashlib.sha256()
        with Path(str(image_path)).open("rb") as fh:
            for block in iter(lambda: fh.read(256 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return ""


def _cached_scan(recognizer, image_path, compute, kind):
    """引擎扫描结果缓存：recognize / recognize_blocks / recognize_words 共用。

    截图翻译里同一张图常被依次问「文本 / 行坐标 / 词坐标」，实时翻译还会
    反复抓到相同画面；缓存后这些重复调用都不再触发 winrt / EasyOCR 推理。
    值只存纯 Python 结构，跨线程安全（winrt 的 COM 对象本身不能跨线程）。
    """
    digest = _image_digest(image_path)
    cache = get_cache("ocr", max_entries=150)
    # 模型目录必须进 key：切换「本地模型」目录后，同一张图不能命中旧模型的
    # 识别结果，否则界面显示已切换、输出却纹丝不动。
    try:
        from ocr_models import active_model_dir
        model_dir = str(active_model_dir() or "")
    except Exception:
        model_dir = ""
    key = (make_key("o1", type(recognizer).__name__, kind,
                    tuple(getattr(recognizer, "languages", []) or []),
                    model_dir, digest)
           if digest else None)
    if key is not None:
        hit = cache.get(key)
        if hit is not None:
            return copy.deepcopy(hit)
    value = compute()
    if key is not None and value is not None:
        cache.put(key, value)
    return copy.deepcopy(value)


def install_engine(engine):
    """兼容旧接口：复用带进度的实现，失败时能拿到真实错误输出。"""
    return install_engine_with_progress(engine)


def install_engine_with_progress(engine, on_progress=None, cancel=None):
    """通过 pip 安装指定 OCR 引擎，实时回调进度。

    ``cancel`` 是可选的 ``threading.Event``：用户在设置页点「取消安装」时
    置位，看门狗随即 kill 掉 pip 子进程，读取循环立刻退出并返回「已取消」，
    不会留下一个装到一半却仍显示「安装中」的界面。
    """
    from subprocess_util import (CANCELLED_TEXT, pip_cmd,
                                 pip_install_with_mirrors)
    packages = {
        'easy': 'easyocr',
        'windows': 'winrt-runtime winrt-Windows.Media.Ocr winrt-Windows.Globalization winrt-Windows.Graphics.Imaging winrt-Windows.Storage.Streams winrt-Windows.Foundation winrt-Windows.Foundation.Collections',
    }
    pkg = packages.get(engine)
    if not pkg:
        return False, f"{engine} 无法安装"
    if cancel is not None and cancel.is_set():
        return False, CANCELLED_TEXT
    cmd, hint = pip_cmd(pkg.split())
    if cmd is None:
        return False, hint

    def on_attempt(i, total, name):
        # 让用户看见「正在换源」，而不是 403 之后长时间黑屏
        if on_progress:
            try:
                on_progress(f"[{i}/{total}] 正在使用{name}安装…\n")
            except Exception:
                pass

    label = 'winrt OCR 组件' if engine == 'windows' else 'EasyOCR 引擎'
    # 以前不指定 -i，完全听用户 pip.ini 的；失效镜像返回 403 时安装必然
    # 失败。这里显式从腾讯云镜像开始换源重试，失败也给出可照做的手动命令。
    return pip_install_with_mirrors(
        pkg.split(), on_progress=on_progress, cancel=cancel,
        on_attempt=on_attempt, label=label)


# ── Windows 系统 OCR 后端 ─────────────────────────────────────

class _ThreadLocalEngineCache:
    """按线程缓存 winrt OcrEngine：线程退出即自动释放 COM 引擎。

    实时翻译浮层每帧都新建一次性线程，用 {threading.get_ident(): engine}
    缓存会无限累积句柄；Windows 线程 ID 还会复用，复用时会命中上一个已销毁
    线程留下的、COM 单元已失效的引擎。threading.local 两个问题都不存在。
    这里刻意保留 dict 的 get / __setitem__ 接口，_ensure_engine 无需改动。
    """

    def __init__(self):
        self._local = threading.local()

    def get(self, _tid, default=None):
        return getattr(self._local, 'engine', default)

    def __setitem__(self, _tid, engine):
        self._local.engine = engine


class WindowsOCRRecognizer:
    # 用户所选语言（PaddleOCR 命名）→ Windows BCP-47 语言码
    _LANG_TO_BCP47 = {
        'ch_sim': 'zh-cn', 'ch_tra': 'zh-hant', 'en': 'en', 'ja': 'ja',
        'ko': 'ko', 'fr': 'fr', 'de': 'de', 'es': 'es', 'ru': 'ru',
        'pt': 'pt', 'it': 'it', 'ar': 'ar', 'th': 'th', 'vi': 'vi',
    }

    def __init__(self, languages=None, auto_language=False):
        if languages is None:
            languages = ['ch_sim', 'en']
        self.languages = languages
        # 「自动识别」：主引擎结果可疑时，用系统其它语言包重识别择优
        self.auto_language = bool(auto_language)
        self._auto_code = None       # 上次胜出的候选语言（粘性，避免每帧重试）
        self._auto_settled = False   # 本次会话已探测过（可被复核推翻）
        self._auto_settled_at = 0.0  # 粘性到期时间，防止换语种后一直用错引擎
        # winrt 的 OcrEngine 绑定创建它的线程的 COM 单元，跨线程调用会触发封送错误。
        # 因此不在构造时创建，改为按调用线程惰性创建并缓存（见 _ensure_engine）。
        self._lang_code = ''
        self._lang_codes = []
        self._engines = _ThreadLocalEngineCache()
        self._alt_engines = threading.local()
        self._compute_codes()

    def _compute_codes(self):
        # 按用户所选语言，逐一尝试创建对应语言的引擎（日/韩/法等不再退化成英文）
        codes = []
        for lang in self.languages or ['ch_sim', 'en']:
            code = self._LANG_TO_BCP47.get(lang)
            if code and code not in codes:
                codes.append(code)
        if not codes:
            codes = ['en', 'zh-cn']
        self._lang_codes = codes

    def _ensure_engine(self):
        """按调用线程惰性创建并缓存 OcrEngine，保证「在哪用就在哪建」，
        规避 winrt 跨线程 COM 封送报错。"""
        import winrt.windows.media.ocr as wocr
        import winrt.windows.globalization as wgl
        tid = threading.get_ident()
        engine = self._engines.get(tid)
        if engine is not None:
            return engine
        chosen = None
        for code in self._lang_codes:
            eng = wocr.OcrEngine.try_create_from_language(wgl.Language(code))
            if eng:
                engine = eng
                chosen = code
                break
        # 兜底：连英文/中文都没有（极少见）再尝试一次英文
        if engine is None:
            eng = wocr.OcrEngine.try_create_from_language(wgl.Language('en'))
            if eng:
                engine = eng
                chosen = 'en'
        if engine is None:
            raise RuntimeError(
                "Windows OCR 引擎创建失败，请检查系统是否安装了对应语言包")
        self._engines[tid] = engine
        self._lang_code = chosen
        return engine

    def _alt_engine(self, code):
        """自动择优用的备用语言引擎，按线程缓存；系统没装该语言返回 None。

        winrt 引擎同样绑定创建它的线程，所以这里也用 threading.local，
        实时翻译的一次性线程不会累积句柄。没装的语言存 None，避免反复创建。
        """
        import winrt.windows.media.ocr as wocr
        import winrt.windows.globalization as wgl
        bucket = getattr(self._alt_engines, "engines", None)
        if bucket is None:
            bucket = {}
            self._alt_engines.engines = bucket
        if code in bucket:
            return bucket[code]
        try:
            eng = wocr.OcrEngine.try_create_from_language(wgl.Language(code))
        except Exception:
            eng = None
        bucket[code] = eng
        return eng

    # 三个对外接口（纯文本 / 行块 / 词块）共用一次 winrt 识别结果。
    # 归一化成纯 Python 结构后既能缓存，也避免 winrt COM 对象跨线程封送。
    _WORD_KEYS = ("text", "x", "y", "w", "h")

    def _auto_language_lines(self, lines, img, primary_engine, recognize):
        """自动语言：粘性只用于提速，结果不对 / 过期就重新择优。

        ``recognize(src, engine) -> lines`` 由调用方注入，便于离屏行为测试
        不需要 winrt 也能验证「先日文后中文」会正确切回主引擎。
        """
        if not getattr(self, 'auto_language', False):
            return lines, primary_engine
        sticky = getattr(self, '_auto_code', None)
        text = " ".join(str(ln.get('text') or '') for ln in lines or ())
        primary_code = str(self._lang_codes[0]) if self._lang_codes else ''
        now = time.monotonic()
        settled = bool(getattr(self, '_auto_settled', False))
        elapsed = (now - float(getattr(self, '_auto_settled_at', 0.0))
                   if settled else 0.0)
        # 粘在主引擎（没选出别的语言）时短 TTL：连续实时帧仍复用，但
        # 隔几秒换一张别的语言截图能立刻重新择优，不用等 20 秒。
        ttl = _AUTO_STICKY_TTL_SEC if sticky else 2.0
        if settled and not auto_result_needs_recheck(
                text, sticky, primary_code, elapsed, ttl):
            alt = self._alt_engine(sticky) if sticky else None
            return lines, (alt or primary_engine)

        alternatives = []
        for code in alternative_language_codes(primary_code):
            alt_engine = self._alt_engine(code)
            if alt_engine is None:
                continue
            alternatives.append(
                (code, lambda e=alt_engine: recognize(img, e)))
        # 粘在别的引擎上时补跑一次主引擎，让「中文截图」有机会被选回来；
        # 本来就用主引擎时直接复用本次结果，不做无谓的第二次识别。
        primary_lines = (lines if sticky is None else
                         [_tightened_line(ln)
                          for ln in recognize(img, primary_engine)])
        lines, chosen = auto_pick_lines(primary_lines, alternatives)
        self._auto_code = chosen
        self._auto_settled = True
        self._auto_settled_at = now
        chosen_engine = primary_engine
        if chosen:
            alt = self._alt_engine(chosen)
            if alt is not None:
                chosen_engine = alt
        return lines, chosen_engine

    def _scan_lines(self, image_path):
        """真正跑一次 winrt OCR，返回 [{text, words:[{...,x2,y2}]}]。

        小选区先放大（小字里的 '.' '/' 才不会被引擎当噪点吞掉），返回的
        词坐标统一除以放大倍数还原，保证译文框 / 按词点选框仍贴在原始
        截图的位置上。
        """
        engine = self._ensure_engine()
        # 自动择优一旦判定过某语言更合适，后续直接用它的引擎作主引擎，
        # 避免实时翻译每一帧都把所有候选语言重跑一遍。
        primary_engine = engine
        sticky = getattr(self, "_auto_code", None)
        if sticky:
            alt = self._alt_engine(sticky)
            if alt is not None:
                primary_engine = alt
        try:
            import winrt.windows.graphics.imaging as wimg
            import winrt.windows.storage.streams as wss
            import cv2

            img = _imread_unicode(image_path)
            if img is None:
                raise RuntimeError(f"无法读取图片: {image_path}")
            img, scale = prepare_for_ocr(img)

            def _recognize(src, eng):
                ret, buf = cv2.imencode(".png", src)
                stream = wss.InMemoryRandomAccessStream()
                stream.write_async(buf.tobytes()).get()
                stream.seek(0)
                decoder = wimg.BitmapDecoder.create_async(stream).get()
                bitmap = decoder.get_software_bitmap_async().get()
                result = eng.recognize_async(bitmap).get()
                lines = []
                for line in result.lines:
                    text = (line.text or "").strip()
                    if not text:
                        continue
                    words = []
                    for word in (line.words or []):
                        word_text = (word.text or "").strip()
                        if not word_text:
                            continue
                        r = word.bounding_rect
                        # winrt 返回的是放大图坐标，必须还原到原图
                        x = float(r.x) / scale
                        y = float(r.y) / scale
                        width = float(r.width) / scale
                        height = float(r.height) / scale
                        words.append({
                            "text": word_text, "x": x, "y": y,
                            "w": max(1.0, width), "h": max(1.0, height),
                            "x2": x + width, "y2": y + height,
                        })
                    lines.append({"text": text, "words": words})
                return lines

            # winrt 会把 CJK 逐词用空格拼起来（'今 日 も …'），先清掉，
            # 否则识别文本和翻译都会把每个字当成独立词。
            lines = [_tightened_line(ln)
                     for ln in _recognize(img, primary_engine)]

            # 「自动识别」：主引擎结果可疑时用系统其它语言包重识别择优。
            # 粘性只用来省掉实时翻译里绝大多数帧的重复识别，一旦结果
            # 脚本特征不对 / 过期，就重新择优并换掉主引擎。
            lines, primary_engine = self._auto_language_lines(
                lines, img, engine, _recognize)

            # 网址的小数点 / 斜杠最容易被吞。只在「明显是残缺 URL」时做一次
            # Otsu 增强重识别，且只有增强结果确实更像完整网址才采纳；增强
            # 失败也保留首次结果，绝不让整个 OCR 因为重试而失败。
            if looks_like_broken_url(" ".join(ln["text"] for ln in lines)):
                try:
                    enhanced = _recognize(binarize_for_ocr(img),
                                          primary_engine)
                    if is_clean_url(" ".join(ln["text"] for ln in enhanced)):
                        lines = [_tightened_line(ln) for ln in enhanced]
                except Exception:
                    pass
            return lines
        except Exception as e:
            raise RuntimeError(f"Windows OCR识别失败: {e}\n提示: 请在系统设置中安装对应语言包")

    def _lines(self, image_path):
        return _cached_scan(self, image_path,
                            lambda: self._scan_lines(image_path), "lines")

    @classmethod
    def _word_blocks(cls, words):
        return [{k: w[k] for k in cls._WORD_KEYS} for w in words]

    def recognize(self, image_path):
        """纯文本接口，供主页 / 文档解析使用。"""
        lines_with_y = [
            (line["text"], line["words"][0]["y"] if line["words"] else 0.0)
            for line in self._lines(image_path)
        ]
        if not lines_with_y:
            return ""
        lines_with_y.sort(key=lambda x: x[1])
        avg_h = max(1, (lines_with_y[-1][1] - lines_with_y[0][1])
                    / max(1, len(lines_with_y) - 1))
        parts = [lines_with_y[0][0]]
        for i in range(1, len(lines_with_y)):
            gap = lines_with_y[i][1] - lines_with_y[i-1][1]
            if gap > avg_h * 1.6:
                parts.append("\n")
            parts.append(lines_with_y[i][0])
        return '\n'.join(parts)

    def recognize_blocks(self, image_path):
        """返回带位置的行块 [{text,x,y,w,h,words}]，坐标为原图像素。"""
        blocks = []
        for line in self._lines(image_path):
            words = line.get("words") or []
            if words:
                x = min(w["x"] for w in words)
                y = min(w["y"] for w in words)
                x2 = max(w["x2"] for w in words)
                y2 = max(w["y2"] for w in words)
            else:
                x = y = 0.0
                x2 = y2 = 1.0
            blocks.append({
                "text": line["text"], "x": float(x), "y": float(y),
                "w": max(1.0, float(x2 - x)),
                "h": max(1.0, float(y2 - y)),
                # 原生词坐标随行块一起返回，提取按词点选时不必再跑一次 OCR
                "words": self._word_blocks(words),
            })
        blocks.sort(key=lambda b: (b["y"], b["x"]))
        return blocks

    def recognize_words(self, image_path, blocks=None):
        """返回【词级】块 [{text,x,y,w,h}]，坐标为传入图片的原图像素。

        传入同一次识别的 blocks 时直接复用其中的 words 字段；没有词坐标的
        行块原样返回，由 text_segment.blocks_to_words 统一再切词。
        """
        if blocks is not None:
            out = []
            for b in blocks:
                inner = b.get("words") or []
                if inner:
                    out.extend(dict(w) for w in inner)
                else:
                    out.append(b)
            return out
        words = []
        for line in self._lines(image_path):
            words.extend(self._word_blocks(line.get("words") or []))
        if not words:
            return self.recognize_blocks(image_path)
        words.sort(key=lambda b: (b["y"], b["x"]))
        return words


# ── EasyOCR 后端 ──────────────────────────────────────────────

EASY_MODEL_DIR = os.path.join(os.path.expanduser("~"), '.EasyOCR', 'model')


def _check_easy_model_exists(languages):
    """本地是否已有「至少一门语言」可离线识别（含手动导入与旧版目录）。"""
    import ocr_models
    return bool(ocr_models.reader_languages(languages))


class EasyOCRRecognizer:
    def __init__(self, languages=None, auto_language=False):
        if languages is None:
            languages = ['ch_sim', 'en']
        self.languages = languages
        self.auto_language = bool(auto_language)
        self._reader_langs = []
        # 自动语言回退的粘性：胜出后只试那一个语言；连续几次没胜出就
        # 停止探测，避免中文截图每次都白跑几遍 Windows OCR。
        self._auto_fallback_code = None
        self._auto_fallback_misses = 0
        self.reader = None
        self._reader_lock = threading.Lock()
        self.model_exists = _check_easy_model_exists(languages)
        if self.model_exists:
            print("EasyOCR: 模型已存在，跳过下载")
        else:
            print("EasyOCR: 正在初始化模型，首次运行需要下载模型文件，请稍候...")

    def _init_reader(self):
        if self.reader is not None:
            return self.reader
        # 多线程并发首次识别时，避免各自创建 Reader（重复模型下载 / 写同一目录冲突）
        with self._reader_lock:
            if self.reader is not None:
                return self.reader
            import easyocr
            # 仅在有 CUDA 时启用 GPU，否则无显卡机器会直接报错
            try:
                import torch
                use_gpu = torch.cuda.is_available()
            except Exception:
                use_gpu = False
            import ocr_models
            model_dir = ocr_models.resolve_model_dir(self.languages)
            # 只启用本地已齐备的语言：用户按「手动下载说明」放了检测模型 +
            # zh_sim_g2.pth 两个文件时，绝不能再为没下的 english_g2.pth 联网，
            # 否则 Reader 直接初始化失败，看起来就像「模型没识别到」。
            usable = ocr_models.available_languages(
                model_dir, self.languages)
            reader_langs = usable or self.languages
            self._reader_langs = list(reader_langs)
            download_enabled = not bool(usable)
            if usable:
                print("EasyOCR: 使用本地模型离线识别，启用语言 "
                      + ",".join(usable))
            if not self.model_exists:
                print("EasyOCR: 开始下载模型文件...")
            try:
                self.reader = easyocr.Reader(
                    reader_langs, gpu=use_gpu,
                    model_storage_directory=model_dir,
                    download_enabled=download_enabled)
            except TypeError:
                # 极旧版 easyocr 不接受这两个参数，退回原行为
                self.reader = easyocr.Reader(reader_langs, gpu=use_gpu)
            if not self.model_exists:
                print("EasyOCR: 模型下载完成！")
                self.model_exists = True
        return self.reader

    def _scan_results(self, image_path):
        """真正跑一次 EasyOCR，转成可缓存的纯 Python 结构。

        recognize()（纯文本）与 recognize_blocks()（行坐标）共用这一次推理，
        以前两个接口各跑一遍 readtext，是截图翻译里最贵的一处重复计算。
        """
        try:
            reader = self._init_reader()
            img = _imread_unicode(image_path)
            if img is None:
                raise RuntimeError(f"无法读取图片: {image_path}")
            # 与 Windows OCR 一致：小选区放大让 '.' '/' 不被吞，pts 按倍数
            # 还原到原图，recognize_blocks 的贴回坐标才不会整体偏移。
            img, scale = prepare_for_ocr(img)
            results = reader.readtext(img) or []
            out = [{"text": r[1],
                    "pts": [[float(p[0]) / scale, float(p[1]) / scale]
                            for p in r[0]]}
                   for r in results]
            if getattr(self, "auto_language", False):
                out = self._auto_language_fallback(image_path, out)
            return out
        except Exception as e:
            msg = str(e)
            if "CUDA" in msg or "gpu" in msg.lower():
                raise RuntimeError(f"GPU加速不可用: {msg}\n原因: 显卡驱动可能需要更新，或显存不足")
            if "model" in msg.lower() or "download" in msg.lower():
                raise RuntimeError(
                    f"OCR模型加载失败: {msg}\n"
                    "原因: 模型文件缺失或损坏。请点设置页「检测本地模型」"
                    "查看缺哪些文件，或点「手动下载说明」重新下载后放进模型"
                    "文件夹（不要删除已经下好的模型）")
            raise RuntimeError(f"EasyOCR识别失败: {msg}")

    def _auto_language_fallback(self, image_path, results):
        """只装了中/英模型时，EasyOCR 会把日文假名认成 '#35妆'。

        结果里出现假名 / 谚文 / 可疑符号、且本地缺对应语言模型时，借用系统
        自带的 Windows OCR 语言包重识别（0 MB、无需下载），明显更好才采用。
        中文截图（无假名、无可疑符号）完全不走这条路径。
        """
        text = " ".join(str(r.get("text") or "") for r in results)
        if not (_KANA_RE.search(text) or _HANGUL_RE.search(text)
                or _SUSPECT_RE.search(text)):
            return results
        # 以前连续 3 次没借到系统语言包就永久停用这条兜底：之后再来一张
        # 日文截图也不会重试。改成按时间窗口复位，并且别把粘性语言锁死。
        now = time.monotonic()
        if now - float(getattr(self, '_auto_fallback_at', 0.0)) > _AUTO_STICKY_TTL_SEC:
            self._auto_fallback_misses = 0
        self._auto_fallback_at = now
        if getattr(self, "_auto_fallback_misses", 0) >= 3:
            return results
        reader_langs = set(getattr(self, "_reader_langs", None) or [])
        pairs = (("ja", "ja", ["ja", "en"]),
                 ("ko", "ko", ["ko", "en"]),
                 ("zh-hant", "ch_tra", ["ch_tra", "en"]))
        sticky = getattr(self, "_auto_fallback_code", None)
        if sticky:
            pairs = tuple(p for p in pairs if p[0] == sticky)
        best, best_score = results, script_score(text)
        won = None
        for code, model_lang, langs in pairs:
            if model_lang in reader_langs or not windows_has_language(code):
                continue
            try:
                blocks = WindowsOCRRecognizer(
                    languages=langs).recognize_blocks(image_path)
            except Exception:
                continue
            cand = [{"text": tighten_cjk_spaces(b.get("text") or ""),
                     "pts": _block_to_pts(b)} for b in blocks]
            score = script_score(" ".join(c["text"] for c in cand))
            if score > best_score + _AUTO_PICK_MARGIN:
                best, best_score, won = cand, score, code
        if won:
            self._auto_fallback_code = won
            self._auto_fallback_misses = 0
        else:
            self._auto_fallback_misses = (
                getattr(self, '_auto_fallback_misses', 0) + 1)
            # 粘性语言这次没帮上忙，下一张图重新全量探测
            self._auto_fallback_code = None
        return best

    def _results(self, image_path):
        return _cached_scan(self, image_path,
                            lambda: self._scan_results(image_path), "results")

    def recognize(self, image_path):
        items = []
        for r in self._results(image_path):
            text = (r["text"] or "").strip()
            if not text:
                continue
            pts = r["pts"]
            y = (pts[0][1] + pts[2][1]) / 2
            items.append((text, y))
        if not items:
            return ""
        items.sort(key=lambda x: x[1])
        avg_h = max(1, (items[-1][1] - items[0][1]) / max(1, len(items) - 1))
        parts = [items[0][0]]
        for i in range(1, len(items)):
            gap = items[i][1] - items[i-1][1]
            if gap > avg_h * 1.6:
                parts.append("\n")
            parts.append(items[i][0])
        return '\n'.join(parts)

    def recognize_blocks(self, image_path):
        """返回带位置的文本块 [{text,x,y,w,h}]，坐标为传入图片的原图像素。"""
        blocks = []
        for r in self._results(image_path):
            text = (r["text"] or "").strip()
            if not text:
                continue
            pts = r["pts"]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            x, y = min(xs), min(ys)
            blocks.append({"text": text, "x": x, "y": y,
                           "w": max(1.0, max(xs) - x),
                           "h": max(1.0, max(ys) - y)})
        blocks.sort(key=lambda b: (b["y"], b["x"]))
        return blocks

    def recognize_words(self, image_path, blocks=None):
        """EasyOCR 只给行级 bbox，词级坐标由 text_segment.blocks_to_words
        按显示宽度分摊；这里保持接口与其它引擎一致，返回原始行块。
        传入 blocks 时直接复用，不重复跑一次 readtext。
        """
        if blocks is not None:
            return list(blocks)
        return self.recognize_blocks(image_path)


# ── 全局单例 ──────────────────────────────────────────────────

_ocr_instance = None
_current_engine = None
_current_languages = None
_current_auto = None


def resolve_ocr_engine(engine, languages):
    """EasyOCR 缺所选语言模型时，自动改用系统自带的 Windows OCR。

    例：选「日语」但本地只有 ch_sim/en 模型，拿中文模型硬认会把假名变成
    '#35妆'；系统装了 ja 语言包就直接用它（0 MB、免下载）。没有对应语言包
    时保留原引擎，至少还能出结果，并在设置页给出下载模型的入口。
    """
    if engine != 'easy':
        return engine
    # 除中 / 英外的任何语言都需要对应官方模型；别把新增预设漏在硬编码
    # 名单外（否则「下载了葡语模型却仍拿中文模型硬认」）。
    needed = [l for l in (languages or [])
              if l not in ('ch_sim', 'en')]
    if not needed:
        return engine
    try:
        import ocr_models
        model_dir = ocr_models.resolve_model_dir(languages)
        usable = set(ocr_models.available_languages(model_dir, languages))
    except Exception:
        return engine
    if all(lang in usable for lang in needed):
        return engine
    to_tag = {'ja': 'ja', 'ko': 'ko', 'ch_tra': 'zh-hant', 'fr': 'fr',
              'de': 'de', 'es': 'es', 'ru': 'ru', 'ar': 'ar',
              'th': 'th', 'vi': 'vi', 'pt': 'pt', 'it': 'it'}
    if any(windows_has_language(to_tag.get(lang, '')) for lang in needed):
        return 'windows'
    return engine


def get_ocr_instance(languages=None, engine=None, auto_language=False):
    """获取OCR实例（单例模式，支持引擎 / 语言 / 自动识别切换）"""
    global _ocr_instance, _current_engine, _current_languages, _current_auto
    if languages is None:
        languages = ['ch_sim', 'en']
    languages = list(languages) or ['ch_sim', 'en']
    if engine is None:
        # 主窗口已按「配置 + 可用性 fallback」解析过引擎并建好实例，直接复用：
        # 若这里重新读配置，配置里那个未安装的引擎会让单例被反复重建
        # （EasyOCR 每次都要重新加载模型）。设置页切换引擎会 reset 单例。
        if _ocr_instance is not None and _current_languages == languages:
            return _ocr_instance
        from config import OCR_ENGINE
        # 尚无实例时才遵循用户在「设置 → OCR 引擎」里的选择，而不是写死常量
        try:
            from config import load_user_config
            engine = str(load_user_config().get('ocr_engine') or OCR_ENGINE)
        except Exception:
            engine = OCR_ENGINE
        if not check_engine_available(engine):
            for fallback in ('windows', 'easy'):
                if fallback != engine and check_engine_available(fallback):
                    engine = fallback
                    break
    # 语言也必须参与缓存判定：主窗口传用户选的 OCR_LANGUAGES，文档图片解析
    # 用默认语言，只看 engine 会让两个调用方共用一个语言不符的实例。
    if (_ocr_instance is not None and _current_engine == engine
            and _current_languages == languages
            and _current_auto == bool(auto_language)):
        return _ocr_instance
    cls = EasyOCRRecognizer if engine == 'easy' else WindowsOCRRecognizer
    # 只有真的开启自动识别才传新关键字：老调用方 / 测试桩用位置参数替换
    # 构造器时不接受关键字，别因为一个默认 False 的参数把它们弄崩。
    if auto_language:
        _ocr_instance = cls(languages, auto_language=True)
    else:
        _ocr_instance = cls(languages)
    _current_engine = engine
    _current_languages = languages
    _current_auto = bool(auto_language)
    return _ocr_instance


def reset_ocr_instance():
    """重置OCR实例（切换引擎 / 语言 / 模型目录时调用）"""
    global _ocr_instance, _current_engine, _current_languages, _current_auto
    _ocr_instance = None
    _current_engine = None
    _current_languages = None
    _current_auto = None
    # 清掉旧的扫描缓存：换模型目录后即使 key 已含目录，清一次也能避免
    # 历史版本的旧 key 残留命中，确保「切换即生效」。
    try:
        get_cache("ocr").clear()
    except Exception:
        pass
