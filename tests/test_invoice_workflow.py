from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import json
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Qt
from PySide6.QtWidgets import QApplication

from app.invoice_issue_dialog import IdentityIssueDialog
from app.invoice_preview import InvoicePreview
from core.batch_amounts import invoice_amounts
from core.formal_invoice import MaterialRequest, PaymentDetails, WordTotals
from core.invoices import Candidate, InvoiceLine, Recognition
from core.models import DraftForm, PaymentMethod, ProfileForm, StorageError, ValidationError
from database.buyer_settings import BuyerSettingsRepository
from database.connection import Database
from database.invoice_amounts import InvoiceAmountRepository
from database.invoice_expenses import InvoiceExpenses, category_state
from database.invoice_issue_repository import InvoiceIssueRepository, missing_identity, state_for
from database.repository import Repository
from services.invoice_import import InvoiceImportService
from storage.invoice_files import InvoiceStorage
from test_invoice_review import submission


class WorkflowFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(self.root / "data" / "reimbursements.sqlite3")
        self.db.initialize()
        self.repo = InvoiceIssueRepository(self.db)
        self.people = Repository(self.db)
        self.one = self.people.save_profile(ProfileForm("合成甲", employee_student_id="0005"))
        self.two = self.people.save_profile(ProfileForm("合成乙"))
        self.batch = self.draft("当前测试批次", self.one)
        self.other = self.draft("另一人员批次", self.two)
        buyers = BuyerSettingsRepository(self.db)
        buyers.save("合成购方", "TEST01", "办公耗材", original=buyers.current())
        self.storage = InvoiceStorage(self.db.path.parent / "invoices")
        self.service = InvoiceImportService(self.repo, self.storage)

    def draft(self, name, person, category=None):
        return self.people.save_draft(DraftForm(name, person, PaymentMethod.PERSONAL_ADVANCE, category))

    def ticket(self, suffix=1, **updates):
        line = InvoiceLine(1, "配件", "配件", "", "件", Decimal(1), Decimal("10.00"), Decimal("10.00"),
                           "13%", Decimal("1.30"), product_category="实验材料")
        return replace(Candidate(1, 1, "partial", number=f"26100000000000000{suffix:03d}",
                                 issued_date="2026-01-20", seller_name="合成销方", seller_tax_id="SELLER1",
                                 buyer_name="合成购方", buyer_tax_id="TEST01", total_amount=Decimal("11.30"),
                                 printed_excl=Decimal("10.00"), printed_tax=Decimal("1.30"),
                                 identity_reliable=True, items=(line,)), **updates)

    def copy(self, name, color, batch, candidate=None, path=None, pages=1):
        if path is None:
            path = self.root / name
            Image.new("RGB", (240, 160), color).save(path)
        with patch("services.invoice_import.recognize",
                   return_value=Recognition("partial", page_count=pages, records=(candidate,) if candidate else ())):
            self.service.execute(batch, [path], retry=False, stop=Event(), progress=lambda _: None)
        return self.repo.list_entries(batch)[-1]

    def inspect(self, row, batch=None):
        return self.repo.identity_case(batch or self.batch, self.repo.key_for(row))

    def edit(self, row, batch, **fields):
        key = self.repo.key_for(row)
        current = self.repo.load_review(batch, key)
        return self.repo.save_review(batch, key, submission(current.candidate, **fields), 1, self.storage)


class IdentityWorkflowTests(WorkflowFixture):
    def test_hash_and_identity_duplicates_show_cross_profile_source(self):
        source = self.copy("base.png", "red", self.other, self.ticket())
        same = self.copy("base.png", "red", self.batch, path=self.root / "base.png")
        self.assertEqual(same["attempt_status"], "hash_duplicate")
        current, other, reason = self.inspect(same)
        self.assertEqual(current["sha256"], other["sha256"])
        self.assertIn("SHA-256", reason)
        self.assertEqual((other["batch_title"], other["profile_name"], other["held"]),
                         ("另一人员批次", "合成乙", 1))
        identity = self.copy("rerender.png", "green", self.batch, self.ticket())
        current, other, reason = self.inspect(identity)
        self.assertNotEqual(current["sha256"], other["sha256"])
        self.assertEqual(other["id"], source["id"])
        self.assertEqual(state_for(identity), "confirmed")
        self.assertIn("标识", reason)
        with self.assertRaises(ValidationError):
            self.repo.resolve_identity(self.batch, self.repo.key_for(identity), "distinct", "需要复核", source["id"])

    def test_suspected_same_identifier_cannot_be_overridden_and_duplicate_is_sticky(self):
        source = self.copy("base.png", "red", self.other, self.ticket())
        suspect = self.copy("same-number.png", "orange", self.batch, self.ticket(issued_date="2026-02-01"))
        key = self.repo.key_for(suspect)
        current, matched, reason = self.inspect(suspect)
        self.assertIn("冲突", reason)
        self.assertNotEqual(current["issued_date"], matched["issued_date"])
        with self.assertRaisesRegex(ValidationError, "理由"):
            self.repo.resolve_identity(self.batch, key, "distinct", " ", source["id"])
        with self.assertRaisesRegex(ValidationError, "不同"):
            self.repo.resolve_identity(self.batch, key, "distinct", "日期不一致", source["id"])
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_identity_decisions").fetchone()[0], 0)
        self.repo.resolve_identity(self.batch, key, "duplicate", "查看双方原件后确认同票", source["id"])
        self.assertEqual(self.repo.list_entries(self.batch)[0]["business_state"], "prohibited")
        history = self.repo.identity_history(self.batch, key)
        self.assertEqual((json.loads(history[0]["before_json"])["state"], json.loads(history[0]["after_json"])["state"]),
                         ("suspected", "confirmed"))
        self.assertTrue(history[0]["occurred_at"])
        with patch("services.invoice_import.recognize",
                   return_value=Recognition("partial", page_count=1, records=(self.ticket(2),))):
            self.service.execute(self.batch, [key.import_id], retry=True, stop=Event(), progress=lambda _: None)
        self.assertEqual(self.repo.list_entries(self.batch)[0]["duplicate_state"], "confirmed")
        amended = self.edit(self.repo.list_entries(self.batch)[0], self.batch, number=self.ticket(2).number)
        self.assertEqual(self.repo.load_review(self.batch, amended).row["business_state"], "prohibited")
        with self.db.transaction() as db:
            claims = tuple(db.execute("SELECT import_id, invoice_id FROM invoice_claims WHERE released_at IS NULL"))
        self.assertEqual([tuple(claim) for claim in claims], [(source["import_id"], source["id"])])

    def test_defer_unknown_and_distinct_after_independent_keys_are_verified(self):
        unknown = self.copy("unknown.png", "red", self.batch, self.ticket(number="", issued_date="", seller_name="",
                                                                            seller_tax_id="", total_amount=None))
        key = self.repo.key_for(unknown)
        self.assertEqual(state_for(unknown), "unknown")
        self.assertEqual(len(missing_identity(self.inspect(unknown)[0])), 4)
        self.repo.resolve_identity(self.batch, key, "defer", "向销售方核对票号")
        self.assertEqual(state_for(self.repo.list_entries(self.batch)[0]), "unknown")
        weak = self.copy("weak.png", "black", self.other, self.ticket(2, number="00000002", identity_reliable=False))
        known = self.copy("known.png", "green", self.batch, self.ticket(2, number="00000002", code="0123456789"))
        self.assertEqual(state_for(known), "suspected")
        self.edit(weak, self.other, code="1223456789")
        source = self.storage.path(weak["storage_name"])
        original = source.read_bytes()
        source.write_bytes(original + b"changed")
        with self.assertRaisesRegex(ValidationError, "内容已变化"):
            self.repo.resolve_identity(self.batch, self.repo.key_for(known), "distinct", "比对后", weak["id"])
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)
        source.write_bytes(original)
        self.repo.resolve_identity(self.batch, self.repo.key_for(known), "distinct", "核对两张纸票发票代码", weak["id"])
        resolved = self.repo.list_entries(self.batch)[-1]
        self.assertEqual(state_for(resolved), "normal")
        entry = self.repo.identity_history(self.batch, self.repo.key_for(resolved))[0]
        self.assertEqual(json.loads(entry["after_json"])["match"]["invoice_code"], "1223456789")
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_completed_cannot_release_but_draft_cancellation_releases(self):
        complete = self.copy("final.png", "red", self.other, self.ticket())
        draft = self.copy("draft.png", "green", self.batch, self.ticket(2))
        with self.db.transaction(write=True) as db:
            db.execute("UPDATE reimbursement_batches SET status='completed' WHERE id=?", (self.other,))
        with self.assertRaises(ValidationError):
            self.repo.cancel_draft(self.other)
        with self.assertRaises(ValidationError):
            self.repo.remove_import(self.other, complete["import_id"])
        self.repo.cancel_draft(self.batch)
        with self.db.transaction() as db:
            states = {item[0]: item[1] for item in db.execute("SELECT import_id, released_at FROM invoice_claims")}
        self.assertIsNone(states[complete["import_id"]])
        self.assertIsNotNone(states[draft["import_id"]])

    def test_filtered_list_comparison_dialog_and_both_read_only_previews(self):
        from app.invoice_dialog import InvoiceDialog

        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        self.copy("base.png", "red", self.other, self.ticket())
        self.copy("different.png", "green", self.batch, self.ticket(issued_date="2026-03-01"))
        self.copy("normal.png", "white", self.batch, self.ticket(3))
        window = InvoiceDialog(None, self.people.get_draft(self.batch), self.repo)
        issue = None
        try:
            window.show()
            app.processEvents()
            window.identity_filter.setCurrentIndex(window.identity_filter.findData("suspected"))
            self.assertEqual(window.table.rowCount(), 1)
            window.table.selectRow(0)
            self.assertTrue(window.issue_button.isEnabled())
            row = window.selected()
            issue = IdentityIssueDialog(window, self.batch, self.repo.key_for(row), row, self.repo, self.storage)
            self.assertIn("有差异", issue.fields[0].toPlainText())
            self.assertIn("另一人员批次", issue.fields[1].toPlainText())
            opened = []

            def read_preview():
                dialog = app.activeModalWidget()
                preview = dialog.findChild(InvoicePreview)
                opened.append((dialog.windowTitle(), preview.document.page_count))
                dialog.accept()

            for preview_button in issue.preview_buttons:
                QTimer.singleShot(30, read_preview)
                preview_button.click()
            self.assertEqual(opened, [("different.png", 1), ("base.png", 1)])
        finally:
            window.hide()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)



class ExpenseWorkflowTests(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.expenses = InvoiceExpenses(self.db)

    def categories(self, batch, rows, code, reason="测试确认分类"):
        self.expenses.set_categories(batch, {self.repo.key_for(row): category_state(row) for row in rows}, code,
                                     reason=reason)

    def test_inherited_default_follows_changes_and_manual_choice_is_retained(self):
        one = self.copy("one.png", "red", self.batch, self.ticket())
        self.assertEqual(category_state(one), (None, "default"))
        selected = self.draft("默认实验材料", self.one, "lab_materials")
        first = self.copy("first.png", "green", selected, self.ticket(2))
        second = self.copy("second.png", "white", selected, self.ticket(3))
        self.assertEqual(category_state(first), ("lab_materials", "default"))
        self.categories(selected, [second], "office_goods")
        draft = self.people.get_draft(selected)
        self.people.save_draft(DraftForm(draft.title, self.one, PaymentMethod.PERSONAL_ADVANCE, "materials_testing"),
                               original=draft)
        rows = self.repo.list_entries(selected)
        self.assertEqual(list(map(category_state, rows)), [("materials_testing", "default"), ("office_goods", "manual")])
        a = self.expenses.history(selected, self.repo.key_for(rows[0]))
        b = self.expenses.history(selected, self.repo.key_for(rows[1]))
        self.assertEqual((a[0]["previous_code"], a[0]["next_code"]), ("lab_materials", "materials_testing"))
        self.assertEqual((b[0]["previous_code"], b[0]["next_code"]), ("lab_materials", "office_goods"))
        self.assertTrue(all(row["occurred_at"] and row["reason"] for row in a + b))
        with self.assertRaisesRegex(ValidationError, "默认费用项目已变更"):
            self.expenses.set_categories(selected, {self.repo.key_for(rows[1]): category_state(rows[1])}, None,
                                         reason="恢复批次默认", expected_default="lab_materials")
        third = self.copy("third.png", "yellow", selected, self.ticket(4))
        self.assertEqual(category_state(third), ("materials_testing", "default"))

    def test_multiple_categories_and_revision_lineage_keep_product_classification(self):
        first = self.copy("first.png", "red", self.batch, self.ticket())
        second = self.copy("second.png", "green", self.batch, self.ticket(2))
        self.categories(self.batch, (first, second), "lab_materials")
        rows = self.repo.list_entries(self.batch)
        self.categories(self.batch, [rows[1]], "office_goods")
        amended = self.edit(rows[0], self.batch, seller_name="更新的销方")
        self.assertEqual(self.repo.load_review(self.batch, amended).row["expense_code"], "lab_materials")
        one, two = self.repo.list_entries(self.batch)
        self.assertEqual((one["expense_code"], two["expense_code"]), ("lab_materials", "office_goods"))
        self.assertEqual(self.repo.items(amended.record_id)[0]["product_category"], "实验材料")
        self.assertEqual(len(self.expenses.history(self.batch, amended)), 1)
        with self.db.transaction() as db:
            cols = {row[1] for row in db.execute("PRAGMA table_info(invoice_items)")}
            self.assertNotIn("expense_code", cols)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.categories(self.batch, [two], None)
        self.assertEqual(category_state(self.repo.list_entries(self.batch)[1]), (None, "default"))

    def test_classification_survives_detached_recognition(self):
        row = self.copy("first.png", "red", self.batch, self.ticket())
        self.categories(self.batch, [row], "office_goods")
        with patch("services.invoice_import.recognize",
                   return_value=Recognition("partial", page_count=1, records=(self.ticket(seller_name="不同原词"),))):
            self.service.execute(self.batch, [row["import_id"]], retry=True, stop=Event(), progress=lambda _: None)
        current = self.repo.list_entries(self.batch)[0]
        self.assertEqual((current["id"], current["expense_code"], current["comparison_result"]),
                         (row["id"], "office_goods", "different"))

    def test_failed_bulk_change_rolls_back_and_stale_choices_are_rejected(self):
        one = self.copy("first.png", "red", self.batch, self.ticket())
        two = self.copy("second.png", "green", self.batch, self.ticket(2))
        with self.db.transaction(write=True) as db:
            db.execute(f"""CREATE TRIGGER reject_test_expense BEFORE INSERT ON invoice_expense_changes
                       WHEN NEW.invoice_id={two['id']} BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        with self.assertRaises(StorageError):
            self.categories(self.batch, [one, two], "lab_materials")
        self.assertEqual([category_state(row) for row in self.repo.list_entries(self.batch)], [(None, "default")] * 2)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_expense_changes").fetchone()[0], 0)
        self.categories(self.batch, [one], "office_goods")
        with self.assertRaisesRegex(ValidationError, "刷新"):
            self.categories(self.batch, [one], "lab_materials")

    def test_desktop_filter_check_all_bulk_and_single_change(self):
        from app.invoice_dialog import InvoiceDialog
        from app.invoice_expense_dialog import InvoiceExpenseDialog
        from app.invoice_review_dialog import InvoiceReviewDialog

        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        self.copy("one.png", "red", self.batch, self.ticket())
        self.copy("two.png", "green", self.batch, self.ticket(2))
        three = self.copy("three.png", "white", self.batch, self.ticket(3))
        self.categories(self.batch, [three], "printing")
        window = InvoiceDialog(None, self.people.get_draft(self.batch), self.repo)
        try:
            window.show()
            app.processEvents()
            window.expense_filter.setCurrentIndex(window.expense_filter.findData(""))
            self.assertEqual(window.table.rowCount(), 2)
            window.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
            self.assertIn("1", window.selected_count.text())
            window.select_all.click()
            self.assertIn("2", window.selected_count.text())
            window.clear_checks.click()
            self.assertFalse(window.classify.isEnabled())
            window.select_all.click()

            def accept_category(code):
                dialog = app.activeModalWidget()
                if not isinstance(dialog, InvoiceExpenseDialog):
                    return
                dialog.category.setCurrentIndex(dialog.category.findData(code))
                dialog.save.click()

            QTimer.singleShot(30, lambda: accept_category("lab_materials"))
            window.classify.click()
            self.assertEqual(window.table.rowCount(), 0)
            window.expense_filter.setCurrentIndex(window.expense_filter.findData("lab_materials"))
            self.assertEqual(window.table.rowCount(), 2)
            window.table.selectRow(0)
            review = InvoiceReviewDialog(window, self.batch, self.repo, self.storage, self.repo.key_for(window.selected()))
            QTimer.singleShot(30, lambda: accept_category("office_goods"))
            review.expense.click()
            self.assertEqual(review.current.row["expense_code"], "office_goods")
            self.assertIn("办公用品", review.status.toPlainText())
        finally:
            window.hide()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)

    def test_word_mapping_and_database_codes_match(self):
        from config.expense_template import WORD_EXPENSE_AMOUNT_CELLS

        options = {category.code: category.label for category in self.people.list_expense_categories()}
        self.assertEqual(set(options), set(WORD_EXPENSE_AMOUNT_CELLS))
        self.assertEqual(len(set(WORD_EXPENSE_AMOUNT_CELLS.values())), 21)
        self.assertEqual(options["office_goods"], "办公用品")
        self.assertEqual(WORD_EXPENSE_AMOUNT_CELLS["materials_testing"], (10, 2))


class AmountWorkflowTests(WorkflowFixture):
    def amount_ticket(self, suffix, base, tax):
        ticket = self.ticket(suffix)
        base, tax = Decimal(base), Decimal(tax)
        line = replace(ticket.items[0], amount_excl=base, tax_amount=tax)
        return replace(ticket, printed_excl=base, printed_tax=tax, total_amount=base + tax, items=(line,))

    def use_category(self, rows, code, batch=None):
        InvoiceExpenses(self.db).set_categories(batch or self.batch,
                                                {self.repo.key_for(row): category_state(row) for row in rows},
                                                code, reason="测试费用分类")

    def test_exact_line_totals_and_published_precision(self):
        ticket = self.ticket()
        amount = invoice_amounts(ticket)
        self.assertEqual(amount.state, "verified_split")
        self.assertEqual(amount.printed, amount.lines)
        self.assertEqual(amount.differences, (Decimal(0),) * 3)
        # A rounded published line amount and the original higher-precision unit price can coexist.
        priced = replace(ticket.items[0], quantity=Decimal(3), unit_price=Decimal("3.333333333"))
        self.assertEqual(invoice_amounts(replace(ticket, items=(priced,))).state, "verified_split")
        off = replace(ticket, total_amount=Decimal("11.31"))
        self.assertEqual(invoice_amounts(off).state, "conflict")
        self.assertEqual(invoice_amounts(off).differences[2], Decimal("0.01"))
        self.assertEqual(invoice_amounts(replace(ticket, printed_tax=None)).state, "verified_total")

    def test_amount_mismatches_report_independent_deltas(self):
        ticket = self.ticket()
        for field, new, column in (("printed_excl", "10.05", 0), ("printed_tax", "1.35", 1),
                                   ("total_amount", "11.35", 2)):
            with self.subTest(field=field):
                evidence = invoice_amounts(replace(ticket, **{field: Decimal(new)}))
                self.assertEqual(evidence.state, "conflict")
                self.assertEqual(evidence.differences[column], Decimal("0.05"))
                self.assertEqual(sum(value != 0 for value in evidence.differences), 1)

    def test_missing_values_and_zero_are_distinguished(self):
        ticket = self.ticket()
        line = replace(ticket.items[0], quantity=None, unit="", amount_excl=None, tax_amount=None)
        missing = invoice_amounts(replace(ticket, items=(line,)))
        self.assertEqual(missing.state, "incomplete")
        self.assertEqual(missing.lines, (None, None, None))
        self.assertEqual(missing.differences, (None, None, None))
        self.assertEqual(missing.line_issues, ("第 1 行缺少未税金额", "第 1 行缺少税额"))
        partial = invoice_amounts(replace(ticket, items=(replace(line, tax_amount=Decimal(0)),)))
        self.assertEqual(partial.lines, (None, Decimal(0), None))
        absent = invoice_amounts(replace(ticket, total_amount=None))
        self.assertEqual((absent.printed[2], absent.lines[2], absent.differences[2]), (None, Decimal("11.30"), None))
        row = self.copy("missing.png", "red", self.batch, replace(ticket, items=(line,)))
        stored = self.repo.items(row["id"])[0]
        self.assertEqual((stored["quantity"], stored["unit"], stored["amount_excl"], stored["tax_amount"]),
                         (None, "", None, None))

    def test_negative_discount_remains_pending_and_explicit_zero_quantity_can_be_used(self):
        ticket = self.ticket()
        rebate = replace(ticket.items[0], quantity=None, unit="", amount_excl=Decimal("-2.80"), tax_amount=Decimal("-0.36"))
        negative = replace(ticket, total_amount=Decimal("8.14"), printed_excl=Decimal("7.20"), printed_tax=Decimal("0.94"),
                           items=(ticket.items[0], rebate))
        first = self.copy("discount.png", "red", self.batch, negative)
        self.assertEqual((first["amount_state"], first["business_state"]), ("verified_split", "needs_review"))
        self.assertEqual(len(self.repo.items(first["id"])), 2)
        self.assertEqual(self.repo.items(first["id"])[1]["amount_excl"], "-2.80")
        zero = self.ticket(2, items=(replace(ticket.items[0], quantity=Decimal(0)),))
        second = self.copy("zero.png", "green", self.batch, zero)
        self.assertEqual((second["amount_state"], second["business_state"]), ("verified_split", "usable"))
        self.assertEqual(self.repo.items(second["id"])[0]["quantity"], "0")
        self.assertEqual(invoice_amounts(zero).line_issues, ())

    def test_decimal_batch_totals_are_disjoint_and_update_after_edits_and_cancellation(self):
        a = self.copy("a.png", "red", self.batch, self.amount_ticket(1, "0.10", "0"))
        b = self.copy("b.png", "green", self.batch, self.amount_ticket(2, "0.20", "0"))
        c = self.copy("c.png", "blue", self.batch, self.amount_ticket(3, "0.30", "0"))
        self.use_category([a], "lab_materials")
        self.use_category([b], "office_goods")
        self.copy("pending.png", "white", self.batch, self.ticket(4, number=""))
        self.copy("unknown-amount.png", "purple", self.batch, self.ticket(5, total_amount=None))
        self.copy("duplicate.png", "yellow", self.batch, self.amount_ticket(1, "0.10", "0"))
        released = self.copy("released.png", "black", self.batch, self.amount_ticket(7, "0.60", "0"))
        self.repo.remove_import(self.batch, released["import_id"])
        summary = self.repo.amount_summary(self.batch)
        self.assertTrue(summary.balanced)
        self.assertEqual(summary.valid.amount, Decimal("0.60"))
        self.assertEqual([(code, bucket.amount) for code, _, bucket in summary.categories],
                         [("lab_materials", Decimal("0.10")), ("office_goods", Decimal("0.20"))])
        self.assertEqual(tuple(summary.groups[k].count for k in summary.groups), (2, 1, 2, 1, 1))
        self.assertEqual(summary.groups["unclassified"].amount, Decimal("0.30"))
        self.assertEqual(summary.groups["pending"].amount, Decimal("11.30"))
        self.assertEqual(summary.groups["prohibited"].amount, Decimal("0.10"))
        self.assertEqual(summary.groups["released"].amount, Decimal("0.60"))
        self.assertEqual(summary.missing, 1)
        self.use_category([c], "lab_materials")
        self.assertEqual(self.repo.amount_summary(self.batch).classified.amount, Decimal("0.60"))
        self.repo.cancel_draft(self.batch)
        cancelled = self.repo.amount_summary(self.batch)
        self.assertEqual((cancelled.status, cancelled.valid.count, cancelled.groups["released"].count),
                         ("cancelled", 0, 7))

    def test_statement_is_audited_and_cannot_waive_amount_conflict(self):
        row = self.copy("delta.png", "red", self.batch, self.ticket(total_amount=Decimal("11.31")))
        self.use_category([row], "lab_materials")
        repo = InvoiceAmountRepository(self.db)
        key = self.repo.key_for(row)
        with self.assertRaises(ValidationError):
            repo.record_amount_note(self.batch, key, " ")
        repo.record_amount_note(self.batch, key, "已见一分钱差额，交财务确认")
        evidence, notes = repo.evidence(self.batch, key)
        self.assertEqual(evidence.state, "conflict")
        self.assertEqual(json.loads(notes[0]["evidence_json"])["differences"][2], "0.01")
        self.assertTrue(notes[0]["occurred_at"])
        preflight = self.repo.preflight(self.batch, MaterialRequest(frozenset({"excel"})))
        self.assertFalse(preflight.allowed)
        self.assertTrue(any(issue.record_id == key.record_id and "不等于" in issue.message
                            for issue in preflight.issues))

    def test_preflight_requires_classification_exact_word_breakdown_and_live_claims(self):
        a = self.copy("a.png", "red", self.batch, self.amount_ticket(1, "0.10", "0"))
        b = self.copy("b.png", "green", self.batch, self.amount_ticket(2, "0.20", "0"))
        excel = MaterialRequest(frozenset({"excel"}))
        incomplete = self.repo.preflight(self.batch, excel)
        self.assertFalse(incomplete.allowed)
        self.assertEqual({item.record_id for item in incomplete.issues if "未分类" in item.message}, {a["id"], b["id"]})
        self.use_category([a], "lab_materials")
        self.use_category([b], "office_goods")
        self.assertTrue(self.repo.preflight(self.batch, excel).allowed)
        pay = PaymentDetails("测试人员", "测试银行", "0000", "0005")
        good = MaterialRequest(frozenset({"word"}), pay,
                               WordTotals(Decimal("0.30"), (("lab_materials", Decimal("0.10")),
                                                          ("office_goods", Decimal("0.20")))))
        bad = replace(good, word_totals=WordTotals(Decimal("0.30"), (("lab_materials", Decimal("0.20")),
                                                                   ("office_goods", Decimal("0.10")))))
        self.assertFalse(self.repo.preflight(self.batch, bad).allowed)
        context = self.repo.prepare_formal_generation(self.batch, good)
        self.assertEqual(context.assignments, ((a["id"], "lab_materials"), (b["id"], "office_goods")))
        with self.db.transaction(write=True) as db:
            db.execute("UPDATE invoice_claims SET released_at='simulated' WHERE invoice_id=?", (a["id"],))
        result = self.repo.preflight(self.batch, excel)
        self.assertTrue(any(x.record_id == a["id"] and x.category_code == "lab_materials" and "占用" in x.message
                            for x in result.issues))

    def test_hash_duplicate_is_reported_in_preflight_and_ui_amount_views_show_values(self):
        from app.invoice_dialog import InvoiceDialog
        from app.invoice_amount_dialog import BatchAmountDialog, InvoiceAmountDialog

        one = self.copy("one.png", "red", self.batch, self.ticket())
        self.use_category([one], "lab_materials")
        same = self.copy("one.png", "red", self.batch, path=self.root / "one.png")
        result = self.repo.preflight(self.batch, MaterialRequest(frozenset({"excel"})))
        self.assertTrue(any(issue.import_id == same["import_id"] and "重复" in issue.message for issue in result.issues))
        self.assertFalse(result.allowed)
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        window = InvoiceDialog(None, self.people.get_draft(self.batch), self.repo)
        try:
            window.show()
            app.processEvents()
            results = []

            def check_dialog():
                dialog = app.activeModalWidget()
                if isinstance(dialog, BatchAmountDialog):
                    results.append((dialog.statuses.item(0, 2).text(), dialog.statuses.item(4, 2).text()))
                if isinstance(dialog, InvoiceAmountDialog):
                    results.append((dialog.table.item(2, 1).text(), dialog.table.item(2, 3).text()))
                dialog.accept()

            QTimer.singleShot(30, check_dialog)
            window.batch_amounts.click()
            window.table.selectRow(0)
            QTimer.singleShot(30, check_dialog)
            window.check_amount.click()
            self.assertEqual(results, [("11.30", "—"), ("11.30", "0.00")])
        finally:
            window.hide()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


class WorkflowMigrationTests(WorkflowFixture):
    tables = ("profiles", "reimbursement_batches", "buyer_setting_versions", "invoice_files", "invoice_attempts",
              "invoice_records", "invoice_items", "invoice_claims", "invoice_review_edits")

    def prepare_v5(self):
        from hashlib import sha256

        batch = self.draft("迁移草稿", self.one, "lab_materials")
        self.copy("example.png", "red", self.other, self.ticket(2))
        row = self.copy("fixture.png", "green", batch, self.ticket())
        revised = self.edit(row, batch, seller_name="修订版销方")
        with self.db.transaction(write=True) as db:
            db.execute("UPDATE reimbursement_batches SET status='completed' WHERE id=?", (self.other,))
            for name in ("batch_history_events", "invoice_amount_notes", "invoice_expense_changes", "invoice_identity_decisions"):
                db.execute(f"DROP TABLE {name}")
            db.execute("PRAGMA user_version=5")
            before = self.snapshot(db)
        original = self.storage.path(row["storage_name"])
        return batch, revised, before, original, sha256(original.read_bytes()).hexdigest()

    def snapshot(self, connection):
        return {table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in self.tables}

    def inspect_backup(self, before):
        from contextlib import closing
        import sqlite3

        backup, = (self.db.path.parent / "migration-backups").glob("pre-v5-to-v6-*.sqlite3")
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(self.snapshot(db), before)

    def test_upgrade_preserves_v5_records_and_both_active_claims(self):
        from hashlib import sha256

        from database.migrations import MIGRATIONS

        batch, revised, before, original, digest = self.prepare_v5()
        with patch("database.connection.MIGRATIONS", MIGRATIONS[:6]):
            self.db.initialize()
        self.inspect_backup(before)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(self.snapshot(db), before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 2)
        self.assertEqual(sha256(original.read_bytes()).hexdigest(), digest)
        self.assertEqual(self.repo.load_review(batch, revised).row["expense_source"], "default")
        self.assertEqual(len(self.repo.history(batch, revised)), 1)

    def test_v6_rollback_keeps_schema_data_and_backup(self):
        from database.migrations import MIGRATIONS
        import sqlite3

        _, _, before, _, _ = self.prepare_v5()

        def fail(connection):
            MIGRATIONS[5](connection)
            connection.execute("UPDATE invoice_claims SET released_at='should roll back'")
            raise sqlite3.OperationalError("test migration rollback")

        with patch("database.connection.MIGRATIONS", (*MIGRATIONS[:5], fail)), self.assertRaises(StorageError):
            self.db.initialize()
        self.inspect_backup(before)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(self.snapshot(db), before)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='invoice_identity_decisions'").fetchone())
