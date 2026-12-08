import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLineEdit, QMessageBox

from app.main_window import MainWindow
from app.dialogs import DraftDialog, ProfileDialog
from database.connection import Database
from database.repository import Repository
from core.models import ProfileForm


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle("Fusion")
        cls.app.setQuitOnLastWindowClosed(False)
        if os.name == "nt":
            cls.app.setFont(QFont("Microsoft YaHei UI", 10))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "全新数据" / "reimbursements.sqlite3")
        self.database.initialize()
        self.repo = Repository(self.database)
        self.window = self.show_window()

    def show_window(self):
        window = MainWindow(self.repo)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        return window

    @staticmethod
    def click(widget):
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)

    def modal(self, trigger, dialog_type, action):
        errors = []
        seen = []

        def handle_dialog():
            widget = self.app.activeModalWidget()
            try:
                self.assertIsInstance(widget, dialog_type)
                action(widget)
                seen.append(widget)
            except Exception as error:
                errors.append(error)
            finally:
                if widget is not None and widget.isVisible():
                    widget.reject()

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(handle_dialog)
        timer.start(30)
        trigger()
        timer.stop()
        if errors:
            raise errors[0]
        self.assertEqual(len(seen), 1)

    def save(self, dialog):
        box = dialog.findChild(QDialogButtonBox)
        self.click(box.button(QDialogButtonBox.StandardButton.Save))
        self.assertFalse(dialog.isVisible(), dialog.error.text())

    def select(self, table, row):
        self.click_at(table.viewport(), table.visualItemRect(table.item(row, 0)).center())
        self.assertIsNotNone(table.selected_id())

    @staticmethod
    def click_at(widget, position):
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=position)

    def test_profiles_default_card_draft_and_restart(self):
        w = self.window
        self.assertEqual(w.page_title.text(), "报销管理")
        self.assertIsNone(self.repo.current_profile_id())
        self.assertEqual(w.drafts.draft_count.text(), "0")
        self.assertFalse(w.drafts.open_button.isEnabled())

        self.click(w.primary_action)
        self.assertEqual(w.page_title.text(), "个人档案")

        def create_first(dialog):
            dialog.name.setText("桌面测试甲")
            dialog.identifier.setText("000019")
            dialog.organization.setText("测试单位")
            dialog.bank_name.setText("中国建设银行")
            dialog.card_entry.setText("0000 1234 5678 9012")
            self.assertEqual(dialog.card_entry.echoMode(), QLineEdit.EchoMode.Password)
            self.assertNotIn("0000", dialog.card_entry.displayText())
            self.save(dialog)

        self.modal(lambda: self.click(w.primary_action), ProfileDialog, create_first)
        first = w.profiles.table.selected_id()
        self.assertEqual(w.profiles.table.item(0, 1).text(), "000019")
        self.assertIn("•••• 9012", w.profiles.table.item(0, 3).text())
        self.assertNotIn("0000123456789012", w.profiles.table.item(0, 3).text())

        def create_second(dialog):
            dialog.name.setText("桌面测试乙")
            dialog.identifier.setText("000020")
            self.save(dialog)

        self.modal(lambda: self.click(w.primary_action), ProfileDialog, create_second)
        second = w.profiles.table.selected_id()
        self.assertEqual(w.profiles.table.rowCount(), 2)
        self.click(w.profiles.use_button)
        self.assertEqual(self.repo.current_profile_id(), second)
        self.select(w.profiles.table, 0)
        self.click(w.profiles.use_button)
        self.assertEqual(self.repo.current_profile_id(), first)

        def edit_first(dialog):
            self.assertEqual(dialog.card_entry.text(), "")
            dialog.name.setText("桌面测试甲（修改）")
            dialog.bank_name.setText("中国农业银行")
            self.save(dialog)

        self.modal(lambda: self.click(w.profiles.edit_button), ProfileDialog, edit_first)
        self.assertIn("中国农业银行", w.profiles.table.item(0, 3).text())
        self.assertIn("•••• 9012", w.profiles.table.item(0, 3).text())

        self.click(w.menu_buttons["报销管理"])
        self.assertEqual(w.drafts.current_profile.text(), "桌面测试甲（修改）")

        def create_draft(dialog):
            self.assertEqual(dialog.person.currentData(), first)
            dialog.title.setText("教学用品采购")
            save_button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
            self.click(save_button)
            self.assertTrue(dialog.isVisible())
            self.assertIn("付款方式", dialog.error.text())
            self.assertEqual(dialog.payment.count(), 3)
            dialog.payment.setCurrentIndex(dialog.payment.findData("personal_advance"))
            dialog.expense.setCurrentIndex(dialog.expense.findData("office_goods"))
            self.save(dialog)

        self.modal(lambda: self.click(w.primary_action), DraftDialog, create_draft)
        self.assertEqual(w.page_title.text(), "报销管理")
        self.assertEqual(w.drafts.table.rowCount(), 1)
        saved = w.drafts.table.selected_id()
        self.assertEqual(w.drafts.table.item(0, 3).text(), "办公用品")

        w.close()
        self.database.initialize()
        self.repo = Repository(Database(self.database.path))
        w = self.show_window()
        self.assertEqual(w.page_title.text(), "报销管理")
        self.assertEqual(w.drafts.draft_count.text(), "1")
        self.assertEqual(w.drafts.current_profile.text(), "桌面测试甲（修改）")
        self.select(w.drafts.table, 0)

        def edit_draft(dialog):
            self.assertEqual(dialog.title.text(), "教学用品采购")
            self.assertEqual(dialog.payment.currentData(), "personal_advance")
            self.assertEqual(dialog.expense.currentData(), "office_goods")
            dialog.title.setText("教学用品采购（已复核）")
            dialog.payment.setCurrentIndex(dialog.payment.findData("direct_to_vendor"))
            dialog.expense.setCurrentIndex(0)
            self.save(dialog)

        self.modal(lambda: self.click(w.drafts.open_button), DraftDialog, edit_draft)
        self.assertEqual(w.drafts.table.selected_id(), saved)
        self.assertEqual(w.drafts.table.item(0, 2).text(), "直接汇款给商家")

        self.click(w.menu_buttons["个人档案"])
        self.select(w.profiles.table, 0)
        self.modal(
            lambda: self.click(w.profiles.toggle_button), QMessageBox,
            lambda dialog: self.click(dialog.button(QMessageBox.StandardButton.Yes)),
        )
        self.assertIsNone(self.repo.current_profile_id())
        self.click(w.menu_buttons["报销管理"])
        self.assertEqual(w.drafts.table.item(0, 1).text(), "桌面测试甲（修改）（已停用）")

        with sqlite3.connect(self.database.path) as stored:
            row = stored.execute(
                "SELECT title, profile_id, payment_method, default_expense_code, status FROM reimbursement_batches"
            ).fetchone()
            self.assertEqual(row, ("教学用品采购（已复核）", first, "direct_to_vendor", None, "draft"))
            row = stored.execute(
                "SELECT employee_student_id, active FROM profiles WHERE id = ?", (first,)
            ).fetchone()
            self.assertEqual(row, ("000019", 0))
            row = stored.execute(
                "SELECT bank_name, card_number FROM bank_accounts WHERE profile_id = ?", (first,)
            ).fetchone()
            self.assertEqual(row, ("中国农业银行", "0000123456789012"))
            self.assertEqual(stored.execute("SELECT count(*) FROM reimbursement_batch_snapshots").fetchone()[0], 0)

    def test_replace_and_remove_default_card_from_profile_form(self):
        person = self.repo.save_profile(ProfileForm("测试档案", bank_name="甲银行",
                                                     new_card_number="00001111"))
        w = self.window
        self.click(w.menu_buttons["个人档案"])
        self.select(w.profiles.table, 0)

        def replace_card(dialog):
            self.assertEqual(dialog.card_entry.text(), "")
            dialog.card_entry.setText("00002222")
            self.save(dialog)

        self.modal(lambda: self.click(w.profiles.edit_button), ProfileDialog, replace_card)
        self.assertIn("•••• 2222", w.profiles.table.item(0, 3).text())
        with self.database.transaction() as connection:
            cards = connection.execute("SELECT card_number FROM bank_accounts WHERE profile_id = ?", (person,))
            self.assertEqual([row[0] for row in cards], ["00002222"])

        def remove_card(dialog):
            self.click(dialog.remove_card)
            self.assertFalse(dialog.card_entry.isEnabled())
            self.save(dialog)

        self.modal(lambda: self.click(w.profiles.edit_button), ProfileDialog, remove_card)
        self.assertEqual(w.profiles.table.item(0, 3).text(), "—")
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM bank_accounts").fetchone()[0], 0)

    def test_settings_page_and_empty_state_at_minimum_size(self):
        w = self.window
        w.resize(w.minimumSize())
        self.app.processEvents()
        self.assertTrue(w.drafts.empty_hint.isVisible())
        self.click(w.menu_buttons["系统设置"])
        self.assertEqual(w.page_title.text(), "系统设置")
        self.assertFalse(w.primary_action.isVisible())
        self.assertTrue(w.settings.isVisible())


if __name__ == "__main__":
    unittest.main()
