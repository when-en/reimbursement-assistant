"""Desktop controls for choosing, preflighting and viewing verified materials."""
from pathlib import Path

from PySide6.QtCore import QThread, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLineEdit, QMenu, QMessageBox, QVBoxLayout, QWidget,
)

from app.widgets import RecordTable, audit_time, button, label
from config.material_templates import BANK_OPTIONS, BUNDLED_TEMPLATES
from core.models import AppError, PaymentMethod, mask_card_suffix
from core.formal_invoice import PaymentDetails
from services.formal_materials import MATERIAL_FILES


MATERIAL_LABELS = {"excel": "Excel 自购明细", "word": "Word 汇总单", "pdf": "汇总单 PDF",
                   "invoice_pdf": "发票合并 PDF"}


class TemplateDialog(QDialog):
    def __init__(self, parent, settings):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("统一材料模板")
        self.resize(680, 285)
        layout = QVBoxLayout(self)
        layout.addWidget(label("统一材料模板", role="dialogTitle"))
        self.paths = {}
        for kind, (_, filename) in BUNDLED_TEMPLATES.items():
            row = QHBoxLayout()
            formatter = label(wrap=True)
            self.paths[kind] = formatter
            row.addWidget(formatter, 1)
            choose = button("选择 Word" if kind == "word" else "选择 Excel")
            choose.clicked.connect(lambda checked=False, key=kind: self.choose(key))
            row.addWidget(choose)
            layout.addLayout(row)
        self.feedback = label("选择后校验文件版本。换用新版模板时须先核验映射。", role="muted", wrap=True)
        layout.addWidget(self.feedback)
        close = button("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close)
        self.refresh()

    def refresh(self):
        current = self.settings.read()
        for kind, (_, filename) in BUNDLED_TEMPLATES.items():
            self.paths[kind].setText(f"{filename}　{current.get(kind, '尚未配置')}")

    def choose(self, kind):
        filename = BUNDLED_TEMPLATES[kind][1]
        current = self.settings.read().get(kind)
        parent = current.parent if current else Path.cwd().parent
        file_filter = "Word 模板 (*.doc *.docx)" if kind == "word" else "Excel 模板 (*.xlsx)"
        path, _ = QFileDialog.getOpenFileName(self, f"选择{filename}", str(parent), file_filter)
        if not path:
            return
        try:
            self.settings.save({kind: Path(path).resolve()})
            self.refresh()
            self.feedback.setText("已核验并保存统一模板设置。")
        except AppError as error:
            self.feedback.setText(str(error))


class MaterialWorker(QThread):
    def __init__(self, parent, service, plan):
        super().__init__(parent)
        self.service, self.plan = service, plan
        self.result = None
        self.error = ""

    def run(self):
        try:
            self.result = self.service.generate(self.plan)
        except AppError as error:
            self.error = str(error)
        except Exception:
            self.error = "材料生成中断。请重新预检，确认本机文件和模板状态。"


class VendorHintWorker(QThread):
    def __init__(self, parent, service, batch_id):
        super().__init__(parent)
        self.service, self.batch_id = service, batch_id
        self.result = PaymentDetails()
        self.error = ""

    def run(self):
        try:
            self.result = self.service.vendor_hint(self.batch_id)
        except AppError as error:
            self.error = str(error)
        except Exception:
            self.error = "无法读取发票中的收款信息，请检查原件。"


class MaterialDialog(QDialog):
    def __init__(self, parent, draft, service):
        super().__init__(parent)
        self.draft, self.service = draft, service
        self.vendor = draft.payment_method == PaymentMethod.DIRECT_TO_VENDOR
        self.output_directory = None
        self.worker = None
        self.plan = None
        self.result = None
        self.jump_issue = None
        self.issues = {}
        self.setWindowTitle("正式报销材料")
        self.resize(770, 490)
        layout = QVBoxLayout(self)
        layout.addWidget(label(draft.title, role="dialogTitle", wrap=True))
        layout.addWidget(label(f"报销人 {draft.profile_name}　付款方式 {draft.payment_method.label}", wrap=True))
        choices = QHBoxLayout()
        self.excel = QCheckBox("Excel 自购明细")
        self.word = QCheckBox("Word 汇总单")
        self.pdf = QCheckBox(MATERIAL_LABELS["pdf"])
        self.invoice_pdf = QCheckBox(MATERIAL_LABELS["invoice_pdf"])
        for option in (self.excel, self.word, self.pdf, self.invoice_pdf):
            option.setChecked(True)
            option.toggled.connect(self.invalidate)
            choices.addWidget(option)
        choices.addStretch()
        self.templates = button("统一模板设置")
        self.templates.clicked.connect(self.manage_templates)
        choices.addWidget(self.templates)
        layout.addLayout(choices)
        self.bank = QComboBox()
        self.bank.setAccessibleName("档案开户行对应的模板银行选项")
        self.bank.addItem("按档案开户行自动匹配", None)
        for bank in BANK_OPTIONS:
            self.bank.addItem(bank, bank)
        self.bank.currentIndexChanged.connect(self.invalidate)
        layout.addWidget(self.bank)
        self.bank.setVisible(not self.vendor)
        self.vendor_fields = []
        if self.vendor:
            form = QFormLayout()
            for caption, placeholder in (
                ("收款商家", "从发票销方名称带入"),
                ("开户银行", "票面未读到时可补录"),
                ("银行账号", "票面未读到时可补录"),
                ("核对依据", "仅人工补充时填写，例如商家正式收款资料"),
            ):
                editor = QLineEdit()
                editor.setAccessibleName(caption)
                editor.setPlaceholderText(placeholder)
                editor.textChanged.connect(self.invalidate)
                if caption == "银行账号":
                    editor.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
                self.vendor_fields.append(editor)
                form.addRow(caption, editor)
            layout.addLayout(form)
        destination = QHBoxLayout()
        destination.addWidget(label("输出位置"))
        self.output_path = QLineEdit()
        self.output_path.setAccessibleName("输出位置")
        self.output_path.setReadOnly(True)
        self.output_path.setPlaceholderText("软件归档目录（默认）")
        destination.addWidget(self.output_path, 1)
        self.choose_output_button = button("选择文件夹")
        self.choose_output_button.clicked.connect(self.choose_output)
        destination.addWidget(self.choose_output_button)
        self.clear_output_button = button("使用默认")
        self.clear_output_button.clicked.connect(self.clear_output)
        destination.addWidget(self.clear_output_button)
        layout.addLayout(destination)
        self.output_name = QLineEdit()
        self.output_name.setAccessibleName("子文件夹名称（可选）")
        self.output_name.setPlaceholderText("留空时直接输出到所选文件夹")
        self.output_name.textChanged.connect(self.invalidate)
        name_form = QFormLayout()
        name_form.addRow("子文件夹（可选）", self.output_name)
        layout.addLayout(name_form)
        self.status = label("请先核验模板、票据和付款信息。正式发布后将冻结本批次。", role="muted", wrap=True)
        self.status.setMinimumHeight(50)
        layout.addWidget(self.status)
        self.table = RecordTable(["涉及发票", "涉及材料", "阻断原因"], stretch_columns=(2,))
        self.table.itemSelectionChanged.connect(self.update_actions)
        self.table.itemDoubleClicked.connect(lambda _: self.return_to_invoice())
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        self.jump = button("返回核对此发票")
        self.jump.clicked.connect(self.return_to_invoice)
        self.check = button("执行生成预检")
        self.check.clicked.connect(self.inspect)
        self.generate = button("正式生成", primary=True)
        self.generate.clicked.connect(self.publish)
        self.close_button = button("关闭")
        self.close_button.clicked.connect(self.reject)
        actions.addWidget(self.jump)
        actions.addStretch()
        for control in (self.check, self.generate, self.close_button):
            actions.addWidget(control)
        layout.addLayout(actions)
        if self.vendor:
            self.worker = VendorHintWorker(self, service, draft.id)
            self.worker.finished.connect(self.finished_vendor_hint)
            self.status.setText("正在从发票读取销方收款信息。")
            self.worker.start()
        self.update_actions()

    def finished_vendor_hint(self):
        worker, self.worker = self.worker, None
        hint, error = worker.result, worker.error
        worker.deleteLater()
        for editor, value in zip(self.vendor_fields[:3], (hint.name, hint.bank, hint.account), strict=True):
            editor.setText(value)
        self.status.setText(error or ("已从发票带入销方收款信息，请核对后预检。"
                                    if hint.has_account else "已带入可确认的票面信息，请核对空缺或冲突项。"))
        self.update_actions()

    def choose_output(self):
        folder = QFileDialog.getExistingDirectory(self, "选择报销材料输出位置",
                                                   str(self.output_directory or Path.home()))
        if folder:
            self.output_directory = Path(folder)
            self.output_path.setText(folder)
            self.output_path.setToolTip(folder)
            self.invalidate()

    def clear_output(self):
        self.output_directory = None
        self.output_path.clear()
        self.output_path.setToolTip("")
        self.output_name.clear()
        self.invalidate()

    def manage_templates(self):
        dialog = TemplateDialog(self, self.service.templates)
        dialog.exec()
        dialog.deleteLater()
        self.invalidate()

    def invalidate(self):
        if hasattr(self, "table"):
            self.plan = None
            self.issues = {}
            self.table.load([])
            self.status.setText("选项已更改，请重新预检。")
            self.update_actions()

    def update_actions(self):
        busy = self.worker is not None
        issue = self.issues.get(self.table.selected_id())
        self.jump.setEnabled(bool(not busy and issue and issue.import_id))
        self.check.setEnabled(not busy)
        self.generate.setEnabled(not busy and self.plan is not None)
        for control in (self.excel, self.word, self.invoice_pdf, self.templates, self.close_button, self.choose_output_button):
            control.setEnabled(not busy)
        self.clear_output_button.setEnabled(not busy and self.output_directory is not None)
        self.output_name.setEnabled(not busy and self.output_directory is not None)
        summary_selected = self.word.isChecked() or self.pdf.isChecked()
        self.pdf.setEnabled(not busy)
        self.bank.setEnabled(not busy and summary_selected)
        for editor in self.vendor_fields:
            editor.setEnabled(not busy and summary_selected)

    def inspect(self):
        kinds = frozenset(key for key, control in (("excel", self.excel), ("word", self.word),
                                                 ("invoice_pdf", self.invoice_pdf)) if control.isChecked())
        self.plan = None
        try:
            payment, evidence = None, ""
            if self.vendor:
                name, bank, account, evidence = (field.text().strip() for field in self.vendor_fields)
                payment = PaymentDetails(name, bank, "".join(account.split()))
            check = self.service.inspect(self.draft.id, kinds, self.service.templates.read(),
                                         bank=self.bank.currentData(), pdf=self.pdf.isChecked(),
                                         vendor_payment=payment, vendor_evidence=evidence,
                                         output_directory=self.output_directory, output_name=self.output_name.text())
            names = {entry["id"] or -entry["import_id"]: entry["invoice_number"] or entry["input_name"]
                     for entry in self.service.repository.list_entries(self.draft.id)}
            self.issues = dict(enumerate(check.issues, 1))
            self.table.load([(index, (names.get(issue.record_id or -(issue.import_id or 0), "批次"),
                                      issue.material or "通用", issue.message))
                             for index, issue in self.issues.items()])
            self.plan = check.plan
            if self.plan:
                context = self.plan.context
                payer = context.request.payment
                card = mask_card_suffix(payer.account[-4:] if len(payer.account) > 4 else "")
                account_label = "银行账号" if self.vendor else "银行卡"
                excluded = len(context.record_ids) - len(context.excel_record_ids)
                excel_note = ""
                if self.excel.isChecked() and excluded:
                    excel_note = (f"\n{excluded} 张发票无需自购备案，已排除在 Excel 自购明细之外。"
                                  if "excel" in context.request.kinds else "\n本批次无需自购备案，已跳过 Excel 自购明细。")
                self.status.setText(f"预检通过　{len(context.record_ids)} 张发票　"
                                    f"价税合计 {context.invoice_total:.2f} 元"
                                    + (f"\n开户银行 {payer.bank}　{account_label} {card}"
                                       if self.word.isChecked() or self.pdf.isChecked() else "") + excel_note)
            else:
                self.status.setText("请处理下列阻断项，或调整所选材料后重新预检。")
        except AppError as error:
            self.status.setText(str(error))
        self.update_actions()

    def return_to_invoice(self):
        issue = self.issues.get(self.table.selected_id())
        if issue and issue.import_id and self.jump.isEnabled():
            self.jump_issue = issue
            self.reject()

    def publish(self):
        if not self.plan:
            return
        destination = (self.plan.output_directory / self.plan.output_name
                       if self.plan.output_directory else self.service.directory)
        confirm = QMessageBox.question(self, "确认发布",
            "将正式生成所选材料并冻结批次、票据和付款快照。请确认所选材料齐全且付款信息已核对。"
            f"\n\n输出位置　{destination}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self.worker = MaterialWorker(self, self.service, self.plan)
        self.worker.finished.connect(self.finished_generation)
        self.status.setText("正在生成并回读核验材料，请等待。")
        self.update_actions()
        self.worker.start()

    def finished_generation(self):
        worker, self.worker = self.worker, None
        self.result = worker.result
        error = worker.error
        worker.deleteLater()
        if self.result:
            self.accept()
        else:
            self.plan = None
            self.status.setText(error)
            self.update_actions()

    def reject(self):
        if self.worker is None:
            super().reject()


class SupplementDialog(QDialog):
    def __init__(self, parent, available):
        super().__init__(parent)
        self.setWindowTitle("补生成格式")
        self.directory = None
        layout = QVBoxLayout(self)
        layout.addWidget(label("沿用原批次冻结的票据、金额和付款信息。", wrap=True))
        self.formats = {}
        for key, caption in MATERIAL_LABELS.items():
            if key in available:
                control = QCheckBox(caption)
                control.setChecked(True)
                self.formats[key] = control
                layout.addWidget(control)
        self.destination = button("选择输出文件夹（默认保存到软件归档）")
        self.destination.clicked.connect(self.choose)
        layout.addWidget(self.destination)
        self.path_label = label(wrap=True)
        layout.addWidget(self.path_label)
        self.output_name = QLineEdit()
        self.output_name.setAccessibleName("子文件夹名称（可选）")
        self.output_name.setPlaceholderText("留空时直接输出到所选文件夹")
        self.output_name.setEnabled(False)
        form = QFormLayout()
        form.addRow("子文件夹（可选）", self.output_name)
        layout.addLayout(form)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.button(QDialogButtonBox.StandardButton.Ok).setText("补生成")
        actions.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        actions.accepted.connect(lambda: self.accept() if self.kinds else None)
        actions.rejected.connect(self.reject)
        layout.addWidget(actions)

    @property
    def kinds(self):
        return frozenset(key for key, control in self.formats.items() if control.isChecked())

    def choose(self):
        directory = QFileDialog.getExistingDirectory(self, "选择补生成的输出文件夹",
                                                       str(self.directory or Path.home()))
        if directory:
            self.directory = Path(directory)
            self.path_label.setText(directory)
            self.output_name.setEnabled(True)


class HistoryWorker(QThread):
    def __init__(self, parent, operation, *args, **kwargs):
        super().__init__(parent)
        self.operation, self.args, self.kwargs = operation, args, kwargs
        self.result = None
        self.error = ""

    def run(self):
        try:
            self.result = self.operation(*self.args, **self.kwargs)
        except AppError as error:
            self.error = str(error)
        except Exception:
            self.error = "操作中断，请刷新后重试。"


class PublishedMaterialsPage(QWidget):
    reopened = Signal(int)

    def __init__(self, parent, service=None, selected=None):
        super().__init__(parent)
        self.service = service
        self.batches = {}
        self.worker = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        controls = QHBoxLayout()
        self.include_hidden = QCheckBox("显示隐藏和已作废记录")
        self.include_hidden.toggled.connect(lambda: self.refresh())
        controls.addWidget(self.include_hidden)
        controls.addStretch()
        layout.addLayout(controls)
        self.table = RecordTable(["报销批次", "金额（元）", "状态", "生成时间", "材料"], stretch_columns=(0,))
        self.table.itemSelectionChanged.connect(self.refresh_selection)
        self.table.itemDoubleClicked.connect(lambda _: self.open_file())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_file_menu)
        layout.addWidget(self.table, 1)
        self.status = label("", role="muted", wrap=True)
        layout.addWidget(self.status)
        files = QHBoxLayout()
        self.files = QComboBox()
        self.files.setAccessibleName("选择要打开的材料")
        files.addWidget(self.files, 1)
        self.file_button = button("打开材料")
        self.file_button.clicked.connect(self.open_file)
        files.addWidget(self.file_button)
        self.print_file_button = button("打开发票合并 PDF")
        self.print_file_button.clicked.connect(self.open_invoice_pdf)
        files.addWidget(self.print_file_button)
        self.output_button = button("打开输出文件夹")
        self.output_button.clicked.connect(self.open_output)
        files.addWidget(self.output_button)
        self.open_button = button("核验并打开归档")
        self.open_button.clicked.connect(self.open_batch)
        files.addWidget(self.open_button)
        layout.addLayout(files)
        actions = QHBoxLayout()
        self.export_button = button("重新导出")
        self.export_button.clicked.connect(self.reexport)
        self.supplement_button = button("补生成格式")
        self.supplement_button.clicked.connect(self.supplement)
        self.reopen_button = button("作废并转为草稿")
        self.reopen_button.clicked.connect(self.reopen)
        self.submit_button = button("标记已提交")
        self.submit_button.clicked.connect(self.mark_submitted)
        self.hide_button = button("隐藏记录")
        self.hide_button.clicked.connect(self.toggle_hidden)
        for control in (self.export_button, self.supplement_button, self.reopen_button, self.submit_button, self.hide_button):
            actions.addWidget(control)
        actions.addStretch()
        layout.addLayout(actions)
        if self.service:
            self.refresh(selected)
        else:
            self.refresh_selection()

    def refresh(self, selected=None):
        if self.service is None or self.worker is not None:
            return
        selected = selected if selected is not None else self.table.selected_id()
        try:
            entries = self.service.published(include_hidden=self.include_hidden.isChecked())
        except AppError as error:
            self.status.setText(str(error))
            return
        self.batches = {entry.batch_id: entry for entry in entries}
        statuses = {"generated": "已生成", "submitted": "已提交", "completed": "已完成", "voided": "已作废"}
        self.table.load([(entry.batch_id, (entry.title, entry.total or "—",
                          statuses[entry.status] + (" · 隐藏" if entry.hidden else ""),
                          audit_time(entry.manifest["generated_at"]),
                          " / ".join(MATERIAL_LABELS[key] for key in MATERIAL_LABELS if key in entry.kinds)))
                         for entry in entries])
        if entries:
            self.table.select_record(selected if selected in self.batches else entries[0].batch_id)
        self.refresh_selection()

    def current(self):
        return self.batches.get(self.table.selected_id())

    def refresh_selection(self):
        entry = self.current()
        busy = self.worker is not None
        active = bool(entry and entry.status != "voided" and not busy)
        available = bool(entry and not busy)
        prior_file = self.files.currentText()
        self.files.clear()
        if entry:
            self.files.addItems(item["file"] for item in entry.file_entries)
            self.files.setCurrentIndex(max(self.files.findText(prior_file), 0))
        output = entry.output_directory if entry else None
        self.output_button.setVisible(output is not None)
        self.output_button.setEnabled(available)
        self.open_button.setEnabled(available)
        self.file_button.setEnabled(available)
        self.print_file_button.setVisible(bool(entry and "invoice_pdf" in entry.kinds))
        self.print_file_button.setEnabled(available)
        self.files.setEnabled(available)
        self.export_button.setEnabled(active)
        self.supplement_button.setEnabled(active and bool(MATERIAL_FILES.keys() - entry.kinds))
        self.reopen_button.setEnabled(active and entry.status == "generated")
        self.submit_button.setEnabled(active and entry.status == "generated")
        self.hide_button.setEnabled(available and entry.status != "voided")
        self.hide_button.setText("恢复显示" if entry and entry.hidden else "隐藏记录")
        self.include_hidden.setEnabled(not busy)
        self.table.setEnabled(not busy)
        if entry and entry.status == "voided":
            self.status.setText(f"已作废。操作记录　{entry.void_reason}")
        elif output:
            self.status.setText(f"最近输出位置　{output}")
        elif entry:
            self.status.setText("材料保存在软件归档目录。")
        else:
            self.status.setText("当前列表没有已生成材料。")

    def open_output(self):
        entry = self.current()
        output = entry.output_directory if entry else None
        if output and (not output.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(output)))):
            self.status.setText("输出文件夹无法打开，可从软件归档获取材料。")

    def open_file(self):
        self._open_archived(folder=False)

    def open_batch(self):
        self._open_archived(folder=True)

    def open_invoice_pdf(self):
        self._open_archived(folder=False, filename=MATERIAL_FILES["invoice_pdf"])

    def show_file_menu(self, position):
        item = self.table.itemAt(position)
        if item is None or self.worker is not None:
            return
        self.table.setCurrentCell(item.row(), 0)
        self.table.selectRow(item.row())
        entry = self.current()
        if entry is None:
            return
        menu = QMenu(self)
        menu.addAction("打开材料", self.open_file)
        if "invoice_pdf" in entry.kinds:
            menu.addAction("打开发票合并 PDF", self.open_invoice_pdf)
        menu.addAction("打开软件归档", self.open_batch)
        if entry.output_directory:
            output = str(entry.output_directory)
            menu.addAction("打开输出文件夹", self.open_output)
            menu.addAction("复制输出路径", lambda: QApplication.clipboard().setText(output))
        if entry.status != "voided":
            menu.addSeparator()
            menu.addAction("重新导出", self.reexport)
        menu.exec(self.table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _open_archived(self, *, folder, filename=None):
        entry = self.current()
        if entry:
            try:
                files = self.service.verified_files(entry)
                path = next((file for file in files if file.name == filename), None) if filename else (
                    files[max(self.files.currentIndex(), 0)] if files else None)
                if path is None:
                    self.status.setText("归档中找不到所选材料。")
                    return
                if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent if folder else path))):
                    self.status.setText("已核验归档材料的文件哈希。")
                else:
                    self.status.setText("无法打开本机材料，请检查文件关联。")
            except AppError as error:
                self.status.setText(str(error))

    def _start(self, caption, operation, *args, **kwargs):
        self.operation_caption = caption
        self.worker = HistoryWorker(self, operation, *args, **kwargs)
        self.worker.finished.connect(self._finished)
        self.refresh_selection()
        self.status.setText(f"正在{caption}，请等待。")
        self.worker.start()

    def _finished(self):
        worker, self.worker = self.worker, None
        result, error = worker.result, worker.error
        worker.deleteLater()
        self.refresh()
        if error:
            self.status.setText(error)
        elif self.operation_caption == "作废重开":
            self.reopened.emit(result)
        elif isinstance(result, Path):
            self.status.setText(f"已重新导出到　{result}")
        else:
            output = result.output_directory if result else None
            self.status.setText(f"补生成完成。输出位置　{output}" if output else "补生成完成，材料已归档。")

    def reexport(self):
        entry = self.current()
        if entry and entry.status != "voided":
            directory = QFileDialog.getExistingDirectory(self, "选择重新导出的文件夹", str(Path.home()))
            if directory:
                self._start("重新导出", self.service.reexport, entry.batch_id, Path(directory))

    def supplement(self):
        entry = self.current()
        if not entry or entry.status == "voided":
            return
        dialog = SupplementDialog(self, MATERIAL_FILES.keys() - entry.kinds)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._start("补生成", self.service.supplement, entry.batch_id, dialog.kinds, dialog.directory,
                        dialog.output_name.text())
        dialog.deleteLater()

    def _confirm(self, title, text, action):
        dialog = QMessageBox(QMessageBox.Icon.Question, title, text,
                             QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.button(QMessageBox.StandardButton.Yes).setText(action)
        dialog.button(QMessageBox.StandardButton.No).setText("返回")
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        result = dialog.exec()
        dialog.deleteLater()
        return result == QMessageBox.StandardButton.Yes

    def reopen(self):
        entry = self.current()
        if not entry or entry.status != "generated":
            return
        if self._confirm("作废并转为草稿",
                         f"请确认「{entry.title}」的材料尚未提交。\n\n"
                         "旧批次会标记为已作废，材料可在历史中查看。发票、核对结果及分类将转入新草稿。",
                         "作废并转入草稿"):
            self._start("作废重开", self.service.history.reopen, entry.batch_id, confirmed_unsubmitted=True)

    def mark_submitted(self):
        entry = self.current()
        if entry and self._confirm("标记已提交", "确认材料已经提交？标记后，发票继续占用，批次不能作废重开。",
                                   "标记已提交"):
            self._change(self.service.history.mark_submitted, entry.batch_id)

    def toggle_hidden(self):
        entry = self.current()
        if entry:
            self._change(self.service.history.set_hidden, entry.batch_id, not entry.hidden)

    def _change(self, operation, *args):
        try:
            operation(*args)
            self.refresh()
        except AppError as error:
            self.status.setText(str(error))
