from decimal import Decimal
import json
from pathlib import Path
from threading import Event

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, QThread, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLineEdit, QMenu, QMessageBox,
    QPlainTextEdit, QProgressBar, QVBoxLayout,
)

from app.material_dialogs import MaterialDialog
from services.formal_materials import FormalMaterials
from app.invoice_review_dialog import InvoiceReviewDialog
from app.invoice_issue_dialog import IdentityIssueDialog
from app.invoice_amount_dialog import BatchAmountDialog, InvoiceAmountDialog
from database.invoice_amounts import InvoiceAmountRepository
from app.invoice_expense_dialog import InvoiceExpenseDialog, category_caption
from app.widgets import InvoiceTable, RecordTable, button, label
from core.invoices import Progress
from core.models import AppError, Draft
from database.invoice_repository import RETRY_STATES, InvoiceRepository
from services.invoice_import import InvoiceImportService
from database.buyer_settings import BuyerSettingsRepository
from database.invoice_review_repository import InvoiceReviewRepository
from database.invoice_issue_repository import InvoiceIssueRepository, state_for
from database.invoice_expenses import InvoiceExpenses, can_classify
from database.repository import Repository
from storage.invoice_files import InvoiceStorage


STATUS_LABELS = {
    "pending": "等待识别",
    "recognized": "已识别",
    "complete": "完整识别",
    "partial": "部分识别",
    "failed": "识别失败",
    "ocr": "待 OCR 或人工补录",
    "review": "待人工确认",
    "non_invoice": "未识别为发票",
    "hash_duplicate": "原件重复",
    "rejected": "导入失败",
    "cancelled": "已停止",
    "superseded": "已有新识别任务",
}
DUPLICATE_LABELS = {
    "normal": "正常",
    "confirmed": "确认重复",
    "suspected": "疑似重复",
    "unknown": "身份未定",
}
BUSINESS_LABELS = {"usable": "可以使用", "needs_data": "待补录", "needs_review": "待核验", "prohibited": "禁止使用"}
BUYER_LABELS = {"matched": "核验通过", "mismatch": "不一致", "missing": "票面待核验",
                "unconfigured": "标准值未配置", "not_evaluated": "尚无可用票面"}
AMOUNT_LABELS = {"verified_split": "票面未税、税额及价税已对账", "verified_total": "已与价税合计对账",
                 "incomplete": "证据不全", "conflict": "金额或精度异常"}
FILTER = "发票文件 (*.pdf *.jpg *.jpeg *.png);;所有文件 (*)"


class InvoiceWorker(QThread):
    progress = Signal(object)

    def __init__(self, service, batch_id: int, inputs, retry: bool, parent):
        super().__init__(parent)
        self.service = service
        self.batch_id = batch_id
        self.inputs = inputs
        self.retry = retry
        self.stop = Event()
        self.result: Progress | None = None
        self.error = ""

    def run(self) -> None:
        try:
            self.result = self.service.execute(self.batch_id, self.inputs, retry=self.retry,
                                               stop=self.stop, progress=self.progress.emit)
        except AppError as error:
            self.error = str(error)
        except Exception:
            self.error = "导入或识别任务意外结束。已保存的原件可在列表中重新识别。"


class InvoiceDialog(QDialog):
    def __init__(self, parent, draft: Draft, repository: InvoiceRepository):
        super().__init__(parent)
        self.draft = draft
        self.generated = False
        self.repository = repository
        self.storage = InvoiceStorage(repository.database.path.parent / "invoices")
        self.service = InvoiceImportService(repository, self.storage)
        self.issues = InvoiceIssueRepository(repository.database)
        self.expenses = InvoiceExpenses(repository.database)
        self.visible_invoices = set()
        self.worker: InvoiceWorker | None = None
        self.rows: dict[int, dict] = {}
        self.sort_column = None
        self.sort_descending = False
        self.setWindowTitle("报销批次")
        available = self.screen().availableGeometry()
        self.resize(min(1220, available.width() - 24), min(650, available.height() - 48))
        self.setMinimumSize(730, 480)
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(label(f"报销管理 / {draft.title}", role="dialogTitle", wrap=True))
        layout.addWidget(label(f"{draft.profile_name}  ·  {draft.payment_method.label}", role="muted"))
        source = QHBoxLayout()
        self.add_files = button("选择发票文件", primary=True)
        self.add_folder = button("导入文件夹")
        self.stop_job = button("停止任务")
        source.addWidget(self.add_files)
        source.addWidget(self.add_folder)
        source.addWidget(self.stop_job)
        source.addStretch()
        layout.addLayout(source)

        settings = BuyerSettingsRepository(repository.database).current()
        if not settings.buyer.configured:
            layout.addWidget(label("仍可导入发票。请在系统设置中填写单位名称后再生成材料。", role="muted", wrap=True))
        self.message = label("可拖入多个文件或文件夹，文件夹只处理当前层。", role="muted", wrap=True)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)
        self.counts = label(role="muted", wrap=True)
        self.counts.hide()
        layout.addWidget(self.counts)
        layout.addWidget(self.message)

        filters = QHBoxLayout()
        self.identity_filter = QComboBox()
        self.identity_filter.setAccessibleName("异常筛选")
        for title, value in (("全部发票", "all"), ("待核对", "review_queue"), ("识别失败", "failed"),
                             ("身份待核查", "pending"), ("疑似重复", "suspected"),
                             ("身份待确认", "unknown"), ("确认重复", "confirmed"), ("已处理异常", "resolved")):
            self.identity_filter.addItem(title, value)
        self.issue_button = button("异常核查")
        filters.addWidget(self.identity_filter)
        filters.addWidget(self.issue_button)
        self.expense_filter = QComboBox()
        self.expense_filter.setAccessibleName("费用项目筛选")
        self.expense_filter.addItem("全部费用项目", "*")
        self.expense_filter.addItem("未分类", "")
        for category in Repository(repository.database).list_expense_categories():
            self.expense_filter.addItem(category.label, category.code)
        filters.addWidget(self.expense_filter)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("搜索发票")
        self.search.setPlaceholderText("搜索文件名、票号或销方")
        filters.addWidget(self.search, 1)
        self.more_columns = button("更多列")
        self.more_columns.setCheckable(True)
        filters.addWidget(self.more_columns)
        layout.addLayout(filters)

        self.table = InvoiceTable(["原始文件名", "发票号码", "开票日期", "销售方", "价税合计",
                                  "识别状态", "费用项目", "业务状态", "重复状态", "所属批次", "匹配或占用批次", "异常处理"], stretch_columns=(0, 3))
        self.table.setAccessibleName("草稿发票及导入结果")
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.horizontalHeader().sectionClicked.connect(self.sort_by_column)
        layout.addWidget(self.table, 1)
        self.toggle_secondary_columns(False)

        selections = QHBoxLayout()
        self.selected_count = label("显示 0 项 · 已选 0 项")
        self.select_all = button("全选当前列表")
        self.clear_checks = button("取消选择")
        self.classify = button("批量设置费用项目")
        self.check_amount = button("发票金额核对")
        self.batch_amounts = button("批次金额汇总")
        for control in (self.selected_count, self.select_all, self.clear_checks, self.classify, self.check_amount, self.batch_amounts):
            selections.addWidget(control)
        selections.addStretch()
        layout.addLayout(selections)

        actions = QHBoxLayout()
        self.details = button("查看详情")
        self.retry = button("重新识别")
        self.remove = button("移除原件记录")
        self.material_button = button("生成材料", primary=True)
        self.cancel_draft = button("取消草稿")
        self.close_button = button("关闭")
        for action in (self.details, self.retry, self.remove):
            actions.addWidget(action)
        actions.addStretch()
        actions.addWidget(self.material_button)
        actions.addWidget(self.cancel_draft)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)

        self.identity_filter.currentIndexChanged.connect(self.show_filtered_entries)
        self.expense_filter.currentIndexChanged.connect(self.show_filtered_entries)
        self.search.textChanged.connect(self.show_filtered_entries)
        self.more_columns.toggled.connect(self.toggle_secondary_columns)
        self.select_all.clicked.connect(lambda: self.change_checks(True))
        self.table.select_visible.clicked.connect(
            lambda: self.change_checks(len(self.table.selected_ids()) < len(self.visible_invoices)))
        self.clear_checks.clicked.connect(lambda: self.change_checks(False))
        self.classify.clicked.connect(self.classify_checked)
        self.check_amount.clicked.connect(self.show_invoice_amount)
        self.batch_amounts.clicked.connect(self.show_batch_amounts)
        self.table.itemChanged.connect(self.checkbox_changed)
        self.issue_button.clicked.connect(self.show_issue)
        self.add_files.clicked.connect(self.choose_files)
        self.add_folder.clicked.connect(self.choose_folder)
        self.stop_job.clicked.connect(self.request_stop)
        self.details.clicked.connect(self.show_details)
        self.retry.clicked.connect(self.retry_selected)
        self.remove.clicked.connect(self.remove_selected)
        self.material_button.clicked.connect(self.show_materials)
        self.cancel_draft.clicked.connect(self.cancel_current_draft)
        self.close_button.clicked.connect(self.reject)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.table.customContextMenuRequested.connect(self.show_context_menu)
        self.table.itemDoubleClicked.connect(self.open_table_item)
        for key, action in (("Shift+F10", self.show_keyboard_menu), ("Menu", self.show_keyboard_menu),
                            ("Delete", self.remove_selected)):
            shortcut = QShortcut(QKeySequence(key), self.table)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)
        self.reload_entries()

    def reload_entries(self) -> None:
        self.rows = {row["id"] or -row["import_id"]: row for row in self.repository.list_entries(self.draft.id)}
        self.show_filtered_entries()

    def show_filtered_entries(self) -> None:
        selected = set(self.table.selected_ids())
        focus = self.table.selected_id()
        vertical = self.table.verticalScrollBar().value()
        horizontal = self.table.horizontalScrollBar().value()
        records = []
        wanted = self.identity_filter.currentData()
        expense = self.expense_filter.currentData()
        search = self.search.text().strip().casefold()
        self.visible_invoices = set()
        for record_id, row in self.rows.items():
            duplicate = state_for(row)
            resolution = row["identity_resolution"] or row["identity_action"]
            resolved = resolution in {"duplicate", "distinct"} or (
                duplicate == "normal" and row["prior_identity_state"] in {"suspected", "unknown"})
            if wanted == "pending":
                visible = duplicate in {"suspected", "unknown"}
            elif wanted == "review_queue":
                visible = (row["business_state"] in {"needs_data", "needs_review"}
                           or self.repository.comparison_unresolved(row))
            elif wanted == "failed":
                visible = row["attempt_status"] in {"failed", "rejected", "non_invoice"}
            elif wanted == "resolved":
                visible = resolved
            else:
                visible = wanted == "all" or wanted == duplicate
            if not visible or (expense != "*" and (not can_classify(row) or (row["expense_code"] or "") != expense)):
                continue
            if search and not any(search in (row[field] or "").casefold()
                                  for field in ("input_name", "invoice_number", "seller_name")):
                continue
            self.visible_invoices.add(record_id)
            status = row["extraction_state"] or row["status"] or row["attempt_status"]
            records.append((record_id, (
                row["input_name"], row["invoice_number"] or "—", row["issued_date"] or "—",
                row["seller_name"] or "—", row["total_amount"] or "—",
                "人工修订" if row["manual_id"] else STATUS_LABELS[status],
                category_caption(row["expense_label"], row["expense_source"]) if row["id"] else "—",
                BUSINESS_LABELS[row["business_state"]], DUPLICATE_LABELS.get(duplicate, "—"), row["batch_title"],
                row["identity_batch"] or "—",
                {"duplicate": "已确认重复", "distinct": "已确认非重复"}.get(resolution, "已补正")
                if resolved else "已暂缓" if row["identity_action"] == "defer" else
                "待处理" if duplicate in {"suspected", "unknown"} else "已拦截" if duplicate == "confirmed" else "—",
            )))
        if self.sort_column is not None:
            known = [record for record in records if record[1][self.sort_column] != "—"]
            unknown = [record for record in records if record[1][self.sort_column] == "—"]
            if self.sort_column == 4:
                known.sort(key=lambda record: Decimal(record[1][4]), reverse=self.sort_descending)
            else:
                known.sort(key=lambda record: record[1][self.sort_column].casefold(),
                           reverse=self.sort_descending)
            records = known + unknown
        with QSignalBlocker(self.table):
            self.table.load(records)
            for index, _ in enumerate(records):
                item = self.table.item(index, 0)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                self.table.item(index, 4).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.set_selected_ids(selected & self.visible_invoices, current=focus)
            self.table.verticalScrollBar().setValue(vertical)
            self.table.horizontalScrollBar().setValue(horizontal)
        self.selection_changed()

    def toggle_secondary_columns(self, visible) -> None:
        for column in (8, 9, 10, 11):
            self.table.setColumnHidden(column, not visible)

    def sort_by_column(self, column) -> None:
        self.sort_descending = column == self.sort_column and not self.sort_descending
        self.sort_column = column
        header = self.table.horizontalHeader()
        header.setSortIndicator(column, Qt.SortOrder.DescendingOrder if self.sort_descending
                                else Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(True)
        self.show_filtered_entries()

    def selection_changed(self) -> None:
        with QSignalBlocker(self.table):
            for number in range(self.table.rowCount()):
                item = self.table.item(number, 0)
                item.setCheckState(Qt.CheckState.Checked if item.isSelected() else Qt.CheckState.Unchecked)
        selected, visible = len(self.table.selected_ids()), self.table.rowCount()
        state = (Qt.CheckState.Unchecked if not selected else Qt.CheckState.Checked if selected == visible
                 else Qt.CheckState.PartiallyChecked)
        self.table.select_visible.setCheckState(state)
        self.update_actions()

    def checkbox_changed(self, item) -> None:
        if item.column() == 0:
            flags = QItemSelectionModel.SelectionFlag
            command = flags.Select if item.checkState() == Qt.CheckState.Checked else flags.Deselect
            self.table.selectionModel().select(self.table.indexFromItem(item), command | flags.Rows)

    def change_checks(self, select_all) -> None:
        self.table.set_selected_ids(self.visible_invoices if select_all else set())

    def classify_checked(self) -> None:
        self.classify_rows(self.selected_rows())

    def classify_rows(self, rows) -> None:
        try:
            rows = [row for row in rows if can_classify(row)]
            if not rows:
                return
            dialog = InvoiceExpenseDialog(self, self.expenses, self.draft.id, rows)
            accepted = dialog.exec()
            dialog.deleteLater()
            if accepted:
                self.reload_entries()
        except AppError as error:
            self.message.setText(str(error))

    def selected(self) -> dict | None:
        current = self.rows.get(self.table.selected_id())
        return current or next(iter(self.selected_rows()), None)

    def selected_rows(self) -> list[dict]:
        return [self.rows[record_id] for record_id in self.table.selected_ids()]

    @staticmethod
    def has_identity_issue(row) -> bool:
        return bool(state_for(row) in {"confirmed", "suspected", "unknown"}
                    or row["identity_match"] or row["identity_action"])

    @staticmethod
    def can_retry(row) -> bool:
        return row["import_state"] == "active" and row["attempt_status"] in RETRY_STATES

    def row_at_table_item(self, item):
        first = self.table.item(item.row(), 0) if item is not None else None
        return self.rows.get(first.data(Qt.ItemDataRole.UserRole)) if first is not None else None

    def open_table_item(self, item):
        row = self.row_at_table_item(item)
        if row is not None and self.worker is None:
            self.show_details(row)

    def context_menu(self, row):
        menu = QMenu(self)
        if self.worker is not None:
            return menu
        if row is None:
            menu.addAction("选择发票文件", self.choose_files)
            menu.addAction("导入文件夹", self.choose_folder)
            return menu
        targets = self.selected_rows()
        if row not in targets:
            record_id = row["id"] or -row["import_id"]
            self.table.set_selected_ids({record_id}, current=record_id)
            targets = [row]
        if len(targets) == 1:
            menu.addAction("人工核对" if InvoiceReviewRepository._editable(row) else "查看详情",
                           lambda: self.show_details(row))
            if self.has_identity_issue(row):
                menu.addAction("异常核查", lambda: self.show_issue(row))
            if self.can_retry(row):
                menu.addAction("重新识别", lambda: self.start([row["import_id"]], retry=True))
        classifiable = sum(can_classify(item) for item in targets)
        if classifiable:
            caption = "设置费用项目" if len(targets) == 1 else f"设置 {classifiable} 张发票的费用项目"
            menu.addAction(caption, lambda: self.classify_rows(targets))
        menu.addSeparator()
        caption = "移除原件记录" if len(targets) == 1 else f"移除所选 {len(targets)} 项"
        menu.addAction(caption, lambda: self.remove_rows(targets))
        return menu

    def show_context_menu(self, position):
        menu = self.context_menu(self.row_at_table_item(self.table.itemAt(position)))
        if menu.actions():
            menu.exec(self.table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def show_keyboard_menu(self):
        item = self.table.currentItem()
        position = self.table.visualItemRect(item).center() if item and item.isSelected() else self.table.viewport().rect().center()
        menu = self.context_menu(self.selected())
        if menu.actions():
            menu.exec(self.table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def update_actions(self) -> None:
        busy = self.worker is not None
        row = self.selected()
        selected = self.selected_rows()
        single = row if len(selected) == 1 else None
        self.selected_count.setText(f"显示 {len(self.visible_invoices)} 项 · 已选 {len(selected)} 项")
        self.table.select_visible.setEnabled(not busy and bool(self.visible_invoices))
        self.select_all.setEnabled(not busy and len(selected) < len(self.visible_invoices))
        self.clear_checks.setEnabled(not busy and bool(selected))
        self.classify.setEnabled(not busy and any(can_classify(item) for item in selected))
        self.check_amount.setEnabled(bool(not busy and single and InvoiceReviewRepository._editable(single)))
        self.batch_amounts.setEnabled(not busy)
        self.add_files.setEnabled(not busy)
        self.add_folder.setEnabled(not busy)
        self.stop_job.setEnabled(busy and not self.worker.stop.is_set())
        self.details.setEnabled(not busy and single is not None)
        self.issue_button.setEnabled(bool(not busy and single and self.has_identity_issue(single)))
        editable = row and InvoiceReviewRepository._editable(row)
        self.details.setText("人工核对" if editable else "查看详情")
        self.remove.setText(f"移除所选 {len(selected)} 项" if len(selected) > 1 else "移除原件记录")
        self.remove.setEnabled(not busy and bool(selected))
        self.retry.setEnabled(bool(not busy and single and self.can_retry(single)))
        self.material_button.setEnabled(not busy)
        self.cancel_draft.setEnabled(not busy)
        self.close_button.setEnabled(not busy)

    def choose_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择发票文件", "", FILTER)
        if paths:
            self.start([Path(path) for path in paths])

    def choose_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择发票文件夹（当前层）")
        if path:
            self.start([Path(path)])

    def dragEnterEvent(self, event) -> None:
        if self.worker is None and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        self.dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        if self.worker is not None:
            event.ignore()
            return
        urls = event.mimeData().urls()
        paths = [Path(url.toLocalFile()) for url in urls if url.isLocalFile()]
        if paths and len(paths) == len(urls):
            event.acceptProposedAction()
            self.start(paths)
        else:
            event.ignore()
            self.message.setText("请拖入本机文件或文件夹。")

    def retry_selected(self) -> None:
        row = self.selected()
        if row:
            self.start([row["import_id"]], retry=True)

    def start(self, inputs, *, retry: bool = False) -> None:
        if self.worker is not None:
            return
        self.message.setText("正在准备任务…")
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self.counts.clear()
        self.worker = InvoiceWorker(self.service, self.draft.id, inputs, retry, self)
        self.worker.progress.connect(self.show_progress)
        self.worker.finished.connect(self.finish)
        self.update_actions()
        self.worker.start()

    def show_progress(self, state: Progress) -> None:
        self.progress_bar.setRange(0, max(state.total_files, 1))
        self.progress_bar.setValue(state.processed_files)
        self.counts.show()
        self.counts.setText(f"已处理文件 {state.processed_files}/{state.total_files}　可计数票据 {state.invoices}"
                            f"　完整识别 {state.recognized}　部分识别 {state.partial}　失败 {state.failed}"
                            f"　疑似重复 {state.suspected}　确认重复 {state.confirmed}　待核查 {state.review}")
        if self.worker is not None and not self.worker.stop.is_set() and state.current_name:
            self.message.setText(f"正在处理 {state.current_name}")

    def request_stop(self) -> None:
        if self.worker is not None:
            self.worker.stop.set()
            self.message.setText("正在停止，已完成的结果会保留。")
            self.update_actions()

    def finish(self) -> None:
        worker = self.worker
        self.worker = None
        message = worker.error
        if worker.result is not None:
            self.show_progress(worker.result)
            remaining = worker.result.processed_files < worker.result.total_files
            message = "任务已停止，可重新导入未处理文件。" if remaining else "任务已结束，可在下方查看全部结果。"
            if worker.result.errors:
                message += "\n" + "\n".join(worker.result.errors[:3])
                if len(worker.result.errors) > 3:
                    message += f"\n其余 {len(worker.result.errors) - 3} 项请查看本机数据库状态后重试。"
        else:
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
        worker.deleteLater()
        try:
            self.reload_entries()
        except AppError as error:
            message += f"\n{error}"
            self.update_actions()
        if any(self.repository.comparison_unresolved(row) for row in self.rows.values()):
            message += "\n重新识别结果与人工版本有差异，请在人工核对中查看对照。"
        self.message.setText(message)

    def reject(self) -> None:
        if self.worker is not None:
            self.request_stop()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if self.worker is not None:
            self.request_stop()
            event.ignore()
        else:
            super().closeEvent(event)

    def _confirm(self, title: str, text: str, action: str) -> bool:
        dialog = QMessageBox(QMessageBox.Icon.Question, title, text,
                             QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        dialog.button(QMessageBox.StandardButton.Yes).setText(action)
        dialog.button(QMessageBox.StandardButton.No).setText("返回")
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        result = dialog.exec()
        dialog.deleteLater()
        return result == QMessageBox.StandardButton.Yes

    def remove_selected(self) -> None:
        self.remove_rows(self.selected_rows())

    def remove_rows(self, rows) -> None:
        if not rows or self.worker is not None:
            return
        imports = {row["import_id"] for row in rows}
        affected = {record_id: row for record_id, row in self.rows.items() if row["import_id"] in imports}
        invoice_count = sum(row["id"] is not None for row in affected.values())
        other_rows = len(affected) - len(rows)
        hidden = len(affected.keys() - self.visible_invoices)
        message = f"将从当前草稿移除 {len(imports)} 个导入记录，涉及 {invoice_count} 张发票。"
        if other_rows:
            message += f"\n同一原件还有 {other_rows} 项会一起移除。"
        if hidden:
            message += f"其中 {hidden} 项在当前筛选下不可见。"
        message += "\n移除后释放对应票据占用，原始文件和导入历史仍可查。"
        if not self._confirm("移除原件记录", message, "确认移除"):
            return
        try:
            self.repository.remove_imports(self.draft.id, sorted(imports))
            self.reload_entries()
            self.message.setText(f"已移除 {len(imports)} 个导入记录，涉及 {invoice_count} 张发票。")
        except AppError as error:
            self.message.setText(str(error))

    def cancel_current_draft(self) -> None:
        if not self._confirm("取消报销草稿", "取消此草稿并释放该草稿占用的发票。批次、导入及操作历史会保留。", "确认取消草稿"):
            return
        try:
            self.repository.cancel_draft(self.draft.id)
        except AppError as error:
            self.message.setText(str(error))
            return
        self.accept()

    def show_materials(self) -> None:
        service = FormalMaterials(self.repository)
        dialog = MaterialDialog(self, self.draft, service)
        try:
            while True:
                dialog.jump_issue = None
                dialog.exec()
                issue, result = dialog.jump_issue, dialog.result
                if not issue or not issue.import_id:
                    break
                row = self.rows.get(issue.record_id or -issue.import_id)
                if row is None:
                    break
                self.show_details(row, problem=issue.message)
                dialog.inspect()
        finally:
            dialog.deleteLater()
        if result:
            self.generated = True
            self.reject()

    def show_batch_amounts(self) -> None:
        try:
            dialog = BatchAmountDialog(self, self.draft.title, self.repository.amount_summary(self.draft.id))
            dialog.exec()
            dialog.deleteLater()
        except AppError as error:
            self.message.setText(str(error))

    def show_invoice_amount(self) -> None:
        row = self.selected()
        if row:
            try:
                dialog = InvoiceAmountDialog(self, InvoiceAmountRepository(self.repository.database),
                                             self.draft.id, self.issues.key_for(row))
                dialog.exec()
                dialog.deleteLater()
            except AppError as error:
                self.message.setText(str(error))

    def show_issue(self, row=None) -> None:
        row = row or self.selected()
        if not row:
            return
        key = self.issues.key_for(row)
        try:
            dialog = IdentityIssueDialog(self, self.draft.id, key, row, self.issues, self.storage)
            dialog.exec()
            follow_up, matched = dialog.follow_up, dialog.match_id
            dialog.deleteLater()
            if follow_up == "review":
                self.show_details(row)
            elif follow_up == "recheck":
                if key.record_id is not None:
                    self.issues.resolve_identity(self.draft.id, key, "recheck", "按受管理原件重新识别以核对身份。", matched)
                self.start([row["import_id"]], retry=True)
            else:
                self.reload_entries()
        except AppError as error:
            self.message.setText(str(error))

    def show_details(self, row=None, *, problem="") -> None:
        row = row or self.selected()
        if not row:
            return
        if InvoiceReviewRepository._editable(row):
            review_repository = InvoiceReviewRepository(self.repository.database)
            try:
                dialog = InvoiceReviewDialog(self, self.draft.id, review_repository, self.storage,
                                              review_repository.key_for(row))
                if problem:
                    dialog.focus_problem(problem)
                dialog.exec()
                current = dialog.current.key
                dialog.deleteLater()
                self.reload_entries()
                self.table.select_record(current.record_id or -current.import_id)
            except AppError as error:
                self.message.setText(str(error))
            return
        try:
            items = self.repository.items(row["id"]) if row["id"] is not None else []
        except AppError as error:
            self.message.setText(str(error))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("发票详情")
        dialog.resize(720, 500)
        layout = QVBoxLayout(dialog)
        info = QPlainTextEdit()
        info.setReadOnly(True)
        fields = (
            ("原始文件", "input_name"), ("所属批次", "batch_title"), ("发票号码", "invoice_number"),
            ("发票代码", "invoice_code"), ("数电发票号", "digital_number"), ("开票日期", "issued_date"),
            ("销售方", "seller_name"), ("销售方税号", "seller_tax_id"),
            ("购买方", "buyer_name"), ("购买方税号", "buyer_tax_id"),
            ("未税金额", "amount_excl"), ("税额", "tax_amount"), ("价税合计", "total_amount"),
        )
        lines = [f"{text}　{row[key]}" for text, key in fields if row[key] not in (None, "")]
        lines.extend((f"业务状态　{BUSINESS_LABELS[row['business_state']]}",
                      f"购方核验　{BUYER_LABELS[row['buyer_state']]}",
                      f"金额校验　{AMOUNT_LABELS[row['amount_state']]}"))
        lines.extend(row["reasons"])
        if row["id"] is not None:
            evidence = json.loads(row["evidence_json"])
            tax_raw = evidence.get("raw_fields", {}).get("buyer_tax_id")
            if tax_raw and not row["buyer_tax_id"]:
                lines.append(f"购方税号原词（待核验）　{tax_raw}")
            for key, field_name in (("printed_excl", "未税金额"), ("printed_tax", "税额")):
                if not evidence.get(key):
                    lines.append(f"未独立取得票面{field_name}小计。")
        if row["page_start"]:
            lines.append(f"原件页码　{row['page_start']}–{row['page_end']} / {row['page_count']}")
        elif row["page_count"]:
            lines.append(f"原件页数　{row['page_count']}")
        detail = row["detail"] or row["attempt_detail"]
        if detail:
            lines.append(detail)
        info.setPlainText("\n".join(lines))
        layout.addWidget(info, 1)
        if items:
            table = RecordTable(["商品名称", "规格型号", "单位", "数量", "单价", "未税金额", "税率", "税额", "页"])
            fields = ("product_name", "specification", "unit", "quantity", "unit_price",
                      "amount_excl", "tax_rate", "tax_amount", "source_page")
            records = []
            for item in items:
                raw = json.loads(item["raw_fields_json"])
                values = []
                for key in fields:
                    value = item[key]
                    original = raw.get(key)
                    values.append(str(value) if value not in (None, "") else
                                  f"{original}（未解析）" if original else "—")
                records.append((item["line_number"], tuple(values)))
            table.load(records)
            table.setAccessibleName("商品明细")
            layout.addWidget(table, 1)
        close = button("关闭")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
        dialog.exec()
        dialog.deleteLater()
