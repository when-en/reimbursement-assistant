from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import json
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from PIL import Image

from core.formal_invoice import MaterialRequest, PaymentDetails, WordTotals
from core.invoice_validation import (BuyerStandard, ExcelFields, InvoiceSettings, assess_invoice, check_buyer)
from core.invoices import Candidate, InvoiceLine, Recognition
from core.models import DraftForm, PaymentMethod, ProfileForm, StorageError, ValidationError
from database.buyer_settings import BuyerSettingsRepository
from database.connection import Database
from database.invoice_repository import InvoiceRepository
from database.migrations import migrate_to_1, migrate_to_2, migrate_to_3
from database.repository import Repository
from services.invoice_import import InvoiceImportService
from storage.invoice_files import InvoiceStorage


class InvoiceQualityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = Database(self.root / "state" / "reimbursements.sqlite3")
        self.database.initialize()
        self.repo = Repository(self.database)
        person = self.repo.save_profile(ProfileForm("测试员工", "000012"))
        self.batch = self.repo.save_draft(DraftForm("自购示例", person, PaymentMethod.PERSONAL_ADVANCE, "lab_materials"))
        self.vendor = self.repo.save_draft(DraftForm("对公示例", person, PaymentMethod.DIRECT_TO_VENDOR, "lab_materials"))
        self.invoice_repo = InvoiceRepository(self.database)
        self.settings = BuyerSettingsRepository(self.database)
        self.service = InvoiceImportService(self.invoice_repo, InvoiceStorage(self.database.path.parent / "invoices"))

    def config(self, name="测试购方", tax="001ABC", category="办公耗材"):
        return self.settings.save(name, tax, category, original=self.settings.current())

    @staticmethod
    def ticket(**overrides):
        row = InvoiceLine(1, "原货品", "货品", "", "件", Decimal("2"), None,
                          Decimal("100.00"), "", Decimal("13.00"))
        return replace(Candidate(
            1, 1, "partial", number="26000000000000000001", issued_date="2026-11-29",
            seller_name="测试销方", buyer_name="测试购方", buyer_tax_id="001ABC",
            total_amount=Decimal("113.00"), identity_reliable=True, items=(row,),
        ), **overrides)

    def import_ticket(self, candidate=None, *, batch=None, file="invoice.png", color="white"):
        file = self.root / file
        Image.new("RGB", (20, 20), color).save(file)
        candidate = candidate or self.ticket()
        with patch("services.invoice_import.recognize", return_value=Recognition(candidate.status, page_count=1,
                                                                                records=(candidate,))):
            return self.service.execute(batch or self.batch, [file], retry=False, stop=Event(), progress=lambda p: None)

    def test_buyer_whitespace_only_mismatch_and_missing_configuration(self):
        standard = BuyerStandard("测试购方有限公司", "001ABC")
        self.assertEqual(check_buyer(standard, "测试购\n方 有限 公司", "00 1\nABC").state, "matched")
        for name, tax in (("测试购方", "001ABC"), ("测试购方有限公司分公司", "001ABC"),
                          ("测试购方有限公司", "001abc"), ("测试购方有限公司", "002ABC")):
            self.assertEqual(check_buyer(standard, name, tax).state, "mismatch")
        self.assertEqual(check_buyer(standard, "测试购方有限公司", "").state, "matched")
        self.assertEqual(check_buyer(BuyerStandard("测试购方有限公司", ""), "测试购方有限公司", "001ABC").state,
                         "matched")
        self.assertEqual(check_buyer(standard, "", "001ABC").state, "missing")
        self.assertEqual(check_buyer(BuyerStandard("", "001ABC"), "测试购方有限公司", "001ABC").state,
                         "unconfigured")
        self.assertEqual(check_buyer(BuyerStandard("ACME CO", "123"), "ACMECO", "123").state, "mismatch")

    def test_unconfigured_import_then_revalidate_without_reextracting(self):
        result = self.import_ticket()
        self.assertEqual(result.processed_files, 1)
        [entry] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual((entry["extraction_state"], entry["business_state"], entry["buyer_state"]),
                         ("partial", "needs_review", "unconfigured"))
        self.assertIsNone(entry["recognized_buyer_version_id"])
        request = MaterialRequest(frozenset({"excel"}))
        with self.assertRaisesRegex(ValidationError, "系统设置"):
            self.invoice_repo.prepare_formal_generation(self.batch, request)
        configured = self.config()
        [verified] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual(verified["id"], entry["id"])
        self.assertEqual((verified["business_state"], verified["buyer_state"]), ("usable", "matched"))
        self.assertEqual(json.loads(verified["assessed_json"])["buyer_state"], "unconfigured")
        self.assertEqual(self.invoice_repo.prepare_formal_generation(self.batch, request).settings, configured)
        self.config(tax="009ABC")
        [rejected] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual(rejected["business_state"], "prohibited")
        with self.assertRaisesRegex(ValidationError, "税号"):
            self.invoice_repo.prepare_formal_generation(self.batch, request)

    def test_optional_buyer_tax_allows_existing_draft_to_pass_material_preflight(self):
        self.config()
        self.import_ticket(self.ticket(buyer_tax_id="", seller_tax_id=""))
        [before] = self.invoice_repo.list_entries(self.batch)
        request = MaterialRequest(frozenset({"excel", "word", "pdf"}),
                                  PaymentDetails("测试员工", "银行", "000111", "000012"),
                                  use_batch_totals=True)
        self.assertEqual((before["buyer_state"], before["business_state"]), ("matched", "usable"))
        self.assertEqual(self.invoice_repo.prepare_formal_generation(self.batch, request).invoice_total,
                         Decimal("113.00"))
        settings = self.config(tax="")
        after, = self.invoice_repo.list_entries(self.batch)
        self.assertEqual(after["id"], before["id"])
        context = self.invoice_repo.prepare_formal_generation(self.batch, request)
        self.assertEqual(context.settings, settings)

    def test_changed_settings_during_job_keep_captured_assessment(self):
        initial = self.config()
        image = self.root / "pending.png"
        Image.new("RGB", (10, 10), "white").save(image)
        job = self.invoice_repo.start_job(self.batch, "import", 1)
        with self.service.storage.stage(image, Event()) as staged:
            attempt = self.invoice_repo.register(self.batch, job, staged, self.service.storage)
        self.config(tax="OTHER")
        self.assertTrue(self.invoice_repo.store_recognition(
            attempt, Recognition("partial", page_count=1, records=(self.ticket(),))))
        [entry] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual(entry["recognized_buyer_version_id"], initial.buyer.version_id)
        self.assertEqual(json.loads(entry["assessed_json"])["buyer_state"], "matched")
        self.assertEqual((entry["buyer_state"], entry["business_state"]), ("mismatch", "prohibited"))

    def test_task_version_and_immutable_formal_snapshot(self):
        request = MaterialRequest(frozenset({"excel"}))
        old = self.config()
        self.import_ticket()
        [entry] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual(entry["recognized_buyer_version_id"], old.buyer.version_id)
        context = self.invoice_repo.prepare_formal_generation(self.batch, request)
        self.config(category="实验材料")
        with self.assertRaisesRegex(ValidationError, "已变更"):
            self.invoice_repo.freeze_after_verified_generation(context, profile={}, payment={}, template={})
        context = self.invoice_repo.prepare_formal_generation(self.batch, request)
        self.invoice_repo.freeze_after_verified_generation(context, profile={"version": 1}, payment={}, template={})
        self.config(name="其他单位", tax="OTHER123")
        self.assertEqual(self.settings.frozen_for_batch(self.batch), old.buyer)
        [frozen] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual((frozen["buyer_state"], frozen["business_state"]), ("matched", "usable"))
        with self.assertRaises(StorageError), self.database.transaction(write=True) as connection:
            connection.execute("UPDATE buyer_setting_versions SET tax_id = '' WHERE id = ?", (old.buyer.version_id,))
        with self.assertRaises(ValidationError):
            self.invoice_repo.cancel_draft(self.batch)

    def test_materials_use_separate_excel_word_and_merchant_requirements(self):
        self.config()
        base = self.ticket()
        self.import_ticket(replace(base, items=(replace(base.items[0], quantity=None, unit=""),)))
        excel = self.invoice_repo.prepare_formal_generation(self.batch, MaterialRequest(frozenset({"excel"})))
        self.assertEqual(excel.invoice_total, Decimal("113.00"))
        request = MaterialRequest(frozenset({"word"}), PaymentDetails("测试人员", "银行", "000111", "000012"),
                                  WordTotals(Decimal("113.00"), (("lab_materials", Decimal("113.00")),)))
        self.assertEqual(self.invoice_repo.prepare_formal_generation(self.batch, request).invoice_total, Decimal("113.00"))
        bad = replace(request, word_totals=WordTotals(Decimal("113.00"), (("lab_materials", Decimal("112.99")),)))
        with self.assertRaisesRegex(ValidationError, "分类金额"):
            self.invoice_repo.prepare_formal_generation(self.batch, bad)

        alternate = replace(base, number="26000000000000000002")
        self.import_ticket(alternate, batch=self.vendor, file="vendor.png", color="red")
        with self.assertRaisesRegex(ValidationError, "对公收款"):
            self.invoice_repo.prepare_formal_generation(self.vendor, MaterialRequest(frozenset({"vendor"})))
        vendor = MaterialRequest(frozenset({"vendor"}), PaymentDetails("商家", "银行", "000012"))
        self.assertEqual(self.invoice_repo.prepare_formal_generation(self.vendor, vendor).invoice_total, Decimal("113.00"))

    def test_word_snapshot_keeps_material_specific_result(self):
        self.config(category="")
        original = self.ticket()
        self.import_ticket(replace(original, items=(replace(original.items[0], quantity=None),)))
        request = MaterialRequest(frozenset({"word"}), PaymentDetails("测试人员", "银行", "000111", "000012"),
                                  WordTotals(Decimal("113.00"), (("lab_materials", Decimal("113.00")),)))
        context = self.invoice_repo.prepare_formal_generation(self.batch, request)
        self.invoice_repo.freeze_after_verified_generation(context, profile={}, payment={}, template={})
        self.config(name="后来配置", tax="OTHER")
        [entry] = self.invoice_repo.list_entries(self.batch)
        self.assertEqual((entry["buyer_state"], entry["business_state"]), ("matched", "usable"))
        with self.database.transaction() as connection:
            record = connection.execute("SELECT invoice_context_json FROM reimbursement_batch_snapshots").fetchone()
            self.assertEqual(json.loads(record[0])["materials"], ["word"])

    def test_line_null_and_source_evidence_are_saved_losslessly(self):
        self.config()
        base = self.ticket()
        line = replace(base.items[0], quantity=None, amount_excl=Decimal("-1.105"), tax_amount=None,
                       raw_fields={"quantity": "", "tax_amount": "—", "amount_excl": "－1.105"})
        self.import_ticket(replace(base, items=(line,)))
        [entry] = self.invoice_repo.list_entries(self.batch)
        [stored] = self.invoice_repo.items(entry["id"])
        self.assertIsNone(stored["quantity"])
        self.assertIsNone(stored["tax_amount"])
        self.assertEqual(stored["amount_excl"], "-1.105")
        self.assertEqual(json.loads(stored["raw_fields_json"])["tax_amount"], "—")
        self.assertNotEqual(entry["business_state"], "usable")
        self.assertIn("负数", " ".join(entry["reasons"]))

    def test_chemical_fields_are_optional_and_duplicate_remains_prohibited(self):
        base = self.ticket()
        settings = InvoiceSettings(BuyerStandard("测试购方", "001ABC"), "化学试剂")
        result = assess_invoice(base, settings, "normal")
        self.assertEqual(result.business_state, "usable")
        extras = (ExcelFields("化学试剂", "示例CAS", Decimal(50), "ml"),)
        self.assertEqual(assess_invoice(base, settings, "normal", excel_fields=extras).business_state, "usable")
        optional_price = replace(base, items=(replace(base.items[0], unit_price=Decimal("-5")),))
        self.assertEqual(assess_invoice(optional_price, settings, "normal", excel_fields=extras).business_state, "usable")
        self.assertEqual(assess_invoice(base, settings, "confirmed", excel_fields=extras).business_state, "prohibited")

    def test_migrate_existing_v3_keeps_rows_claims_and_versions(self):
        old = Database(self.root / "old" / "reimbursements.sqlite3")
        old.path.parent.mkdir()
        with old.transaction(write=True) as c:
            for migration in (migrate_to_1, migrate_to_2, migrate_to_3):
                migration(c)
            c.execute("PRAGMA user_version=3")
            c.execute("INSERT INTO profiles (id,name) VALUES (1,'旧档案')")
            c.execute("""INSERT INTO reimbursement_batches (id,title,profile_id,payment_method,created_at,updated_at)
                         VALUES (1,'旧草稿',1,'personal_advance','time','time')""")
            c.execute("""INSERT INTO invoice_files (id,sha256,original_name,extension,byte_size,storage_name,created_at,source_batch_id)
                         VALUES (1,?,'old.pdf','pdf',20,'stored.pdf','time',1)""", ("a" * 64,))
            c.execute("""INSERT INTO invoice_jobs (id,batch_id,kind,state,required_buyer,total_inputs,started_at)
                         VALUES (1,1,'import','finished','旧名称',1,'time')""")
            c.execute("""INSERT INTO invoice_imports (id,batch_id,file_id,input_name,state,imported_at)
                         VALUES (1,1,1,'old.pdf','active','time')""")
            c.execute("INSERT INTO invoice_attempts (id,job_id,import_id,status) VALUES (1,1,1,'recognized')")
            c.execute("UPDATE invoice_imports SET current_attempt_id=1 WHERE id=1")
            c.execute("""INSERT INTO invoice_records (id,attempt_id,page_start,page_end,invoice_type,invoice_number,invoice_code,
                         digital_number,issued_date,seller_name,seller_tax_id,buyer_name,buyer_tax_id,total_amount,
                         status,duplicate_state,detail,identity_key,seller_name_key,seller_tax_key)
                         VALUES (1,1,1,1,'','00000001','0123456789','','','', '','旧名称','','5.00',
                                 'recognized','normal','','legacy:0123456789:00000001','','')""")
            c.execute("""INSERT INTO invoice_items (invoice_id,line_number,source_page,raw_name,product_name,
                         specification,unit,quantity,amount_excl,tax_rate,tax_amount)
                         VALUES (1,1,1,'货品','货品','','件','1','5.00','','0.00')""")
            c.execute("""INSERT INTO invoice_claims (identity_key,import_id,invoice_id,claimed_at)
                         VALUES ('legacy:0123456789:00000001',1,1,'time')""")
        old.initialize()
        [backup] = (old.path.parent / "migration-backups").glob("pre-v3-to-v7-*.sqlite3")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT amount_excl FROM invoice_items").fetchone()[0], "5.00")
        with old.transaction() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(c.execute("SELECT count(*) FROM invoice_claims").fetchone()[0], 1)
        self.assertFalse(BuyerSettingsRepository(old).current().buyer.configured)
        [legacy] = InvoiceRepository(old).list_entries(1)
        self.assertEqual(legacy["business_state"], "needs_review")
        self.assertIsNone(legacy["extraction_state"])
