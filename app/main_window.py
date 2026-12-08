from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.dialogs import DraftDialog, ProfileDialog
from app.pages import DraftsPage, ProfilesPage, SettingsPage
from app.style import STYLE
from app.widgets import button, label
from core.models import AppError
from database.buyer_settings import BuyerSettingsRepository
from database.invoice_repository import InvoiceRepository
from database.repository import Repository


class MainWindow(QMainWindow):
    def __init__(self, repo: Repository):
        super().__init__()
        self.repo = repo
        self.setWindowTitle("报销助手")
        self.setMinimumSize(840, 540)
        available = self.screen().availableGeometry()
        self.resize(min(1080, available.width() - 24), min(680, available.height() - 48))
        self.setStyleSheet(STYLE)

        root = QWidget()
        self.setCentralWidget(root)
        frame = QHBoxLayout(root)
        frame.setContentsMargins(0, 0, 0, 0)
        frame.setSpacing(0)
        rail = QFrame()
        rail.setObjectName("navigation")
        rail.setFixedWidth(174)
        menu = QVBoxLayout(rail)
        menu.setContentsMargins(14, 20, 14, 16)
        menu.setSpacing(6)
        menu.addWidget(label("报销助手", role="brand"))
        menu.addSpacing(14)
        frame.addWidget(rail)

        workspace = QWidget()
        workspace.setObjectName("workspace")
        workspace_layout = QVBoxLayout(workspace)
        workspace_layout.setContentsMargins(24, 22, 24, 16)
        workspace_layout.setSpacing(16)
        frame.addWidget(workspace, 1)
        header = QHBoxLayout()
        self.page_title = label(role="pageTitle")
        header.addWidget(self.page_title)
        header.addStretch()
        self.primary_action = button("", primary=True)
        self.primary_action.clicked.connect(self.run_primary_action)
        header.addWidget(self.primary_action)
        workspace_layout.addLayout(header)
        self.stack = QStackedWidget()
        workspace_layout.addWidget(self.stack, 1)

        self.drafts = DraftsPage()
        self.profiles = ProfilesPage()
        self.settings = SettingsPage(
            repo.database.path.parent, BuyerSettingsRepository(repo.database),
            on_open_failure=lambda: self.show_warning("无法打开数据目录。"),
        )
        self.pages = {
            "报销管理": self.drafts,
            "个人档案": self.profiles,
            "系统设置": self.settings,
        }
        group = QButtonGroup(self)
        self.menu_buttons = {}
        for name, page in self.pages.items():
            navigation = button(name)
            navigation.setObjectName("navButton")
            navigation.setCheckable(True)
            navigation.clicked.connect(lambda checked=False, key=name: self.navigate(key))
            menu.addWidget(navigation)
            group.addButton(navigation)
            self.menu_buttons[name] = navigation
            self.stack.addWidget(page)
        menu.addStretch()

        self.drafts.table.itemSelectionChanged.connect(self.refresh_draft_actions)
        self.drafts.open_button.clicked.connect(lambda: self.open_selected_draft(self.drafts.table))
        self.drafts.table.itemDoubleClicked.connect(lambda _: self.open_selected_draft(self.drafts.table))
        self.drafts.invoice_button.clicked.connect(self.open_invoice_manager)
        self.drafts.tabs.currentChanged.connect(lambda _: self.refresh_history())
        self.drafts.history.reopened.connect(self.open_replacement_draft)
        self.settings.material_templates_button.clicked.connect(self.open_material_templates)
        self.profiles.edit_button.clicked.connect(self.open_selected_profile)
        self.profiles.table.itemDoubleClicked.connect(lambda item: self.open_selected_profile())
        self.profiles.use_button.clicked.connect(self.use_selected_profile)
        self.profiles.toggle_button.clicked.connect(self.toggle_selected_profile)
        self.statusBar().showMessage("就绪")
        self.navigate("报销管理")

    def navigate(self, name: str) -> None:
        self.page_title.setText(name)
        self.stack.setCurrentWidget(self.pages[name])
        self.menu_buttons[name].setChecked(True)
        text = {"报销管理": "新建报销", "个人档案": "新增档案"}.get(name)
        self.primary_action.setVisible(text is not None)
        if text:
            self.primary_action.setText(text)
        self.refresh()

    def refresh(self) -> None:
        page = self.stack.currentWidget()
        try:
            if page is self.drafts:
                picked = self.repo.current_profile_id()
                profiles = self.repo.list_profiles() if picked is not None else []
                profile = next((profile for profile in profiles if profile.id == picked and profile.active), None)
                page.populate(self.repo.list_drafts(), profile)
                self.refresh_history()
            elif page is self.profiles:
                page.populate(self.repo.list_profiles(), self.repo.current_profile_id())
            elif page is self.settings:
                page.load_invoice_settings()
        except AppError as error:
            self.show_warning(str(error))

    def run_primary_action(self) -> None:
        if self.stack.currentWidget() is self.profiles:
            self.show_profile_dialog()
        else:
            self.show_draft_dialog()

    def open_selected_profile(self) -> None:
        profile = self.profiles.selected_profile()
        if profile is not None:
            self.show_profile_dialog(profile)

    def show_profile_dialog(self, profile=None) -> None:
        dialog = ProfileDialog(self, self.repo, profile)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh()
            self.profiles.table.select_record(dialog.saved_id)
            self.statusBar().showMessage("个人档案已保存。", 5000)
        dialog.deleteLater()

    def use_selected_profile(self) -> None:
        profile = self.profiles.selected_profile()
        if profile is None:
            return
        try:
            self.repo.set_current_profile(profile.id)
            self.refresh()
            self.statusBar().showMessage("已切换当前档案。", 5000)
        except AppError as error:
            self.show_warning(str(error))

    def toggle_selected_profile(self) -> None:
        profile = self.profiles.selected_profile()
        if profile is None:
            return
        if profile.active:
            confirmation = QMessageBox(
                QMessageBox.Icon.Question,
                "停用个人档案",
                "停用后，新建草稿时将无法选择此档案。已有批次仍保留关联。确定停用吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                self,
            )
            confirmation.button(QMessageBox.StandardButton.Yes).setText("停用")
            confirmation.button(QMessageBox.StandardButton.No).setText("取消")
            confirmation.setDefaultButton(QMessageBox.StandardButton.No)
            result = confirmation.exec()
            confirmation.deleteLater()
            if result != QMessageBox.StandardButton.Yes:
                return
        try:
            self.repo.set_profile_active(profile.id, not profile.active)
            self.refresh()
            self.statusBar().showMessage("档案状态已更新。", 5000)
        except AppError as error:
            self.show_warning(str(error))

    def open_selected_draft(self, table) -> None:
        draft_id = table.selected_id()
        if draft_id is not None:
            self.show_draft_dialog(draft_id)

    def open_invoice_manager(self) -> None:
        draft_id = self.drafts.table.selected_id()
        if draft_id is None:
            return
        try:
            from app.invoice_dialog import InvoiceDialog
        except (ImportError, SystemExit):
            self.show_warning("发票识别依赖尚未安装，请按 README 更新桌面环境。")
            return
        try:
            draft = self.repo.get_draft(draft_id)
            dialog = InvoiceDialog(self, draft, InvoiceRepository(self.repo.database))
        except AppError as error:
            self.show_warning(str(error))
            return
        cancelled = dialog.exec() == QDialog.DialogCode.Accepted
        generated = dialog.generated
        dialog.deleteLater()
        self.refresh()
        if generated:
            self.drafts.tabs.setCurrentWidget(self.drafts.history)
            self.refresh_history(draft_id)
            self.statusBar().showMessage("材料已生成并归档。", 5000)
        elif cancelled:
            self.statusBar().showMessage("草稿已取消，对应发票占用已释放。", 5000)

    def open_material_templates(self):
        from app.material_dialogs import TemplateDialog
        from services.formal_materials import TemplateSettings

        dialog = TemplateDialog(self, TemplateSettings(self.repo.database.path.parent))
        dialog.exec()
        dialog.deleteLater()

    def refresh_draft_actions(self):
        selected = self.drafts.table.selected_id() is not None
        self.drafts.open_button.setEnabled(selected)
        self.drafts.invoice_button.setEnabled(selected)

    def refresh_history(self, selected=None):
        page = self.drafts.history
        if self.drafts.tabs.currentWidget() is not page:
            return
        if page.service is None:
            try:
                from services.formal_materials import FormalMaterials
            except ImportError:
                page.status.setText("材料依赖尚未安装，请按 README 更新桌面环境。")
                return
            page.service = FormalMaterials(InvoiceRepository(self.repo.database))
        page.refresh(selected)

    def open_replacement_draft(self, draft_id):
        self.drafts.tabs.setCurrentWidget(self.drafts.draft_tab)
        self.navigate("报销管理")
        self.drafts.table.select_record(draft_id)
        self.drafts.table.setFocus()
        self.statusBar().showMessage("已转为新草稿，可继续管理发票或编辑批次。", 8000)

    def closeEvent(self, event):
        if self.drafts.history.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)

    def show_draft_dialog(self, draft_id: int | None = None) -> None:
        try:
            profiles = self.repo.list_profiles()
            draft = self.repo.get_draft(draft_id) if draft_id is not None else None
            if draft is None and not any(profile.active for profile in profiles):
                self.navigate("个人档案")
                self.statusBar().showMessage("请先新增或启用一个个人档案。", 8000)
                return
            current_id = self.repo.current_profile_id() if draft is None else None
            dialog = DraftDialog(self, self.repo, profiles, current_id, draft)
        except AppError as error:
            self.show_warning(str(error))
            return
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.drafts.tabs.setCurrentWidget(self.drafts.draft_tab)
            self.navigate("报销管理")
            self.drafts.table.select_record(dialog.saved_id)
            self.statusBar().showMessage("报销草稿已保存。", 5000)
        dialog.deleteLater()

    def show_warning(self, message: str) -> None:
        QMessageBox.warning(self, "报销助手", message)
