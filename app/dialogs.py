from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from app.widgets import label
from core.models import AppError, Draft, DraftForm, PaymentMethod, Profile, ProfileForm
from database.repository import Repository


class EditDialog(QDialog):
    def __init__(self, parent: QWidget, title: str, save_label: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(450)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)
        layout.addWidget(label(title, role="dialogTitle"))
        self.form = QFormLayout()
        self.form.setHorizontalSpacing(18)
        self.form.setVerticalSpacing(10)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.addLayout(self.form)
        self.error = label(role="formError", wrap=True)
        self.error.hide()
        layout.addWidget(self.error)
        actions = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save = actions.button(QDialogButtonBox.StandardButton.Save)
        save.setText(save_label)
        save.setProperty("primary", True)
        actions.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        actions.accepted.connect(self.save)
        actions.rejected.connect(self.reject)
        layout.addWidget(actions)

    def save(self) -> None:
        raise NotImplementedError

    def show_error(self, error: AppError) -> None:
        self.error.setText(str(error))
        self.error.show()


class ProfileDialog(EditDialog):
    def __init__(self, parent: QWidget, repo: Repository, profile: Profile | None = None):
        super().__init__(parent, "编辑个人档案" if profile else "新增个人档案", "保存档案")
        self.repo = repo
        self.profile = profile

        self.name = QLineEdit(profile.name if profile else "")
        self.identifier = QLineEdit(profile.employee_student_id if profile else "")
        self.organization = QLineEdit(profile.organization if profile else "")
        self.department = QLineEdit(profile.department if profile else "")
        self.phone = QLineEdit(profile.phone if profile else "")
        self.bank_name = QLineEdit(profile.bank_name if profile else "")
        self.card_entry = QLineEdit()
        self.card_entry.setEchoMode(QLineEdit.EchoMode.Password)
        self.card_entry.setInputMethodHints(
            Qt.InputMethodHint.ImhSensitiveData | Qt.InputMethodHint.ImhNoPredictiveText
        )
        self.remove_card = QCheckBox("移除默认银行卡")
        self.remove_card.toggled.connect(self.toggle_card_inputs)

        self.form.addRow("姓名（必填）", self.name)
        self.form.addRow("工（学）号", self.identifier)
        self.form.addRow("所属单位", self.organization)
        self.form.addRow("所属部门", self.department)
        self.form.addRow("联系电话", self.phone)
        self.form.addRow("开户银行", self.bank_name)
        if profile and profile.masked_card_number:
            self.form.addRow("当前默认卡号", label(profile.masked_card_number))
            self.card_entry.setPlaceholderText("留空保留当前卡号")
        else:
            self.card_entry.setPlaceholderText("设为默认卡时填写")
        self.form.addRow("银行卡号", self.card_entry)
        if profile and profile.masked_card_number:
            self.form.addRow("", self.remove_card)
        self.name.setFocus()

    def toggle_card_inputs(self, remove: bool) -> None:
        self.bank_name.setDisabled(remove)
        self.card_entry.setDisabled(remove)

    def save(self) -> None:
        try:
            self.saved_id = self.repo.save_profile(ProfileForm(
                name=self.name.text(),
                employee_student_id=self.identifier.text(),
                organization=self.organization.text(),
                department=self.department.text(),
                phone=self.phone.text(),
                bank_name=self.bank_name.text(),
                new_card_number=self.card_entry.text(),
                remove_card=self.remove_card.isChecked(),
            ), self.profile)
        except AppError as error:
            self.show_error(error)
            return
        self.card_entry.clear()
        self.accept()


class DraftDialog(EditDialog):
    def __init__(
        self,
        parent: QWidget,
        repo: Repository,
        profiles: list[Profile],
        current_profile_id: int | None,
        draft: Draft | None = None,
    ):
        super().__init__(parent, "编辑报销草稿" if draft else "新建报销草稿", "保存草稿")
        self.repo = repo
        self.draft = draft

        self.title = QLineEdit(draft.title if draft else "")
        self.person = QComboBox()
        self.person.addItem("请选择报销人", None)
        for profile in profiles:
            if profile.active or (draft and profile.id == draft.profile_id):
                details = profile.employee_student_id or profile.organization
                suffix = f" · {details}" if details else f" · 档案 {profile.id}"
                state = "" if profile.active else "（已停用）"
                self.person.addItem(f"{profile.name}{suffix}{state}", profile.id)
        picked_profile = draft.profile_id if draft else current_profile_id
        self.person.setCurrentIndex(max(0, self.person.findData(picked_profile)))

        self.payment = QComboBox()
        self.payment.addItem("请选择付款方式", None)
        for method in PaymentMethod:
            self.payment.addItem(method.label, method.value)
        if draft:
            self.payment.setCurrentIndex(self.payment.findData(draft.payment_method.value))

        self.expense = QComboBox()
        self.expense.addItem("无默认费用项目", None)
        for category in repo.list_expense_categories():
            self.expense.addItem(category.label, category.code)
        if draft and draft.default_expense_code:
            self.expense.setCurrentIndex(self.expense.findData(draft.default_expense_code))

        self.form.addRow("批次名称（必填）", self.title)
        self.form.addRow("报销人（必选）", self.person)
        self.form.addRow("付款方式（必选）", self.payment)
        self.form.addRow("默认费用项目", self.expense)
        self.title.setFocus()

    def save(self) -> None:
        method = self.payment.currentData()
        try:
            self.saved_id = self.repo.save_draft(DraftForm(
                title=self.title.text(),
                profile_id=self.person.currentData(),
                payment_method=PaymentMethod(method) if method else None,
                default_expense_code=self.expense.currentData(),
            ), self.draft)
        except AppError as error:
            self.show_error(error)
            return
        self.accept()
