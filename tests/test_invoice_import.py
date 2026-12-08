from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from PIL import Image

from core.invoices import Candidate, InvoiceLine, Recognition
from core.models import DraftForm, PaymentMethod, ProfileForm, StorageError, ValidationError
from database.connection import Database
from database.invoice_repository import InvoiceRepository
from database.migrations import migrate_to_1, migrate_to_2
from database.repository import Repository
from services.invoice_import import InvoiceImportService
from services.recognition import recognize
from storage.invoice_files import InvoiceStorage


class InvoiceImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = Database(self.root / "data" / "reimbursements.sqlite3")
        self.database.initialize()
        profiles = Repository(self.database)
        first = profiles.save_profile(ProfileForm("测试甲", "0001"))
        second = profiles.save_profile(ProfileForm("测试乙", "0002"))
        self.batch1 = profiles.save_draft(DraftForm("草稿一", first, PaymentMethod.PERSONAL_ADVANCE))
        self.batch2 = profiles.save_draft(DraftForm("草稿二", second, PaymentMethod.DIRECT_TO_VENDOR))
        self.repo = InvoiceRepository(self.database)
        self.storage = InvoiceStorage(self.database.path.parent / "invoices")
        self.service = InvoiceImportService(self.repo, self.storage)

    def image(self, file: str, color="white") -> Path:
        path = self.root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (12, 16), color).save(path)
        return path

    def ticket(self, **kwargs) -> Candidate:
        line = InvoiceLine(1, "商品", "商品", "规格", "件", Decimal("1.125"),
                           Decimal("4.001234567"), Decimal("10.00"), "13%", Decimal("1.30"))
        base = Candidate(1, 1, "recognized", number="26000000000000000001",
                         issued_date="2026-11-29", seller_name="测试商家", seller_tax_id="TEST-001",
                         buyer_name="测试单位", amount_excl=Decimal("10.00"), tax_amount=Decimal("1.30"),
                         total_amount=Decimal("11.30"), identity_reliable=True, items=(line, line))
        return replace(base, **kwargs)

    def run_import(self, batch, paths, *, retry=False, update=lambda state: None, stop=None):
        return self.service.execute(batch, paths, retry=retry, stop=stop or Event(), progress=update)

    def test_bulk_removal_is_atomic_and_keeps_managed_originals(self):
        self.run_import(self.batch1, [self.image("first.png", "red"), self.image("second.png", "blue")])
        self.run_import(self.batch2, [self.image("other.png", "green")])
        first, second = self.repo.list_entries(self.batch1)
        other, = self.repo.list_entries(self.batch2)
        with self.assertRaisesRegex(ValidationError, "不属于"):
            self.repo.remove_imports(self.batch1, [first["import_id"], other["import_id"]])
        self.assertEqual(len(self.repo.list_entries(self.batch1)), 2)
        self.repo.remove_imports(self.batch1, [first["import_id"], second["import_id"], first["import_id"]])
        self.assertFalse(self.repo.list_entries(self.batch1))
        self.assertEqual(len(self.repo.list_entries(self.batch2)), 1)
        self.assertTrue(all(self.storage.path(row["storage_name"]).is_file() for row in (first, second)))
        with self.database.transaction() as connection:
            rows = connection.execute("SELECT import_id FROM invoice_events WHERE action='remove_import' ORDER BY id").fetchall()
            self.assertEqual([row[0] for row in rows], [first["import_id"], second["import_id"]])

    def test_v2_backup_and_migration_preserve_profiles_and_drafts(self):
        old = Database(self.root / "old.sqlite3")
        with old.transaction(write=True) as connection:
            migrate_to_1(connection)
            migrate_to_2(connection)
            connection.execute("PRAGMA user_version = 2")
        repo = Repository(old)
        owner = repo.save_profile(ProfileForm("旧档案", "00042", bank_name="测试银行",
                                              new_card_number="000011112222"))
        draft = repo.save_draft(DraftForm("旧草稿", owner, PaymentMethod.PERSONAL_ADVANCE))
        old.initialize()
        backup, = (self.root / "migration-backups").glob("pre-v2-to-v7-*.sqlite3")
        with closing(sqlite3.connect(backup)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("SELECT employee_student_id FROM profiles").fetchone()[0], "00042")
            self.assertEqual(connection.execute("SELECT title FROM reimbursement_batches").fetchone()[0], "旧草稿")
        self.assertEqual(repo.get_draft(draft).profile_id, owner)
        self.assertEqual(repo.list_profiles()[0].masked_card_number, "•••• 2222")
        with old.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_failed_backup_leaves_old_database_untouched(self):
        old = Database(self.root / "old.sqlite3")
        with old.transaction(write=True) as connection:
            migrate_to_1(connection)
            migrate_to_2(connection)
            connection.execute("PRAGMA user_version = 2")
        with patch("database.connection.save_migration_backup", side_effect=OSError):
            with self.assertRaisesRegex(StorageError, "备份"):
                old.initialize()
        with old.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name='invoice_files'"
            ).fetchone())

    def test_copy_hashed_original_and_record_invalid_inputs(self):
        source = self.image("input/发票.png")
        self.image("input/附图.jpeg", "blue")
        (source.parent / "说明.txt").write_text("fixture", encoding="utf-8")
        (source.parent / "空子目录").mkdir()
        original = source.read_bytes()
        progress = []
        result = self.run_import(self.batch1, [source.parent], update=progress.append)
        self.assertEqual((result.total_files, result.processed_files, result.failed, result.review), (4, 4, 4, 2))
        self.assertEqual(progress[0].processed_files, 0)
        self.assertEqual(progress[-1].processed_files, 4)
        self.assertEqual([event.processed_files for event in progress],
                         sorted(event.processed_files for event in progress))
        statuses = {entry["input_name"]: entry["attempt_status"] for entry in self.repo.list_entries(self.batch1)}
        self.assertEqual(statuses, {"发票.png": "ocr", "附图.jpeg": "ocr",
                                    "说明.txt": "rejected", "空子目录": "rejected"})
        with self.database.transaction() as connection:
            row = connection.execute("SELECT * FROM invoice_files WHERE original_name = '发票.png'").fetchone()
            self.assertEqual(row["sha256"], sha256(original).hexdigest())
            self.assertEqual(row["byte_size"], len(original))
            self.assertEqual(row["extension"], "png")
            self.assertEqual(row["source_batch_id"], self.batch1)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.storage.path(row["storage_name"]).read_bytes(), original)

    def test_database_failure_cleans_staged_and_published_files(self):
        path = self.image("invoice.png")
        job = self.repo.start_job(self.batch1, "import", 1)
        with self.storage.stage(path, Event()) as staged:
            with patch.object(self.repo, "_add_attempt", side_effect=StorageError("模拟数据库写入失败")):
                with self.assertRaises(StorageError):
                    self.repo.register(self.batch1, job, staged, self.storage)
        self.assertEqual(list(self.storage.directory.iterdir()), [])
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_files").fetchone()[0], 0)

    def test_file_recovery_preserves_unregistered_original_in_quarantine(self):
        self.storage.directory.mkdir(parents=True)
        stranded = self.storage.path("a" * 32 + ".png")
        stranded.write_bytes(b"interrupted complete copy")
        self.repo.recover_orphans(self.storage)
        self.assertFalse(stranded.exists())
        recovered, = (self.storage.directory / "orphaned").iterdir()
        self.assertEqual(recovered.read_bytes(), b"interrupted complete copy")

    def test_hash_duplicate_cross_batch_and_same_name_different_bytes(self):
        path = self.image("first/发票.png")
        rename = self.root / "改名.png"
        rename.write_bytes(path.read_bytes())
        other = self.image("second/发票.png", "blue")
        cases = self.run_import(self.batch1, [path, rename])
        self.assertEqual(cases.confirmed, 1)
        self.assertEqual(self.run_import(self.batch2, [rename, other]).confirmed, 1)
        entries = self.repo.list_entries(self.batch2)
        self.assertEqual([row["attempt_status"] for row in entries], ["hash_duplicate", "ocr"])
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_files").fetchone()[0], 2)

    def test_same_identity_and_decimal_fields_across_changed_files_and_people(self):
        paths = [self.image("first.png"), self.image("second.png", "red")]
        result = Recognition("recognized", page_count=1, records=(self.ticket(),))
        other_result = replace(result, records=(self.ticket(total_amount=Decimal("11.3")),))
        with patch("services.invoice_import.recognize", side_effect=[result, other_result]):
            self.run_import(self.batch1, [paths[0]])
            counters = self.run_import(self.batch2, [paths[1]])
        self.assertEqual((counters.invoices, counters.recognized, counters.confirmed), (1, 1, 1))
        row1, = self.repo.list_entries(self.batch1)
        row2, = self.repo.list_entries(self.batch2)
        self.assertEqual(row2["duplicate_state"], "confirmed")
        self.assertEqual(row2["matched_invoice_id"], row1["id"])
        self.assertEqual(row1["digital_number"], "26000000000000000001")
        self.assertEqual(row1["total_amount"], "11.30")
        self.assertEqual([item["unit_price"] for item in self.repo.items(row1["id"])],
                         ["4.001234567", "4.001234567"])

    def test_conflicting_strong_key_weak_match_and_distinct_codes(self):
        candidates = (
            self.ticket(number="00001234", code="0123456789"),
            self.ticket(number="00001234", code="0123456789", seller_tax_id="DIFFERENT"),
            self.ticket(number="00001234", code="1123456789"),
            self.ticket(number="00001234", code=""),
            self.ticket(number="", code="", seller_name="无关联", seller_tax_id="OTHER"),
        )
        paths = [self.image(f"{index}.jpg", (index * 35, 10, 80)) for index in range(len(candidates))]
        with patch("services.invoice_import.recognize", side_effect=[
            Recognition("recognized", page_count=1, records=(candidate,)) for candidate in candidates
        ]):
            self.run_import(self.batch1, [paths[0]])
            result = self.run_import(self.batch2, paths[1:])
        self.assertEqual(result.confirmed, 0)
        self.assertEqual(result.suspected, 2)
        self.assertEqual([r["duplicate_state"] for r in self.repo.list_entries(self.batch2)],
                         ["suspected", "normal", "suspected", "unknown"])

    def test_cancel_releases_both_claims_and_keeps_history(self):
        path = self.image("original.png")
        changed = self.image("changed.png", "red")
        result = Recognition("recognized", page_count=1, records=(self.ticket(),))
        with patch("services.invoice_import.recognize", return_value=result):
            self.run_import(self.batch1, [path])
            self.repo.cancel_draft(self.batch1)
            counters = self.run_import(self.batch2, [path, changed])
        self.assertEqual(counters.confirmed, 1)
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM reimbursement_batches WHERE id = ?", (self.batch1,)
            ).fetchone()[0], "cancelled")
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_events").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NOT NULL").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)
        self.assertEqual(self.repo.list_entries(self.batch1), [])
        with self.assertRaises(ValidationError):
            self.repo.cancel_draft(self.batch1)

    def test_confirmed_duplicate_can_retry_after_original_claim_released(self):
        path = self.image("original.png")
        other = self.image("other.png", "red")
        result = Recognition("recognized", page_count=1, records=(self.ticket(),))
        with patch("services.invoice_import.recognize", return_value=result):
            self.run_import(self.batch1, [path])
            self.run_import(self.batch2, [other])
            first, = self.repo.list_entries(self.batch1)
            second, = self.repo.list_entries(self.batch2)
            self.repo.remove_import(self.batch1, first["import_id"])
            self.run_import(self.batch2, [second["import_id"]], retry=True)
        row, = self.repo.list_entries(self.batch2)
        self.assertEqual(row["duplicate_state"], "normal")
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_records").fetchone()[0], 3)

    def test_two_workers_race_for_identical_hash_and_for_same_ticket(self):
        first = self.image("first.png")
        other = self.image("other.png", "blue")
        ready = Barrier(2)

        def delayed_result(*args):
            ready.wait(timeout=5)
            return Recognition("recognized", page_count=1, records=(self.ticket(),))

        with ThreadPoolExecutor(2) as workers:
            results = [workers.submit(self.run_import, batch, [first]) for batch in (self.batch1, self.batch2)]
            self.assertEqual(sorted(task.result().confirmed for task in results), [0, 1])
        owner = next(batch for batch in (self.batch1, self.batch2)
                     if self.repo.list_entries(batch)[0]["import_state"] == "active")
        record = self.repo.list_entries(owner)[0]
        self.repo.remove_import(owner, record["import_id"])
        with patch("services.invoice_import.recognize", side_effect=delayed_result):
            with ThreadPoolExecutor(2) as workers:
                results = [workers.submit(self.run_import, batch, [paths])
                           for batch, paths in ((self.batch1, first), (self.batch2, other))]
                self.assertEqual(sorted(task.result().confirmed for task in results), [0, 1])
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)

    def test_failure_does_not_abort_other_files_and_retry_reads_saved_bytes(self):
        bad = self.root / "bad.pdf"
        bad.write_bytes(b"%PDF-1.4\ninvalid fixture")
        still_good = self.image("invoice.jpg")
        result = self.run_import(self.batch1, [bad, still_good])
        self.assertEqual(result.processed_files, 2)
        rows = self.repo.list_entries(self.batch1)
        self.assertEqual([row["attempt_status"] for row in rows], ["failed", "ocr"])
        bad.unlink()
        with patch("services.invoice_import.recognize", return_value=Recognition(
            "recognized", page_count=1, records=(self.ticket(),)
        )):
            retry = self.run_import(self.batch1, [rows[0]["import_id"]], retry=True)
        self.assertEqual(retry.recognized, 1)

    def test_retry_refuses_changed_local_original_and_reimport_restores_it(self):
        path = self.image("original.png")
        self.run_import(self.batch1, [path])
        row, = self.repo.list_entries(self.batch1)
        with self.database.transaction() as connection:
            stored = connection.execute("SELECT storage_name FROM invoice_files").fetchone()[0]
        self.storage.path(stored).write_bytes(b"changed bytes")
        self.run_import(self.batch1, [row["import_id"]], retry=True)
        failed, = self.repo.list_entries(self.batch1)
        self.assertEqual(failed["attempt_status"], "failed")
        self.assertIn("内容已变化", failed["attempt_detail"])
        self.repo.remove_import(self.batch1, failed["import_id"])
        self.run_import(self.batch2, [path])
        self.assertEqual(self.storage.path(stored).read_bytes(), path.read_bytes())

    def test_cancel_task_keeps_completed_entries_and_remains_resumable(self):
        first = self.image("first.jpg")
        second = self.image("second.jpg", "red")
        stop = Event()

        def cancel_after_first(state):
            if state.processed_files == 1:
                stop.set()

        state = self.run_import(self.batch1, [first, second], update=cancel_after_first, stop=stop)
        self.assertEqual((state.total_files, state.processed_files), (2, 1))
        self.assertEqual(len(self.repo.list_entries(self.batch1)), 1)
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT state FROM invoice_jobs").fetchone()[0], "cancelled")
        self.assertEqual(self.run_import(self.batch1, [second]).processed_files, 1)

    def test_cancel_draft_prevents_inflight_recognition_from_claiming(self):
        path = self.image("pending.png")
        job_id = self.repo.start_job(self.batch1, "import", 1)
        with self.storage.stage(path, Event()) as staged:
            attempt = self.repo.register(self.batch1, job_id, staged, self.storage)
        self.repo.cancel_draft(self.batch1)
        result = Recognition("recognized", page_count=1, records=(self.ticket(),))
        self.assertFalse(self.repo.store_recognition(attempt, result))
        self.repo.finish_job(job_id, "finished")
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM invoice_claims").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT status FROM invoice_attempts").fetchone()[0], "cancelled")
            self.assertEqual(connection.execute("SELECT state FROM invoice_jobs").fetchone()[0], "cancelled")
        self.assertEqual(self.run_import(self.batch2, [path]).confirmed, 0)

    def test_image_only_pdf(self):
        scan = self.root / "scan.pdf"
        Image.new("RGB", (48, 48), "white").save(scan)
        result = recognize(scan, Event())
        self.assertEqual((result.status, result.page_count, result.records), ("ocr", 1, ()))


if __name__ == "__main__":
    unittest.main()
