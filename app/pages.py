from datetime import datetime

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFormLayout, QFrame, QHBoxLayout, QLineEdit, QTabWidget, QVBoxLayout, QWidget

from app import __version__
from app.material_dialogs import PublishedMaterialsPage
from app.widgets import RecordTable, button, label
from config.invoice_fields import DEFAULT_PRODUCT_CATEGORY
from core.models import AppError, Draft, Profile


def draft_table() -> RecordTable:
    return RecordTable(["批次名称", "报销人", "付款方式", "默认费用项目", "更新时间"])


def load_drafts(table: RecordTable, drafts: list[Draft]) -> None:
    records = []
    for draft in drafts:
        updated = datetime.fromisoformat(draft.updated_at).astimezone().strftime("%Y-%m-%d %H:%M")
        records.append((draft.id, (
            draft.title,
            draft.profile_name if draft.profile_active else f"{draft.profile_name}（已停用）",
            draft.payment_method.label,
            draft.default_expense_label or "—",
            updated,
        )))
    table.load(records)


class DraftsPage(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        summary = QHBoxLayout()
        self.current_profile = label("未选择")
        self.draft_count = label("0")
        summary.addWidget(label("当前报销人", role="muted"))
        summary.addWidget(self.current_profile)
        summary.addSpacing(16)
        summary.addWidget(label("草稿数", role="muted"))
        summary.addWidget(self.draft_count)
        summary.addStretch()
        layout.addLayout(summary)

        self.tabs = QTabWidget()
        self.draft_tab = QWidget()
        drafts = QVBoxLayout(self.draft_tab)
        drafts.setContentsMargins(0, 4, 0, 0)
        tools = QHBoxLayout()
        tools.addStretch()
        self.open_button = button("编辑草稿")
        self.invoice_button = button("管理发票")
        tools.addWidget(self.open_button)
        tools.addWidget(self.invoice_button)
        drafts.addLayout(tools)
        self.empty_hint = label("暂无报销草稿。", role="muted")
        drafts.addWidget(self.empty_hint)
        self.table = draft_table()
        self.table.setAccessibleName("报销草稿列表")
        drafts.addWidget(self.table, 1)

        self.history = PublishedMaterialsPage(self)
        self.tabs.addTab(self.draft_tab, "草稿")
        self.tabs.addTab(self.history, "已生成")
        layout.addWidget(self.tabs, 1)

    def populate(self, drafts: list[Draft], profile: Profile | None) -> None:
        self.current_profile.setText(profile.name if profile else "未选择")
        self.draft_count.setText(str(len(drafts)))
        load_drafts(self.table, drafts)
        self.empty_hint.setVisible(not drafts)
        self.open_button.setEnabled(self.table.selected_id() is not None)
        self.invoice_button.setEnabled(self.table.selected_id() is not None)


class ProfilesPage(QWidget):
    def __init__(self):
        super().__init__()
        self.profiles: dict[int, Profile] = {}
        self.current_id: int | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        tools = QHBoxLayout()
        self.current = label(role="sectionTitle")
        tools.addWidget(self.current)
        tools.addStretch()
        self.use_button = button("设为当前档案")
        self.edit_button = button("编辑档案")
        self.toggle_button = button("停用档案")
        for action in (self.use_button, self.edit_button, self.toggle_button):
            tools.addWidget(action)
        layout.addLayout(tools)
        self.empty_hint = label("暂无个人档案。请先新增至少一条档案。", role="muted")
        layout.addWidget(self.empty_hint)
        self.table = RecordTable(
            ["姓名", "工（学）号", "所属单位", "默认银行卡", "状态"], stretch_columns=(0, 2)
        )
        self.table.setAccessibleName("个人档案列表")
        layout.addWidget(self.table, 1)
        self.table.itemSelectionChanged.connect(self.update_actions)

    def populate(self, profiles: list[Profile], current_id: int | None) -> None:
        self.profiles = {profile.id: profile for profile in profiles}
        self.current_id = current_id
        current = self.profiles.get(current_id)
        self.current.setText(f"当前档案  {current.name}" if current else "当前档案未选择")
        records = []
        for profile in profiles:
            card_text = f"{profile.bank_name}  {profile.masked_card_number}" if profile.bank_name else "—"
            state = "已停用" if not profile.active else "当前" if profile.id == current_id else "可用"
            records.append((profile.id, (
                profile.name, profile.employee_student_id or "—", profile.organization or "—",
                card_text, state,
            )))
        self.table.load(records)
        self.empty_hint.setVisible(not profiles)
        self.update_actions()

    def selected_profile(self) -> Profile | None:
        return self.profiles.get(self.table.selected_id())

    def update_actions(self) -> None:
        profile = self.selected_profile()
        self.use_button.setEnabled(bool(profile and profile.active and profile.id != self.current_id))
        self.edit_button.setEnabled(profile is not None)
        self.toggle_button.setEnabled(profile is not None)
        self.toggle_button.setText("启用档案" if profile and not profile.active else "停用档案")


class SettingsPage(QWidget):
    def __init__(self, data_directory, buyer_repository, *, on_open_failure):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        panel = QFrame()
        panel.setObjectName("metricCard")
        info = QVBoxLayout(panel)
        info.setContentsMargins(16, 16, 16, 16)
        info.setSpacing(12)
        info.addWidget(label("本机数据", role="sectionTitle"))
        path = label(str(data_directory), role="muted", wrap=True)
        path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info.addWidget(path)
        open_folder = button("打开数据目录")
        open_folder.clicked.connect(
            lambda: self._open(data_directory, on_open_failure)
        )
        info.addWidget(open_folder, 0, Qt.AlignmentFlag.AlignLeft)
        self.material_templates_button = button("统一材料模板")
        info.addWidget(self.material_templates_button, 0, Qt.AlignmentFlag.AlignLeft)
        info.addWidget(label("此软件供可信任人员在同一台电脑上共用。能访问数据目录的人可读取本机档案和草稿。", wrap=True))
        layout.addWidget(panel)
        self.buyer_repository = buyer_repository
        self.original_invoice_settings = None
        buyer_panel = QFrame()
        buyer_panel.setObjectName("metricCard")
        buyer_form = QVBoxLayout(buyer_panel)
        buyer_form.setContentsMargins(16, 14, 16, 14)
        buyer_form.addWidget(label("购方与自购设置", role="sectionTitle"))
        fields = QFormLayout()
        fields.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.buyer_name = QLineEdit()
        self.buyer_tax_id = QLineEdit()
        self.excel_category = label(DEFAULT_PRODUCT_CATEGORY)
        fields.addRow("标准购方名称", self.buyer_name)
        fields.addRow("标准购方税号（选填）", self.buyer_tax_id)
        fields.addRow("自购默认产品分类", self.excel_category)
        buyer_form.addLayout(fields)
        self.buyer_note = label(role="muted", wrap=True)
        buyer_form.addWidget(self.buyer_note)
        self.save_buyer_button = button("保存发票设置", primary=True)
        self.save_buyer_button.clicked.connect(self.save_invoice_settings)
        buyer_form.addWidget(self.save_buyer_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(buyer_panel)
        layout.addWidget(label(f"版本 {__version__}", role="muted"))
        layout.addStretch()

    def load_invoice_settings(self) -> None:
        try:
            self._show_invoice_settings(self.buyer_repository.current())
        except AppError as error:
            self.buyer_note.setText(str(error))

    def _show_invoice_settings(self, settings) -> None:
        self.original_invoice_settings = settings
        self.buyer_name.setText(settings.buyer.name)
        self.buyer_tax_id.setText(settings.buyer.tax_id)
        self.buyer_note.setText("已配置购方名称。税号选填，双方都有税号时核对是否一致。"
                                if settings.buyer.configured else
                                "购方配置待完善。可以导入与识别，正式报销需要标准购方名称。")

    def save_invoice_settings(self) -> None:
        if self.original_invoice_settings is None:
            self.load_invoice_settings()
            return
        try:
            settings = self.buyer_repository.save(self.buyer_name.text(), self.buyer_tax_id.text(),
                                                  self.original_invoice_settings.excel_category,
                                                  original=self.original_invoice_settings)
            self._show_invoice_settings(settings)
            self.buyer_note.setText("已保存。 " + self.buyer_note.text())
        except AppError as error:
            self.buyer_note.setText(str(error))

    @staticmethod
    def _open(directory, on_failure) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
            on_failure()
