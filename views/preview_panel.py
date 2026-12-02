from __future__ import annotations

from pathlib import PurePosixPath

from PIL import Image
from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSlider,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from models.preview_item import PreviewItem
from services.image_diff_service import FrameDiffAnalysis, build_diff_overlay, detect_changed_frame_flags
from views.direction_compass import DirectionCompass


STATUS_EMPTY_TEXT = {
    "missing": "当前角色缺失",
    "not_previewable": "当前动作不可预览",
    "error": "预览失败",
}

PREVIEW_MODE_DIFF = "diff"
PREVIEW_MODE_PARALLEL = "parallel"
PREVIEW_MODE_BLINK = "blink"


def _pil_to_qpixmap(image: Image.Image) -> QPixmap:
    """把 Pillow RGBA 图像安全转成 QPixmap（拷贝像素缓冲区，避免悬空内存）。"""
    rgba = image.convert("RGBA")
    raw = rgba.tobytes("raw", "RGBA")
    qimage = QImage(raw, rgba.width, rgba.height, rgba.width * 4, QImage.Format_RGBA8888).copy()
    return QPixmap.fromImage(qimage)


def draw_checkerboard(
    painter: QPainter,
    x: int,
    y: int,
    width: int,
    height: int,
    tile_size: int = 8,
) -> None:
    """在透明图像下方绘制中性暗色棋盘格，兼顾序列帧与 UI 图标透明度检查。"""
    if width <= 0 or height <= 0:
        return
    light = QColor("#2c3138")
    dark = QColor("#21252b")
    painter.save()
    painter.fillRect(x, y, width, height, dark)
    for row_start in range(0, height, tile_size):
        row_index = row_start // tile_size
        tile_h = min(tile_size, height - row_start)
        for col_start in range((row_index % 2) * tile_size, width, tile_size * 2):
            tile_w = min(tile_size, width - col_start)
            painter.fillRect(x + col_start, y + row_start, tile_w, tile_h, light)
    painter.restore()


def draw_hud_overlay(
    painter: QPainter,
    *,
    role: str,
    frame_number: int,
    frame_count: int,
    original_width: int,
    original_height: int,
    zoom_percent: int,
    draw_x: int,
    draw_y: int,
    scaled_width: int,
    scaled_height: int,
) -> None:
    """在 pixmap 四角绘制半透明 HUD 胶囊信息。"""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    font = QFont()
    font.setPointSize(9)
    font.setBold(True)
    painter.setFont(font)

    side_color = "#4ade80" if role == "source" else ("#f59e0b" if role == "diff" else "#60a5fa")
    side_label = "来源" if role == "source" else ("差异" if role == "diff" else "目标")
    frame_text = f"{frame_number} / {max(1, frame_count)}"
    size_text = f"{original_width}×{original_height}"
    zoom_text = f"{zoom_percent}%"

    padding_x = 8
    padding_y = 4
    corner_radius = 4
    text_color = QColor("#f1f5f9")
    bg_color = QColor(0, 0, 0, 160)
    metrics = painter.fontMetrics()

    def _pill(x: int, y: int, text: str, dot_hex: str | None = None) -> None:
        text_w = metrics.horizontalAdvance(text)
        dot_offset = 10 if dot_hex else 0
        pill_w = text_w + padding_x * 2 + dot_offset
        pill_h = metrics.height() + padding_y * 2 - 4

        path = QPainterPath()
        path.addRoundedRect(x, y, pill_w, pill_h, corner_radius, corner_radius)
        painter.fillPath(path, bg_color)

        painter.setPen(text_color)
        painter.drawText(x + padding_x + dot_offset, y + pill_h - padding_y + 1, text)
        if dot_hex:
            painter.setBrush(QColor(dot_hex))
            painter.setPen(Qt.NoPen)
            dot_r = 4
            painter.drawEllipse(x + padding_x + 1, y + pill_h // 2 - dot_r, dot_r * 2, dot_r * 2)

    _pill(draw_x + 6, draw_y + 6, side_label, side_color)

    frame_w = metrics.horizontalAdvance(frame_text) + padding_x * 2
    _pill(draw_x + scaled_width - frame_w - 6, draw_y + 6, frame_text)

    _pill(draw_x + 6, draw_y + scaled_height - 22 - 6, size_text)

    zoom_w = metrics.horizontalAdvance(zoom_text) + padding_x * 2
    _pill(draw_x + scaled_width - zoom_w - 6, draw_y + scaled_height - 22 - 6, zoom_text)

    painter.restore()


class FrameTimelineWidget(QWidget):
    """可视化帧时间轴：橙色标出有变化的帧，点按或拖动即可直接跳转。"""

    frame_clicked = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._frame_count = 0
        self._current_index = 0
        self._changed_flags: list[bool] = []
        self._hover_index = -1
        self.setFixedHeight(24)
        self.setMinimumWidth(80)
        self.setMouseTracking(True)

    def set_frames(self, count: int, changed_flags: list[bool] | None = None) -> None:
        self._frame_count = max(0, count)
        if changed_flags is None:
            self._changed_flags = [False] * self._frame_count
        else:
            padded = list(changed_flags[: self._frame_count])
            if len(padded) < self._frame_count:
                padded.extend([False] * (self._frame_count - len(padded)))
            self._changed_flags = padded
        if self._current_index >= self._frame_count:
            self._current_index = max(0, self._frame_count - 1)
        if self._frame_count > 0:
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()
        self.update()

    def set_current_index(self, index: int) -> None:
        clamped = max(0, min(max(0, self._frame_count - 1), index))
        if clamped != self._current_index:
            self._current_index = clamped
            self.update()

    def changed_indices(self) -> list[int]:
        """返回所有有变化帧的 0-based 下标，供汇总文案和单元测试使用。"""
        return [index for index, changed in enumerate(self._changed_flags) if changed]

    def frame_count(self) -> int:
        return self._frame_count

    def _segment_rect(self, index: int) -> QRect:
        if self._frame_count <= 0:
            return QRect()
        gap = 3 if self._frame_count <= 24 else 1
        total_w = max(1, self.width())
        seg_w = (total_w - gap * (self._frame_count - 1)) / self._frame_count
        x0 = round(index * (seg_w + gap))
        x1 = total_w if index == self._frame_count - 1 else round((index + 1) * (seg_w + gap) - gap)
        return QRect(x0, 2, max(2, x1 - x0), max(8, self.height() - 4))

    def _index_at_x(self, x: float) -> int:
        if self._frame_count <= 0:
            return -1
        ratio = max(0.0, min(0.999999, x / max(1, self.width())))
        return int(ratio * self._frame_count)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self._frame_count <= 0:
            painter.fillRect(self.rect(), QColor("#23262a"))
            return
        font = self.font()
        font.setPointSize(8)
        for index in range(self._frame_count):
            rect = self._segment_rect(index)
            changed = self._changed_flags[index] if index < len(self._changed_flags) else False
            is_current = index == self._current_index
            is_hovered = index == self._hover_index

            if changed:
                fill = QColor(245, 158, 11, 88 if is_hovered else 62)
                border = QColor("#fbbf24" if is_hovered else "#f59e0b")
                text_color = QColor("#fde68a")
            else:
                fill = QColor("#32373e" if is_hovered else "#2A2E33")
                border = QColor("#4A5058" if is_hovered else "#3A3F46")
                text_color = QColor("#b8c0c8" if is_hovered else "#7e8994")

            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, 3.0, 3.0)

            if is_current:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor("#5b9bd5"), 2.0))
                painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 3.0, 3.0)

            if rect.width() >= 15:
                font.setBold(changed or is_current)
                painter.setFont(font)
                painter.setPen(text_color)
                painter.drawText(rect, Qt.AlignCenter, str(index + 1))

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        index = self._index_at_x(event.position().x())
        if index != self._hover_index:
            self._hover_index = index
            if 0 <= index < self._frame_count:
                changed = self._changed_flags[index] if index < len(self._changed_flags) else False
                state_text = "有变化" if changed else "无变化"
                self.setToolTip(f"第 {index + 1} / {self._frame_count} 帧 · {state_text}（点击跳转）")
            self.update()
        if (event.buttons() & Qt.LeftButton) and 0 <= index < self._frame_count:
            self.frame_clicked.emit(index)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._hover_index != -1:
            self._hover_index = -1
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.LeftButton and self._frame_count > 0:
            index = self._index_at_x(event.position().x())
            if 0 <= index < self._frame_count:
                self.frame_clicked.emit(index)
                event.accept()
                return
        super().mousePressEvent(event)


class PreviewCanvas(QLabel):
    resized = Signal()
    path_dropped = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self.resized.emit()

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # type: ignore[override]
        urls = event.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if path:
                self.path_dropped.emit(path)


class ElidedPathLabel(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self._full_text = "-"
        self.setProperty("pathDetail", True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setFixedHeight(self.fontMetrics().height() + 6)

    def set_path(self, path: str) -> None:
        self._full_text = path or "-"
        self.setToolTip(self._full_text)
        self._update_text()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._update_text()

    def _update_text(self) -> None:
        available = max(20, self.contentsRect().width())
        self.setText(self.fontMetrics().elidedText(self._full_text, Qt.ElideMiddle, available))


class SinglePreviewWidget(QWidget):
    path_dropped = Signal(str, str)
    direction_clicked = Signal(str)

    def __init__(self, title: str, role: str) -> None:
        super().__init__()
        self._role = role
        self._static_pixmap = QPixmap()
        self._frame_pixmaps: list[QPixmap] = []
        self._override_pixmap = QPixmap()
        self._override_role: str | None = None
        self._meta_note = ""
        self._zoom_percent = 100
        self._offset_y = 50
        self._progress = 0.0
        # Stage 3-2：动作和 UI 两个模式统一在透明图片下方铺中性棋盘格
        self._checkerboard_enabled = True
        self._item = PreviewItem(role, "", None, None)
        self.setProperty("previewPanelRole", role)
        self.setAttribute(Qt.WA_StyledBackground, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(5)

        top_row = QHBoxLayout()
        self.role_label = QLabel(title)
        self.role_label.setProperty("previewRole", role)
        self.action_label = QLabel("未选择动作")
        self.action_label.setProperty("previewAction", True)
        self.zoom_badge = QLabel("100%")
        self.zoom_badge.setProperty("hintBadge", True)
        top_row.addWidget(self.role_label)
        top_row.addWidget(self.action_label)
        top_row.addStretch(1)
        top_row.addWidget(self.zoom_badge)

        self.canvas = PreviewCanvas()
        self.canvas.setAlignment(Qt.AlignCenter)
        self.canvas.setMinimumHeight(240)
        self.canvas.setWordWrap(True)
        self.canvas.setProperty("previewCanvas", True)
        self.canvas.resized.connect(self._render_current_frame)
        self.canvas.path_dropped.connect(lambda p: self.path_dropped.emit(self._role, p))

        # 方向罗盘：覆盖层对鼠标透明（不挡拖放），仅 8 个方向按钮接收点击。
        self.compass = DirectionCompass(self.canvas)
        self.compass.direction_clicked.connect(self.direction_clicked)
        self.canvas.resized.connect(self._sync_compass_geometry)

        self.meta_label = QLabel("尺寸: - · 帧: -")
        self.meta_label.setProperty("secondaryText", True)
        self.meta_label.setFixedHeight(self.meta_label.fontMetrics().height() + 6)
        self.path_label = ElidedPathLabel()

        layout.addLayout(top_row)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(self.meta_label)
        layout.addWidget(self.path_label)
        self._set_empty_state("请选择动作以预览")

    @property
    def frame_count(self) -> int:
        if self._frame_pixmaps:
            return len(self._frame_pixmaps)
        return max(0, self._item.frame_count)

    @property
    def frame_interval_ms(self) -> int:
        return max(16, self._item.frame_interval_ms)

    def set_zoom_percent(self, zoom_percent: int) -> None:
        self._zoom_percent = zoom_percent
        self.zoom_badge.setText(f"{zoom_percent}%")
        self._render_current_frame()

    def set_offset_y(self, offset_y: int) -> None:
        self._offset_y = offset_y
        self._render_current_frame()

    def set_preview(self, item: PreviewItem) -> None:
        self._item = item
        self._static_pixmap = QPixmap()
        self._frame_pixmaps = []
        self._override_pixmap = QPixmap()
        self._override_role = None
        self._meta_note = ""
        self._progress = 0.0
        self.action_label.setText(self._action_label(item.relative_path))
        self.path_label.set_path(item.source_path or "-")

        if item.status == "ready":
            if item.frame_paths:
                frames = [QPixmap(path) for path in item.frame_paths]
                self._frame_pixmaps = [frame for frame in frames if not frame.isNull()]
                if len(self._frame_pixmaps) == 1:
                    self._static_pixmap = self._frame_pixmaps[0]
            elif item.cache_path:
                self._static_pixmap = QPixmap(item.cache_path)
            self._update_meta()
            self._render_current_frame()
            return

        self._update_meta()
        if item.status == "not_previewable":
            self._set_empty_state(item.message or STATUS_EMPTY_TEXT.get(item.status, "暂无预览"))
            return
        self._set_empty_state(STATUS_EMPTY_TEXT.get(item.status, "暂无预览"))

    def set_overlay_pixmap(
        self,
        pixmap: QPixmap | None,
        *,
        meta_note: str = "",
        hud_role: str | None = None,
        render: bool = True,
    ) -> None:
        """在不覆盖原始目标帧的前提下，临时在画布上显示差异高亮叠加图。"""
        self._override_pixmap = QPixmap(pixmap) if pixmap is not None and not pixmap.isNull() else QPixmap()
        self._override_role = hud_role if not self._override_pixmap.isNull() else None
        self._meta_note = meta_note
        self._update_meta()
        if render:
            self._render_current_frame()

    def render_at_progress(self, progress: float) -> None:
        self._progress = max(0.0, min(1.0, progress))
        self._update_meta()
        self._render_current_frame()

    def pixmap_at_progress(self, progress: float) -> QPixmap:
        if self._frame_pixmaps:
            index = self._index_for_progress(progress, len(self._frame_pixmaps))
            return self._frame_pixmaps[index]
        return self._static_pixmap

    def frame_path_at_progress(self, progress: float) -> str | None:
        """返回给定播放进度对应的原始帧文件路径（无帧序列时退回 cache_path）。"""
        if self._item.frame_paths:
            index = self._index_for_progress(progress, len(self._item.frame_paths))
            return self._item.frame_paths[index]
        return self._item.cache_path

    def frame_number_at_progress(self, progress: float) -> int:
        count = max(1, self.frame_count)
        return self._index_for_progress(progress, count) + 1

    def clear_preview(self) -> None:
        self._item = PreviewItem(self._item.side, "", None, None)
        self._static_pixmap = QPixmap()
        self._frame_pixmaps = []
        self._override_pixmap = QPixmap()
        self._override_role = None
        self._meta_note = ""
        self.action_label.setText("未选择动作")
        self.path_label.set_path("-")
        self.meta_label.setText("尺寸: - · 帧: -")
        self.compass.set_context("", "", {})
        self._set_empty_state("请选择动作以预览")

    def set_direction_context(
        self,
        current_direction: str,
        action_name: str,
        direction_status: dict[str, str],
        known_directions: set[str],
    ) -> None:
        """同步方向罗盘：当前方向高亮、同名动作可用性、变更圆点。"""
        self.compass.set_context(current_direction, action_name, direction_status, known_directions)

    def set_compass_visible(self, visible: bool) -> None:
        self.compass.set_user_visible(visible)

    def set_role_title(self, title: str) -> None:
        self.role_label.setText(title)

    def set_checkerboard_enabled(self, enabled: bool) -> None:
        self._checkerboard_enabled = enabled
        self._render_current_frame()

    def _sync_compass_geometry(self) -> None:
        self.compass.setGeometry(self.canvas.rect())

    def _render_current_frame(self) -> None:
        base_pixmap = self.pixmap_at_progress(self._progress)
        display_pixmap = self._override_pixmap if not self._override_pixmap.isNull() else base_pixmap
        if display_pixmap.isNull():
            return
        available = self.canvas.contentsRect().size()
        if available.width() < 2 or available.height() < 2:
            return
        scaled = self._scale_pixmap(display_pixmap)
        frame = QPixmap(available)
        frame.fill(Qt.transparent)
        painter = QPainter(frame)
        draw_x = int((available.width() - scaled.width()) / 2)
        draw_y = int((available.height() - scaled.height()) / 2 + self._offset_y)
        if self._checkerboard_enabled:
            draw_checkerboard(painter, draw_x, draw_y, scaled.width(), scaled.height())
        painter.drawPixmap(draw_x, draw_y, scaled)

        draw_hud_overlay(
            painter,
            role=self._override_role or self._role,
            frame_number=self.frame_number_at_progress(self._progress),
            frame_count=max(1, self.frame_count),
            original_width=display_pixmap.width(),
            original_height=display_pixmap.height(),
            zoom_percent=self._zoom_percent,
            draw_x=draw_x,
            draw_y=draw_y,
            scaled_width=scaled.width(),
            scaled_height=scaled.height(),
        )

        painter.end()
        self.canvas.setText("")
        self.canvas.setPixmap(frame)

    def _scale_pixmap(self, pixmap: QPixmap) -> QPixmap:
        desired = QSize(
            max(1, int(pixmap.width() * self._zoom_percent / 100)),
            max(1, int(pixmap.height() * self._zoom_percent / 100)),
        )
        if desired == pixmap.size():
            return pixmap
        # 缩小用平滑变换（避免锯齿），放大用快速变换（保留像素风锐利边缘）
        mode = Qt.SmoothTransformation if self._zoom_percent < 100 else Qt.FastTransformation
        return pixmap.scaled(desired, Qt.KeepAspectRatio, mode)

    def _update_meta(self) -> None:
        size = f"{self._item.width}×{self._item.height}" if self._item.width else "-"
        if self.frame_count:
            current = self.frame_number_at_progress(self._progress)
            frames = f"{current}/{self.frame_count}"
        else:
            frames = "-"
        text = f"尺寸: {size} · 帧: {frames}"
        if self._meta_note:
            text = f"{text} · {self._meta_note}"
        self.meta_label.setText(text)

    def _set_empty_state(self, message: str) -> None:
        self.canvas.setPixmap(QPixmap())
        self.canvas.setText(message)

    @staticmethod
    def _index_for_progress(progress: float, count: int) -> int:
        if count <= 1:
            return 0
        return min(count - 1, max(0, round(progress * (count - 1))))

    @staticmethod
    def _action_label(relative_path: str) -> str:
        """预览标题：带方向前缀（如 "SE · idle"），无方向层时只显示动作名。"""
        if not relative_path:
            return "未选择动作"
        path = PurePosixPath(relative_path)
        parent = path.parent.as_posix()
        return f"{parent} · {path.name}" if parent and parent != "." else path.name


class BlinkPreviewWidget(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._pixmap = QPixmap()
        self._role = "source"
        self._zoom_percent = 100
        self._offset_y = 50
        self._frame_number = 0
        self._frame_count = 0
        # 闪烁模式同样保持中性棋盘格底纹
        self._checkerboard_enabled = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title_label = QLabel("来源｜新动作")
        self.title_label.setProperty("previewRole", "source")
        self.canvas = PreviewCanvas()
        self.canvas.setAlignment(Qt.AlignCenter)
        self.canvas.setMinimumHeight(240)
        self.canvas.setProperty("previewCanvas", True)
        self.canvas.resized.connect(self._render)
        self.meta_label = QLabel("差异闪烁模式")
        self.meta_label.setProperty("secondaryText", True)
        layout.addWidget(self.title_label)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(self.meta_label)

    def show_frame(self, pixmap: QPixmap, role: str, frame_number: int, frame_count: int) -> None:
        self._pixmap = pixmap
        self._role = role
        self._frame_number = frame_number
        self._frame_count = frame_count
        role_text = "来源｜新动作" if role == "source" else "目标｜SVN"
        self.title_label.setText(role_text)
        self.title_label.setProperty("previewRole", role)
        self.title_label.style().unpolish(self.title_label)
        self.title_label.style().polish(self.title_label)
        self.meta_label.setText(f"差异闪烁模式 · {frame_number}/{frame_count or 1}")
        self._render()

    def set_zoom_percent(self, value: int) -> None:
        self._zoom_percent = value
        self._render()

    def set_offset_y(self, value: int) -> None:
        self._offset_y = value
        self._render()

    def set_checkerboard_enabled(self, enabled: bool) -> None:
        self._checkerboard_enabled = enabled
        self._render()

    def _render(self) -> None:
        if self._pixmap.isNull():
            self.canvas.setPixmap(QPixmap())
            self.canvas.setText("当前帧不可用")
            return
        available = self.canvas.contentsRect().size()
        if available.width() < 2 or available.height() < 2:
            return
        desired = QSize(
            max(1, int(self._pixmap.width() * self._zoom_percent / 100)),
            max(1, int(self._pixmap.height() * self._zoom_percent / 100)),
        )
        mode = Qt.SmoothTransformation if self._zoom_percent < 100 else Qt.FastTransformation
        scaled = self._pixmap.scaled(desired, Qt.KeepAspectRatio, mode)
        frame = QPixmap(available)
        frame.fill(Qt.transparent)
        painter = QPainter(frame)
        draw_x = (available.width() - scaled.width()) // 2
        draw_y = (available.height() - scaled.height()) // 2 + self._offset_y
        if self._checkerboard_enabled:
            draw_checkerboard(painter, draw_x, draw_y, scaled.width(), scaled.height())
        painter.drawPixmap(draw_x, draw_y, scaled)

        draw_hud_overlay(
            painter,
            role=self._role,
            frame_number=self._frame_number,
            frame_count=max(1, self._frame_count),
            original_width=self._pixmap.width(),
            original_height=self._pixmap.height(),
            zoom_percent=self._zoom_percent,
            draw_x=draw_x,
            draw_y=draw_y,
            scaled_width=scaled.width(),
            scaled_height=scaled.height(),
        )

        painter.end()
        self.canvas.setText("")
        self.canvas.setPixmap(frame)


class PreviewPanel(QWidget):
    path_dropped = Signal(str, str)
    direction_clicked = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._play_timer = QTimer(self)
        self._play_timer.timeout.connect(self._advance_frame)
        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(450)
        self._blink_timer.timeout.connect(self._toggle_blink_side)
        self._blink_side = "source"
        self._ui_mode = False
        # Stage 3-2：默认进入「差异叠加」模式，让改动像素一眼可见
        self._preview_mode = PREVIEW_MODE_DIFF
        self._diff_cache: dict[tuple[str, str], tuple[QPixmap | None, FrameDiffAnalysis]] = {}
        self._changed_flags: list[bool] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        self.title_label = QLabel("同步动画对比")
        self.title_label.setProperty("sectionTitle", True)
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.diff_overlay_button = QPushButton("差异叠加")
        self.diff_overlay_button.setCheckable(True)
        self.diff_overlay_button.setChecked(True)
        self.diff_overlay_button.setProperty("segment", True)
        self.diff_overlay_button.setToolTip("在右侧高亮显示变化像素区域与包围框")
        self.parallel_button = QPushButton("并排")
        self.parallel_button.setCheckable(True)
        self.parallel_button.setProperty("segment", True)
        self.blink_button = QPushButton("差异闪烁")
        self.blink_button.setCheckable(True)
        self.blink_button.setProperty("segment", True)
        self.mode_group.addButton(self.diff_overlay_button, 0)
        self.mode_group.addButton(self.parallel_button, 1)
        self.mode_group.addButton(self.blink_button, 2)
        self.compass_toggle = QToolButton()
        self.compass_toggle.setText("朝向罗盘")
        self.compass_toggle.setCheckable(True)
        self.compass_toggle.setChecked(True)
        self.compass_toggle.setToolTip("在预览画布上显示朝向罗盘；点击 NW、SE 等位置可跳转到该朝向的同名动作")
        self.compass_toggle.setAccessibleName("朝向罗盘开关")
        self.compass_toggle.setProperty("compassToggle", True)
        header.addWidget(self.title_label)
        header.addStretch(1)
        header.addWidget(self.diff_overlay_button)
        header.addWidget(self.parallel_button)
        header.addWidget(self.blink_button)
        header.addWidget(self.compass_toggle)

        self.dimension_warning_label = QLabel()
        self.dimension_warning_label.setProperty("dimensionWarning", True)
        self.dimension_warning_label.setWordWrap(True)
        self.dimension_warning_label.setVisible(False)

        self.left_preview = SinglePreviewWidget("来源｜新动作", "source")
        self.right_preview = SinglePreviewWidget("差异高亮", "target")
        self.left_preview.path_dropped.connect(self.path_dropped)
        self.right_preview.path_dropped.connect(self.path_dropped)
        self.left_preview.direction_clicked.connect(self.direction_clicked)
        self.right_preview.direction_clicked.connect(self.direction_clicked)
        parallel_page = QWidget()
        parallel_layout = QHBoxLayout(parallel_page)
        parallel_layout.setContentsMargins(0, 0, 0, 0)
        parallel_layout.setSpacing(12)
        parallel_layout.addWidget(self.left_preview, 1)
        parallel_layout.addWidget(self.right_preview, 1)

        self.blink_preview = BlinkPreviewWidget()
        self.preview_stack = QStackedWidget()
        self.preview_stack.addWidget(parallel_page)
        self.preview_stack.addWidget(self.blink_preview)

        # 帧时间轴：有变化的帧标橙色，点击直接跳转到对应帧
        self.timeline_row_widget = QWidget()
        timeline_layout = QVBoxLayout(self.timeline_row_widget)
        timeline_layout.setContentsMargins(0, 0, 0, 0)
        timeline_layout.setSpacing(3)
        self.timeline_hint_label = QLabel("帧时间轴（橙色 = 有变化，点击跳转）")
        self.timeline_hint_label.setProperty("secondaryText", True)
        self.timeline_hint_label.setStyleSheet("font-size: 11px;")
        self.frame_timeline = FrameTimelineWidget()
        timeline_layout.addWidget(self.timeline_hint_label)
        timeline_layout.addWidget(self.frame_timeline)
        self.timeline_row_widget.setVisible(False)

        # 保留隐藏的 frame_slider 与既有播放/测试逻辑保持同步
        self.frame_slider = QSlider(Qt.Horizontal)
        self.frame_slider.setRange(0, 0)
        self.frame_slider.setVisible(False)

        controls_bar = QWidget()
        controls_bar.setMinimumHeight(38)
        controls = QHBoxLayout(controls_bar)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        self.play_button = QToolButton()
        self.play_button.setIcon(self._tinted_icon(QStyle.SP_MediaPause))
        self.play_button.setToolTip("播放/暂停")
        self.play_button.setAccessibleName("播放或暂停")
        self.frame_label = QLabel("0 / 0")
        self.diff_summary_label = QLabel("")
        self.diff_summary_label.setProperty("secondaryText", True)
        self.diff_summary_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.fit_button = QToolButton()
        self.fit_button.setText("适应")
        self.fit_button.setToolTip("适应窗口大小")
        self.fit_button.setAutoRaise(True)
        self.fit_button.setStyleSheet("QToolButton { padding: 2px 6px; }")
        self.fit_button.setAccessibleName("适应窗口")
        self.reset_zoom_button = QToolButton()
        self.reset_zoom_button.setText("1:1")
        self.reset_zoom_button.setToolTip("实际大小 (100%)")
        self.reset_zoom_button.setAutoRaise(True)
        self.reset_zoom_button.setStyleSheet("QToolButton { padding: 2px 6px; }")
        self.reset_zoom_button.setAccessibleName("实际大小")
        self.adjust_summary_label = QLabel("100% · Y+50")
        self.adjust_summary_label.setProperty("secondaryText", True)
        self.adjust_summary_label.setStyleSheet("font-size: 12px;")

        # 缩放滑条和 Y 位移滑条收进「⋯」弹出菜单，释放主操作条横向空间
        self.more_button = QToolButton()
        self.more_button.setText("⋯")
        self.more_button.setToolTip("调整缩放比例与 Y 位移")
        self.more_button.setAccessibleName("缩放与位移设置")
        self.more_button.setAutoRaise(True)
        self.more_button.setPopupMode(QToolButton.InstantPopup)
        self.more_button.setStyleSheet(
            "QToolButton { padding: 2px 8px; } QToolButton::menu-indicator { image: none; width: 0px; }"
        )
        self.adjust_menu = QMenu(self)
        self.adjust_menu.setStyleSheet(
            """
            QMenu {
                background: #23262a;
                border: 1px solid #3A3F46;
                border-radius: 6px;
                padding: 6px;
            }
            """
        )
        popup_widget = QWidget()
        popup_layout = QVBoxLayout(popup_widget)
        popup_layout.setContentsMargins(6, 4, 6, 4)
        popup_layout.setSpacing(6)

        self.zoom_label = QLabel("缩放 100%")
        self.zoom_slider = QSlider(Qt.Horizontal)
        self.zoom_slider.setRange(25, 300)
        self.zoom_slider.setValue(100)
        self.zoom_slider.setMinimumWidth(140)
        zoom_row = QHBoxLayout()
        zoom_row.setSpacing(8)
        zoom_row.addWidget(self.zoom_label)
        zoom_row.addWidget(self.zoom_slider, 1)

        self.reset_offset_button = QToolButton()
        self.reset_offset_button.setText("归位")
        self.reset_offset_button.setToolTip("Y 位移归零")
        self.reset_offset_button.setAutoRaise(True)
        self.reset_offset_button.setStyleSheet("QToolButton { padding: 2px 6px; }")
        self.offset_label = QLabel("Y 位移 +50")
        self.offset_slider = QSlider(Qt.Horizontal)
        self.offset_slider.setRange(-200, 200)
        self.offset_slider.setValue(50)
        self.offset_slider.setMinimumWidth(140)
        offset_row = QHBoxLayout()
        offset_row.setSpacing(8)
        offset_row.addWidget(self.offset_label)
        offset_row.addWidget(self.offset_slider, 1)
        offset_row.addWidget(self.reset_offset_button)

        popup_layout.addLayout(zoom_row)
        popup_layout.addLayout(offset_row)
        popup_action = QWidgetAction(self.adjust_menu)
        popup_action.setDefaultWidget(popup_widget)
        self.adjust_menu.addAction(popup_action)
        self.more_button.setMenu(self.adjust_menu)

        controls.addWidget(self.play_button)
        controls.addWidget(self.frame_label)
        controls.addWidget(self.diff_summary_label, 1)
        controls.addWidget(self.fit_button)
        controls.addWidget(self.reset_zoom_button)
        controls.addWidget(self.adjust_summary_label)
        controls.addWidget(self.more_button)

        layout.addLayout(header)
        layout.addWidget(self.dimension_warning_label)
        layout.addWidget(self.preview_stack, 1)
        layout.addWidget(self.timeline_row_widget)
        layout.addWidget(controls_bar)

        self.play_button.clicked.connect(self._toggle_playback)
        self.frame_slider.valueChanged.connect(self._render_progress)
        self.frame_timeline.frame_clicked.connect(self._on_timeline_frame_clicked)
        self.fit_button.clicked.connect(self._fit_to_window)
        self.reset_zoom_button.clicked.connect(lambda: self.zoom_slider.setValue(100))
        self.zoom_slider.valueChanged.connect(self._on_zoom_changed)
        self.reset_offset_button.clicked.connect(lambda: self.offset_slider.setValue(0))
        self.offset_slider.valueChanged.connect(self._on_offset_changed)
        self.mode_group.idClicked.connect(self._set_mode)
        self.compass_toggle.toggled.connect(self._on_compass_toggled)
        self._play_timer.start(80)

    @property
    def preview_mode(self) -> str:
        """当前预览模式：'diff'（差异叠加）、'parallel'（并排）或 'blink'（差异闪烁）。"""
        return self._preview_mode

    def set_preview_mode(self, mode: str) -> None:
        """切换预览模式并同步顶部按钮选中状态与画布。"""
        mapping = {
            PREVIEW_MODE_DIFF: (0, self.diff_overlay_button),
            PREVIEW_MODE_PARALLEL: (1, self.parallel_button),
            PREVIEW_MODE_BLINK: (2, self.blink_button),
        }
        entry = mapping.get(mode)
        if entry is None:
            return
        mode_id, button = entry
        button.setChecked(True)
        self._set_mode(mode_id)

    def set_preview(self, side: str, item: PreviewItem) -> None:
        preview = self.left_preview if side == "left" else self.right_preview
        preview.set_preview(item)
        self._diff_cache.clear()
        self._refresh_changed_flags()
        self._update_dimension_warning()
        self._reset_timeline()

    def set_ui_mode(self, enabled: bool) -> None:
        self._ui_mode = enabled
        self.title_label.setText("UI 单图对比" if enabled else "同步动画对比")
        self.left_preview.set_role_title("来源｜UI 修改" if enabled else "来源｜新动作")
        # 棋盘格在两种模式下均保持启用
        self.left_preview.set_checkerboard_enabled(True)
        self.right_preview.set_checkerboard_enabled(True)
        self.blink_preview.set_checkerboard_enabled(True)
        self.compass_toggle.setVisible(not enabled)
        effective_compass = False if enabled else self.compass_toggle.isChecked()
        self.left_preview.set_compass_visible(effective_compass)
        self.right_preview.set_compass_visible(effective_compass)
        for widget in (self.play_button, self.frame_label):
            widget.setVisible(not enabled)
        self._sync_timeline_visibility()

    def set_direction_context(
        self,
        current_direction: str,
        action_name: str,
        direction_status: dict[str, str],
        known_directions: set[str],
    ) -> None:
        self.left_preview.set_direction_context(current_direction, action_name, direction_status, known_directions)
        self.right_preview.set_direction_context(current_direction, action_name, direction_status, known_directions)

    @property
    def compass_visible(self) -> bool:
        return self.compass_toggle.isChecked()

    def set_compass_visible(self, visible: bool) -> None:
        self.compass_toggle.setChecked(visible)

    def _on_compass_toggled(self, checked: bool) -> None:
        effective = False if self._ui_mode else checked
        self.left_preview.set_compass_visible(effective)
        self.right_preview.set_compass_visible(effective)

    def clear_all(self) -> None:
        self.left_preview.clear_preview()
        self.right_preview.clear_preview()
        self._diff_cache.clear()
        self._changed_flags = []
        self.frame_timeline.set_frames(0, [])
        self.timeline_row_widget.setVisible(False)
        self.diff_summary_label.setText("")
        self.dimension_warning_label.clear()
        self.dimension_warning_label.setVisible(False)
        self.frame_slider.setRange(0, 0)
        self.frame_label.setText("0 / 0")
        self._sync_right_role_title()

    def _sync_right_role_title(self) -> None:
        if self._preview_mode == PREVIEW_MODE_DIFF:
            self.right_preview.set_role_title("差异高亮")
        else:
            self.right_preview.set_role_title("目标｜SVN")

    def _sync_timeline_visibility(self) -> None:
        has_frames = max(self.left_preview.frame_count, self.right_preview.frame_count) > 0
        self.timeline_row_widget.setVisible(not self._ui_mode and has_frames)

    @staticmethod
    def _item_frame_paths(item: PreviewItem) -> list[str]:
        if item.status != "ready":
            return []
        if item.frame_paths:
            return list(item.frame_paths)
        return [item.cache_path] if item.cache_path else []

    def _refresh_changed_flags(self) -> None:
        left_item = self.left_preview._item
        right_item = self.right_preview._item
        left_paths = self._item_frame_paths(left_item)
        right_paths = self._item_frame_paths(right_item)
        if left_item.status == "ready" and right_item.status == "ready":
            self._changed_flags = detect_changed_frame_flags(left_paths, right_paths)
        elif left_item.status == "ready" and right_item.status == "missing":
            self._changed_flags = [True] * max(len(left_paths), left_item.frame_count)
        else:
            self._changed_flags = []

    def _update_dimension_warning(self) -> None:
        left_item = self.left_preview._item
        right_item = self.right_preview._item
        if (
            left_item.status == "ready"
            and right_item.status == "ready"
            and left_item.width > 0
            and left_item.height > 0
            and right_item.width > 0
            and right_item.height > 0
            and (left_item.width, left_item.height) != (right_item.width, right_item.height)
        ):
            self.dimension_warning_label.setText(
                f"⚠ 尺寸不一致：来源 {left_item.width}×{left_item.height} ≠ 目标 {right_item.width}×{right_item.height}"
            )
            self.dimension_warning_label.setVisible(True)
        else:
            self.dimension_warning_label.clear()
            self.dimension_warning_label.setVisible(False)

    def _reset_timeline(self) -> None:
        raw_count = max(self.left_preview.frame_count, self.right_preview.frame_count)
        maximum = max(raw_count, 1)
        self.frame_slider.blockSignals(True)
        self.frame_slider.setRange(0, maximum - 1)
        self.frame_slider.setValue(0)
        self.frame_slider.blockSignals(False)
        self.frame_timeline.set_frames(raw_count, self._changed_flags)
        self._sync_timeline_visibility()
        interval = min(self.left_preview.frame_interval_ms, self.right_preview.frame_interval_ms)
        self._play_timer.setInterval(max(16, interval))
        self._render_progress()

    def _on_timeline_frame_clicked(self, index: int) -> None:
        # 显式点击时间轴某一帧时暂停播放，方便美术仔细核对这一帧的差异
        if self._play_timer.isActive():
            self._play_timer.stop()
            self.play_button.setIcon(self._tinted_icon(QStyle.SP_MediaPlay))
        self.frame_slider.setValue(index)

    def _advance_frame(self) -> None:
        maximum = self.frame_slider.maximum()
        if maximum <= 0:
            return
        self.frame_slider.setValue((self.frame_slider.value() + 1) % (maximum + 1))

    def _tinted_icon(self, standard_pixmap: QStyle.StandardPixmap) -> QIcon:
        """把 QStyle 标准图标着色为前景色，避免黑色图标在暗色主题下不可见。"""
        icon = self.style().standardIcon(standard_pixmap)
        size = icon.actualSize(QSize(16, 16))
        source = icon.pixmap(size)
        tinted = QPixmap(source.size())
        tinted.fill(Qt.transparent)
        painter = QPainter(tinted)
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.drawPixmap(0, 0, source)
        painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
        painter.fillRect(tinted.rect(), QColor("#E8E4D9"))
        painter.end()
        return QIcon(tinted)

    def _toggle_playback(self) -> None:
        if self._play_timer.isActive():
            self._play_timer.stop()
            self.play_button.setIcon(self._tinted_icon(QStyle.SP_MediaPlay))
        else:
            self._play_timer.start()
            self.play_button.setIcon(self._tinted_icon(QStyle.SP_MediaPause))

    def _get_diff_result(
        self,
        left_path: str | None,
        right_path: str | None,
    ) -> tuple[QPixmap | None, FrameDiffAnalysis]:
        key = (left_path or "", right_path or "")
        cached = self._diff_cache.get(key)
        if cached is not None:
            return cached
        overlay_image, analysis = build_diff_overlay(left_path, right_path)
        overlay_pixmap = _pil_to_qpixmap(overlay_image) if overlay_image is not None else None
        result = (overlay_pixmap, analysis)
        self._diff_cache[key] = result
        return result

    def _apply_right_diff_state(self, progress: float, frame_index: int, frame_count: int) -> None:
        self._sync_right_role_title()
        left_item = self.left_preview._item
        right_item = self.right_preview._item
        changed_count = len(self.frame_timeline.changed_indices())

        if left_item.status != "ready" or right_item.status != "ready":
            self.right_preview.set_overlay_pixmap(None, meta_note="", render=False)
            if left_item.status == "ready" and right_item.status == "missing":
                self.diff_summary_label.setText("新增动作 · 目标侧尚无旧帧")
            else:
                self.diff_summary_label.setText("")
            return

        left_path = self.left_preview.frame_path_at_progress(progress)
        right_path = self.right_preview.frame_path_at_progress(progress)
        overlay_pixmap, analysis = self._get_diff_result(left_path, right_path)

        if self._preview_mode != PREVIEW_MODE_DIFF:
            self.right_preview.set_overlay_pixmap(None, meta_note="", render=False)
        elif analysis.status in {"changed", "size_mismatch"} and overlay_pixmap is not None:
            note = "尺寸不一致" if analysis.status == "size_mismatch" else f"变化 {analysis.changed_ratio * 100:.1f}%"
            self.right_preview.set_overlay_pixmap(
                overlay_pixmap,
                meta_note=note,
                hud_role="diff",
                render=False,
            )
        elif analysis.status == "same":
            self.right_preview.set_overlay_pixmap(None, meta_note="无像素差异", render=False)
        else:
            self.right_preview.set_overlay_pixmap(None, meta_note="", render=False)

        if self._ui_mode:
            if analysis.status == "size_mismatch":
                self.diff_summary_label.setText("尺寸不一致")
            elif analysis.has_diff:
                self.diff_summary_label.setText(f"像素有变化 ({analysis.changed_ratio * 100:.1f}%)")
            else:
                self.diff_summary_label.setText("无像素差异")
            return

        if analysis.status == "size_mismatch":
            self.diff_summary_label.setText(f"第 {frame_index + 1} 帧 · 尺寸不一致")
        elif analysis.has_diff:
            total_note = f"（共 {changed_count}/{frame_count} 帧有变化）" if changed_count else ""
            self.diff_summary_label.setText(f"第 {frame_index + 1} 帧 · 有变化{total_note}")
        elif changed_count:
            self.diff_summary_label.setText(f"第 {frame_index + 1} 帧无变化（共 {changed_count}/{frame_count} 帧有变化）")
        else:
            self.diff_summary_label.setText("全部帧无像素差异")

    def _render_progress(self) -> None:
        maximum = self.frame_slider.maximum()
        current_index = self.frame_slider.value()
        progress = current_index / maximum if maximum else 0.0
        self.left_preview.render_at_progress(progress)
        self.frame_timeline.set_current_index(current_index)
        self._apply_right_diff_state(progress, current_index, maximum + 1)
        self.right_preview.render_at_progress(progress)
        self.frame_label.setText(f"{current_index + 1} / {maximum + 1}")
        self._render_blink(progress)

    def _fit_to_window(self) -> None:
        """根据当前画面和画布尺寸，自动计算缩放比例使画面完整显示在画布内。"""
        max_width = 0
        max_height = 0
        for preview in (self.left_preview, self.right_preview):
            pixmap = preview.pixmap_at_progress(0.0)
            if not pixmap.isNull():
                max_width = max(max_width, pixmap.width())
                max_height = max(max_height, pixmap.height())
        if max_width == 0 or max_height == 0:
            return
        canvas = self.left_preview.canvas.contentsRect()
        if canvas.width() < 2 or canvas.height() < 2:
            return
        margin = 20
        scale_x = (canvas.width() - margin) / max_width
        scale_y = (canvas.height() - margin) / max_height
        scale_percent = int(min(scale_x, scale_y) * 100)
        scale_percent = max(self.zoom_slider.minimum(), min(self.zoom_slider.maximum(), scale_percent))
        if scale_percent > 0:
            self.zoom_slider.setValue(scale_percent)

    def _set_mode(self, mode_id: int) -> None:
        if mode_id == 0:
            self._preview_mode = PREVIEW_MODE_DIFF
            self.preview_stack.setCurrentIndex(0)
            self._blink_timer.stop()
        elif mode_id == 1:
            self._preview_mode = PREVIEW_MODE_PARALLEL
            self.preview_stack.setCurrentIndex(0)
            self._blink_timer.stop()
        else:
            self._preview_mode = PREVIEW_MODE_BLINK
            self.preview_stack.setCurrentIndex(1)
            self._blink_timer.start()
        self._render_progress()

    def _toggle_blink_side(self) -> None:
        self._blink_side = "target" if self._blink_side == "source" else "source"
        self._render_progress()

    def _render_blink(self, progress: float) -> None:
        preview = self.left_preview if self._blink_side == "source" else self.right_preview
        self.blink_preview.show_frame(
            preview.pixmap_at_progress(progress),
            self._blink_side,
            preview.frame_number_at_progress(progress),
            preview.frame_count,
        )

    def _update_adjust_summary(self) -> None:
        zoom = self.zoom_slider.value()
        offset = self.offset_slider.value()
        self.adjust_summary_label.setText(f"{zoom}% · Y{offset:+d}")

    def _on_zoom_changed(self, value: int) -> None:
        self.zoom_label.setText(f"缩放 {value}%")
        self._update_adjust_summary()
        self.left_preview.set_zoom_percent(value)
        self.right_preview.set_zoom_percent(value)
        self.blink_preview.set_zoom_percent(value)

    def _on_offset_changed(self, value: int) -> None:
        self.offset_label.setText(f"Y 位移 {value:+d}")
        self._update_adjust_summary()
        self.left_preview.set_offset_y(value)
        self.right_preview.set_offset_y(value)
        self.blink_preview.set_offset_y(value)
