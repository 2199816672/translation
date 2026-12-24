#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图片 / 文档图片处理：去水印、扫描件增强、裁边、旋转、格式转换与合并 PDF。

设计约束（与冻结版打包一致）：
* 只用 Pillow + numpy，二者都随安装包内置；**不依赖 cv2 / scipy / skimage**
  （cv2 属于用户在设置页按需安装的运行时组件，默认安装包里没有）。
* 完全不碰 Qt，便于纯函数测试与后台线程调用。
* 所有操作都返回新图像，绝不原地修改调用方持有的对象；导出也绝不覆盖原文件。
"""
import glob
import os

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

# Pillow 首次 open / save 会懒加载格式插件（importlib 逐个 import）。放到
# 后台线程里才触发时，导出 PDF 会卡在插件发现上（离屏实测 >8 秒未完成）。
# 模块在主线程导入时一次预热，启动多几十毫秒，导出链路稳定；_plugins 是
# Pillow 发行包里的静态清单，冻结版同样可用。
Image.preinit()
Image.init()

# 超过这个像素数就不整张载入 numpy 数组，避免一张超大图把内存吃光
MAX_IMAGE_PIXELS = 60_000_000

IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tif', '.tiff')
SUPPORTED_FORMATS = ('PNG', 'JPG', 'WEBP', 'BMP', 'TIFF')

# 操作元数据：UI 直接据此建分段导航、下拉与参数区，避免多处清单不同步。
# group 决定它属于「去除水印 / 添加水印 / 文档工具」哪一页。
OPERATIONS = {
    'doc_watermark': {
        'label': '智能清除文档水印',
        'hint': '识别斜向大字、平铺浅字与红蓝印章，按局部纸面颜色修复；'
                '黑色正文原样保留，发黄/渐变纸面不会被洗白',
        'group': 'remove', 'needs_strength': True, 'needs_region': True,
        'region_optional': True,
    },
    'light_watermark': {
        'label': '淡化浅色水印 / 底纹（基础）',
        'hint': '按全图背景色淡化浅灰底纹与红章；适合纯白纸，处理更快',
        'group': 'remove', 'needs_strength': True, 'needs_region': False,
    },
    'inpaint_region': {
        'label': '擦除选中区域（照片水印）',
        'hint': '拖框选中水印，用周围像素调和重建 + 邻域纹理匹配；'
                '适合照片角标、logo，复杂纹理可能有轻微涂抹',
        'group': 'remove', 'needs_strength': True, 'needs_region': True,
    },
    'add_watermark': {
        'label': '添加文字水印',
        'hint': '自定义文字、居中或平铺满版，可调字号、角度、透明度与颜色',
        'group': 'add', 'needs_strength': False, 'needs_region': False,
        'needs_watermark': True,
    },
    'enhance': {
        'label': '文档增强（去底色 / 提清晰）',
        'hint': '适合拍歪、发灰的扫描件与试卷，自动色阶 + 轻度锐化',
        'group': 'tools', 'needs_strength': False, 'needs_region': False,
    },
    'grayscale': {
        'label': '转灰度 / 黑白扫描件',
        'hint': '灰度化并提升对比度，输出体积更小、更像扫描件',
        'group': 'tools', 'needs_strength': False, 'needs_region': False,
    },
    'autocrop': {
        'label': '裁掉四周白边',
        'hint': '自动找正文边界，去掉多余空白（只对浅色背景有效）',
        'group': 'tools', 'needs_strength': False, 'needs_region': False,
    },
    'rotate': {
        'label': '旋转 / 校正方向',
        'hint': '按所选角度旋转并补白边，适合手机拍歪的文档照片',
        'group': 'tools', 'needs_strength': False, 'needs_region': False,
        'needs_angle': True,
    },
    'convert': {
        'label': '格式转换 / 压缩',
        'hint': '转换成所选格式并控制质量，不改动画面内容',
        'group': 'tools', 'needs_strength': False, 'needs_region': False,
        'needs_format': True,
    },
    'brush_erase': {
        'label': '橡皮擦涂抹去水印（推荐）',
        'hint': '在预览图上按住鼠标像用橡皮擦一样涂抹水印，松开即擦除；'
                '笔刷大小可调，擦错可撤销，比拖框更贴合不规则水印',
        'group': 'remove', 'needs_strength': True, 'needs_region': False,
        'needs_brush': True,
    },
}

OPERATION_GROUPS = (
    ('remove', '去除水印'),
    ('add', '添加水印'),
    ('tools', '文档工具'),
)


def operations_in_group(group):
    return [k for k, v in OPERATIONS.items() if v['group'] == group]


def is_image_file(path):
    return os.path.splitext(str(path or ''))[1].lower() in IMAGE_EXTENSIONS


def load_image(path):
    """读图并统一为 RGB；自动按 EXIF 摆正手机照片。"""
    with Image.open(path) as src:
        img = ImageOps.exif_transpose(src).convert('RGB')
    if img.width * img.height > MAX_IMAGE_PIXELS:
        raise ValueError(
            f'图片过大（{img.width}×{img.height}），请先缩小再处理')
    return img


def _array(img):
    return np.asarray(img.convert('RGB'), dtype=np.float32)


def _image(arr):
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), 'RGB')


def _background(arr, percentile=95):
    """按通道高分位数估计背景色：白纸≈白，纯色底≈底色。"""
    flat = arr.reshape(-1, 3)
    # 大图抽样， percentile 全量算太慢
    if flat.shape[0] > 400_000:
        flat = flat[::max(1, flat.shape[0] // 400_000)]
    return np.percentile(flat, percentile, axis=0).astype(np.float32)


def remove_light_watermark(img, strength=1.0, tolerance=70.0,
                           remove_red_stamp=True):
    """淡化文档上的浅色水印 / 底纹 / 红色印章，同时保护深色正文。

    思路：浅色水印与背景的亮度差很小，正文与背景差很大。只把「够亮、
    接近背景」的像素往背景色推；深色像素完全不动。红色印章单独按
    (R 明显大于 G/B) 判定，避免把黑字一起洗掉。
    """
    a = _array(img)
    bg = _background(a)
    lum = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    bg_lum = float(bg @ np.array([0.299, 0.587, 0.114], dtype=np.float32))
    tol = max(1.0, float(tolerance))
    # 比背景暗 tol 以上视为正文（权重 0）；再往上一小段斜坡就到满权重。
    # 用 tol 当分母太缓（实测浅灰水印只淡化 41%，肉眼仍在），这里让浅色
    # 水印快速推到背景、深色正文一点不动，强度仍交给用户调。
    start = bg_lum - tol
    ramp = max(4.0, tol * 0.35)
    light = np.clip((lum - start) / ramp, 0, 1)[..., None]
    w = np.clip(light * float(strength), 0, 1)
    out = a + (bg - a) * w

    if remove_red_stamp:
        # 红色印章：R 显著高于 G/B，且不是接近白色的浅粉点
        redness = a[..., 0] - np.maximum(a[..., 1], a[..., 2])
        stamp = np.clip((redness - 28) / 40, 0, 1)
        stamp *= np.clip((bg_lum - lum + 40) / 80, 0, 1)
        stamp = (stamp * float(strength))[..., None]
        out = out + (bg - out) * np.clip(stamp, 0, 1)
    return _image(out)


def _background_map(arr, block=48, percentile=88):
    """分块高分位估计「局部纸面颜色」，再平滑放大到全尺寸。

    旧的全局单一背景色会把发黄 / 渐变的纸面整体洗白（实测亮度被抬高
    约 5）。文档正文占比通常不到 15%，所以每块取 88 分位就是那一块的
    纸面本色；水印笔画更窄，不会把分位数拉走。大图先抽样再分块，避免
    一张高分辨率扫描件把 percentile 跑成几十秒。
    """
    h, w = arr.shape[:2]
    stride = max(1, int((h * w / 600_000) ** 0.5))
    sample = arr[::stride, ::stride]
    sh, sw = sample.shape[:2]
    step = max(3, block // stride)
    bh, bw = max(1, (sh + step - 1) // step), max(1, (sw + step - 1) // step)
    small = np.empty((bh, bw, 3), np.float32)
    for by in range(bh):
        for bx in range(bw):
            patch = sample[by * step:(by + 1) * step,
                           bx * step:(bx + 1) * step].reshape(-1, 3)
            small[by, bx] = np.percentile(patch, percentile, axis=0)
    smooth = Image.fromarray(small.astype(np.uint8), 'RGB').resize(
        (w, h), Image.Resampling.BICUBIC)
    return np.asarray(smooth, dtype=np.float32)


def is_document_like(img):
    """是否像浅色纸面文档；照片不该走文档水印那条路，避免误伤画面。"""
    a = _array(img)[::4, ::4]
    bg = _background(a)
    bg_lum = float(bg @ np.array([0.299, 0.587, 0.114], dtype=np.float32))
    return bg_lum > 185 and float(bg.max() - bg.min()) < 45


def remove_document_watermark(img, strength=1.0, box=None):
    """智能清除文档水印：斜向大字 / 平铺浅字 / 中等灰度 / 彩色 / 红蓝印章。

    与「基础淡化」的区别：用**局部纸面颜色**做修复目标、按软掩膜只推
    「不是深色正文」的像素，因此发黄或渐变纸面不会被整体洗白，浅蓝浅红
    这类彩色水印与蓝章也能一起去掉。``box`` 给定时只处理框选区域，边缘
    做了羽化，适合水印只占文档一角的情况。
    """
    a = _array(img)
    bg = _background_map(a)
    lum = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    bg_lum = bg @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    dev = np.abs(a - bg).max(axis=2)
    chroma = a.max(axis=2) - a.min(axis=2)

    # 深色中性像素 = 正文，必须零权重；彩色像素不给这层保护（红蓝章要去掉）。
    # 笔画的抗锯齿灰边同样是正文，用 5px 膨胀把邻域一起保护，避免文字变细。
    core = ((bg_lum - lum > 85) & (chroma < 45)).astype(np.uint8) * 255
    grown = np.asarray(Image.fromarray(core, 'L').filter(
        ImageFilter.MaxFilter(5)), dtype=np.float32) / 255.0
    protect = 1 - grown
    # 亮度高于「正文亮度上限」的都可能是水印，包括中等灰度大字
    light = np.clip((lum - (bg_lum - 170)) / 110, 0, 1)

    paper = (np.clip((float(bg_lum.mean()) - 170) / 50, 0, 1)
             * np.clip((45 - float((bg.max(axis=2) - bg.min(axis=2)).mean())) / 30, 0, 1))
    score = np.clip((dev - 3) / 22, 0, 1) * light * protect
    color_score = np.clip((chroma - 16) / 35, 0, 1) * light * paper
    score = np.maximum(score, color_score * 0.9)

    # 印章往往偏暗偏彩色，亮度掩膜拿不到它，单独用色偏判定
    redness = a[..., 0] - np.maximum(a[..., 1], a[..., 2])
    blueness = a[..., 2] - np.maximum(a[..., 0], a[..., 1])
    stamp = np.clip((np.maximum(redness, blueness) - 25) / 40, 0, 1)
    stamp *= np.clip((bg_lum - lum + 40) / 110, 0, 1) * paper
    score = np.maximum(score, stamp)
    # 非纸面照片只做很轻的浅色淡化，绝不把画面颜色洗掉
    score *= (0.3 + 0.7 * paper)
    w = np.clip(score * float(strength), 0, 1)

    rect = clamp_box(box, img.size) if box is not None else None
    if rect is not None:
        x0, y0, x1, y1 = rect
        roi = np.zeros(w.shape, np.float32)
        feather = max(2, min(10, min(x1 - x0, y1 - y0) // 8))
        roi[y0:y1, x0:x1] = 1
        # 可分离羽化：横向取两侧最小值，纵向同理，再归一化
        fx = np.minimum(np.clip((np.arange(w.shape[1]) - x0 + feather) / feather, 0, 1),
                        np.clip((x1 - 1 - np.arange(w.shape[1]) + feather) / feather, 0, 1))
        fy = np.minimum(np.clip((np.arange(w.shape[0]) - y0 + feather) / feather, 0, 1),
                        np.clip((y1 - 1 - np.arange(w.shape[0]) + feather) / feather, 0, 1))
        roi *= fx[None, :] * fy[:, None]
        w *= roi

    return _image(a + (bg - a) * w[..., None])


def _text_font(size):
    """找一款能画中文的字体；只用系统字体，不随包分发字体文件。"""
    dirs = [os.path.join(os.environ.get('WINDIR', 'C:\\Windows'), 'Fonts')]
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets')
    if os.path.isdir(local):
        dirs.append(local)
    names = ('msyh.ttc', 'msyhbd.ttc', 'simhei.ttf', 'simsun.ttc',
             'segoeui.ttf', 'arial.ttf', 'DejaVuSans.ttf')
    for directory in dirs:
        for name in names:
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                try:
                    return ImageFont.truetype(path, int(size))
                except OSError:
                    continue
    for pattern in ('*.ttf', '*.ttc', '*.otf'):
        for path in glob.glob(os.path.join(dirs[0], pattern)):
            try:
                return ImageFont.truetype(path, int(size))
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=int(size))
    except TypeError:
        return ImageFont.load_default()


def _tile_text(text, font, color, opacity, angle):
    """画一块带角度的文字瓦片（RGBA），平铺/居中都复用它。"""
    alpha = int(round(255 * float(np.clip(opacity, 0, 1))))
    rgb = tuple(int(np.clip(c, 0, 255)) for c in color)
    bbox = font.getbbox(text)
    tw, th = max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])
    pad = max(3, int(font.size * 0.18)) if hasattr(font, 'size') else 6
    tile = Image.new('RGBA', (tw + 2 * pad, th + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((pad - bbox[0], pad - bbox[1]), text,
                              font=font, fill=rgb + (alpha,))
    angle = float(angle or 0) % 360
    if angle > 0.01:
        tile = tile.rotate(angle, resample=Image.Resampling.BICUBIC,
                           expand=True)
    return tile


def _composite_tile(layer, tile, x, y):
    """把 RGBA 瓦片按 alpha 叠加到图层，允许瓦片超出边界（自动裁剪）。"""
    x, y = int(x), int(y)
    if (x >= layer.width or y >= layer.height
            or x + tile.width <= 0 or y + tile.height <= 0):
        return
    sx0, sy0 = max(0, -x), max(0, -y)
    sx1 = min(tile.width, layer.width - x)
    sy1 = min(tile.height, layer.height - y)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    part = tile.crop((sx0, sy0, sx1, sy1))
    layer.alpha_composite(part, (max(0, x), max(0, y)))


def add_text_watermark(img, text, font_size=48, opacity=0.24,
                       color=None, angle=-30, tile=False,
                       position='center', density=1.0):
    """添加文字水印：居中 / 四角 / 斜向平铺满版，支持中文与任意角度。

    ``color=None`` 时按画面明暗自动选对比色：亮底用深蓝灰，暗底用近白，
    否则白纸文档上盖白色水印等于什么都没加。只返回新图，绝不改动原图
    对象；文字用系统字体绘制，不会往安装包里塞字体文件。
    """
    text = str(text or '').strip()
    if not text:
        raise ValueError('请输入水印文字')
    w, h = img.size
    if color is None:
        mean_lum = float(np.asarray(img.convert('L'))[::4, ::4].mean())
        color = (245, 245, 245) if mean_lum < 130 else (75, 88, 115)
    size = int(np.clip(float(font_size), 10, 400))
    font = _text_font(size)
    tile_img = _tile_text(text, font, color, opacity, angle)
    layer = Image.new('RGBA', (w, h), (0, 0, 0, 0))

    if tile:
        step_x = max(16, int(tile_img.width * float(np.clip(density, 0.6, 3.0))))
        step_y = max(16, int(tile_img.height * float(np.clip(density, 0.6, 3.0))))
        for y in range(-tile_img.height, h + tile_img.height, step_y):
            for x in range(-tile_img.width, w + tile_img.width, step_x):
                _composite_tile(layer, tile_img, x, y)
    else:
        # 居中 / 单条水印按图片短边自适应，避免小图上文字撑爆画面
        scale = min(1.0, (w * 0.72) / max(1, tile_img.width),
                    (h * 0.5) / max(1, tile_img.height))
        if scale < 1:
            tile_img = tile_img.resize(
                (max(1, int(tile_img.width * scale)),
                 max(1, int(tile_img.height * scale))),
                Image.Resampling.LANCZOS)
        gap = max(8, min(w, h) // 25)
        cx, cy = (w - tile_img.width) // 2, (h - tile_img.height) // 2
        positions = {
            'center': (cx, cy),
            'top-left': (gap, gap),
            'top-right': (w - tile_img.width - gap, gap),
            'bottom-left': (gap, h - tile_img.height - gap),
            'bottom-right': (w - tile_img.width - gap,
                             h - tile_img.height - gap),
        }
        x, y = positions.get(str(position), (cx, cy))
        _composite_tile(layer, tile_img, x, y)
    return Image.alpha_composite(img.convert('RGBA'), layer).convert('RGB')


def clamp_box(box, size):
    """把 (x0, y0, x1, y1) 夹到图像内并去掉零/负尺寸；不合适返回 None。"""
    try:
        x0, y0, x1, y1 = [int(round(float(v))) for v in box]
    except (TypeError, ValueError):
        return None
    x0, x1 = min(x0, x1), max(x0, x1)
    y0, y1 = min(y0, y1), max(y0, y1)
    w, h = size
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(w, x1), min(h, y1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return (x0, y0, x1, y1)


def scale_box(box, from_size, to_size):
    """把相对某张图选定的框，按尺寸比例映射到另一张图（批量擦除用）。"""
    if box is None:
        return None
    fw, fh = from_size
    tw, th = to_size
    if not fw or not fh:
        return None
    sx, sy = tw / fw, th / fh
    return (box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy)


def _harmonic_fill(a, rect, iterations=90):
    """Dirichlet 边界下的调和填充：四边固定为选区外真实像素，内部解 Laplace。

    纯色 / 渐变背景会得到几乎完美的重建（线性函数本身就是调和的）；
    比旧版「按距离羽化」更彻底——旧版越靠选区边缘替换权重越低，水印
    笔画压到边框时就会留下白边（实测选区内最大残留偏差 133）。
    """
    x0, y0, x1, y1 = rect
    H, W = a.shape[:2]
    bw, bh = x1 - x0, y1 - y0
    # 取外圈 3px 的中位数而不是紧贴的一行：用户框选常常差几像素没框全，
    # 单行恰好落在水印笔画上会把白色一路带进调和场（实测留下 97 的亮斑）。
    inner = a[y0:y1, x0:x1]
    left = (np.median(a[y0:y1, max(0, x0 - 3):x0], axis=1).astype(np.float32)
            if x0 > 0 else inner.mean(axis=1))
    right = (np.median(a[y0:y1, x1:min(W, x1 + 3)], axis=1).astype(np.float32)
             if x1 < W else inner.mean(axis=1))
    top = (np.median(a[max(0, y0 - 3):y0, x0:x1], axis=0).astype(np.float32)
           if y0 > 0 else inner.mean(axis=0))
    bottom = (np.median(a[y1:min(H, y1 + 3), x0:x1], axis=0).astype(np.float32)
              if y1 < H else inner.mean(axis=0))

    wx = (np.arange(bw, dtype=np.float32) / max(1, bw - 1))[None, :, None]
    wy = (np.arange(bh, dtype=np.float32) / max(1, bh - 1))[:, None, None]
    initial = 0.5 * (left[:, None, :] * (1 - wx) + right[:, None, :] * wx) \
        + 0.5 * (top[None, :, :] * (1 - wy) + bottom[None, :, :] * wy)

    work = np.empty((bh + 2, bw + 2, 3), np.float32)
    work[1:-1, 1:-1] = initial
    work[0, 1:-1], work[-1, 1:-1] = top, bottom
    work[1:-1, 0], work[1:-1, -1] = left, right
    # Jacobi 迭代；初值已是双线性解，几十次足以收敛到边界驱动的真实渐变
    for _ in range(iterations):
        work[1:-1, 1:-1] = 0.25 * (work[:-2, 1:-1] + work[2:, 1:-1]
                                   + work[1:-1, :-2] + work[1:-1, 2:])
    return work[1:-1, 1:-1], (left, right, top, bottom)


def _texture_patch(a, rect, fill, borders):
    """在邻近区域找与边界最吻合的同尺寸纹理块，避免渐变以外的纹理被抹平。"""
    x0, y0, x1, y1 = rect
    H, W = a.shape[:2]
    bw, bh = x1 - x0, y1 - y0
    left, right, top, bottom = borders
    offsets = []
    for dy in (-2 * bh, -bh, bh, 2 * bh):
        offsets.append((dy, 0))
    for dx in (-2 * bw, -bw, bw, 2 * bw):
        offsets.append((0, dx))
    offsets += [(-bh, -bw), (-bh, bw), (bh, -bw), (bh, bw)]
    best, best_score = None, float('inf')
    for dy, dx in offsets:
        sy0, sx0 = y0 + dy, x0 + dx
        if sy0 < 0 or sx0 < 0 or sy0 + bh > H or sx0 + bw > W:
            continue
        patch = a[sy0:sy0 + bh, sx0:sx0 + bw]
        # 边界吻合度优先，其次才看与调和填充是否一致
        err = (np.abs(patch[:, 0] - left).mean()
               + np.abs(patch[:, -1] - right).mean()
               + np.abs(patch[0] - top).mean()
               + np.abs(patch[-1] - bottom).mean()) / 4
        err += 0.25 * float(np.abs(patch - fill).mean())
        if err < best_score:
            best, best_score = patch, err
    return best, best_score


def inpaint_region(img, box, strength=1.0):
    """擦除框选区域：调和填充 + 邻域纹理匹配，选区外像素严格不动。"""
    rect = clamp_box(box, img.size)
    if rect is None:
        return img.copy()
    x0, y0, x1, y1 = rect
    a = _array(img)
    bw, bh = x1 - x0, y1 - y0
    fill, borders = _harmonic_fill(a, rect)
    patch, err = _texture_patch(a, rect, fill, borders)
    if patch is not None:
        # 只有边界吻合得够好才借纹理；中心偏纹理，边缘必须接回真实像素
        quality = np.clip((26 - err) / 26, 0, 1) * float(np.clip(strength, 0, 1.5)) * 0.65
        wx = np.arange(bw, dtype=np.float32) / max(1, bw - 1)
        wy = np.arange(bh, dtype=np.float32) / max(1, bh - 1)
        feather = (np.clip(np.minimum(wx, 1 - wx) * 5, 0, 1)[None, :, None]
                   * np.clip(np.minimum(wy, 1 - wy) * 5, 0, 1)[:, None, None])
        fill = fill * (1 - quality * feather) + patch * (quality * feather)
    a[y0:y1, x0:x1] = fill
    return _image(a)


def stroke_bbox(points, radius=24, size=None, pad=8):
    """笔刷轨迹在原图上的外接矩形；供增量历史只存小块像素用。"""
    xs, ys = [], []
    for p in (points or []):
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if np.isfinite(x) and np.isfinite(y):
            xs.append(x)
            ys.append(y)
    if not xs:
        return None
    try:
        r = max(2, int(float(radius)))
    except (TypeError, ValueError):
        r = 24
    margin = r + max(0, int(pad))
    x0 = int(np.floor(min(xs) - margin))
    y0 = int(np.floor(min(ys) - margin))
    x1 = int(np.ceil(max(xs) + margin))
    y1 = int(np.ceil(max(ys) + margin))
    if size is not None:
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(int(size[0]), x1), min(int(size[1]), y1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return (x0, y0, x1, y1)


def erase_stroke(img, points, radius=24, strength=1.0):
    """橡皮擦：沿鼠标笔画的圆刷覆盖区做一次调和重建，返回新图。

    与 :func:`inpaint_region` 的矩形框不同，这里用 PIL 画出笔刷掩膜（圆点
    + 连线），只在掩膜内部求解 Laplace 边界问题：掩膜外一圈的真实像素固定，
    内部用四邻域迭代逼近，因此纯色 / 渐变底能接回去而不留白边。再在距边界
    较远处混入邻域纹理，避免照片上的重复图案被抹成一片。

    ``points`` 是原图坐标序列；只用 Pillow + numpy，掩膜外像素严格不动。
    """
    try:
        radius = int(np.clip(float(radius), 2, 400))
    except (TypeError, ValueError):
        radius = 24
    pts = []
    for p in (points or []):
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if np.isfinite(x) and np.isfinite(y):
            pts.append((x, y))
    if not pts:
        return img.copy()

    mask = Image.new('L', img.size, 0)
    draw = ImageDraw.Draw(mask)
    try:
        draw.line(pts, fill=255, width=max(2, 2 * radius), joint='curve')
    except TypeError:                    # 老版本 Pillow 没有 joint 参数
        draw.line(pts, fill=255, width=max(2, 2 * radius))
    for x, y in pts:
        draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                     fill=255)
    bbox = mask.getbbox()
    if bbox is None:
        return img.copy()
    pad = max(6, radius // 2)
    x0, y0 = max(0, bbox[0] - pad), max(0, bbox[1] - pad)
    x1, y1 = min(img.width, bbox[2] + pad), min(img.height, bbox[3] + pad)
    m = np.asarray(mask.crop((x0, y0, x1, y1)), dtype=np.uint8) > 0
    if not m.any():
        return img.copy()

    a = _array(img)                      # 不原地改调用方图像
    crop = a[y0:y1, x0:x1].copy()
    h, w = m.shape
    work = crop.copy()
    # 迭代次数按掩膜面积自适应：小笔刷求得更收敛，横跨大图也不卡住界面。
    # 超大裁剪区必须压低迭代并复用同一块 padded 缓冲——旧版每轮新建一张
    # 与裁剪区等大的 float32 数组，60M 像素的图会在几轮内堆到数 GB 直接崩。
    area = h * w
    iters = int(np.clip(900_000 / max(1, int(m.sum())), 16, 90))
    if area > 12_000_000:
        iters = min(iters, 16)
    padded = np.empty((h + 2, w + 2, 3), np.float32)
    for i in range(iters):
        padded[1:-1, 1:-1] = work
        padded[0, 1:-1], padded[-1, 1:-1] = work[0], work[-1]
        padded[1:-1, 0], padded[1:-1, -1] = work[:, 0], work[:, -1]
        padded[0, 0] = work[0, 0]
        padded[0, -1] = work[0, -1]
        padded[-1, 0] = work[-1, 0]
        padded[-1, -1] = work[-1, -1]
        nxt = 0.25 * (padded[:-2, 1:-1] + padded[2:, 1:-1]
                      + padded[1:-1, :-2] + padded[1:-1, 2:])
        delta = nxt[m] - work[m]
        work[m] = nxt[m]
        if i % 6 == 5 and np.abs(delta).max() < 0.3:
            break
    del padded

    # 只改「与周围底色明显不同」的像素：渐变本身是调和函数，干净区域的
    # work 与 crop 几乎相同，直接整块写回反而会引入几级噪点（实测 0.18→3.2）。
    diff = np.abs(work - crop).max(axis=2)
    apply = np.clip((diff - 3) / 12, 0, 1) * float(np.clip(strength, 0, 1.5))
    apply = np.clip(apply, 0, 1)
    filled = crop + (work - crop) * apply[..., None]

    # 邻近同尺寸纹理块：只在掩膜中心按权重混入，边缘继续用调和结果接真像素
    best, best_err = None, float('inf')
    for dy, dx in ((-h, 0), (h, 0), (0, -w), (0, w),
                   (-h, -w), (-h, w), (h, -w), (h, w)):
        sy, sx = y0 + dy, x0 + dx
        if sy < 0 or sx < 0 or sy + h > a.shape[0] or sx + w > a.shape[1]:
            continue
        patch = a[sy:sy + h, sx:sx + w]
        err = float((np.abs(patch[:2] - crop[:2]).mean()
                     + np.abs(patch[-2:] - crop[-2:]).mean()
                     + np.abs(patch[:, :2] - crop[:, :2]).mean()
                     + np.abs(patch[:, -2:] - crop[:, -2:]).mean()) / 4)
        if err < best_err:
            best, best_err = patch, err
    if area > 12_000_000:       # 超大区域不再做纹理采样，避免再复制整块大图
        best = None
    if best is not None and best_err < 34:
        mm = Image.fromarray(m.astype(np.uint8) * 255, 'L')
        core1 = np.asarray(mm.filter(ImageFilter.MinFilter(5)),
                           dtype=np.uint8) > 0
        core2 = np.asarray(mm.filter(ImageFilter.MinFilter(9)),
                           dtype=np.uint8) > 0
        weight = np.full(m.shape, 0.12, np.float32)
        weight[core1] = 0.28
        weight[core2] = 0.42
        tw = weight * apply * np.clip((34 - best_err) / 34, 0, 1)
        wt = tw[m][..., None]
        filled[m] = filled[m] * (1 - wt) + best[m] * wt

    a[y0:y1, x0:x1][m] = np.clip(filled[m], 0, 255)
    return _image(a)


def enhance_document(img, sharpen=1.5):
    """去底色 + 自动色阶 + 轻度锐化，专治发灰的拍照文档。"""
    a = _array(img)
    bg = _background(a)
    lum = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    bg_lum = float(bg @ np.array([0.299, 0.587, 0.114], dtype=np.float32))
    # 只有中性浅色纸面才做「去底色」，彩色 / 深色照片直接走色阶，别把
    # 画面渐变当噪点洗掉
    cleaned = img
    if bg_lum > 190 and float(bg.max() - bg.min()) < 30:
        light = np.clip((lum - (bg_lum - 45)) / 45, 0, 1)[..., None]
        cleaned = _image(a + (bg - a) * light)
    cleaned = ImageOps.autocontrast(cleaned, cutoff=1)
    return ImageEnhance.Sharpness(cleaned).enhance(float(sharpen))


def to_grayscale(img, binary=False):
    gray = ImageOps.grayscale(img)
    if binary:
        arr = np.asarray(gray, dtype=np.uint8)
        # numpy 直方图版 Otsu，不依赖 cv2 / scipy
        hist = np.bincount(arr.ravel(), minlength=256).astype(np.float64)
        total = arr.size
        omega = np.cumsum(hist)
        mu = np.cumsum(hist * np.arange(256))
        mu_t = mu[-1]
        denom = omega * (total - omega)
        with np.errstate(divide='ignore', invalid='ignore'):
            sigma = np.where(denom > 0,
                             (mu_t * omega - total * mu) ** 2 / denom, 0)
        threshold = int(np.argmax(sigma))
        arr = np.where(arr > threshold, 255, 0).astype(np.uint8)
        gray = Image.fromarray(arr, 'L')
    return ImageOps.autocontrast(gray).convert('RGB')


def autocrop_borders(img, margin=12, tolerance=28):
    """裁掉浅色背景的多余白边；找不到明显正文时原样返回。"""
    a = _array(img)
    bg = _background(a)
    bg_lum = float(bg @ np.array([0.299, 0.587, 0.114], dtype=np.float32))
    # 渐变 / 彩色 / 深色背景不是纸面：实测曾把渐变照片从 200px 高裁到
    # 117px，属于「结果悄悄被毁」。这里只认中性浅色纸 + 四边都有空白带。
    if bg_lum < 200 or float(bg.max() - bg.min()) > 30:
        return img.copy()
    diff = np.abs(a - bg).max(axis=2)
    mask = diff > tolerance
    ys, xs = np.where(mask)
    if ys.size == 0 or mask.mean() > 0.75:
        return img.copy()   # 纯空白 / 满屏内容，裁了反而毁图
    edge = max(2, min(4, min(mask.shape) // 40))
    if (mask[:edge].mean() > 0.02 or mask[-edge:].mean() > 0.02
            or mask[:, :edge].mean() > 0.02 or mask[:, -edge:].mean() > 0.02):
        return img.copy()   # 内容顶到边，没有可裁的白边
    x0 = max(0, int(xs.min()) - margin)
    x1 = min(img.width, int(xs.max()) + 1 + margin)
    y0 = max(0, int(ys.min()) - margin)
    y1 = min(img.height, int(ys.max()) + 1 + margin)
    if (x1 - x0) >= img.width and (y1 - y0) >= img.height:
        return img.copy()
    return img.crop((x0, y0, x1, y1))


def rotate_image(img, degrees=90):
    degrees = float(degrees)
    if abs(degrees % 90) < 1e-6:
        turns = int(round(degrees / 90)) % 4
        out = img
        for _ in range(turns):
            out = out.transpose(Image.Transpose.ROTATE_90)
        return out.copy()
    return img.rotate(degrees, resample=Image.Resampling.BICUBIC,
                      expand=True, fillcolor=(255, 255, 255))


_WATERMARK_KEYS = ('text', 'font_size', 'opacity', 'color', 'angle',
                  'tile', 'position', 'density')


def apply_operation(img, operation, strength=1.0, box=None, angle=90,
                     target_format=None, watermark=None, region_only=False,
                     points=None, radius=24):
    """统一入口：UI、批量处理、测试都走这里，保证同一套行为。"""
    meta = OPERATIONS.get(operation)
    if meta is None:
        raise ValueError(f'未知的图像处理操作: {operation}')
    if operation == 'doc_watermark':
        return remove_document_watermark(
            img, strength=strength, box=box if region_only else None)
    if operation == 'add_watermark':
        opts = {k: v for k, v in dict(watermark or {}).items()
                if k in _WATERMARK_KEYS}
        return add_text_watermark(img, **opts)
    if operation == 'light_watermark':
        return remove_light_watermark(img, strength=strength)
    if operation == 'inpaint_region':
        if box is None:
            raise ValueError('擦除水印前请先在预览图上框选水印区域')
        return inpaint_region(img, box, strength=strength)
    if operation == 'brush_erase':
        if not points:
            raise ValueError('橡皮擦还没涂抹：请在预览图上按住鼠标划过水印')
        return erase_stroke(img, points, radius=radius, strength=strength)
    if operation == 'enhance':
        return enhance_document(img)
    if operation == 'grayscale':
        return to_grayscale(img)
    if operation == 'autocrop':
        return autocrop_borders(img)
    if operation == 'rotate':
        return rotate_image(img, angle)
    if operation == 'convert':
        return img.copy()   # 画面不变，格式 / 质量在 save_image 里生效
    raise ValueError(f'未知的图像处理操作: {operation}')


_SAVE_FORMAT = {
    'PNG': ('PNG', '.png'), 'JPG': ('JPEG', '.jpg'),
    'WEBP': ('WEBP', '.webp'), 'BMP': ('BMP', '.bmp'),
    'TIFF': ('TIFF', '.tiff'),
}


def output_name(path, target_format=None, suffix='_processed'):
    """生成不会覆盖原文件的输出名。"""
    base, ext = os.path.splitext(os.path.basename(str(path)))
    if target_format:
        fmt = str(target_format).upper()
        ext = _SAVE_FORMAT.get(fmt, (None, ext))[1]
    else:
        ext = ext.lower() if ext.lower() in IMAGE_EXTENSIONS else '.png'
        # JPEG 不能存 alpha，但这里统一 RGB，安全
    return f'{base}{suffix}{ext}'


def save_image(img, out_path, target_format=None, quality=90):
    """按目标格式安全保存；JPEG 强制 RGB，其余保留原样。"""
    fmt = str(target_format or os.path.splitext(out_path)[1].lstrip('.')).upper()
    pil_fmt, _ = _SAVE_FORMAT.get(fmt, (None, None))
    if fmt == 'JPG':
        pil_fmt = 'JPEG'
    if pil_fmt is None:
        pil_fmt = 'PNG'
    out = img.convert('RGB') if pil_fmt in ('JPEG', 'BMP', 'WEBP') else img
    kwargs = {}
    if pil_fmt in ('JPEG', 'WEBP'):
        kwargs['quality'] = int(np.clip(quality, 1, 100))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or '.', exist_ok=True)
    out.save(out_path, format=pil_fmt, **kwargs)
    return out_path


def images_to_pdf(images, out_path, quality=90):
    """把多张图片按顺序合成一个 PDF（Pillow 内置 PDF 编码器，无需 reportlab）。"""
    if not images:
        raise ValueError('请先导入至少一张图片')
    pages = [im.convert('RGB') for im in images]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or '.', exist_ok=True)
    pages[0].save(out_path, 'PDF', resolution=100.0, save_all=True,
                  append_images=pages[1:], quality=int(np.clip(quality, 1, 100)))
    return out_path


def human_size(num):
    n = float(num or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024
    return f'{n:.1f} GB'
