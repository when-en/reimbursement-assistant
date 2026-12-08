from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from app.invoice_preview import InvoicePreview
from app.invoice_review_dialog import InvoiceReviewDialog
from core.formal_invoice import MaterialRequest
from core.invoice_review import FIELD_LABELS, LINE_LABELS, LineEdit, ReviewSubmission
from core.invoices import Candidate, InvoiceLine, Recognition
from core.models import DraftForm, PaymentMethod, ProfileForm, StorageError, ValidationError
from database.buyer_settings import BuyerSettingsRepository
from database.connection import Database
from database.invoice_review_repository import InvoiceReviewRepository
from database.migrations import MIGRATIONS
from database.repository import Repository
from services.invoice_import import InvoiceImportService
from services.invoice_preview import InvoicePreviewFile
from storage.invoice_files import InvoiceStorage


def string(value):
    return "" if value is None else str(value)


def submission(candidate, **changes):
    fields = {name: string(getattr(candidate, name)) for name in FIELD_LABELS}
    fields.update(changes)
    lines = tuple(LineEdit({name: string(getattr(line, name)) for name in LINE_LABELS}, index)
                  for index, line in enumerate(candidate.items, 1))
    return ReviewSubmission(fields, lines, True)


class InvoiceReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(self.root / "app" / "reimbursements.sqlite3")
        self.db.initialize()
        repo = Repository(self.db)
        one = repo.save_profile(ProfileForm("测试人员甲"))
        two = repo.save_profile(ProfileForm("测试人员乙"))
        self.batch = repo.save_draft(DraftForm("合成测试", one, PaymentMethod.PERSONAL_ADVANCE, "lab_materials"))
        self.other = repo.save_draft(DraftForm("另一草稿", two, PaymentMethod.PERSONAL_ADVANCE))
        buyer = BuyerSettingsRepository(self.db)
        buyer.save("示例购方", "TEST0001", "办公耗材", original=buyer.current())
        self.repo = InvoiceReviewRepository(self.db)
        self.storage = InvoiceStorage(self.db.path.parent / "invoices")
        self.service = InvoiceImportService(self.repo, self.storage)

    @staticmethod
    def dispose_window(window):
        window.hide()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)

    def image(self, name, color):
        path = self.root / name
        Image.new("RGB", (240, 180), color).save(path)
        return path

    def two_pages(self, name="source.pdf"):
        path = self.root / name
        one = Image.new("RGB", (480, 360), "white")
        two = Image.new("RGB", (480, 360), "lightgray")
        one.save(path, save_all=True, append_images=[two])
        return path

    @staticmethod
    def ticket(suffix=1, **changes):
        line = InvoiceLine(1, "识别原词", "连接线", "", "件", Decimal(1), None, Decimal("10.00"),
                           "13%", Decimal("1.30"), {"name": "识别原词"})
        return replace(Candidate(
            1, 1, "partial", number=f"26000000000000000{suffix:03d}", buyer_name="示例购方", buyer_tax_id="TEST0001",
            seller_name="示例销方", issued_date="2026-11-29", identity_reliable=True,
            total_amount=Decimal("11.30"), printed_excl=Decimal("10.00"), printed_tax=Decimal("1.30"),
            items=(line,),
        ), **changes)

    def import_with(self, path, *tickets, batch=None, pages=1):
        batch = batch or self.batch
        if tickets:
            with patch("services.invoice_import.recognize", return_value=Recognition("partial", page_count=pages,
                                                                                     records=tickets)):
                self.service.execute(batch, [path], retry=False, stop=Event(), progress=lambda _: None)
        else:
            self.service.execute(batch, [path], retry=False, stop=Event(), progress=lambda _: None)
        return self.repo.keys(batch)

    def current(self, key, batch=None):
        return self.repo.load_review(batch or self.batch, key)

    def save(self, key, draft, *, pages=1, batch=None):
        return self.repo.save_review(batch or self.batch, key, draft, pages, self.storage)

    def test_pdf_and_image_preview_is_read_only(self):
        for path in (self.two_pages(), self.image("test.jpg", "blue"), self.image("test.png", "red")):
            before = sha256(path.read_bytes()).digest()
            document = InvoicePreviewFile(path)
            first = document.render(1, 1, 0)
            rotated = document.render(1, 1.5, 1)
            self.assertGreater(rotated.height, rotated.width)
            if path.suffix == ".pdf":
                self.assertEqual(document.page_count, 2)
                self.assertNotEqual(first.getpixel((100, 100)), document.render(2, 1, 0).getpixel((100, 100)))
            else:
                self.assertEqual(document.page_count, 1)
            self.assertEqual(sha256(path.read_bytes()).digest(), before)

    def test_preview_preserves_pixel_density_and_fits_portrait_page(self):
        source = self.root / "portrait.png"
        Image.new("RGB", (600, 900), "white").save(source)
        view = InvoicePreview()
        self.addCleanup(self.dispose_window, view)
        view.resize(480, 400)
        view.show()
        self.app.processEvents()
        ratio = view.scroll.viewport().devicePixelRatioF()
        view.show_document(InvoicePreviewFile(source))
        pixmap = view.canvas.pixmap()
        self.assertAlmostEqual(pixmap.devicePixelRatio(), ratio)
        self.assertLessEqual(abs(pixmap.width() - ratio * view.canvas.width()), 1)
        self.assertLessEqual(view.canvas.width(), view.scroll.viewport().width())
        self.assertGreater(view.canvas.height(), view.scroll.viewport().height())
        displayed_width = view.canvas.width()
        view.fit.click()
        self.assertLessEqual(view.canvas.height(), view.scroll.viewport().height())
        self.assertLess(view.canvas.width(), displayed_width)
        view.fit_width.click()
        self.assertEqual(view.canvas.width(), displayed_width)
        view.plus.click()
        self.assertGreater(view.canvas.width(), displayed_width)

    def test_save_header_lines_add_remove_and_preserve_original(self):
        base = self.ticket()
        dropped = replace(base.items[0], product_name="错误行", quantity=None, amount_excl=None, tax_amount=None)
        base = replace(base, items=(*base.items, dropped))
        [key] = self.import_with(self.image("one.png", "white"), base)
        draft = submission(self.current(key).candidate, buyer_name="示例购方", seller_name="核对后的销方")
        first = replace(draft.lines[0], values=dict(draft.lines[0].values, specification="修订规格", unit_price=""))
        added = LineEdit(dict(first.values, product_name="新增商品", quantity="", amount_excl="", tax_amount=""))
        new = self.save(key, replace(draft, lines=(first, added)))
        entry = self.current(new)
        self.assertEqual(entry.candidate.seller_name, "核对后的销方")
        self.assertEqual(entry.candidate.items[0].specification, "修订规格")
        self.assertIsNone(entry.candidate.items[0].unit_price)
        self.assertIsNone(entry.candidate.items[1].amount_excl)
        self.assertEqual(entry.row["amount_state"], "incomplete")
        self.assertEqual(self.repo.keys(self.batch), [new])
        self.assertEqual(self.repo.items(key.record_id)[1]["product_name"], "错误行")
        [(created, before, after, links)] = self.repo.history(self.batch, new)
        self.assertTrue(created)
        self.assertEqual(before.items[1].product_name, "错误行")
        self.assertEqual(after.items[1].product_name, "新增商品")
        self.assertEqual(links, [1, None])
        with self.assertRaisesRegex(ValidationError, "已变更"):
            self.save(key, draft)

    def test_manually_enter_scan_and_revalidate_strict_buyer(self):
        source = self.image("scan.png", "yellow")
        [key] = self.import_with(source)
        self.assertIsNone(key.record_id)
        self.assertEqual(self.current(key).row["attempt_status"], "ocr")
        typed = submission(self.ticket(), buyer_tax_id="OTHER")
        typed = replace(typed, lines=(replace(typed.lines[0], previous_line=None),))
        with self.assertRaisesRegex(ValidationError, "对照原件"):
            self.save(key, replace(typed, confirmed=False))
        first = self.save(key, typed)
        self.assertEqual(self.current(first).row["business_state"], "prohibited")
        second = self.save(first, submission(self.current(first).candidate, buyer_tax_id="TEST0001"))
        entry = self.current(second)
        self.assertEqual((entry.row["buyer_state"], entry.row["amount_state"], entry.row["business_state"]),
                         ("matched", "verified_split", "usable"))
        self.assertEqual(len(self.repo.history(self.batch, second)), 2)
        self.assertEqual(self.repo.prepare_formal_generation(
            self.batch, MaterialRequest(frozenset({"excel"}))).record_ids, (second.record_id,))

    def test_used_identity_cannot_be_taken_and_prior_claim_survives(self):
        [occupied] = self.import_with(self.image("other.jpg", "blue"), self.ticket(2), batch=self.other)
        [own] = self.import_with(self.image("own.png", "red"), self.ticket(1))
        new = self.save(own, submission(self.current(own).candidate, number=self.ticket(2).number))
        self.assertEqual(self.current(new).row["duplicate_state"], "confirmed")
        self.assertEqual(self.current(new).row["business_state"], "prohibited")
        self.assertEqual(self.current(new).row["matched_invoice_id"], occupied.record_id)
        with self.db.transaction() as conn:
            claims = dict(conn.execute("SELECT import_id, identity_key FROM invoice_claims WHERE released_at IS NULL"))
        self.assertEqual(claims, {occupied.import_id: self.ticket(2).identity_key, own.import_id: self.ticket(1).identity_key})
        with self.assertRaises(ValidationError):
            self.repo.prepare_formal_generation(self.batch, MaterialRequest(frozenset({"excel"})))

    def test_reliable_correction_releases_only_superseded_key(self):
        path = self.two_pages()
        second = self.ticket(2, page_start=2, page_end=2,
                             items=(replace(self.ticket(2).items[0], source_page=2),))
        one, two = self.import_with(path, self.ticket(), second, pages=2)
        new = self.save(one, submission(self.current(one).candidate, number=self.ticket(3).number), pages=2)
        self.assertEqual(self.repo.keys(self.batch), [new, two])
        with self.db.transaction() as conn:
            active = dict(conn.execute("SELECT identity_key, invoice_id FROM invoice_claims WHERE released_at IS NULL"))
        self.assertEqual(active, {self.ticket(3).identity_key: new.record_id, self.ticket(2).identity_key: two.record_id})
        self.repo.cancel_draft(self.batch)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM invoice_review_edits").fetchone()[0], 1)

    def test_recheck_keeps_manual_and_audits_compare_decision(self):
        base = self.ticket()
        [key] = self.import_with(self.image("source.jpg", "blue"), base)
        revised = self.save(key, submission(self.current(key).candidate, seller_name="核对后的销方"))
        with patch("services.invoice_import.recognize", return_value=Recognition("partial", page_count=1, records=(base,))):
            self.service.execute(self.batch, [key.import_id], retry=True, stop=Event(), progress=lambda _: None)
        row = self.current(revised).row
        self.assertEqual(row["comparison_result"], "different")
        self.assertEqual(row["business_state"], "needs_review")
        self.assertEqual(self.current(revised).candidate.seller_name, "核对后的销方")
        readback = self.repo.comparison(self.batch, revised)[1][0]
        self.assertEqual(readback.seller_name, base.seller_name)
        with self.assertRaisesRegex(ValidationError, "差异"):
            self.repo.prepare_formal_generation(self.batch, MaterialRequest(frozenset({"excel"})))
        self.repo.keep_manual(self.batch, revised, row["comparison_id"])
        self.assertEqual(self.current(revised).row["business_state"], "usable")
        with self.db.transaction() as conn:
            self.assertTrue(conn.execute("SELECT acknowledged_at FROM invoice_review_comparisons").fetchone()[0])

    def test_amount_mismatch_and_wrong_page_cannot_pass(self):
        base = self.ticket()
        [key] = self.import_with(self.two_pages(), base, pages=2)
        draft = submission(self.current(key).candidate, total_amount="11.31")
        bad = replace(draft.lines[0], values=dict(draft.lines[0].values, source_page="2"))
        with self.assertRaisesRegex(ValidationError, "关联"):
            self.save(key, replace(draft, lines=(bad,)), pages=2)
        revised = self.save(key, draft, pages=2)
        self.assertEqual(self.current(revised).row["amount_state"], "conflict")
        with self.assertRaisesRegex(ValidationError, "金额"):
            self.repo.prepare_formal_generation(self.batch, MaterialRequest(frozenset({"excel"})))

    def test_review_navigation_keeps_unsaved_edits_and_page_is_independent(self):
        path = self.two_pages()
        one, two = self.import_with(path, self.ticket(), self.ticket(2, page_start=2, page_end=2), pages=2)
        dialog = InvoiceReviewDialog(None, self.batch, self.repo, self.storage, one)
        self.addCleanup(self.dispose_window, dialog)
        dialog.show()
        self.app.processEvents()
        self.assertTrue(dialog.preview_ready)
        dialog.preview.next.click()
        self.assertEqual(dialog.preview.page, 2)
        self.assertEqual(dialog.current.key, one)
        dialog.preview.rotate.click()
        self.assertEqual(dialog.preview.turns, 1)
        dialog.fields["seller_name"].setText("未保存")

        def choose(text):
            prompt = self.app.activeModalWidget()
            if isinstance(prompt, QMessageBox):
                next(button for button in prompt.buttons() if button.text() == text).click()

        QTimer.singleShot(10, lambda: choose("继续编辑"))
        dialog.next.click()
        self.assertEqual(dialog.current.key, one)
        self.assertEqual(dialog.fields["seller_name"].text(), "未保存")
        dialog.confirm.setChecked(True)
        QTimer.singleShot(10, lambda: choose("保存并继续"))
        dialog.next.click()
        self.assertEqual(dialog.current.key, two)
        self.assertEqual(self.current(self.repo.keys(self.batch)[0]).candidate.seller_name, "未保存")

    def test_next_pending_skips_usable_invoices_and_preflight_focus_selects_amount_cell(self):
        first = self.ticket()
        second = self.ticket(2, page_start=2, page_end=2,
                             items=(replace(first.items[0], source_page=2, amount_excl=None),))
        one, two = self.import_with(self.two_pages(), first, second, pages=2)
        dialog = InvoiceReviewDialog(None, self.batch, self.repo, self.storage, one)
        self.addCleanup(self.dispose_window, dialog)
        dialog.show()
        self.app.processEvents()
        dialog.next_pending.click()
        self.assertEqual(dialog.current.key, two)
        self.assertEqual(dialog.preview.page, 2)
        dialog.focus_problem("第 1 行未税金额缺失。")
        self.app.processEvents()
        self.assertEqual((dialog.table.currentRow(), dialog.table.currentColumn()),
                         (0, list(LINE_LABELS).index("amount_excl")))
        self.assertIn("未税金额缺失", dialog.feedback.text())
        dialog.next_pending.click()
        self.assertEqual(dialog.current.key, two)
        self.assertIn("没有其他待核对", dialog.feedback.text())

    def test_preview_wheel_zoom_and_drag_pan(self):
        path = self.root / "poster.png"
        Image.new("RGB", (600, 900), "white").save(path)
        view = InvoicePreview()
        self.addCleanup(self.dispose_window, view)
        view.resize(520, 420)
        view.show()
        self.app.processEvents()
        view.show_document(InvoicePreviewFile(path))
        viewport = view.scroll.viewport()
        visible = viewport.rect().center()
        wheel = QWheelEvent(QPointF(visible), QPointF(viewport.mapToGlobal(visible)), QPoint(), QPoint(0, 240),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
                            Qt.ScrollPhase.ScrollUpdate, False)
        before = view.canvas.width()
        QApplication.sendEvent(viewport, wheel)
        self.assertGreater(view.canvas.width(), before)
        start = viewport.mapToGlobal(QPoint(100, 100))
        anchor = view.canvas.mapFromGlobal(start)
        offset = view.scroll.verticalScrollBar().value()
        QTest.mousePress(view.canvas, Qt.MouseButton.LeftButton, pos=anchor)
        QTest.mouseMove(view.canvas, anchor - QPoint(0, 30))
        self.assertGreater(view.scroll.verticalScrollBar().value(), offset)
        QTest.mouseRelease(view.canvas, Qt.MouseButton.LeftButton)
        self.assertIsNone(view.drag_position)

    def test_review_ui_edits_and_reopens_goods(self):
        [key] = self.import_with(self.image("one.png", "blue"), self.ticket())
        dialog = InvoiceReviewDialog(None, self.batch, self.repo, self.storage, key)
        self.addCleanup(self.dispose_window, dialog)
        dialog.show()
        self.app.processEvents()
        dialog.table.item(0, 1).setText("通过界面修改")
        dialog.add_line.click()
        dialog.table.item(1, 0).setText("手工新增")
        dialog.table.item(1, 9).setText("生物试剂")
        dialog.confirm.setChecked(True)
        dialog.save.click()
        new = dialog.current.key
        self.assertNotEqual(new, key)
        reopened = InvoiceReviewDialog(None, self.batch, self.repo, self.storage, new)
        self.addCleanup(self.dispose_window, reopened)
        self.assertEqual(reopened.table.item(0, 1).text(), "通过界面修改")
        self.assertEqual(reopened.table.item(1, 9).text(), "生物试剂")
        reopened.table.selectRow(1)
        reopened.remove_line.click()
        reopened.confirm.setChecked(True)
        reopened.save.click()
        self.assertEqual(reopened.table.rowCount(), 1)
        history = self.repo.history(self.batch, reopened.current.key)
        self.assertEqual(len(history[0][1].items), 2)
        self.assertEqual(history[0][3], [1])

    def test_changed_managed_file_blocks_a_manual_save(self):
        [key] = self.import_with(self.image("before.png", "white"), self.ticket())
        current = self.current(key)
        path = self.storage.path(current.row["storage_name"])
        Image.new("RGB", (240, 180), "purple").save(path)
        with self.assertRaisesRegex(ValidationError, "内容已变化"):
            self.save(key, submission(current.candidate))
        self.assertEqual(self.repo.keys(self.batch), [key])
        self.assertEqual(self.repo.history(self.batch, key), [])

    def v4_database(self):
        old = Database(self.root / "v4" / "old.sqlite3")
        old.path.parent.mkdir()
        with old.transaction(write=True) as conn:
            for migrate in MIGRATIONS[:4]:
                migrate(conn)
            conn.execute("PRAGMA user_version = 4")
            conn.execute("INSERT INTO profiles (id, name, employee_student_id) VALUES (1, '迁移测试', '0007')")
            conn.execute("""INSERT INTO reimbursement_batches
                         (id, title, profile_id, payment_method, created_at, updated_at)
                         VALUES (1, '旧草稿', 1, 'personal_advance', 'time', 'time')""")
            conn.execute("""INSERT INTO invoice_files
                         (id, sha256, original_name, extension, byte_size, storage_name, created_at, source_batch_id)
                         VALUES (1, ?, 'legacy.pdf', 'pdf', 20, 'stored.pdf', 'time', 1)""", ("a" * 64,))
            conn.execute("""INSERT INTO invoice_jobs (id, batch_id, kind, state, required_buyer, total_inputs, started_at)
                         VALUES (1, 1, 'import', 'finished', '', 1, 'time')""")
            conn.execute("""INSERT INTO invoice_imports (id, batch_id, file_id, input_name, state, imported_at)
                         VALUES (1, 1, 1, 'legacy.pdf', 'active', 'time')""")
            conn.execute("INSERT INTO invoice_attempts (id, job_id, import_id, status) VALUES (1, 1, 1, 'recognized')")
            conn.execute("UPDATE invoice_imports SET current_attempt_id=1 WHERE id=1")
            conn.execute("""INSERT INTO invoice_records (id, attempt_id, page_start, page_end, invoice_type,
                         invoice_number, invoice_code, digital_number, issued_date, seller_name, seller_tax_id,
                         buyer_name, buyer_tax_id, total_amount, status, duplicate_state, detail, identity_key,
                         seller_name_key, seller_tax_key)
                         VALUES (1, 1, 1, 1, '', '00000001', '0123456789', '', '', '', '', '', '', '5.00',
                                 'recognized', 'normal', '', 'legacy:0123456789:00000001', '', '')""")
            conn.execute("""INSERT INTO invoice_items (invoice_id, line_number, source_page, raw_name, product_name,
                         specification, unit, quantity, amount_excl, tax_rate, tax_amount)
                         VALUES (1, 1, 1, '旧商品', '旧商品', '', '件', '1', '5.00', '', '0.00')""")
            conn.execute("""INSERT INTO invoice_claims (identity_key, import_id, invoice_id, claimed_at)
                         VALUES ('legacy:0123456789:00000001', 1, 1, 'time')""")
            return old, self.v4_rows(conn)

    @staticmethod
    def v4_rows(conn):
        columns = {
            "profiles": "id, name, employee_student_id",
            "reimbursement_batches": "id, title, profile_id, payment_method, status",
            "invoice_files": "id, sha256, storage_name, source_batch_id",
            "invoice_imports": "id, batch_id, file_id, current_attempt_id, state",
            "invoice_records": "id, attempt_id, invoice_number, total_amount",
            "invoice_items": "invoice_id, line_number, product_name, quantity, amount_excl, tax_amount",
            "invoice_claims": "identity_key, import_id, invoice_id, released_at",
        }
        return {table: [tuple(row) for row in conn.execute(f"SELECT {fields} FROM {table}")]
                for table, fields in columns.items()}

    def assert_database(self, conn, version, previous):
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.v4_rows(conn), previous)
        self.assertEqual(conn.execute(
            "SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)

    def assert_backup(self, old, previous):
        [backup] = (old.path.parent / "migration-backups").glob("pre-v4-to-v5-*.sqlite3")
        with closing(sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True)) as conn:
            self.assert_database(conn, 4, previous)

    def test_review_upgrade_has_backup_and_keeps_v4_data(self):
        old, previous = self.v4_database()
        with patch("database.connection.MIGRATIONS", MIGRATIONS[:5]):
            old.initialize()
        self.assert_backup(old, previous)
        with old.transaction() as conn:
            self.assert_database(conn, 5, previous)
            self.assertEqual(conn.execute("SELECT product_category, capacity FROM invoice_items").fetchone()[:],
                             ("", None))
            self.assertEqual(conn.execute("SELECT count(*) FROM invoice_review_edits").fetchone()[0], 0)

    def test_v5_migration_failure_rolls_back_schema_rows_and_occupancy(self):
        old, previous = self.v4_database()

        def migration_with_failure(conn):
            MIGRATIONS[4](conn)
            conn.execute("UPDATE profiles SET name='不应保留'")
            conn.execute("UPDATE invoice_claims SET released_at='不应保留'")
            raise sqlite3.OperationalError("injected migration failure")

        with patch("database.connection.MIGRATIONS", (*MIGRATIONS[:4], migration_with_failure)):
            with self.assertRaises(StorageError):
                old.initialize()
        self.assert_backup(old, previous)
        with old.transaction() as conn:
            self.assert_database(conn, 4, previous)
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='invoice_review_edits'").fetchone())
            self.assertNotIn("capacity", {row[1] for row in conn.execute("PRAGMA table_info(invoice_items)")})
