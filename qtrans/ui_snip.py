"""截圖框選，以及把 QImage 轉成送辨識用的 ImagePayload。

框選的做法：先把每個螢幕各拍一張，再在每個螢幕蓋一層全螢幕的無框視窗，
把剛拍的畫面畫上去、整片調暗，使用者拖曳的範圍恢復原亮度。
「先拍再蓋」而不是「蓋一層半透明視窗」，是為了讓框選期間畫面完全靜止 ——
影片、捲動中的網頁、會自己消失的選單都能穩穩截到。

每個螢幕各一層、各用自己的縮放比例，是為了混用不同 DPI 的多螢幕
（例如筆電 150% 接外接螢幕 100%）。用一整片橫跨所有螢幕的視窗，
在這種組合下框選位置會偏移。
"""
from __future__ import annotations

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .ocr import ImagePayload

# 送雲端模型的圖片最長邊上限。太大只是多花上傳時間和額度，辨識率不會更好。
MAX_SIDE = 2400
# 太小的截圖（例如只框一行字）先放大，Windows OCR 對小字的辨識率差很多。
UPSCALE_BELOW = 700
# 編碼後超過這個大小就改用 JPEG（照片用 PNG 動輒好幾 MB）。
PNG_LIMIT = 3 * 1024 * 1024


def _encode(image: QImage, fmt: str, quality: int = -1) -> bytes:
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.WriteOnly)
    image.save(buf, fmt, quality)
    buf.close()
    return bytes(data.data())


def prepare_image(image: QImage) -> ImagePayload | None:
    """縮放、轉格式，產生送辨識用的資料。無效圖片回傳 None。"""
    if image is None or image.isNull() or image.width() < 2 or image.height() < 2:
        return None

    longest = max(image.width(), image.height())
    if longest > MAX_SIDE:
        image = image.scaled(MAX_SIDE, MAX_SIDE, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    elif longest < UPSCALE_BELOW:
        factor = 2 if longest * 2 <= MAX_SIDE else 1
        if factor > 1:
            image = image.scaled(image.width() * factor, image.height() * factor,
                                 Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

    # 透明背景的 PNG（例如去背的文字圖）直接轉成不透明時會變全黑，
    # 先鋪一層白底。
    if image.hasAlphaChannel():
        flat = QImage(image.size(), QImage.Format_RGB32)
        flat.fill(QColor("white"))
        painter = QPainter(flat)
        painter.drawImage(0, 0, image)
        painter.end()
        image = flat

    encoded, mime = _encode(image, "PNG"), "image/png"
    if len(encoded) > PNG_LIMIT:
        encoded, mime = _encode(image, "JPEG", 90), "image/jpeg"

    # Windows OCR 要預乘 alpha 的 BGRA8；在 little-endian 的 x86/ARM 上，
    # Qt 的 ARGB32_Premultiplied 在記憶體裡的排列正好就是 B,G,R,A。
    bgra_img = image.convertToFormat(QImage.Format_ARGB32_Premultiplied)
    width, height = bgra_img.width(), bgra_img.height()
    row = width * 4
    stride = bgra_img.bytesPerLine()
    raw = bytes(bgra_img.constBits())
    if stride != row:   # 32 位元格式通常不會有對齊補白，保險起見還是處理
        raw = b"".join(raw[y * stride: y * stride + row] for y in range(height))
    else:
        raw = raw[: row * height]

    return ImagePayload(encoded=encoded, mime=mime, bgra=raw,
                        width=width, height=height)


def load_image_file(path: str) -> QImage | None:
    image = QImage(path)
    return None if image.isNull() else image


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff")
IMAGE_FILTER = "圖片 (*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff)"


def is_image_path(path: str) -> bool:
    return (path or "").lower().endswith(IMAGE_SUFFIXES)


# --------------------------------------------------------------------------
class _SnipOverlay(QWidget):
    """單一螢幕上的框選層。"""

    MIN_SIZE = 6

    def __init__(self, controller: "SnipController", screen, shot):
        super().__init__(None)
        self.controller = controller
        self.shot = shot                    # QPixmap，帶有該螢幕的 devicePixelRatio
        self._origin: QPoint | None = None
        self._current: QPoint | None = None

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setCursor(Qt.CrossCursor)
        self.setMouseTracking(True)
        self.setScreen(screen)
        self.setGeometry(screen.geometry())

    # ------------------------------------------------------------ 繪製
    def _selection(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.drawPixmap(self.rect(), self.shot)
        p.fillRect(self.rect(), QColor(0, 0, 0, 110))

        sel = self._selection()
        if not sel.isEmpty():
            dpr = self.shot.devicePixelRatio() or 1.0
            src = QRect(int(sel.x() * dpr), int(sel.y() * dpr),
                        int(sel.width() * dpr), int(sel.height() * dpr))
            p.drawPixmap(sel, self.shot, src)
            p.setPen(QPen(QColor("#2f7df6"), 2))
            p.drawRect(sel.adjusted(0, 0, -1, -1))

        # 操作提示：只畫在滑鼠所在的螢幕，避免多螢幕時每一片都在講話
        if self.geometry().contains(QCursor.pos()) and sel.isEmpty():
            text = "拖曳框選要翻譯的範圍　·　Esc 或右鍵取消"
            font = QFont()
            font.setPointSize(12)
            p.setFont(font)
            metrics = p.fontMetrics()
            w = metrics.horizontalAdvance(text) + 28
            h = metrics.height() + 16
            box = QRect((self.width() - w) // 2, 28, w, h)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(20, 20, 20, 200))
            p.drawRoundedRect(box, 8, 8)
            p.setPen(QColor("white"))
            p.drawText(box, Qt.AlignCenter, text)
        p.end()

    # ------------------------------------------------------------ 滑鼠
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.RightButton:
            self.controller.cancel()
            return
        if ev.button() == Qt.LeftButton:
            self._origin = ev.position().toPoint()
            self._current = self._origin
            self.update()

    def mouseMoveEvent(self, ev) -> None:
        if self._origin is not None:
            self._current = ev.position().toPoint()
        self.update()

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() != Qt.LeftButton or self._origin is None:
            return
        self._current = ev.position().toPoint()
        sel = self._selection()
        self._origin = self._current = None
        if sel.width() < self.MIN_SIZE or sel.height() < self.MIN_SIZE:
            self.update()           # 只是點一下，不算框選，讓使用者重拉
            return
        dpr = self.shot.devicePixelRatio() or 1.0
        src = QRect(int(sel.x() * dpr), int(sel.y() * dpr),
                    int(sel.width() * dpr), int(sel.height() * dpr))
        image = self.shot.copy(src).toImage()
        anchor = self.mapToGlobal(sel.bottomRight())
        self.controller.finish(image, anchor)

    def keyPressEvent(self, ev) -> None:
        if ev.key() == Qt.Key_Escape:
            self.controller.cancel()
        else:
            super().keyPressEvent(ev)


class SnipController(QObject):
    """開始一次框選。完成時送出 captured(QImage, 全域座標錨點)。"""

    captured = Signal(object, object)
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._overlays: list[_SnipOverlay] = []

    @property
    def active(self) -> bool:
        return bool(self._overlays)

    def start(self, delay_ms: int = 150) -> None:
        """delay_ms：讓剛收起的彈窗、選單有時間從畫面上消失再拍。"""
        if self.active:
            return
        QTimer.singleShot(max(0, delay_ms), self._grab_and_show)

    def _grab_and_show(self) -> None:
        if self.active:
            return
        cursor = QCursor.pos()
        target = None
        for screen in QGuiApplication.screens():
            shot = screen.grabWindow(0)
            if shot.isNull():
                continue
            overlay = _SnipOverlay(self, screen, shot)
            self._overlays.append(overlay)
            overlay.show()
            if screen.geometry().contains(cursor):
                target = overlay
        target = target or (self._overlays[0] if self._overlays else None)
        if target is None:
            self.cancelled.emit()
            return
        target.raise_()
        target.activateWindow()
        target.setFocus()

    def _close_all(self) -> None:
        overlays, self._overlays = self._overlays, []
        for overlay in overlays:
            overlay.close()

    def finish(self, image, anchor) -> None:
        self._close_all()
        self.captured.emit(image, anchor)

    def cancel(self) -> None:
        self._close_all()
        self.cancelled.emit()
