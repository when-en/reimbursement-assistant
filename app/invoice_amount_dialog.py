"""Invoice reconciliation evidence and batch amount summary."""
from PySide6.QtWidgets import QDialog, QHBoxLayout, QInputDialog, QVBoxLayout

from app.widgets import RecordTable, audit_time, button, label
from core.batch_amounts import money_label
from core.models import AppError


AMOUNT_STATUS = {"verified_split": "票面三项金额核对通过", "verified_total": "价税合计已对账，票面分项待补证",
                 "incomplete": "证据不全，无法完成对账", "conflict": "存在金额差异或精度异常"}


class InvoiceAmountDialog(QDialog):
    def __init__(self, parent, repository, batch_id, key):
        super().__init__(parent)
        self.repository, self.batch_id, self.key = repository, batch_id, key
        self.setWindowTitle("发票金额核对")
        self.resize(740, 480)
        layout = QVBoxLayout(self)
        self.heading = label(role="dialogTitle", wrap=True)
        layout.addWidget(self.heading)
        self.table = RecordTable(["金额项目", "票面", "商品明细合计", "差额（票面减明细）"])
        self.table.setAccessibleName("逐票金额与差额")
        self.table.setMinimumHeight(138)
        layout.addWidget(self.table, 1)
        self.issues = label(role="muted", wrap=True)
        layout.addWidget(self.issues)
        self.notes = RecordTable(["记录时间", "核对说明"], stretch_columns=(1,))
        self.notes.setMinimumHeight(92)
        self.notes.setAccessibleName("金额核对说明历史")
        layout.addWidget(self.notes, 1)
        self.feedback = label(role="muted", wrap=True)
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        self.note_button = button("记录核对说明")
        self.note_button.setEnabled(key.record_id is not None)
        self.note_button.clicked.connect(self.add_note)
        actions.addWidget(self.note_button)
        actions.addStretch()
        close = button("关闭")
        close.clicked.connect(self.accept)
        actions.addWidget(close)
        layout.addLayout(actions)
        self.refresh()

    def refresh(self):
        evidence, notes = self.repository.evidence(self.batch_id, self.key)
        self.heading.setText(AMOUNT_STATUS[evidence.state])
        lines = zip(("未税金额", "税额", "价税合计"), evidence.printed, evidence.lines, evidence.differences)
        self.table.load([(index, (name, *(money_label(value) for value in values)))
                         for index, (name, *values) in enumerate(lines, 1)])
        issues = (*evidence.reasons, *evidence.line_issues)
        if len(issues) > 4:
            self.issues.setToolTip("\n".join(issues))
            issues = (*issues[:4], f"另有 {len(issues) - 4} 项，悬停查看。")
        for index, values in enumerate(zip(evidence.printed, evidence.lines, evidence.differences)):
            for column, value in enumerate(values, 1):
                if value is not None and value.is_finite() and f"{value:.2f}" != format(value, "f"):
                    self.table.item(index, column).setToolTip(f"原值 {value:f}")
        self.issues.setText("\n".join(issues))
        self.notes.load([(note["id"], (audit_time(note["occurred_at"]), note["reason"])) for note in notes])

    def add_note(self):
        text, confirmed = QInputDialog.getMultiLineText(self, "记录金额核对说明", "说明与依据（不改变校验结果）")
        if not confirmed:
            return
        try:
            self.repository.record_amount_note(self.batch_id, self.key, text)
            self.refresh()
        except AppError as error:
            self.feedback.setText(str(error))


class BatchAmountDialog(QDialog):
    def __init__(self, parent, title, summary):
        super().__init__(parent)
        self.setWindowTitle("批次金额汇总")
        available = self.screen().availableGeometry()
        self.resize(min(830, available.width() - 30), min(640, available.height() - 50))
        layout = QVBoxLayout(self)
        layout.addWidget(label(title, role="dialogTitle", wrap=True))
        groups = summary.groups
        layout.addWidget(label(
            f"发票记录 {summary.count} 张　有效 {summary.valid.count} 张　"
            f"待核查 {groups['pending'].count} 张　有效已分类 {summary.classified.count} 张　"
            f"有效未分类 {groups['unclassified'].count} 张", wrap=True))
        self.categories = RecordTable(["有效发票的费用项目", "发票数量", "价税合计（元）"])
        self.categories.load([(i, (name, str(count.count), count.display_amount))
                              for i, (_, name, count) in enumerate(summary.categories, 1)])
        self.categories.setMinimumHeight(95)
        layout.addWidget(self.categories, 1)
        self.statuses = RecordTable(["金额口径", "发票数量", "已取得的票面金额（元）", "金额缺失"])
        labels = (("有效总额", summary.valid), ("有效已分类", summary.classified),
                  ("有效未分类", groups["unclassified"]), ("待核查或待补录", groups["pending"]),
                  ("确认重复或禁止使用", groups["prohibited"]), ("已取消或移除", groups["released"]))
        self.statuses.load([(i, (name, str(count.count), count.display_amount, str(count.missing)))
                            for i, (name, count) in enumerate(labels, 1)])
        self.statuses.setMinimumHeight(135)
        layout.addWidget(self.statuses, 2)
        balance = "有效总额与有效分类金额核对一致。" if summary.balanced else "有效总额与分类金额存在差异。"
        balance += f" 金额不明 {summary.missing} 张。"
        if summary.ignored_inputs:
            balance += f" 另有 {summary.ignored_inputs} 项导入失败。"
        if groups["unclassified"].count or groups["pending"].count or groups["prohibited"].count:
            balance += " 请先处理未分类或阻断项。"
        if not summary.valid.count:
            balance = "本批次暂无有效发票。 " + balance
        self.balance = label(balance, role="muted", wrap=True)
        layout.addWidget(self.balance)
        close = button("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close)
