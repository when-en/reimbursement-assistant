from contextlib import closing
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from shutil import copyfile
import sqlite3
from unittest.mock import patch

import pypdfium2 as pdfium
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation

from core.formal_invoice import PaymentDetails
from core.invoice_validation import ExcelFields, prepare_excel_rows
from core.invoices import Recognition
from core.models import DraftForm, PaymentMethod, ProfileForm, StorageError, ValidationError
from database.invoice_expenses import InvoiceExpenses, category_state
from reimbursement_automation import EXPECTED_HEADERS
from services.formal_materials import FormalMaterials, sha256
from test_invoice_workflow import WorkflowFixture


class FormalMaterialsTests(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.materials = FormalMaterials(self.repo)
        self.templates = {}
        for kind, name in (("excel", "fixture.xlsx"), ("word", "fixture.doc")):
            path = self.root / name
            path.write_bytes(kind.encode())
            self.templates[kind] = path
        verifier = patch("services.formal_materials.confirmed_template_digest", side_effect=lambda kind, path: sha256(path))
        verifier.start()
        self.addCleanup(verifier.stop)
        self.personal = self.people.save_profile(ProfileForm("合成领款人", "00003",
                    bank_name="中国建设银行", new_card_number="0000000000000000007"))
        self.personal_draft = self.draft("合成个人材料", self.personal, "lab_materials")
        self.vendor_draft = self.people.save_draft(DraftForm("合成商家材料", self.one, PaymentMethod.DIRECT_TO_VENDOR, "office_goods"))

    def personal_plan(self, pdf=True):
        return self.materials.inspect(self.personal_draft, frozenset({"excel", "word"}), self.templates, pdf=pdf)

    @staticmethod
    def fake_word(template, output, pdf, context, bank, *, vendor):
        output.write_bytes(b"verified fixture docx")
        if pdf:
            pdf.write_bytes(b"verified fixture pdf")

    @staticmethod
    def fake_excel(template, output, context, lines):
        output.write_bytes(b"verified fixture xlsx")
        return [{"invoice_id": row[0], "line": 1, "page": row[2].page_start, "excel_row": index}
                for index, row in enumerate(lines, 2)]

    def test_publication_freezes_snapshot_and_uses_verified_relative_archive(self):
        ticket = self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        self.materials.templates.save(self.templates)
        result = self.personal_plan()
        self.assertFalse(result.issues)
        self.assertEqual(result.plan.bank, "建行")
        with patch("services.formal_materials.write_excel", self.fake_excel), patch(
                "services.formal_materials.write_word", self.fake_word):
            self.materials.generate(result.plan)
        [entry] = self.materials.published()
        files = self.materials.verified_files(entry)
        self.assertEqual([file.suffix for file in files], [".xlsx", ".docx", ".pdf"])
        self.assertEqual(entry.manifest["line_sources"][0]["invoice_id"], ticket["id"])
        with self.assertRaises(ValidationError):
            self.repo.cancel_draft(self.personal_draft)
        with self.db.transaction() as db:
            row = db.execute("SELECT * FROM reimbursement_batch_snapshots WHERE batch_id=?", (self.personal_draft,)).fetchone()
            payment = json.loads(row["payment_json"])
            self.assertEqual(payment["account"], "0000000000000000007")
            self.assertEqual(json.loads(row["invoice_context_json"])["category_totals"], [["lab_materials", "11.30"]])
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)
        files[0].write_bytes(b"changed")
        with self.assertRaisesRegex(ValidationError, "完整性"):
            self.materials.verified_files(entry)

    def test_selected_output_contains_only_checked_materials_and_keeps_archive(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        output = self.root / "桌面提交材料"
        output.mkdir()
        existing = output / "报销汇总单.docx"
        existing.write_bytes(b"user file")
        result = self.materials.inspect(self.personal_draft, frozenset({"excel", "word"}), self.templates,
                                        pdf=True, output_directory=output)
        self.assertIsNotNone(result.plan, result.issues)
        with patch("services.formal_materials.write_excel", self.fake_excel), patch(
                "services.formal_materials.write_word", self.fake_word):
            self.materials.generate(result.plan)
        published, = self.materials.published()
        chosen = published.output_directory
        self.assertEqual(chosen, output)
        archived = self.materials.verified_files(published)
        names = {"自购明细.xlsx": "自购明细.xlsx", "报销汇总单.pdf": "报销汇总单.pdf",
                 "报销汇总单.docx": "报销汇总单 (2).docx"}
        self.assertEqual({file.name for file in chosen.iterdir()}, set(names.values()) | {existing.name})
        self.assertEqual({file.name: sha256(chosen / names[file.name]) for file in archived},
                         {file.name: sha256(file) for file in archived})
        self.assertEqual(existing.read_bytes(), b"user file")
        self.assertTrue(any(path.name.startswith("模板-") for path in archived[0].parent.iterdir()))

    def test_invoice_print_pdf_preserves_order_and_unique_pages_and_names_output(self):
        from threading import Event

        source = self.root / "原件.pdf"
        with pdfium.PdfDocument.new() as pdf:
            for width in (100, 200, 300, 400):
                pdf.new_page(width, 180).close()
            pdf.save(source)
        before = sha256(source)
        invoices = (self.ticket(page_end=2), self.ticket(suffix=2, page_start=2, page_end=3))
        with patch("services.invoice_import.recognize", return_value=Recognition("partial", page_count=4, records=invoices)):
            self.service.execute(self.personal_draft, [source], retry=False, stop=Event(), progress=lambda _: None)
        self.copy("扫描票.png", "blue", self.personal_draft, self.ticket(suffix=3))

        name = "打印报销材料"
        occupied = self.root / name
        occupied.mkdir()
        (occupied / "原文件.txt").write_text("保留", encoding="utf-8")
        invalid = self.materials.inspect(self.personal_draft, {"invoice_pdf"}, {},
                                         output_directory=self.root, output_name="../报销")
        self.assertEqual(len(invalid.issues), 1)
        self.assertIn("文件夹名称", invalid.issues[0].message)
        check = self.materials.inspect(self.personal_draft, {"invoice_pdf"}, {},
                                       output_directory=self.root, output_name=name)
        self.assertFalse(check.issues)
        result = self.materials.generate(check.plan)
        self.assertEqual(result.output_directory.name, f"{name} (2)")
        self.assertEqual(sorted(path.name for path in occupied.iterdir()), ["原文件.txt"])
        [entry] = self.materials.published()
        self.assertEqual(entry.kinds, {"invoice_pdf"})
        [archived] = self.materials.verified_files(entry)
        self.assertEqual(archived.name, "发票合并.pdf")
        self.assertEqual(sha256(result.output_directory / archived.name), sha256(archived))
        with pdfium.PdfDocument(archived) as merged:
            self.assertEqual(len(merged), 4)
            for index, width in enumerate((100, 200, 300)):
                with closing(merged[index]) as page:
                    self.assertEqual(page.get_size(), (width, 180))
            with closing(merged[3]) as page, closing(page.render()) as bitmap:
                self.assertEqual(bitmap.to_pil().convert("RGB").getpixel((120, 80)), (0, 0, 254))
        self.assertEqual(sha256(source), before)
        exported = self.materials.reexport(self.personal_draft, self.root, name)
        self.assertEqual(exported.name, f"{name} (3)")
        self.assertEqual(sha256(exported / archived.name), sha256(archived))

    def test_output_copy_failure_leaves_draft_and_no_published_artifacts(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        output = self.root / "export"
        output.mkdir()
        result = self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates,
                                        output_directory=output)
        self.assertIsNotNone(result.plan, result.issues)

        def failed_copy(source, target):
            if target.parent.parent == output:
                raise OSError("disk full")
            return copyfile(source, target)

        with patch("services.formal_materials.write_word", self.fake_word), patch(
                "services.formal_materials.copyfile", side_effect=failed_copy):
            with self.assertRaises(ValidationError):
                self.materials.generate(result.plan)
        self.assertEqual(self.materials.published(), [])
        self.assertEqual(list(output.iterdir()), [])
        self.assertEqual([draft.id for draft in self.people.list_drafts() if draft.id == self.personal_draft],
                         [self.personal_draft])

    def test_missing_or_non_directory_output_is_rejected_before_generation(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        for output in (self.root / "missing", self.templates["excel"]):
            check = self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates,
                                           output_directory=output)
            self.assertIsNone(check.plan)
            self.assertTrue(any("输出位置" in issue.message for issue in check.issues))

    def test_missing_quantity_and_unit_allow_excel_word_pdf_and_export_with_sources(self):
        invoice = self.ticket()
        missing = replace(invoice.items[0], quantity=None, unit="", product_category="",
                          capacity=Decimal("123456789123456789"), capacity_unit="毫升",
                          cas_number="不参与首版导出", specification="票面规格",
                          unit_price=Decimal("3.25"), note="已有商品备注")
        original = replace(missing, quantity=Decimal("2.50"), unit="盒", product_category="办公耗材",
                           raw_fields={"quantity_source": "ocr", "unit_source": "ocr"})
        zero = replace(missing, quantity=Decimal(0), unit="个")
        total = invoice.total_amount * 3
        ticket = self.copy("missing.png", "blue", self.personal_draft,
                           replace(invoice, items=(missing, original, zero), total_amount=total,
                                   printed_excl=invoice.printed_excl * 3, printed_tax=invoice.printed_tax * 3))
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "导入"
        sheet.append(EXPECTED_HEADERS)
        sheet.freeze_panes = "A2"
        workbook.create_sheet("使用说明")
        for address in ("A2:A990", "E2:E990", "F2:F990", "G2:I990", "L2:L990"):
            rule = DataValidation(type="custom", formula1="TRUE")
            rule.add(address)
            sheet.add_data_validation(rule)
        workbook.save(self.templates["excel"])
        workbook.close()

        result = self.personal_plan()
        self.assertEqual(result.issues, ())
        self.assertTrue(result.plan.pdf)
        self.assertEqual(result.plan.context.invoice_total, total)
        self.assertIsNotNone(self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates).plan)
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(result.plan)
        entry, = self.materials.published()
        excel = next(path for path in self.materials.verified_files(entry) if path.suffix == ".xlsx")
        workbook = load_workbook(excel, read_only=True)
        try:
            sheet = workbook["导入"]
            values = list(sheet.iter_rows(min_row=2, max_row=4, max_col=12, values_only=True))
            self.assertEqual([(r[0], r[4], r[5], r[6], r[7]) for r in values],
                             [("实验材料", 1, "件", 10, 1.30), ("办公耗材", 2.50, "盒", 10, 1.30),
                              ("实验材料", 0, "个", 10, 1.30)])
            self.assertEqual([r[1] for r in values], [missing.product_name] * 3)
            self.assertTrue(all(row[column] is None for row in values for column in (2, 3, 8, 9, 10, 11)))
        finally:
            workbook.close()
        sources = [r["field_sources"] for r in entry.manifest["line_sources"]]
        self.assertEqual(sources[0], dict.fromkeys(("product_category", "quantity", "unit"), "system_default"))
        self.assertEqual((sources[1]["quantity"], sources[1]["unit"]), ("ocr", "ocr"))
        stored = self.repo.items(ticket["id"])[0]
        self.assertIsNone(stored["quantity"])
        self.assertEqual((stored["specification"], stored["unit_price"], stored["note"]),
                         ("票面规格", "3.25", "已有商品备注"))

    def test_export_uses_safe_defaults_for_unmapped_unit_and_quantity(self):
        invoice = self.ticket()
        base = invoice.items[0]
        variants = (
            replace(base, unit="组装件", quantity=Decimal("1000000"), product_category="旧分类",
                    raw_fields={"unit": "组装件", "unit_source": "pdf_text", "quantity_source": "pdf_text"}),
            replace(base, unit="未知", quantity=Decimal("1.000000000000000000000000000000000001")),
            base,
        )
        ticket = self.copy("fallback.png", "blue", self.personal_draft,
                           replace(invoice, items=variants, total_amount=invoice.total_amount * 3,
                                   printed_excl=invoice.printed_excl * 3, printed_tax=invoice.printed_tax * 3))
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "导入"
        sheet.append(EXPECTED_HEADERS)
        sheet.freeze_panes = "A2"
        workbook.create_sheet("使用说明")
        for address in ("A2:A990", "E2:E990", "F2:F990", "G2:I990", "L2:L990"):
            rule = DataValidation(type="custom", formula1="TRUE")
            rule.add(address)
            sheet.add_data_validation(rule)
        workbook.save(self.templates["excel"])
        workbook.close()

        check = self.personal_plan()
        self.assertEqual(check.issues, ())
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(check.plan)
        entry, = self.materials.published()
        line_sources = entry.manifest["line_sources"]
        self.assertEqual(line_sources[0]["units"],
                         {"recognized": "组装件", "exported": "件", "source": "system_default"})
        self.assertEqual(line_sources[1]["units"],
                         {"recognized": "未知", "exported": "件", "source": "system_default"})
        self.assertEqual(line_sources[2]["units"],
                         {"recognized": "件", "exported": "件", "source": "recorded"})
        self.assertEqual(self.repo.items(ticket["id"])[0]["unit"], "组装件")
        excel = next(path for path in self.materials.verified_files(entry) if path.suffix == ".xlsx")
        workbook = load_workbook(excel, read_only=True)
        try:
            rows = workbook["导入"].iter_rows(min_row=2, max_row=4, max_col=8, values_only=True)
            self.assertEqual([r[4:8] for r in rows], [(1, "件", 10, 1.30)] * 3)
        finally:
            workbook.close()

    def test_excel_only_issue_does_not_contaminate_word_totals_or_pdf(self):
        invoice = self.ticket()
        item = replace(invoice.items[0], product_name="")
        self.copy("no-product.png", "blue", self.personal_draft, replace(invoice, items=(item,)))
        check = self.personal_plan()
        self.assertEqual([issue.message for issue in check.issues], ["第 1 行缺少商品名称。"])
        self.assertIsNone(check.plan)
        word = self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates)
        self.assertEqual(word.plan.context.invoice_total, Decimal("11.30"))
        pdf = self.materials.inspect(self.personal_draft, frozenset({"pdf"}), self.templates)
        self.assertEqual(pdf.plan.context.category_totals, (("lab_materials", Decimal("11.30")),))
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(pdf.plan)
        entry, = self.materials.published()
        self.assertEqual([file.suffix for file in self.materials.verified_files(entry)], [".pdf"])

    def test_excel_excludes_transport_and_testing_but_other_materials_keep_all_tickets(self):
        batch = self.personal_draft
        material = self.copy("material.png", "blue", batch, self.ticket())
        for index, (code, color) in enumerate((("local_transport", "white"), ("private_vehicle", "red"),
                                               ("materials_testing", "green")), 2):
            ticket = self.ticket(suffix=index)
            ticket = replace(ticket, items=(replace(ticket.items[0], product_name=""),))
            row = self.copy(f"exempt-{index}.png", color, batch, ticket)
            InvoiceExpenses(self.db).set_categories(batch, {self.repo.key_for(row): category_state(row)},
                                                     code, reason="合成测试")
        self.templates["excel"] = Path(__file__).resolve().parents[1] / "assets/bundled_templates/自购模板.xlsx"
        check = self.materials.inspect(batch, {"excel", "word", "invoice_pdf"}, self.templates, pdf=True)
        self.assertFalse(check.issues)
        self.assertEqual(check.plan.context.excel_record_ids, {material["id"]})
        self.assertEqual(set(dict(check.plan.context.category_totals)),
                         {"lab_materials", "local_transport", "private_vehicle", "materials_testing"})
        self.assertEqual(check.plan.context.invoice_total, Decimal("45.20"))
        with patch("services.formal_materials.write_word", self.fake_word):
            published = self.materials.generate(check.plan)
        files = {file.name: file for file in self.materials.verified_files(published)}
        with pdfium.PdfDocument(files["发票合并.pdf"]) as pdf:
            self.assertEqual(len(pdf), 4)
        workbook = load_workbook(files["自购明细.xlsx"], read_only=True)
        try:
            first, extra = workbook["导入"].iter_rows(min_row=2, max_row=3, max_col=8, values_only=True)
            self.assertEqual(first[1], "配件")
            self.assertTrue(all(cell is None for cell in extra))
        finally:
            workbook.close()

    def test_batch_entirely_exempt_skips_excel_template_and_does_not_supplement_a_blank_excel(self):
        batch = self.draft("合成市内交通", self.personal, "local_transport")
        self.copy("ride.png", "blue", batch, self.ticket())
        check = self.materials.inspect(batch, {"excel"}, {})
        self.assertIsNone(check.plan)
        self.assertIn("无需自购备案", check.issues[0].message)
        check = self.materials.inspect(batch, {"excel", "invoice_pdf"}, {})
        self.assertFalse(check.issues)
        self.assertEqual(check.plan.context.request.kinds, {"invoice_pdf"})
        published = self.materials.generate(check.plan)
        self.assertEqual(published.kinds, {"invoice_pdf"})
        with self.assertRaisesRegex(ValidationError, "无需自购备案"):
            self.materials.supplement(batch, {"excel"})

    def test_supplemental_excel_filters_using_frozen_invoice_categories(self):
        batch = self.personal_draft
        purchase = self.copy("purchase.png", "blue", batch, self.ticket())
        service = self.ticket(suffix=2)
        service = replace(service, items=(replace(service.items[0], product_name=""),))
        testing = self.copy("testing.png", "green", batch, service)
        InvoiceExpenses(self.db).set_categories(batch, {self.repo.key_for(testing): category_state(testing)},
                                                 "materials_testing", reason="合成测试")
        check = self.materials.inspect(batch, {"invoice_pdf"}, {})
        self.assertFalse(check.issues)
        self.materials.generate(check.plan)
        supplement = self.materials.supplement(batch, {"excel"})
        self.assertEqual(supplement.kinds, {"excel"})
        self.assertEqual([row["invoice_id"] for row in supplement.manifest["line_sources"]], [purchase["id"]])

    def test_negative_quantity_return_still_blocks_only_excel_template(self):
        invoice = self.ticket()
        discount = replace(invoice.items[0], quantity=Decimal(-1),
                           amount_excl=Decimal("-2.00"), tax_amount=Decimal("-0.26"))
        invoice = replace(invoice, items=(*invoice.items, discount), printed_excl=Decimal("8.00"),
                          printed_tax=Decimal("1.04"), total_amount=Decimal("9.04"))
        self.copy("discount.png", "blue", self.personal_draft, invoice)
        check = self.personal_plan()
        self.assertEqual(len(check.issues), 2)
        self.assertTrue(all(issue.material == "Excel" and "负数" in issue.message for issue in check.issues))
        word = self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates)
        self.assertEqual(word.plan.context.invoice_total, Decimal("9.04"))
        self.assertEqual(self.repo.amount_summary(self.personal_draft).classified.amount, Decimal("9.04"))

    def test_excel_exports_net_discount_and_preserves_invoice_lines(self):
        invoice = self.ticket()
        original = replace(invoice.items[0], specification="不锈钢底盖", unit="个", quantity=Decimal(2),
                           amount_excl=Decimal("64.69"), tax_rate="1%", tax_amount=Decimal("0.65"))
        discount = replace(original, specification="", unit="", quantity=None, unit_price=None,
                           amount_excl=Decimal("-0.99"), tax_amount=Decimal("-0.01"))
        invoice = replace(invoice, items=(original, discount), printed_excl=Decimal("63.70"),
                          printed_tax=Decimal("0.64"), total_amount=Decimal("64.34"))
        ticket = self.copy("discount.png", "blue", self.personal_draft, invoice)
        self.templates["excel"] = Path(__file__).resolve().parents[1] / "assets/bundled_templates/自购模板.xlsx"
        check = self.materials.inspect(self.personal_draft, frozenset({"excel"}), self.templates)
        self.assertFalse(check.issues)
        self.assertEqual(check.plan.context.invoice_total, Decimal("64.34"))
        self.materials.generate(check.plan)

        entry, = self.materials.published()
        excel, = self.materials.verified_files(entry)
        workbook = load_workbook(excel, read_only=True)
        try:
            filled, empty = workbook["导入"].iter_rows(min_row=2, max_row=3, max_col=9, values_only=True)
            self.assertEqual(filled[4:], (2, "个", 63.70, 0.64, None))
            self.assertTrue(all(value is None for value in empty))
        finally:
            workbook.close()
        source, = entry.manifest["line_sources"]
        self.assertEqual(source["line"], 1)
        self.assertEqual(source["adjustments"], [
            {"line": 2, "page": 1, "amount_excl": "-0.99", "tax_amount": "-0.01"}
        ])
        self.assertEqual([(r["amount_excl"], r["tax_amount"]) for r in self.repo.items(ticket["id"])],
                         [("64.69", "0.65"), ("-0.99", "-0.01")])

    def test_excel_keeps_ambiguous_or_out_of_range_discounts_for_review(self):
        invoice = self.ticket()
        product = invoice.items[0]
        discount = replace(product, quantity=None, unit_price=None,
                           amount_excl=Decimal("-2.00"), tax_amount=Decimal("-0.26"))
        cases = {
            "同名多规格且抵减行未标规格": ((product, replace(product, specification="型号二"), discount), ()),
            "抵减行税率不同": ((product, replace(discount, tax_rate="3%")), ()),
            "抵减行分类不同": ((product, discount), (ExcelFields(), ExcelFields(category="办公耗材"))),
            "抵减后税额为负": ((product, replace(discount, tax_amount=Decimal("-1.40"))), ()),
        }
        for label, (lines, fields) in cases.items():
            with self.subTest(label=label):
                excl = sum(line.amount_excl for line in lines)
                tax = sum(line.tax_amount for line in lines)
                candidate = replace(invoice, items=lines, printed_excl=excl, printed_tax=tax, total_amount=excl + tax)
                rows, issues = prepare_excel_rows(candidate, fields)
                self.assertEqual(tuple(row.line for row in rows), lines)
                self.assertTrue(issues)

    def test_reviewed_discount_can_restore_legacy_name_fragment_for_excel(self):
        invoice = self.ticket()
        product = replace(invoice.items[0], product_name="通讯线工 业级FT2", specification="CM253",
                          amount_excl=Decimal("78.76"), tax_amount=Decimal("10.24"))
        discount = replace(product, product_name="通讯线工", raw_name="*通讯线工", specification="",
                           raw_fields={"specification": "业级FT2"}, unit="", quantity=None, unit_price=None,
                           amount_excl=Decimal("-3.15"), tax_amount=Decimal("-0.41"))
        invoice = replace(invoice, items=(product, discount), printed_excl=Decimal("75.61"),
                          printed_tax=Decimal("9.83"), total_amount=Decimal("85.44"))
        net, issues = prepare_excel_rows(invoice)
        self.assertFalse(issues)
        merged, = net
        self.assertEqual((merged.adjustments, merged.line.amount_excl, merged.line.tax_amount),
                         ((2,), Decimal("75.61"), Decimal("9.83")))
        self.assertEqual(invoice.items[1].product_name, "通讯线工")
        for item in (replace(discount, specification="业级FT2"),
                     replace(discount, product_name="其他通讯线"),
                     replace(discount, raw_fields={})):
            with self.subTest(item=item):
                self.assertTrue(prepare_excel_rows(replace(invoice, items=(product, item)))[1])
        other = replace(product, product_name=discount.product_name, specification="CM254",
                        amount_excl=Decimal("1.00"), tax_amount=Decimal("0.13"))
        ambiguous = replace(invoice, items=(product, other, discount), printed_excl=Decimal("76.61"),
                            printed_tax=Decimal("9.96"), total_amount=Decimal("86.57"))
        self.assertTrue(prepare_excel_rows(ambiguous)[1])

    def test_common_amount_and_duplicate_checks_block_every_format(self):
        invoice = self.ticket()
        other = self.draft("合成占用", self.one, "lab_materials")
        self.copy("owner.png", "red", other, invoice)
        self.copy("duplicate.png", "blue", self.personal_draft, invoice)
        bad = replace(self.ticket(suffix=2), total_amount=Decimal("11.31"))
        self.copy("difference.png", "green", self.personal_draft, bad)
        for kind in ("excel", "word", "pdf"):
            with self.subTest(kind=kind):
                check = self.materials.inspect(self.personal_draft, frozenset({kind}), self.templates)
                self.assertIsNone(check.plan)
                common = [issue.message for issue in check.issues if not issue.material]
                self.assertTrue(any("确认重复" in message for message in common))
                self.assertTrue(any("不等于票面价税合计" in message for message in common))

    def test_excel_only_does_not_require_word_payment_or_template(self):
        batch = self.draft("合成自购", self.one, "lab_materials")
        self.copy("excel-only.png", "red", batch, self.ticket())
        check = self.materials.inspect(batch, frozenset({"excel"}), {"excel": self.templates["excel"]})
        self.assertEqual(check.issues, ())
        self.assertIsNotNone(check.plan)

    def test_missing_fiscal_fields_still_block_generation(self):
        invoice = self.ticket()
        line = replace(invoice.items[0], product_name="", amount_excl=None, tax_amount=None,
                       quantity=None, unit="")
        self.copy("fiscal.png", "red", self.personal_draft, replace(invoice, items=(line,)))
        issues = self.personal_plan().issues
        self.assertTrue(any("商品名称" in issue.message for issue in issues))
        self.assertTrue(any("未税金额或税额" in issue.message for issue in issues))
        self.assertFalse(any("数量" in issue.message or "包装单位" in issue.message for issue in issues))

    def test_template_change_or_failed_writer_keeps_draft_and_claim(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        plan = self.personal_plan().plan
        self.templates["word"].write_bytes(b"changed")
        with self.assertRaisesRegex(ValidationError, "重新核验"):
            self.materials.generate(plan)
        plan = self.personal_plan().plan
        with patch("services.formal_materials.write_excel", self.fake_excel), patch(
                "services.formal_materials.write_word", side_effect=ValidationError("回读失败")):
            with self.assertRaisesRegex(ValidationError, "回读失败"):
                self.materials.generate(plan)
        self.assertEqual(list(self.materials.directory.iterdir()), [])
        self.assertEqual(self.materials.published(), [])
        self.assertEqual(self.people.get_draft(self.personal_draft).title, "合成个人材料")

    def test_profile_change_during_generation_rolls_back_publish(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        plan = self.personal_plan().plan

        def change_payment(*args, **kwargs):
            self.fake_word(*args, **kwargs)
            with self.db.transaction(write=True) as db:
                db.execute("UPDATE bank_accounts SET card_number='0000000000000000019' WHERE profile_id=?", (self.personal,))

        with patch("services.formal_materials.write_excel", self.fake_excel), patch(
                "services.formal_materials.write_word", change_payment):
            with self.assertRaisesRegex(ValidationError, "档案或默认银行卡"):
                self.materials.generate(plan)
        self.assertEqual(list(self.materials.directory.iterdir()), [])
        self.assertEqual(self.materials.published(), [])

    def test_failed_snapshot_commit_removes_published_folder_and_preserves_claim(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        output = self.root / "rollback-output"
        output.mkdir()
        existing = output / "报销汇总单.docx"
        existing.write_bytes(b"previous report")
        plan = self.materials.inspect(self.personal_draft, frozenset({"excel", "word"}), self.templates,
                                      pdf=True, output_directory=output).plan
        with self.db.transaction(write=True) as db:
            db.execute("""
                CREATE TRIGGER test_failed_snapshot BEFORE INSERT ON reimbursement_batch_snapshots
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
            """)
        with patch("services.formal_materials.write_excel", self.fake_excel), patch(
                "services.formal_materials.write_word", self.fake_word):
            with self.assertRaises(StorageError):
                self.materials.generate(plan)
        self.assertEqual(list(self.materials.directory.iterdir()), [])
        self.assertEqual(list(output.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"previous report")
        self.assertEqual(self.materials.published(), [])
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT status FROM reimbursement_batches WHERE id=?",
                                        (self.personal_draft,)).fetchone()[0], "draft")
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)

    def test_direct_vendor_uses_confirmed_single_seller_evidence(self):
        seller = self.ticket(raw_fields={"seller_account_hint": "000101", "seller_bank_hint": "示例开户银行"})
        self.copy("ticket.png", "blue", self.vendor_draft, seller)
        hint = self.materials.vendor_hint(self.vendor_draft)
        self.assertEqual((hint.name, hint.bank, hint.account), ("合成销方", "示例开户银行", "000101"))
        kinds = frozenset({"word"})
        automatic = self.materials.inspect(self.vendor_draft, kinds, self.templates)
        self.assertEqual(automatic.issues, ())
        self.assertEqual(automatic.plan.context.request.payment, hint)
        self.assertIn("发票票面", automatic.plan.vendor_evidence)
        result = self.materials.inspect(self.vendor_draft, kinds, self.templates, vendor_payment=hint,
                                      vendor_evidence="合成收款资料已核对")
        self.assertEqual(result.plan.context.request.payment, hint)
        self.assertIsNone(result.plan.bank)
        check = self.materials.inspect(self.vendor_draft, kinds, self.templates,
                                     vendor_payment=replace(hint, account="000102"), vendor_evidence="核对")
        self.assertTrue(any("银行信息有差异" in issue.message for issue in check.issues))
        self.copy("other.png", "green", self.vendor_draft, self.ticket(2, seller_name="另一商家", seller_tax_id="OTHER"))
        check = self.materials.inspect(self.vendor_draft, kinds, self.templates, vendor_payment=hint, vendor_evidence="核对")
        self.assertTrue(any("多个销售方" in issue.message for issue in check.issues))

    def test_vendor_partial_evidence_needs_only_missing_value_and_manual_source(self):
        invoice = self.ticket(raw_fields={"seller_payment": {"banks": ["示例开户银行"], "accounts": []}})
        self.copy("partial.png", "red", self.vendor_draft, invoice)
        hint = self.materials.vendor_hint(self.vendor_draft)
        self.assertEqual(hint, PaymentDetails("合成销方", "示例开户银行", ""))
        kinds = frozenset({"word"})
        without_account = self.materials.inspect(self.vendor_draft, kinds, self.templates)
        self.assertTrue(any("银行账号" in issue.message for issue in without_account.issues))
        supplement = PaymentDetails(account="000101")
        self.assertIsNone(self.materials.inspect(self.vendor_draft, kinds, self.templates,
                                                 vendor_payment=supplement).plan)
        check = self.materials.inspect(self.vendor_draft, kinds, self.templates, vendor_payment=supplement,
                                       vendor_evidence="核对合成商家收款资料")
        self.assertEqual(check.plan.context.request.payment, replace(hint, account="000101"))

    def test_legacy_draft_reads_verified_saved_pages_once_without_reimport(self):
        original = self.root / "legacy.pdf"
        original.write_bytes(b"%PDF-1.4 synthetic fixture")
        invoice = self.ticket()
        ticket = self.copy(original.name, "red", self.vendor_draft, invoice, path=original)
        expected = PaymentDetails("合成销方", "示例开户银行", "000101")
        with patch("services.recognition.read_seller_payment", return_value=({expected.bank}, {expected.account})) as read:
            self.assertEqual(self.materials.vendor_hint(self.vendor_draft), expected)
            result = self.materials.inspect(self.vendor_draft, frozenset({"word"}), self.templates)
            self.assertEqual(result.plan.context.request.payment, expected)
            read.assert_called_once_with(self.materials.originals.path(ticket["storage_name"]),
                                         1, 1, invoice.identity_key)
        [current] = self.repo.list_entries(self.vendor_draft)
        self.assertEqual((current["id"], current["attempt_id"]), (ticket["id"], ticket["attempt_id"]))

    def test_conflicting_seller_accounts_do_not_auto_select_one(self):
        for index, account in enumerate(("000101", "000202"), 1):
            raw = {"seller_payment": {"banks": ["示例开户银行"], "accounts": [account]}}
            self.copy(f"conflict-{index}.png", ("red", "blue")[index-1], self.vendor_draft,
                      self.ticket(index, raw_fields=raw))
        hint = self.materials.vendor_hint(self.vendor_draft)
        self.assertEqual(hint, PaymentDetails("合成销方", "示例开户银行", ""))
        attempt = self.materials.inspect(self.vendor_draft, frozenset({"word"}), self.templates,
                                         vendor_payment=replace(hint, account="000101"), vendor_evidence="核对")
        self.assertIsNone(attempt.plan)
        self.assertTrue(any("银行信息有差异" in issue.message for issue in attempt.issues))

    def test_history_supplement_and_reexport_use_frozen_payment_and_templates(self):
        self.copy("saved.png", "blue", self.personal_draft, self.ticket())
        initial = self.materials.inspect(self.personal_draft, {"word"}, {"word": self.templates["word"]})
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(initial.plan)
        with self.db.transaction(write=True) as db:
            old = db.execute("SELECT * FROM reimbursement_batch_snapshots").fetchone()
            db.execute("UPDATE bank_accounts SET card_number='0000000020' WHERE profile_id=?", (self.personal,))
        self.templates["word"].write_bytes(b"replacement template")

        def frozen_writer(template, docx, pdf, context, bank, *, vendor):
            self.assertEqual((context.request.payment.account, context.invoice_total, bank),
                             ("0000000000000000007", Decimal("11.30"), "建行"))
            self.assertEqual(template.read_bytes(), b"word")
            self.fake_word(template, docx, pdf, context, bank, vendor=vendor)

        with patch("services.formal_materials.write_word", frozen_writer):
            self.materials.supplement(self.personal_draft, {"pdf"})
        supplement_folder = self.root / "补打发票"
        supplement_folder.mkdir()
        additional = self.materials.supplement(self.personal_draft, {"invoice_pdf"}, supplement_folder)
        self.assertEqual(additional.output_directory, supplement_folder)
        self.assertEqual([file.name for file in supplement_folder.iterdir()], ["发票合并.pdf"])
        entry, = self.materials.published()
        self.assertEqual(entry.kinds, {"word", "pdf", "invoice_pdf"})
        self.assertEqual(entry.total, "11.30")
        self.assertEqual(len(entry.packages), 3)
        with self.assertRaisesRegex(ValidationError, "尚未生成"):
            self.materials.supplement(self.personal_draft, {"pdf"})
        folder = self.root / "复制材料"
        folder.mkdir()
        output = self.materials.reexport(self.personal_draft, folder)
        self.assertEqual(output, folder)
        self.assertEqual({path.name for path in output.iterdir()}, {"报销汇总单.docx", "报销汇总单.pdf", "发票合并.pdf"})
        self.assertEqual(self.materials.published()[0].output_directory, output)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT * FROM reimbursement_batch_snapshots").fetchone(), old)
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)

    def test_history_reopen_transfers_claim_revisions_and_category(self):
        source = self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        revised = self.edit(source, self.personal_draft, seller_name="合成修订销方")
        row, = self.repo.list_entries(self.personal_draft)
        InvoiceExpenses(self.db).set_categories(self.personal_draft, {revised: category_state(row)},
                                               "office_goods", reason="测试修订")
        plan = self.materials.inspect(self.personal_draft, {"word"}, self.templates).plan
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(plan)
        with self.assertRaisesRegex(ValidationError, "确认"):
            self.materials.history.reopen(self.personal_draft, "改分类")
        draft = self.materials.history.reopen(self.personal_draft, "补发票", confirmed_unsubmitted=True)
        self.assertEqual(self.materials.published(), [])
        voided, = self.materials.published(include_hidden=True)
        self.assertEqual((voided.status, voided.replacement, voided.void_reason), ("voided", draft, "补发票"))
        self.assertTrue(self.materials.verified_files(voided))
        moved, = self.repo.list_entries(draft)
        self.assertEqual((moved["seller_name"], moved["expense_code"], moved["sha256"]),
                         ("合成修订销方", "office_goods", source["sha256"]))
        self.assertEqual(len(self.repo.history(draft, self.repo.key_for(moved))), 1)
        self.assertTrue(self.materials.inspect(draft, {"word"}, self.templates).plan)
        duplicate = self.copy("ticket.png", "blue", self.other, path=self.root / "ticket.png")
        self.assertEqual(duplicate["attempt_status"], "hash_duplicate")
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_history_reopen_rolls_back_transfers_if_new_claim_fails(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        plan = self.materials.inspect(self.personal_draft, {"word"}, self.templates).plan
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(plan)
        with self.db.transaction(write=True) as db:
            db.execute("""
                CREATE TRIGGER abort_test_claim BEFORE INSERT ON invoice_claims
                BEGIN SELECT RAISE(ABORT, 'test rollback'); END
            """)
        with self.assertRaises(StorageError):
            self.materials.history.reopen(self.personal_draft, "测试失败", confirmed_unsubmitted=True)
        entry, = self.materials.published()
        self.assertEqual(entry.status, "generated")
        [source] = self.repo.list_entries(self.personal_draft)
        self.assertEqual(source["import_state"], "active")
        with self.db.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM batch_history_events").fetchone()[0], 0)

    def test_history_hide_restore_and_mark_submitted_never_release_claim(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        plan = self.materials.inspect(self.personal_draft, {"word"}, self.templates).plan
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(plan)
        self.materials.history.set_hidden(self.personal_draft, True)
        self.assertEqual(self.materials.published(), [])
        self.assertTrue(self.materials.published(include_hidden=True)[0].hidden)
        self.materials.history.set_hidden(self.personal_draft, False)
        self.materials.history.mark_submitted(self.personal_draft)
        self.assertEqual(self.materials.published()[0].status, "submitted")
        with self.assertRaisesRegex(ValidationError, "未提交"):
            self.materials.history.reopen(self.personal_draft, "已提交不得改", confirmed_unsubmitted=True)
        duplicate = self.copy("ticket.png", "blue", self.other, path=self.root / "ticket.png")
        self.assertEqual(duplicate["attempt_status"], "hash_duplicate")

    def test_v6_history_migration_backs_up_and_preserves_archive_and_claim(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        plan = self.materials.inspect(self.personal_draft, {"word"}, self.templates).plan
        with patch("services.formal_materials.write_word", self.fake_word):
            self.materials.generate(plan)
        with self.db.transaction(write=True) as db:
            db.execute("DROP TABLE batch_history_events")
            db.execute("PRAGMA user_version=6")
            snapshot = tuple(db.execute("SELECT * FROM reimbursement_batch_snapshots").fetchone())
        self.db.initialize()
        (backup,) = (self.db.path.parent / "migration-backups").glob("pre-v6-to-v7-*.sqlite3")
        with closing(sqlite3.connect(backup.as_uri()+"?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT * FROM reimbursement_batch_snapshots").fetchone(), snapshot)
        with self.db.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT count(*) FROM invoice_claims WHERE released_at IS NULL").fetchone()[0], 1)
        (entry,) = self.materials.published()
        self.assertTrue(self.materials.verified_files(entry))

    def test_template_bank_choice_requires_matching_or_explicit_review(self):
        self.copy("ticket.png", "blue", self.personal_draft, self.ticket())
        check = self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates, bank="中行")
        self.assertTrue(any("不一致" in issue.message for issue in check.issues))
        with self.db.transaction(write=True) as db:
            db.execute("UPDATE bank_accounts SET bank_name='建设银行测试支行' WHERE profile_id=?", (self.personal,))
        self.assertIsNone(self.personal_plan().plan)
        check = self.materials.inspect(self.personal_draft, frozenset({"word"}), self.templates, bank="建行")
        self.assertTrue(check.plan.bank_confirmed)
