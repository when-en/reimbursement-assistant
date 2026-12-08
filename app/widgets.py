from datetime import datetime
from html import escape

from PySide6.QtCore import QEvent, QItemSelection, QItemSelectionModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QHeaderView,
    QLabel,
    QPushButton,
    QStyle,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
)


def audit_time(utc_text: str) -> str:
    return datetime.fromisoformat(utc_text).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def label(text: str = "", *, role: str = "", wrap: bool = False) -> QLabel:
    result = QLabel(text)
    result.setTextFormat(Qt.TextFormat.PlainText)
    result.setWordWrap(wrap)
    if role:
        result.setObjectName(role)
    return result


def button(text: str, *, primary: bool = False) -> QPushButton:
    result = QPushButton(text)
    if primary:
        result.setProperty("primary", True)
    return result


class RecordTable(QTableWidget):
    def __init__(self, columns: list[str], *, stretch_columns: tuple[int, ...] = (0,)):
        super().__init__(0, len(columns))
        self.setHorizontalHeaderLabels(columns)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(36)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        for column in stretch_columns:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)

    def selected_id(self) -> int | None:
        item = self.item(self.currentRow(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item and item.isSelected() else None

    def select_record(self, record_id: int) -> None:
        for row in range(self.rowCount()):
            item = self.item(row, 0)
            if item.data(Qt.ItemDataRole.UserRole) == record_id:
                self.setCurrentCell(row, 0)
                self.selectRow(row)
                self.scrollToItem(item)
                return

    def load(self, records: list[tuple[int, tuple[str, ...]]]) -> None:
        selected = self.selected_id()
        self.clearContents()
        self.clearSelection()
        self.setRowCount(len(records))
        for row, (record_id, values) in enumerate(records):
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if text:
                    item.setToolTip(f"<qt>{escape(text)}</qt>")
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, record_id)
                self.setItem(row, column, item)
            if selected == record_id:
                self.setCurrentCell(row, 0)
                self.selectRow(row)


class InvoiceTable(RecordTable):
    def __init__(self, columns, *, stretch_columns):
        super().__init__(columns, stretch_columns=stretch_columns)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        header = self.horizontalHeader()
        header.setSectionsClickable(True)
        self.select_visible = QCheckBox(header.viewport())
        self.select_visible.setTristate(True)
        self.select_visible.setAccessibleName("选择当前可见发票")
        self.select_visible.setToolTip("全选或取消选择当前可见记录")
        self.select_visible.setFixedSize(self.select_visible.sizeHint())
        header.geometriesChanged.connect(self._position_select_visible)
        header.sectionResized.connect(self._position_select_visible)
        self.horizontalScrollBar().valueChanged.connect(self._position_select_visible)

    def _position_select_visible(self) -> None:
        header = self.horizontalHeader()
        left = header.sectionViewportPosition(0)
        self.select_visible.setVisible(left >= 0 and not header.isSectionHidden(0))
        self.select_visible.move(left + 8, (header.viewport().height() - self.select_visible.height()) // 2)

    def selected_ids(self) -> list[int]:
        return [self.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
                for index in sorted(self.selectionModel().selectedRows(0), key=lambda index: index.row())]

    def set_selected_ids(self, ids, *, current=None) -> None:
        selected = QItemSelection()
        focus = None
        first = None
        for number in range(self.rowCount()):
            record_id = self.item(number, 0).data(Qt.ItemDataRole.UserRole)
            index = self.model().index(number, 0)
            if record_id in ids:
                selected.select(index, index)
                if first is None:
                    first = index
            if record_id == current and record_id in ids:
                focus = index
        flags = QItemSelectionModel.SelectionFlag
        selection = self.selectionModel()
        if first is None:
            selection.clearSelection()
        else:
            selection.setCurrentIndex(focus if focus is not None else first, flags.NoUpdate)
            selection.select(selected, flags.ClearAndSelect | flags.Rows)

    def selectionCommand(self, index, event=None):
        if event and event.type() in {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease}:
            if event.button() == Qt.MouseButton.RightButton:
                return QItemSelectionModel.SelectionFlag.NoUpdate
            if event.button() == Qt.MouseButton.LeftButton and index.isValid() and index.column() == 0:
                option = QStyleOptionViewItem()
                self.initViewItemOption(option)
                option.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
                option.checkState = self.itemFromIndex(index).checkState()
                option.rect = self.visualRect(index)
                indicator = self.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, self)
                if indicator.contains(event.position().toPoint()):
                    return QItemSelectionModel.SelectionFlag.NoUpdate
        return super().selectionCommand(index, event)
