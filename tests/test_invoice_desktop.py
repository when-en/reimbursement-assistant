import builtins
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from time import sleep
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QMimeData, QPoint, QPointF, QTimer, Qt, QUrl
from PySide6.QtGui import QContextMenuEvent, QDesktopServices, QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QStyle, QStyleOptionViewItem

from app.invoice_dialog import InvoiceDialog
from app.invoice_review_dialog import InvoiceReviewDialog
from app.main_window import MainWindow
from app.material_dialogs import MaterialDialog
from core.formal_invoice import PaymentDetails
from core.invoices import Candidate, InvoiceLine, Recognition
from core.invoice_review import LINE_LABELS
from core.models import DraftForm, PaymentMethod, ProfileForm
from database.buyer_settings import BuyerSettingsRepository
from database.connection import Database
from database.invoice_repository import InvoiceRepository
from database.repository import Repository
from services.formal_materials import FormalMaterials, PublishedMaterials
from services.invoice_import import InvoiceImportService


class InvoiceDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        database = Database(self.root / "data" / "reimbursements.sqlite3")
        database.initialize()
        self.repo = Repository(database)
        self.invoices = InvoiceRepository(database)
        person = self.repo.save_profile(ProfileForm("演示档案"))
        self.batch = self.repo.save_draft(DraftForm("桌面票据测试", person, PaymentMethod.PERSONAL_ADVANCE))
        self.window = MainWindow(self.repo)
        self.addCleanup(self.window.close)
        self.window.show()
        self.app.processEvents()

    def source_image(self, filename, color):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (18, 18), color).save(path)
        return path

    def wait_for(self, test, timeout=6000):
        for _ in range(timeout // 20):
            if test():
                return
            self.app.processEvents()
            sleep(0.02)
        self.assertTrue(test(), "等待桌面识别任务超时")

    def open_modal(self, exercise):
        errors = []

        def operate():
            dialog = self.app.activeModalWidget()
            try:
                self.assertIsInstance(dialog, InvoiceDialog)
                exercise(dialog)
            except Exception as error:
                errors.append(error)
            finally:
                if isinstance(dialog, InvoiceDialog) and dialog.isVisible():
                    dialog.request_stop()
                    self.wait_for(lambda: dialog.worker is None)
                    dialog.reject()

        self.window.navigate("报销管理")
        self.window.drafts.table.select_record(self.batch)
        self.assertTrue(self.window.drafts.invoice_button.isEnabled())
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(operate)
        timer.start(30)
        self.window.drafts.invoice_button.click()
        timer.stop()
        if errors:
            raise errors[0]

    def test_file_picker_background_progress_details_retry_and_folder(self):
        first = self.source_image("第一张.png", "blue")
        second = self.source_image("第二张.jpg", "green")
        folder_image = self.source_image("文件夹/第三张.jpeg", "red")
        entered = Event()
        allow_finish = Event()

        def delayed_ocr(path, stop):
            entered.set()
            if not allow_finish.wait(timeout=3):
                raise RuntimeError()
            return Recognition("ocr", "需要 OCR", 1)

        def exercise(dialog):
            with patch.object(QFileDialog, "getOpenFileNames", return_value=([str(first), str(second)], "")):
                with patch("services.invoice_import.recognize", side_effect=delayed_ocr):
                    dialog.add_files.click()
                    try:
                        self.wait_for(entered.is_set)
                        self.wait_for(lambda: dialog.progress_bar.maximum() == 2)
                        self.assertTrue(dialog.stop_job.isEnabled())
                        self.assertFalse(dialog.add_files.isEnabled())
                        self.assertIn("正在处理", dialog.message.text())
                        self.assertEqual(dialog.table.rowCount(), 0)
                    finally:
                        allow_finish.set()
                    self.wait_for(lambda: dialog.worker is None)
            self.assertEqual(dialog.table.rowCount(), 2)
            self.assertEqual(dialog.progress_bar.value(), 2)
            self.assertIn("已处理文件 2/2", dialog.counts.text())
            self.assertIn("待核查 2", dialog.counts.text())
            dialog.table.selectRow(0)
            self.assertTrue(dialog.retry.isEnabled())
            with patch("services.invoice_import.recognize", return_value=Recognition("ocr", "仍需核对", 1)):
                dialog.retry.click()
                self.wait_for(lambda: dialog.worker is None)
            dialog.table.selectRow(0)
            displayed = []

            def read_detail():
                from PySide6.QtWidgets import QPlainTextEdit, QDialog
                detail = self.app.activeModalWidget()
                if detail is not dialog:
                    displayed.append(detail.findChild(QPlainTextEdit).toPlainText())
                    detail.done(int(QDialog.DialogCode.Accepted))

            QTimer.singleShot(30, read_detail)
            dialog.details.click()
            self.assertTrue(displayed)
            self.assertIn("仍需核对", displayed[0])
            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder_image.parent)):
                dialog.add_folder.click()
                self.wait_for(lambda: dialog.worker is None)
            self.assertEqual(dialog.table.rowCount(), 3)

        self.open_modal(exercise)
        rows = self.invoices.list_entries(self.batch)
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["attempt_status"] for row in rows], ["ocr", "ocr", "ocr"])

    def test_published_material_dialog_opens_default_archive_and_selected_output(self):
        service = FormalMaterials(self.invoices)
        output = self.root / "chosen-output"
        output.mkdir()
        archive_file = self.root / "software-archive" / "报销汇总单.pdf"
        invoice_pdf = archive_file.with_name("发票合并.pdf")
        manifest = {"generated_at": "2026-11-30T03:00:00+00:00",
                    "files": [{"file": archive_file.name}, {"file": invoice_pdf.name}]}
        archived = PublishedMaterials(1, "默认归档", manifest)
        custom = PublishedMaterials(2, "自选输出", {**manifest, "output_directory": str(output)})

        with patch.object(service, "published", return_value=[archived, custom]), patch.object(
                service, "verified_files", return_value=[archive_file, invoice_pdf]) as verified, patch.object(
                QDesktopServices, "openUrl", return_value=True) as opened:
            history = self.window.drafts.history
            history.service = service
            self.window.drafts.tabs.setCurrentWidget(history)
            self.assertEqual(history.table.rowCount(), 2)
            self.assertEqual(history.table.selected_id(), archived.batch_id)
            self.assertTrue(history.output_button.isHidden())
            self.assertTrue(history.print_file_button.isVisible())
            history.print_file_button.click()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), invoice_pdf)
            verified.reset_mock()
            history.open_button.click()
            verified.assert_called_once_with(archived)
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), archive_file.parent)
            history.table.select_record(custom.batch_id)
            self.assertFalse(history.output_button.isHidden())
            history.output_button.click()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), output)

    def test_mouse_multiselect_filter_and_context_menu_bulk_remove(self):
        sources = [self.source_image(f"发票{letter}.png", color)
                   for letter, color in zip("ABCD", ("blue", "green", "red", "white"))]

        def exercise(dialog):
            dialog.start(sources)
            self.wait_for(lambda: dialog.worker is None)
            table = dialog.table
            left = Qt.MouseButton.LeftButton
            plain = Qt.KeyboardModifier.NoModifier
            row_ids = [table.item(row, 0).data(Qt.ItemDataRole.UserRole) for row in range(4)]

            def click(row, modifiers=plain):
                point = table.visualRect(table.model().index(row, 1)).center()
                QTest.mouseClick(table.viewport(), left, modifiers, point)

            def click_checkbox(row):
                index = table.model().index(row, 0)
                option = QStyleOptionViewItem()
                table.initViewItemOption(option)
                option.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
                option.rect = table.visualRect(index)
                point = table.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator,
                                                     option, table).center()
                QTest.mouseClick(table.viewport(), left, plain, point)

            click(0)
            click(2, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(table.selected_ids(), [row_ids[0], row_ids[2]])
            self.assertEqual(table.select_visible.checkState(), Qt.CheckState.PartiallyChecked)
            click(0)
            click(2, Qt.KeyboardModifier.ShiftModifier)
            self.assertEqual(table.selected_ids(), row_ids[:3])
            click_checkbox(3)
            self.assertEqual(table.selected_ids(), row_ids)
            click_checkbox(3)
            self.assertEqual(table.selected_ids(), row_ids[:3])
            QTest.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(table.selected_ids(), row_ids)
            self.assertEqual(table.select_visible.checkState(), Qt.CheckState.Checked)
            table.select_visible.click()
            self.assertEqual(table.selected_ids(), [])
            table.select_visible.click()
            self.assertEqual(table.selected_ids(), row_ids)

            dialog.sort_by_column(0)
            dialog.sort_by_column(0)
            self.assertEqual(table.item(0, 0).text(), "发票D.png")
            self.assertEqual(set(table.selected_ids()), set(row_ids))
            dialog.search.setText("发票A")
            self.assertEqual(table.rowCount(), 1)
            self.assertEqual(table.selected_ids(), [row_ids[0]])
            dialog.search.clear()
            self.assertEqual(table.selected_ids(), [row_ids[0]])

            dialog.select_all.click()
            point = table.visualRect(table.model().index(1, 1)).center()
            right_click = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, table.viewport().mapToGlobal(point))

            def cancel_context_remove():
                menu = self.app.activePopupWidget()
                if isinstance(menu, QMenu):
                    action = next((item for item in menu.actions() if item.text() == "移除所选 4 项"), None)
                    if action is not None:
                        QTest.mouseClick(menu, left, plain, menu.actionGeometry(action).center())
                    menu.close()

            popup_timer = QTimer()
            popup_timer.setSingleShot(True)
            popup_timer.timeout.connect(cancel_context_remove)
            with patch.object(dialog, "_confirm", return_value=False) as confirmation:
                popup_timer.start(30)
                try:
                    QApplication.sendEvent(table.viewport(), right_click)
                finally:
                    popup_timer.stop()
                confirmation.assert_called_once()
            self.assertEqual(len(self.invoices.list_entries(self.batch)), 4)

            dialog.change_checks(False)
            self.assertFalse(table.selected_ids())
            table.set_selected_ids({row_ids[0], row_ids[1]})
            menu = dialog.context_menu(dialog.rows[row_ids[2]])
            self.assertEqual(table.selected_ids(), [row_ids[2]])
            menu.deleteLater()
            dialog.select_all.click()
            with patch.object(dialog, "_confirm", return_value=True) as confirm:
                QTest.keyClick(table, Qt.Key.Key_Delete)
                self.assertIn("4 个导入记录", confirm.call_args.args[1])
            self.assertEqual(table.rowCount(), 0)

        self.open_modal(exercise)
        self.assertFalse(self.invoices.list_entries(self.batch))
        self.assertTrue(all(source.exists() for source in sources))

    def test_removing_a_filtered_invoice_counts_other_invoices_in_its_original(self):
        source = self.root / "两张发票.pdf"
        first_page = Image.new("RGB", (90, 60), "white")
        first_page.save(source, save_all=True, append_images=[Image.new("RGB", (90, 60), "grey")])
        one = Candidate(1, 1, "partial", number="26000000000000000001", identity_reliable=True)
        two = replace(one, page_start=2, page_end=2, number="26000000000000000002")

        def exercise(dialog):
            with patch("services.invoice_import.recognize", return_value=Recognition("partial", page_count=2,
                                                                                     records=(one, two))):
                dialog.start([source])
                self.wait_for(lambda: dialog.worker is None)
            self.assertEqual(dialog.table.rowCount(), 2)
            dialog.search.setText(one.number)
            self.assertEqual(dialog.table.rowCount(), 1)
            dialog.select_all.click()
            with patch.object(dialog, "_confirm", return_value=True) as confirm:
                dialog.remove.click()
            message = confirm.call_args.args[1]
            self.assertIn("1 个导入记录", message)
            self.assertIn("2 张发票", message)
            self.assertIn("1 项在当前筛选下不可见", message)
            dialog.search.clear()
            self.assertEqual(dialog.table.rowCount(), 0)

        self.open_modal(exercise)
        self.assertTrue(source.is_file())

    def test_material_dialog_can_choose_and_reset_output_directory(self):
        draft = self.repo.get_draft(self.batch)
        service = FormalMaterials(self.invoices)
        dialog = MaterialDialog(self.window, draft, service)
        try:
            self.assertFalse(dialog.clear_output_button.isEnabled())
            self.assertFalse(dialog.output_name.isEnabled())
            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)):
                dialog.choose_output_button.click()
            self.assertEqual(dialog.output_directory, self.root)
            self.assertEqual(dialog.output_path.text(), str(self.root))
            self.assertEqual(dialog.output_name.text(), "")
            self.assertTrue(dialog.output_name.isEnabled())
            dialog.output_name.setText("我的提交材料")
            with patch.object(QFileDialog, "getExistingDirectory", return_value=""):
                dialog.choose_output_button.click()
            self.assertEqual(dialog.output_directory, self.root)
            with patch.object(service, "inspect", wraps=service.inspect) as inspect:
                dialog.check.click()
                self.assertEqual(inspect.call_args.kwargs["output_directory"], self.root)
                self.assertEqual(inspect.call_args.kwargs["output_name"], "我的提交材料")
                self.assertIn("invoice_pdf", inspect.call_args.args[1])
            dialog.clear_output_button.click()
            self.assertIsNone(dialog.output_directory)
            self.assertEqual(dialog.output_path.text(), "")
            self.assertEqual(dialog.output_name.text(), "")
        finally:
            dialog.reject()
            dialog.deleteLater()

    def test_preflight_returns_to_same_dialog_after_fixing_the_flagged_invoice_line(self):
        draft = self.repo.get_draft(self.batch)
        self.repo.save_draft(DraftForm(draft.title, draft.profile_id, draft.payment_method, "office_goods"), draft)
        buyers = BuyerSettingsRepository(self.repo.database)
        buyers.save("合成购方", "", "", original=buyers.current())
        original = self.source_image("预检票.png", "blue")
        line = InvoiceLine(1, "配件", "配件", "", "件", Decimal(1), None, None, "13%", Decimal("1.30"))
        candidate = Candidate(1, 1, "partial", number="26000000000000000001", seller_name="合成销方",
                              buyer_name="合成购方", total_amount=Decimal("11.30"), identity_reliable=True,
                              items=(line,))

        def exercise(dialog):
            with patch("services.invoice_import.recognize", return_value=Recognition("partial", page_count=1,
                                                                                     records=(candidate,))):
                dialog.start([original])
                self.wait_for(lambda: dialog.worker is None)
            sessions = []
            errors = []
            amount_column = list(LINE_LABELS).index("amount_excl")

            def interact():
                active = self.app.activeModalWidget()
                if active is None or active is dialog:
                    return
                try:
                    if len(sessions) == 0:
                        self.assertIsInstance(active, MaterialDialog)
                        sessions.append(active)
                        for option in (active.excel, active.word, active.pdf):
                            option.setChecked(False)
                        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)):
                            active.choose_output_button.click()
                        active.output_name.setText("预检输出")
                        active.check.click()
                        issue_id = next(index for index, issue in active.issues.items() if "第 1 行" in issue.message)
                        active.table.select_record(issue_id)
                        active.jump.click()
                    elif len(sessions) == 1:
                        self.assertIsInstance(active, InvoiceReviewDialog)
                        sessions.append(active)
                        self.assertEqual((active.table.currentRow(), active.table.currentColumn()), (0, amount_column))
                        active.table.item(0, amount_column).setText("10.00")
                        active.confirm.setChecked(True)
                        active.save.click()
                        self.assertFalse(active.dirty())
                        active.back.click()
                    else:
                        self.assertIs(active, sessions[0])
                        sessions.append(active)
                        self.assertEqual(active.output_directory, self.root)
                        self.assertEqual(active.output_name.text(), "预检输出")
                        self.assertFalse(active.excel.isChecked())
                        self.assertTrue(active.generate.isEnabled())
                        active.close_button.click()
                except Exception as error:
                    errors.append(error)
                    active.done(0)

            timer = QTimer()
            timer.timeout.connect(interact)
            timer.start(30)
            try:
                dialog.material_button.click()
            finally:
                timer.stop()
            if errors:
                raise errors[0]
            self.assertEqual(len(sessions), 3)
            self.assertIn("人工修订", dialog.table.item(0, 5).text())

        self.open_modal(exercise)

    def test_reopen_from_history_only_requires_confirmation(self):
        draft = self.repo.get_draft(self.batch)
        self.repo.save_draft(DraftForm(draft.title, draft.profile_id, draft.payment_method, "office_goods"), draft)
        buyers = BuyerSettingsRepository(self.repo.database)
        buyers.save("合成购方", "", "", original=buyers.current())
        service = FormalMaterials(self.invoices)
        source = self.source_image("作废重开测试.png", "blue")
        line = InvoiceLine(1, "配件", "配件", "", "件", Decimal(1), Decimal("10.00"),
                           Decimal("10.00"), "13%", Decimal("1.30"))
        ticket = Candidate(1, 1, "recognized", number="26000000000000000001",
                           seller_name="合成销方", buyer_name="合成购方", total_amount=Decimal("11.30"),
                           identity_reliable=True, items=(line,))
        with patch("services.invoice_import.recognize", return_value=Recognition("recognized", page_count=1,
                                                                                 records=(ticket,))):
            InvoiceImportService(self.invoices, service.originals).execute(
                self.batch, [source], retry=False, stop=Event(), progress=lambda _: None)
        plan = service.inspect(self.batch, {"invoice_pdf"}, {}).plan
        self.assertIsNotNone(plan)
        service.generate(plan)
        history = self.window.drafts.history
        history.service = service
        self.window.drafts.tabs.setCurrentWidget(history)
        self.assertTrue(history.reopen_button.isEnabled())

        def click_reopen(answer):
            dialogs = []

            def respond():
                prompt = self.app.activeModalWidget()
                if prompt is None:
                    return
                if isinstance(prompt, QMessageBox):
                    dialogs.append((prompt.defaultButton().text(), prompt.text()))
                    prompt.button(answer).click()
                else:
                    dialogs.append(None)
                    prompt.reject()

            timer = QTimer()
            timer.timeout.connect(respond)
            timer.start(20)
            try:
                history.reopen_button.click()
            finally:
                timer.stop()
            (confirmation,) = dialogs
            self.assertEqual(confirmation[0], "返回")
            self.assertIn("尚未提交", confirmation[1])

        click_reopen(QMessageBox.StandardButton.No)
        self.assertEqual(service.published()[0].status, "generated")
        self.assertIsNone(history.worker)

        click_reopen(QMessageBox.StandardButton.Yes)
        self.wait_for(lambda: history.worker is None)
        (old,) = service.published(include_hidden=True)
        self.assertEqual((old.status, old.void_reason), ("voided", "确认未提交，转入新草稿"))
        self.assertTrue(service.verified_files(old))
        self.assertIs(self.window.drafts.tabs.currentWidget(), self.window.drafts.draft_tab)
        self.assertIsNotNone(old.replacement)
        self.assertEqual(self.window.drafts.table.selected_id(), old.replacement)
        (moved,) = self.invoices.list_entries(old.replacement)
        self.assertEqual((moved["expense_code"], moved["invoice_number"]), ("office_goods", ticket.number))
        with self.repo.database.transaction() as connection:
            claim, = connection.execute("SELECT import_id FROM invoice_claims WHERE released_at IS NULL").fetchall()
            self.assertEqual(claim["import_id"], moved["import_id"])

    def test_vendor_dialog_prefills_readable_invoice_payment_in_background(self):
        person = self.repo.save_profile(ProfileForm("汇款测试档案"))
        draft_id = self.repo.save_draft(DraftForm("汇款界面", person, PaymentMethod.DIRECT_TO_VENDOR))
        draft = self.repo.get_draft(draft_id)
        service = FormalMaterials(self.invoices)
        expected = PaymentDetails("合成销方", "示例银行", "000101")
        with patch.object(service, "vendor_hint", return_value=expected):
            dialog = MaterialDialog(self.window, draft, service)
            try:
                self.wait_for(lambda: dialog.worker is None)
                self.assertEqual([item.text() for item in dialog.vendor_fields],
                                 [expected.name, expected.bank, expected.account, ""])
                self.assertIn("已从发票带入", dialog.status.text())
                self.assertTrue(dialog.check.isEnabled())
            finally:
                dialog.reject()
                dialog.deleteLater()

    def test_edit_buyer_at_settings_persists_and_reloads_version(self):
        self.window.menu_buttons["系统设置"].click()
        settings = self.window.settings
        buyer_repo = BuyerSettingsRepository(self.repo.database)
        self.assertFalse(buyer_repo.current().buyer.configured)
        self.assertIn("配置待完善", settings.buyer_note.text())
        settings.buyer_name.setText("示例购方")
        settings.save_buyer_button.click()
        self.assertTrue(buyer_repo.current().buyer.configured)
        self.assertIn("税号选填", settings.buyer_note.text())
        settings.buyer_tax_id.setText("000 TEST01")
        self.assertEqual(settings.excel_category.text(), "实验材料")
        settings.save_buyer_button.click()
        actual = buyer_repo.current()
        self.assertEqual((actual.buyer.name, actual.buyer.tax_id, actual.excel_category),
                         ("示例购方", "000TEST01", ""))
        self.assertIn("已配置", settings.buyer_note.text())
        self.window.menu_buttons["报销管理"].click()
        self.window.menu_buttons["系统设置"].click()
        self.assertEqual(settings.buyer_tax_id.text(), "000TEST01")

    def test_missing_recognition_dependency_keeps_existing_desktop_available(self):
        self.window.navigate("报销管理")
        self.window.drafts.table.select_record(self.batch)
        real_import = builtins.__import__

        def import_module(name, *args, **kwargs):
            if name == "app.invoice_dialog":
                raise ImportError("invoice dependencies missing")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=import_module):
            with patch.object(self.window, "show_warning") as warning:
                self.window.drafts.invoice_button.click()
        self.assertIn("按 README 更新", warning.call_args.args[0])
        self.assertEqual(self.repo.count_drafts(), 1)
        self.window.navigate("报销管理")
        self.assertEqual(self.window.drafts.draft_count.text(), "1")

    def test_qt_file_drop_and_confirmed_cancel_draft(self):
        image = self.source_image("拖入.png", "blue")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(image))])

        def exercise(dialog):
            position = QPoint(30, 35)
            enter = QDragEnterEvent(position, Qt.DropAction.CopyAction, mime,
                                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            drop = QDropEvent(QPointF(position), Qt.DropAction.CopyAction, mime,
                              Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(dialog, enter)
            QApplication.sendEvent(dialog, drop)
            self.assertTrue(enter.isAccepted())
            self.assertTrue(drop.isAccepted())
            self.wait_for(lambda: dialog.worker is None)
            self.assertEqual(dialog.table.rowCount(), 1)
            self.assertEqual(dialog.table.item(0, 0).text(), "拖入.png")
            self.assertIn("待 OCR", dialog.table.item(0, 5).text())

            def confirm():
                popup = self.app.activeModalWidget()
                if isinstance(popup, QMessageBox):
                    popup.button(QMessageBox.StandardButton.Yes).click()

            QTimer.singleShot(30, confirm)
            dialog.cancel_draft.click()

        self.open_modal(exercise)
        self.assertEqual(self.repo.count_drafts(), 0)
        with self.repo.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT action FROM invoice_events").fetchone()[0], "cancel_draft")
            self.assertEqual(connection.execute("SELECT state FROM invoice_imports").fetchone()[0], "released")


if __name__ == "__main__":
    unittest.main()
