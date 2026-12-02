"""图像像素差异分析与叠加图生成（纯 Python + Pillow，不依赖 Qt 界面）。

为什么单独拆出服务层：
Stage 3-2 需要让预览区默认把「来源和目标哪里改了」直接画出来，
同时在帧时间轴上把有变化的帧标成橙色。把像素比对放在 services 层后：
1. 可以用纯 Python 单元测试快速覆盖同图、局部修改、尺寸不一致、缺失帧等边界情况；
2. 全部采用 Pillow 内置通道/直方图运算，避免 Python 逐像素循环拖慢序列帧切换。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance

_HIGHLIGHT_RGBA = (255, 118, 38, 225)
_BBOX_OUTLINE_RGBA = (245, 158, 11, 255)


@dataclass(frozen=True)
class FrameDiffAnalysis:
    """单帧像素级对比结果。"""

    has_diff: bool
    status: str  # "same" | "changed" | "size_mismatch" | "left_only" | "right_only" | "empty"
    bbox: tuple[int, int, int, int] | None
    changed_ratio: float
    left_size: tuple[int, int] | None = None
    right_size: tuple[int, int] | None = None


def _binary_diff_mask(diff_rgba: Image.Image) -> Image.Image:
    """把四通道差值图压缩成「任意通道有变化 = 255」的二值遮罩（基于 C 查表）。"""
    r, g, b, a = diff_rgba.split()
    max_channel = ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(b, a))
    # 用查表一次把所有非零差值压到 255，速度远快于逐像素遍历
    return max_channel.point(lambda value: 255 if value > 0 else 0, mode="L")


def _same_file_bytes(left_path: Path, right_path: Path) -> bool:
    """快路径：两路径相同或文件内容逐字节一致时直接判等，省去解码 PNG 开销。"""
    if not (left_path.is_file() and right_path.is_file()):
        return False
    try:
        if left_path.resolve() == right_path.resolve():
            return True
        if left_path.stat().st_size != right_path.stat().st_size:
            return False
        return left_path.read_bytes() == right_path.read_bytes()
    except OSError:
        return False


def _images_have_identical_pixels(left_path: Path, right_path: Path) -> bool:
    """解码后检查像素是否完全一致（忽略 PNG 编码时间戳/压缩参数等元数据差异）。"""
    try:
        with Image.open(left_path) as left_raw, Image.open(right_path) as right_raw:
            if left_raw.size != right_raw.size:
                return False
            left_rgba = left_raw.convert("RGBA")
            right_rgba = right_raw.convert("RGBA")
            # 注意：RGBA 图像的 getbbox() 会把 alpha==0 的像素视为空白，
            # 而两张不透明图相减后 alpha 差值恰好是 0；必须先合并 R/G/B/A 到 L 遮罩再取 bbox。
            diff = ImageChops.difference(left_rgba, right_rgba)
            return _binary_diff_mask(diff).getbbox() is None
    except Exception:  # noqa: BLE001 - 坏图或不可读图片当作存在异常变化以提醒核对
        return False


def detect_changed_frame_flags(left_paths: list[str], right_paths: list[str]) -> list[bool]:
    """逐帧判断左右序列是否存在像素变化，供帧时间轴把变化帧标为橙色。"""
    total = max(len(left_paths), len(right_paths))
    if total == 0:
        return []
    flags: list[bool] = []
    for index in range(total):
        left_raw = left_paths[index] if index < len(left_paths) else ""
        right_raw = right_paths[index] if index < len(right_paths) else ""
        if not left_raw or not right_raw:
            flags.append(True)
            continue
        left_file = Path(left_raw)
        right_file = Path(right_raw)
        if _same_file_bytes(left_file, right_file):
            flags.append(False)
        else:
            flags.append(not _images_have_identical_pixels(left_file, right_file))
    return flags


def _center_onto_canvas(image: Image.Image, canvas_size: tuple[int, int]) -> Image.Image:
    if image.size == canvas_size:
        return image
    canvas = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
    offset_x = (canvas_size[0] - image.width) // 2
    offset_y = (canvas_size[1] - image.height) // 2
    canvas.paste(image, (offset_x, offset_y))
    return canvas


def _dim_keeping_alpha(image: Image.Image, factor: float = 0.45) -> Image.Image:
    """压暗底图颜色但保留透明通道，让透明区域下方仍可透出中性棋盘格。"""
    rgb_dimmed = ImageEnhance.Brightness(image.convert("RGB")).enhance(factor)
    alpha = image.getchannel("A")
    dimmed = rgb_dimmed.convert("RGBA")
    dimmed.putalpha(alpha)
    return dimmed


def _padded_bbox(
    bbox: tuple[int, int, int, int],
    canvas_size: tuple[int, int],
    pad: int = 3,
) -> tuple[int, int, int, int]:
    width, height = canvas_size
    x0 = max(0, bbox[0] - pad)
    y0 = max(0, bbox[1] - pad)
    x1 = min(max(0, width - 1), bbox[2] + pad - 1)
    y1 = min(max(0, height - 1), bbox[3] + pad - 1)
    return (x0, y0, max(x0, x1), max(y0, y1))


def build_diff_overlay(
    left_path: str | None,
    right_path: str | None,
) -> tuple[Image.Image | None, FrameDiffAnalysis]:
    """生成单帧的「差异叠加」高亮图与统计信息。

    处理规则：
    - 缺任意一侧：不合成叠加图，只返回 left_only / right_only / empty；
    - 尺寸一致且像素全等：返回 (None, status="same")；
    - 存在像素变化或尺寸不一致：压暗底图，把变化像素涂成醒目橙红，并用琥珀框标出包围盒。
    """
    left_exists = bool(left_path) and Path(left_path).is_file()
    right_exists = bool(right_path) and Path(right_path).is_file()
    if not left_exists and not right_exists:
        return None, FrameDiffAnalysis(False, "empty", None, 0.0)
    if left_exists and not right_exists:
        return None, FrameDiffAnalysis(True, "left_only", None, 1.0)
    if not left_exists and right_exists:
        return None, FrameDiffAnalysis(True, "right_only", None, 1.0)

    assert left_path is not None and right_path is not None
    left_file = Path(left_path)
    right_file = Path(right_path)

    if _same_file_bytes(left_file, right_file):
        with Image.open(left_file) as img:
            size = img.size
        return None, FrameDiffAnalysis(False, "same", None, 0.0, left_size=size, right_size=size)

    try:
        with Image.open(left_file) as left_raw, Image.open(right_file) as right_raw:
            left_img = left_raw.convert("RGBA")
            right_img = right_raw.convert("RGBA")
    except Exception:  # noqa: BLE001
        return None, FrameDiffAnalysis(False, "empty", None, 0.0)

    left_size = left_img.size
    right_size = right_img.size
    size_mismatch = left_size != right_size
    canvas_size = (max(left_size[0], right_size[0]), max(left_size[1], right_size[1]))

    base_left = _center_onto_canvas(left_img, canvas_size)
    base_right = _center_onto_canvas(right_img, canvas_size)
    diff = ImageChops.difference(base_left, base_right)
    mask = _binary_diff_mask(diff)
    bbox = mask.getbbox()

    if bbox is None and not size_mismatch:
        return None, FrameDiffAnalysis(
            has_diff=False,
            status="same",
            bbox=None,
            changed_ratio=0.0,
            left_size=left_size,
            right_size=right_size,
        )

    overlay = _dim_keeping_alpha(base_left)
    changed_ratio = 0.0
    if bbox is not None:
        changed_pixels = mask.histogram()[255]
        total_pixels = max(1, canvas_size[0] * canvas_size[1])
        changed_ratio = changed_pixels / total_pixels
        highlight = Image.new("RGBA", canvas_size, _HIGHLIGHT_RGBA)
        overlay.paste(highlight, (0, 0), mask)
        draw = ImageDraw.Draw(overlay)
        draw.rectangle(_padded_bbox(bbox, canvas_size), outline=_BBOX_OUTLINE_RGBA, width=2)
    else:
        # 尺寸不同但居中叠放后像素恰好全等（例如纯透明边距不同）：画出外框提醒尺寸差异
        draw = ImageDraw.Draw(overlay)
        draw.rectangle(
            (0, 0, max(0, canvas_size[0] - 1), max(0, canvas_size[1] - 1)),
            outline=_BBOX_OUTLINE_RGBA,
            width=2,
        )

    status = "size_mismatch" if size_mismatch else "changed"
    return overlay, FrameDiffAnalysis(
        has_diff=True,
        status=status,
        bbox=bbox,
        changed_ratio=changed_ratio,
        left_size=left_size,
        right_size=right_size,
    )
