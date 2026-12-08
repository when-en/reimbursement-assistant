from html import escape
import re
from threading import Event

from PySide6.QtCore import Qt, QSignalBlocker, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QGridLayout, QHBoxLayout, QLineEdit,
    QMessageBox, QPlainTextEdit, QScrollArea, QSplitter, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from config.invoice_fields import DEFAULT_PACKAGE_UNIT, DEFAULT_PRODUCT_CATEGORY, DEFAULT_QUANTITY
from app.invoice_preview import InvoicePreview
from app.invoice_amount_dialog import InvoiceAmountDialog
from database.invoice_amounts import InvoiceAmountRepository
from app.invoice_expense_dialog import InvoiceExpenseDialog, category_caption
from database.invoice_expenses import InvoiceExpenses, can_classify
from database.invoice_repository import InvoiceRepository
from app.widgets import button, label
from core.invoice_review import FIELD_LABELS, LINE_LABELS, LineEdit, ReviewSubmission
from core.models import AppError, ValidationError
from services.invoice_preview import InvoicePreviewFile


BUSINESS_LABELS = {"usable": "可以使用", "needs_data": "待补录", "needs_review": "待核验", "prohibited": "禁止使用"}
BUYER_LABELS = {"matched": "核验通过", "mismatch": "不一致", "missing": "票面待核验",
                "unconfigured": "标准值未配置", "not_evaluated": "尚无可用票面"}
AMOUNT_LABELS = {"verified_split": "已核对三项票面金额", "verified_total": "已核对价税合计",
                 "incomplete": "证据不全", "conflict": "金额或精度异常"}
DUPLICATE_LABELS = {"normal": "正常", "confirmed": "确认重复", "suspected": "疑似重复", "unknown": "身份未定"}
EXTRACTION_LABELS = {
    "complete": "完整识别", "partial": "部分识别", "ocr": "待 OCR 或人工补录",
    "recognized": "已识别", "review": "待人工确认", "failed": "识别失败", "non_invoice": "未识别为发票",
}


def text(value) -> str:
    return "" if value is None else str(value)


class InvoiceReviewDialog(QDialog):
    def __init__(self, parent, batch_id, repository, storage, first_key):
        super().__init__(parent)
        self.batch_id, self.repository, self.storage = batch_id, repository, storage
        self.current = None
        self.preview_ready = False
        self.loading = False
        self.initial = None
        self.setWindowTitle("发票人工核对")
        available = self.screen().availableGeometry()
        self.resize(min(1220, available.width() - 24), min(760, available.height() - 48))
        self.setMinimumSize(820, 460)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 12)
        outer.setSpacing(9)
        heading = QHBoxLayout()
        self.title = label("核对发票", role="dialogTitle")
        self.previous = button("上一张发票")
        self.next = button("下一张发票")
        self.next_pending = button("下一张待核对")
        self.back = button("返回发票列表")
        heading.addWidget(self.title, 1)
        for widget in (self.previous, self.next, self.next_pending, self.back):
            heading.addWidget(widget)
        outer.addLayout(heading)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 9, 0)
        left_layout.addWidget(label("原始发票", role="sectionTitle"))
        self.preview = InvoicePreview()
        left_layout.addWidget(self.preview, 1)
        splitter.addWidget(left)

        self.detail_scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(9, 0, 3, 3)
        right_layout.setSpacing(8)
        source_row = QHBoxLayout()
        source_row.addWidget(label("票面信息", role="sectionTitle"))
        self.source = label(role="muted")
        source_row.addWidget(self.source, 1)
        self.history = button("修订记录")
        source_row.addWidget(self.history)
        right_layout.addLayout(source_row)
        self.fields = {}
        form = QGridLayout()
        form.setContentsMargins(0, 0, 0, 0)
        for index, (field, caption) in enumerate(FIELD_LABELS.items()):
            editor = QLineEdit()
            editor.setAccessibleName(caption)
            if field == "number":
                editor.setMinimumWidth(editor.fontMetrics().horizontalAdvance("0" * 20) + 20)
            if field == "issued_date":
                editor.setPlaceholderText("YYYY-MM-DD")
            editor.textChanged.connect(self._refresh_actions)
            row, column = divmod(index, 2)
            field_label = label(caption)
            field_label.setBuddy(editor)
            form.addWidget(field_label, row, column * 2)
            form.addWidget(editor, row, column * 2 + 1)
            self.fields[field] = editor
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        right_layout.addLayout(form)
        self.status = QPlainTextEdit()
        self.status.setAccessibleName("识别和业务校验状态")
        self.status.setReadOnly(True)
        right_layout.addWidget(self.status)
        self.compare = button("查看重新识别对照")
        right_layout.addWidget(self.compare, alignment=Qt.AlignmentFlag.AlignLeft)

        products = QHBoxLayout()
        products.addWidget(label("商品明细", role="sectionTitle"), 1)
        self.add_line = button("新增商品行")
        self.remove_line = button("删除所选行")
        self.line_page = button("查看原始页")
        for widget in (self.add_line, self.remove_line, self.line_page):
            products.addWidget(widget)
        right_layout.addLayout(products)
        self.table = QTableWidget(0, len(LINE_LABELS))
        self.table.setAccessibleName("商品明细编辑表")
        self.table.setHorizontalHeaderLabels(list(LINE_LABELS.values()))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(155)
        self.table.verticalHeader().setDefaultSectionSize(33)
        for index, width in enumerate((143, 70, 63, 50, 60, 71, 54, 61, 52, 100, 110, 70, 82, 120)):
            self.table.setColumnWidth(index, width)
        right_layout.addWidget(self.table, 1)
        scroll.setWidget(right)
        splitter.addWidget(scroll)
        splitter.setStretchFactor(0, 44)
        splitter.setStretchFactor(1, 56)
        splitter.setSizes([520, 670])
        outer.addWidget(splitter, 1)

        bottom = QHBoxLayout()
        self.confirm = QCheckBox("已对照原件核对票面和商品行")
        self.expense = button("费用项目")
        self.amount_check = button("金额核对")
        self.discard = button("取消未保存修改")
        self.save = button("保存并校验", primary=True)
        bottom.addWidget(self.confirm)
        bottom.addStretch()
        bottom.addWidget(self.expense)
        bottom.addWidget(self.amount_check)
        bottom.addWidget(self.discard)
        bottom.addWidget(self.save)
        outer.addLayout(bottom)
        self.feedback = label(role="muted", wrap=True)
        outer.addWidget(self.feedback)

        self.previous.clicked.connect(lambda: self.navigate(-1))
        self.next.clicked.connect(lambda: self.navigate(1))
        self.next_pending.clicked.connect(self.navigate_pending)
        self.back.clicked.connect(self.reject)
        self.add_line.clicked.connect(self._new_line)
        self.remove_line.clicked.connect(self._remove_line)
        self.line_page.clicked.connect(self._line_page)
        self.table.itemChanged.connect(self._refresh_actions)
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.preview.rendered.connect(self._preview_rendered)
        self.confirm.toggled.connect(self._refresh_actions)
        self.history.clicked.connect(self.show_history)
        self.compare.clicked.connect(self.show_comparison)
        self.expense.clicked.connect(self.change_expense)
        self.amount_check.clicked.connect(self.show_amounts)
        self.discard.clicked.connect(self.reset_form)
        self.save.clicked.connect(self.save_review)
        self.load(first_key)

    def load(self, key, *, preserve_preview=False) -> None:
        current = self.repository.load_review(self.batch_id, key)
        keys = self.repository.keys(self.batch_id)
        if key not in keys:
            raise ValidationError("这张发票已由其他窗口修改，请返回列表刷新。")
        self.loading = True
        try:
            self.current = current
            index = keys.index(key)
            self.previous.setEnabled(index > 0)
            self.next.setEnabled(index < len(keys) - 1)
            row = current.row
            self.title.setText(f"{row['input_name']}  ·  {index + 1} / {len(keys)}")
            self.source.setText(
                ("人工修订" if row["manual_id"] else "自动识别")
                + (f" · 原件第 {row['page_start']}–{row['page_end']} 页" if row["page_start"] else "")
            )
            self.history.setEnabled(bool(row["manual_id"]))
            self.compare.setVisible(bool(row["comparison_result"]))
            self._populate_fields()
            self._status()
            self.feedback.clear()
            if not preserve_preview:
                self.preview_ready = False
                self.preview.show_document(None)
                try:
                    path = self.storage.path(row["storage_name"])
                    self.storage.verify(path, row["sha256"], Event())
                    document = InvoicePreviewFile(path)
                    self.preview.show_document(document, current.candidate.page_start)
                except AppError as error:
                    self.preview.show_error(str(error))
        finally:
            self.loading = False
        self._refresh_actions()

    def _status(self) -> None:
        row = self.current.row
        status = row["original_extraction_state"]
        extraction = EXTRACTION_LABELS.get(status, status)
        if row["manual_id"]:
            extraction = f"{extraction}（已人工核对）"
        reasons = tuple(row["reasons"])
        tax_sources = {line.raw_fields.get("tax_amount_source") for line in self.current.candidate.items
                       if line.tax_amount == 0}
        if "fiscal_toll_without_tax_column" in tax_sources:
            reasons = (*reasons, "通行费财政票据没有税额栏，按票面收费金额核对。")
        elif "printed_no_tax" in tax_sources:
            reasons = (*reasons, "部分明细票面标明免税或不征税，核对时计入零税额。")
        detail = row["detail"] or row["attempt_detail"]
        if detail and not row["manual_id"]:
            reasons = (*reasons, detail)
        summary = (
            f"识别 {extraction}  ·  业务 {BUSINESS_LABELS[row['business_state']]}",
            f"购方 {BUYER_LABELS[row['buyer_state']]}  ·  金额 {AMOUNT_LABELS[row['amount_state']]}  ·  "
            f"防重 {DUPLICATE_LABELS.get(row['duplicate_state'], '身份未定')}",
            "费用项目　" + category_caption(row["expense_label"], row["expense_source"]),
            *reasons,
        )
        self.status.setPlainText("\n".join(summary))
        self.status.setFixedHeight(self.status.fontMetrics().lineSpacing() * min(4, len(summary)) + 18)

    def show_amounts(self) -> None:
        try:
            dialog = InvoiceAmountDialog(self, InvoiceAmountRepository(self.repository.database),
                                         self.batch_id, self.current.key)
            dialog.exec()
            dialog.deleteLater()
        except AppError as error:
            self.feedback.setText(str(error))

    def change_expense(self) -> None:
        try:
            dialog = InvoiceExpenseDialog(self, InvoiceExpenses(self.repository.database),
                                          self.batch_id, [self.current.row])
            accepted = dialog.exec()
            dialog.deleteLater()
            if accepted:
                self.current = self.repository.load_review(self.batch_id, self.current.key)
                self._status()
        except AppError as error:
            self.feedback.setText(str(error))

    def _populate_fields(self) -> None:
        candidate = self.current.candidate
        for field, editor in self.fields.items():
            editor.setText(text(getattr(candidate, field)))
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            for index, item in enumerate(candidate.items, 1):
                self._insert_line({key: text(getattr(item, key)) for key in LINE_LABELS}, index, item.raw_fields)
        self.confirm.setChecked(False)
        self.initial = self.submission()

    def _insert_line(self, data, prior, raw=None) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        defaults = {"quantity": DEFAULT_QUANTITY, "unit": DEFAULT_PACKAGE_UNIT,
                    "product_category": DEFAULT_PRODUCT_CATEGORY}
        for index, field in enumerate(LINE_LABELS):
            value = data.get(field, "")
            item = QTableWidgetItem(value)
            if index == 0:
                item.setData(Qt.ItemDataRole.UserRole, prior)
            evidence = str(raw.get(field, "")) if raw else ""
            notes = [f"原始识别：{escape(evidence)}"] if evidence else []
            if not value and field in defaults:
                notes.append(f"Excel 将填入系统默认值 {defaults[field]}")
            if notes:
                item.setToolTip("<qt>" + "<br>".join(notes) + "</qt>")
            self.table.setItem(row, index, item)

    def _new_line(self) -> None:
        page = self.preview.page
        candidate = self.current.candidate
        if self.current.key.record_id is not None and not candidate.page_start <= page <= candidate.page_end:
            page = candidate.page_start
        with QSignalBlocker(self.table):
            self._insert_line({"source_page": str(page)}, None)
        self.table.setCurrentCell(self.table.rowCount() - 1, 0)
        self._refresh_actions()

    def _remove_line(self) -> None:
        if self.table.currentRow() >= 0:
            self.table.removeRow(self.table.currentRow())
            self._refresh_actions()

    def _line_page(self) -> None:
        page_item = self.table.item(self.table.currentRow(), list(LINE_LABELS).index("source_page"))
        value = page_item.text().strip() if page_item else ""
        if value.isascii() and value.isdecimal() and len(value) <= 9:
            self.preview.set_page(int(value))

    def focus_problem(self, message: str) -> None:
        self.feedback.setText(message)
        match = re.search(r"第\s*(\d{1,6})\s*行", message)
        if match and 0 < int(match[1]) <= self.table.rowCount():
            row = int(match[1]) - 1
            column = list(LINE_LABELS).index("amount_excl" if "未税金额" in message else
                                             "tax_amount" if "税额" in message else "product_name")
            self.table.setCurrentCell(row, column)
            self._line_page()
            self.table.setFocus()
            def show_line():
                self.detail_scroll.ensureWidgetVisible(self.table, 0, 12)
                self.table.scrollToItem(self.table.item(row, column))

            QTimer.singleShot(0, self, show_line)

    def submission(self) -> ReviewSubmission:
        lines = []
        for row in range(self.table.rowCount()):
            cells = [self.table.item(row, col) for col in range(len(LINE_LABELS))]
            values = {field: cell.text() if cell else "" for field, cell in zip(LINE_LABELS, cells)}
            lines.append(LineEdit(values, cells[0].data(Qt.ItemDataRole.UserRole) if cells[0] else None))
        return ReviewSubmission({key: editor.text() for key, editor in self.fields.items()},
                                tuple(lines), self.confirm.isChecked())

    def dirty(self) -> bool:
        return self.initial is not None and self.submission() != self.initial

    def _preview_rendered(self, ok: bool) -> None:
        self.preview_ready = ok
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        if self.loading or not self.current:
            return
        selected = self.table.currentRow() >= 0
        self.expense.setEnabled(can_classify(self.current.row))
        self.remove_line.setEnabled(selected)
        self.line_page.setEnabled(selected and self.preview_ready)
        self.discard.setEnabled(self.dirty())
        self.save.setEnabled(self.preview_ready and self.dirty())

    def _finish_edit(self) -> None:
        # Clicking a navigation or save button must commit the active cell editor first.
        focus = self.focusWidget()
        if focus and self.table.isAncestorOf(focus):
            focus.clearFocus()

    def reset_form(self) -> None:
        self._finish_edit()
        self.loading = True
        try:
            self._populate_fields()
            self.feedback.setText("已恢复到最近一次保存的版本。")
        finally:
            self.loading = False
        self._refresh_actions()

    def save_review(self) -> bool:
        self._finish_edit()
        if not self.preview_ready or self.preview.document is None:
            self.feedback.setText("请先打开保存的发票原件。")
            return False
        try:
            key = self.repository.save_review(self.batch_id, self.current.key, self.submission(),
                                              self.preview.document.page_count, self.storage)
            self.load(key, preserve_preview=True)
        except AppError as error:
            self.feedback.setText(str(error))
            return False
        self.feedback.setText("人工修订已保存，购方、金额、模板字段和身份已重新校验。")
        return True

    def _allow_leaving(self) -> bool:
        self._finish_edit()
        if not self.dirty():
            return True
        prompt = QMessageBox(QMessageBox.Icon.Question, "保留核对修改", "这张票还有未保存的修改。",
                             QMessageBox.StandardButton.NoButton, self)
        save = prompt.addButton("保存并继续", QMessageBox.ButtonRole.AcceptRole)
        discard = prompt.addButton("放弃修改", QMessageBox.ButtonRole.DestructiveRole)
        cancel = prompt.addButton("继续编辑", QMessageBox.ButtonRole.RejectRole)
        prompt.setDefaultButton(cancel)
        prompt.exec()
        picked = prompt.clickedButton()
        prompt.deleteLater()
        if picked is save:
            return self.save_review()
        return picked is discard

    def navigate(self, direction) -> None:
        if not self._allow_leaving():
            return
        try:
            keys = self.repository.keys(self.batch_id)
            if self.current.key not in keys:
                self.feedback.setText("当前发票已变更，请返回列表刷新。")
                return
            target = keys.index(self.current.key) + direction
            if 0 <= target < len(keys):
                self.load(keys[target])
        except AppError as error:
            self.feedback.setText(str(error))

    def navigate_pending(self) -> None:
        try:
            keys = self.repository.keys(self.batch_id)
            if self.current.key not in keys:
                self.feedback.setText("当前发票已变更，请返回列表刷新。")
                return
            entries = InvoiceRepository(self.repository.database).list_entries(self.batch_id)
            pending = {self.repository.key_for(row) for row in entries
                       if row["business_state"] in {"needs_data", "needs_review"}
                       or InvoiceRepository.comparison_unresolved(row)}
            index = keys.index(self.current.key)
            target = next((key for key in keys[index + 1:] + keys[:index] if key in pending), None)
            if target:
                if self._allow_leaving():
                    self.load(target)
            else:
                self.feedback.setText("没有其他待核对的发票。")
        except AppError as error:
            self.feedback.setText(str(error))

    def reject(self) -> None:
        if self._allow_leaving():
            super().reject()

    def closeEvent(self, event) -> None:
        # Use the same decision path for the title bar and list-return button.
        self.reject()
        if self.isVisible():
            event.ignore()
        else:
            event.accept()

    @staticmethod
    def _describe(candidate) -> str:
        if candidate is None:
            return "识别未取得票面信息"
        fields = [f"原件页 {candidate.page_start}–{candidate.page_end}"]
        fields.extend(f"{caption}  {text(getattr(candidate, key)) or '—'}"
                      for key, caption in FIELD_LABELS.items())
        for index, line in enumerate(candidate.items, 1):
            fields.append(f"商品行 {index} · 页 {line.source_page}")
            fields.append("  ".join(f"{caption} {text(getattr(line, key))}" for key, caption in LINE_LABELS.items()
                                    if key != "source_page" and text(getattr(line, key))))
        return "\n".join(fields)

    def _open_report(self, title, left, right, *, confirm=None) -> bool:
        report = QDialog(self)
        report.setWindowTitle(title)
        report.resize(900, 520)
        layout = QVBoxLayout(report)
        split = QSplitter()
        for heading, content in (left, right):
            panel = QWidget()
            rows = QVBoxLayout(panel)
            rows.addWidget(label(heading, role="sectionTitle"))
            editor = QPlainTextEdit(content)
            editor.setReadOnly(True)
            rows.addWidget(editor)
            split.addWidget(panel)
        layout.addWidget(split)
        controls = QHBoxLayout()
        controls.addStretch()
        close = button("返回核对")
        close.clicked.connect(report.reject)
        controls.addWidget(close)
        if confirm:
            keep = button(confirm, primary=True)
            keep.clicked.connect(report.accept)
            controls.addWidget(keep)
        layout.addLayout(controls)
        result = report.exec() == QDialog.DialogCode.Accepted
        report.deleteLater()
        return result

    def show_history(self) -> None:
        try:
            history = self.repository.history(self.batch_id, self.current.key)
        except AppError as error:
            self.feedback.setText(str(error))
            return
        before, after = [], []
        for timestamp, old, new, links in history:
            removed = set(range(1, len(old.items) + 1)) - set(links) if old else set()
            before.append(f"{timestamp}\n{self._describe(old)}")
            summary = f"新增 {links.count(None)} 行，移除旧行 {', '.join(map(str, sorted(removed))) or '无'}"
            after.append(f"{timestamp}\n{summary}\n{self._describe(new)}")
        self._open_report("人工修订记录", ("修改前", "\n\n".join(before)), ("修改后", "\n\n".join(after)))

    def show_comparison(self) -> None:
        try:
            detail, candidates, current = self.repository.comparison(self.batch_id, self.current.key)
            row = self.current.row
            different = self.repository.comparison_unresolved(row)
            approved = self._open_report(
                "重新识别对照", ("当前有效版本（整份原件）", "\n\n".join(self._describe(item) for item in current)),
                ("本次新识别（整份原件）", "\n\n".join(self._describe(item) for item in candidates)
                 or detail or "本次未提取到可对照的票面信息。"),
                confirm="确认已核对整份原件并保留人工版本" if different else None,
            )
            if approved:
                self.repository.keep_manual(self.batch_id, self.current.key, row["comparison_id"])
                self.current = self.repository.load_review(self.batch_id, self.current.key)
                self._status()
                self.feedback.setText("已保留人工版本，重新识别结果与确认时间已记录。")
        except AppError as error:
            self.feedback.setText(str(error))
