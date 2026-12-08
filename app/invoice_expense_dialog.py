"""Set or review an invoice expense category."""
from collections import Counter

from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLineEdit, QPlainTextEdit, QVBoxLayout

from app.widgets import audit_time, button, label
from core.models import AppError
from database.invoice_expenses import category_state
from database.invoice_review_repository import InvoiceReviewRepository
from database.repository import Repository


def category_caption(name, source):
    if not name:
        return "未分类"
    return name + ("（继承）" if source == "default" else "（手动）")


class InvoiceExpenseDialog(QDialog):
    def __init__(self, parent, repository, batch_id, rows):
        super().__init__(parent)
        self.setWindowTitle("设置发票费用项目")
        self.resize(550, 420)
        self.repository = repository
        self.batch_id = batch_id
        self.decisions = {InvoiceReviewRepository.key_for(row): category_state(row) for row in rows}
        self.groups = Counter(category_caption(row["expense_label"], row["expense_source"]) for row in rows)
        categories = Repository(repository.database).list_expense_categories()
        names = {category.code: category.label for category in categories}
        self.expected_default = rows[0]["batch_default_expense"]
        default = names.get(self.expected_default, "未分类")
        self.default = f"{default}（随批次默认）"
        layout = QVBoxLayout(self)
        layout.addWidget(label(f"设置 {len(rows)} 张发票的费用项目", role="dialogTitle", wrap=True))
        if len(rows) == 1:
            layout.addWidget(label(f"{rows[0]['input_name']}　{rows[0]['invoice_number'] or '票号待核验'}",
                                   role="muted", wrap=True))
        self.category = QComboBox()
        self.category.setAccessibleName("新的费用项目")
        self.category.addItem("请选择费用项目")
        self.category.addItem("使用批次默认", None)
        for category in categories:
            self.category.addItem(category.label, category.code)
        layout.addWidget(self.category)
        self.changes = QPlainTextEdit()
        self.changes.setReadOnly(True)
        self.changes.setAccessibleName("修改前后的费用项目")
        layout.addWidget(self.changes, 1)
        self.reason = QLineEdit("批量设置费用项目" if len(rows) > 1 else "设置单张发票费用项目")
        self.reason.setAccessibleName("操作原因")
        layout.addWidget(label("操作原因"))
        layout.addWidget(self.reason)
        if len(rows) == 1:
            history = repository.history(batch_id, next(iter(self.decisions)))
            detail = QPlainTextEdit()
            detail.setReadOnly(True)
            detail.setMaximumHeight(98)
            detail.setPlainText("\n".join(
                f"{audit_time(item['occurred_at'])}　{category_caption(item['previous_label'], item['previous_source'])}"
                f" → {category_caption(item['next_label'], item['next_source'])}　{item['reason']}"
                for item in history) or "暂无分类修改记录。")
            layout.addWidget(label("分类历史", role="sectionTitle"))
            layout.addWidget(detail)
        self.feedback = label(role="muted", wrap=True)
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        actions.addStretch()
        close = button("取消")
        close.clicked.connect(self.reject)
        self.save = button("确认修改", primary=True)
        self.save.clicked.connect(self.save_categories)
        actions.addWidget(close)
        actions.addWidget(self.save)
        layout.addLayout(actions)
        self.category.currentIndexChanged.connect(self.describe_changes)
        self.describe_changes()

    def describe_changes(self):
        index = self.category.currentIndex()
        target = "待选择" if index == 0 else self.default if index == 1 else self.category.currentText() + "（手动）"
        self.changes.setPlainText("\n".join(f"{count} 张　{label} → {target}" for label, count in self.groups.items()))
        self.save.setEnabled(index > 0)

    def save_categories(self):
        if self.category.currentIndex() == 0:
            return
        try:
            self.repository.set_categories(self.batch_id, self.decisions, self.category.currentData(),
                                           reason=self.reason.text(), expected_default=self.expected_default)
        except AppError as error:
            self.feedback.setText(str(error))
            return
        self.accept()
