"""Identity comparison for the selected record in the draft invoice list."""
from threading import Event

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QInputDialog, QPlainTextEdit, QVBoxLayout

from app.invoice_preview import InvoicePreview
from app.widgets import audit_time, button, label
from core.models import AppError
from database.invoice_issue_repository import COMPARE_FIELDS, missing_identity, state_for
from services.invoice_preview import InvoicePreviewFile


ISSUE_LABELS = {"confirmed": "确认重复", "suspected": "疑似重复", "unknown": "身份待确认",
                "normal": "身份正常"}
DECISIONS = {"duplicate": "确认重复", "distinct": "确认非重复",
             "defer": "暂缓处理", "recheck": "重新识别"}


class IdentityIssueDialog(QDialog):
    def __init__(self, parent, batch_id, key, row, repository, storage):
        super().__init__(parent)
        self.repository, self.storage = repository, storage
        self.batch_id, self.key = batch_id, key
        self.follow_up = None
        self.setWindowTitle("发票身份核查")
        available = self.screen().availableGeometry()
        self.resize(min(950, available.width() - 40), min(630, available.height() - 48))
        current, other, explanation = repository.identity_case(batch_id, key)
        self.match_id = other["id"] if other else None
        state = state_for(row)

        layout = QVBoxLayout(self)
        layout.addWidget(label(ISSUE_LABELS.get(state, "身份记录"), role="dialogTitle"))
        if explanation:
            layout.addWidget(label(explanation, wrap=True))
        missing = missing_identity(current)
        if missing and state in {"unknown", "suspected"}:
            layout.addWidget(label("待核对字段　" + "、".join(missing), wrap=True))
        if state == "confirmed":
            layout.addWidget(label("该发票禁止使用。可查看匹配来源和原件。", wrap=True))
        comparison = QHBoxLayout()
        self.fields = []
        self.preview_buttons = []
        for title, source in (("当前发票", current), ("匹配发票", other)):
            column = QVBoxLayout()
            column.addWidget(label(title, role="sectionTitle"))
            display = QPlainTextEdit()
            display.setReadOnly(True)
            display.setAccessibleName(title)
            lines = []
            if source:
                for key_name, caption in COMPARE_FIELDS.items():
                    differs = other and key_name in tuple(COMPARE_FIELDS)[:8] and current[key_name] != other[key_name]
                    value = source[key_name] if source[key_name] not in (None, "") else "—"
                    lines.append(f"{caption}　{value}" + ("  ［有差异］" if differs else ""))
            display.setPlainText("\n".join(lines) or "当前没有可对照的来源记录。")
            column.addWidget(display)
            preview = button("预览原件")
            preview.setEnabled(bool(source and source["storage_name"]))
            preview.clicked.connect(lambda checked=False, data=source: self.open_original(data))
            column.addWidget(preview, alignment=Qt.AlignmentFlag.AlignLeft)
            self.fields.append(display)
            self.preview_buttons.append(preview)
            comparison.addLayout(column, 1)
        layout.addLayout(comparison, 1)
        history = repository.identity_history(batch_id, key)
        if history:
            history_area = QPlainTextEdit()
            history_area.setReadOnly(True)
            history_area.setMaximumHeight(90)
            history_area.setPlainText("\n".join(
                f"{audit_time(item['occurred_at'])}　{DECISIONS[item['action']]}　{item['reason']}" for item in history))
            layout.addWidget(label("处理记录", role="sectionTitle"))
            layout.addWidget(history_area)
        self.feedback = label(role="muted", wrap=True)
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        editable = row["import_state"] == "active" and state != "confirmed" and row["attempt_status"] != "pending"
        controls = (("review", "人工核对", editable), ("recheck", "重新识别", editable),
                    ("duplicate", DECISIONS["duplicate"], editable and state == "suspected" and other is not None),
                    ("distinct", DECISIONS["distinct"], editable and other is not None),
                    ("defer", DECISIONS["defer"], editable and bool(row["id"]) and state in {"suspected", "unknown"}))
        self.actions = {}
        for action, title, enabled in controls:
            if enabled:
                control = button(title)
                if action == "distinct" and not other["distinct_eligible"]:
                    control.setEnabled(False)
                    control.setToolTip("请先核对双方原件，取得完整且不同的可靠票据标识。")
                control.clicked.connect(lambda checked=False, operation=action: self.decide(operation))
                self.actions[action] = control
                actions.addWidget(control)
        actions.addStretch()
        close = button("关闭")
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        layout.addLayout(actions)

    def open_original(self, evidence):
        try:
            path = self.storage.path(evidence["storage_name"])
            self.storage.verify(path, evidence["sha256"], Event())
            source = InvoicePreviewFile(path)
        except AppError as error:
            self.feedback.setText(str(error))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(evidence["input_name"])
        available = self.screen().availableGeometry()
        dialog.resize(min(850, available.width() - 45), min(620, available.height() - 50))
        layout = QVBoxLayout(dialog)
        preview = InvoicePreview()
        layout.addWidget(preview)
        preview.show_document(source, evidence["page_start"] or 1)
        dialog.exec()
        dialog.deleteLater()

    def decide(self, action):
        if action in {"review", "recheck"}:
            self.follow_up = action
            self.accept()
            return
        why, ok = QInputDialog.getMultiLineText(self, DECISIONS[action], "处理理由及判断依据")
        if not ok:
            return
        try:
            self.repository.resolve_identity(self.batch_id, self.key, action, why, self.match_id)
        except AppError as error:
            self.feedback.setText(str(error))
            return
        self.accept()
