from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from app.widgets import button, label
from core.models import AppError
from services.invoice_preview import MAX_EDGE


class InvoicePreview(QWidget):
    rendered = Signal(bool)

    def __init__(self):
        super().__init__()
        self.document = None
        self.page = 1
        self.turns = 0
        self.zoom = None
        self.fit_mode = "width"
        self.drag_position = None
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self.render)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        pages = QHBoxLayout()
        self.previous = button("上一页")
        self.next = button("下一页")
        self.page_count = label("— / —")
        self.scale = label()
        for widget in (self.previous, self.page_count, self.next):
            pages.addWidget(widget)
        pages.addStretch()
        pages.addWidget(self.scale)
        layout.addLayout(pages)
        tools = QHBoxLayout()
        self.fit_width = button("适应宽度")
        self.fit = button("适应整页")
        self.minus = button("缩小")
        self.plus = button("放大")
        self.rotate = button("旋转")
        for widget in (self.fit_width, self.fit, self.minus, self.plus, self.rotate):
            tools.addWidget(widget)
        tools.addStretch()
        layout.addLayout(tools)
        self.canvas = label("尚无原件预览")
        self.canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll = QScrollArea()
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.canvas)
        self.scroll.viewport().installEventFilter(self)
        self.canvas.installEventFilter(self)
        self.scroll.setToolTip("Ctrl + 滚轮缩放原件。放大后按住鼠标左键拖动查看。")
        layout.addWidget(self.scroll, 1)
        self.previous.clicked.connect(lambda: self.set_page(self.page - 1))
        self.next.clicked.connect(lambda: self.set_page(self.page + 1))
        self.minus.clicked.connect(lambda: self.change_zoom(.8))
        self.plus.clicked.connect(lambda: self.change_zoom(1.25))
        self.fit_width.clicked.connect(lambda: self.fit_to("width"))
        self.fit.clicked.connect(lambda: self.fit_to("page"))
        self.rotate.clicked.connect(self.rotate_page)
        self._buttons()

    def show_document(self, document, number: int = 1) -> None:
        self.document = document
        self.page = max(1, min(number, document.page_count)) if document else 1
        self.turns = 0
        self.zoom = None
        self.fit_mode = "width"
        self.drag_position = None
        self.canvas.unsetCursor()
        self.render()

    def set_page(self, page: int) -> None:
        if self.document and 1 <= page <= self.document.page_count and page != self.page:
            self.page = page
            self.render()

    def current_scale(self, width, height) -> float:
        dpr = self.scroll.viewport().devicePixelRatioF()
        limit = MAX_EDGE / (max(width, height) * dpr)
        if self.zoom is not None:
            return min(self.zoom, limit)
        available = self.scroll.maximumViewportSize()
        usable_width = max(40, available.width() - 12)
        usable_height = max(40, available.height() - 12)
        width_scale = usable_width / width
        if self.fit_mode == "page":
            return min(width_scale, usable_height / height, 4, limit)
        if min(width_scale, 4, limit) * height > usable_height:
            usable_width = max(40, usable_width - self.scroll.verticalScrollBar().sizeHint().width())
        return min(usable_width / width, 4, limit)

    def change_zoom(self, factor) -> None:
        if self.document:
            try:
                width, height = self.document.page_size(self.page, self.turns)
                self.zoom = min(6, max(.08, self.current_scale(width, height) * factor))
                self.render()
            except AppError as error:
                self.show_error(str(error))

    def fit_to(self, mode: str) -> None:
        self.fit_mode = mode
        self.zoom = None
        self.render()

    def rotate_page(self) -> None:
        self.turns = (self.turns + 1) % 4
        self.render()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.document and self.zoom is None:
            self._fit_timer.start(45)

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.DevicePixelRatioChange and getattr(self, "document", None):
            self._fit_timer.start(45)
        return super().event(event)

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if (kind == QEvent.Type.Wheel and self.document and self.canvas.pixmap()
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            delta = event.angleDelta().y()
            if delta:
                viewport = self.scroll.viewport()
                position = viewport.mapFromGlobal(event.globalPosition().toPoint())
                relative = self.canvas.mapFrom(viewport, position)
                x = relative.x() / self.canvas.width()
                y = relative.y() / self.canvas.height()
                self.change_zoom(1.25 ** max(-4, min(4, delta / 120)))
                anchor = self.canvas.mapTo(viewport, QPoint(round(x * self.canvas.width()),
                                                           round(y * self.canvas.height())))
                for bar, offset in ((self.scroll.horizontalScrollBar(), anchor.x() - position.x()),
                                    (self.scroll.verticalScrollBar(), anchor.y() - position.y())):
                    bar.setValue(bar.value() + offset)
            event.accept()
            return True
        if watched is self.canvas:
            horizontal = self.scroll.horizontalScrollBar()
            vertical = self.scroll.verticalScrollBar()
            if (kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton
                    and (horizontal.maximum() or vertical.maximum()) and self.canvas.pixmap()):
                self.drag_position = event.globalPosition().toPoint()
                self.canvas.setCursor(Qt.CursorShape.ClosedHandCursor)
                return True
            if self.drag_position is not None:
                if kind == QEvent.Type.MouseMove:
                    position = event.globalPosition().toPoint()
                    delta = self.drag_position - position
                    horizontal.setValue(horizontal.value() + delta.x())
                    vertical.setValue(vertical.value() + delta.y())
                    self.drag_position = position
                    return True
                if kind in {QEvent.Type.MouseButtonRelease, QEvent.Type.UngrabMouse}:
                    self.drag_position = None
                    self.canvas.unsetCursor()
        return super().eventFilter(watched, event)

    def _buttons(self) -> None:
        valid = self.document is not None
        for widget in (self.plus, self.minus, self.rotate, self.fit, self.fit_width):
            widget.setEnabled(valid)
        self.previous.setEnabled(valid and self.page > 1)
        self.next.setEnabled(valid and self.page < self.document.page_count)
        self.page_count.setText(f"{self.page} / {self.document.page_count}" if valid else "— / —")

    def render(self) -> None:
        self._buttons()
        if not self.document:
            self.show_error("尚无原件预览")
            return
        try:
            width, height = self.document.page_size(self.page, self.turns)
            ratio = self.scroll.viewport().devicePixelRatioF()
            bitmap = self.document.render(self.page, self.current_scale(width, height) * ratio, self.turns)
            frame = QImage(bitmap.tobytes(), bitmap.width, bitmap.height, bitmap.width * 3,
                           QImage.Format.Format_RGB888).copy()
        except AppError as error:
            self.show_error(str(error))
            return
        pixmap = QPixmap.fromImage(frame)
        pixmap.setDevicePixelRatio(ratio)
        self.canvas.setPixmap(pixmap)
        self.canvas.resize(pixmap.deviceIndependentSize().toSize())
        self.scale.setText(f"{bitmap.width / (width * ratio):.0%}")
        self.rendered.emit(True)

    def show_error(self, message: str) -> None:
        self.canvas.setText(message)
        self.canvas.adjustSize()
        self.scale.clear()
        self.rendered.emit(False)
