from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pdfplumber.utils.text import WordExtractor

from core.invoice_validation import BuyerStandard, InvoiceSettings, assess_invoice, check_amount, prepare_excel_rows
from core.invoices import Candidate, FISCAL_TOLL_TYPE, InvoiceLine
from services.recognition import _Page, _group_pages, _read_page, recognize
from services.vendor_payment import extract_seller_payment, stored_seller_payment


def candidate(page=1, total="16.95", **changes):
    item = InvoiceLine(page, "原始示例", "示例商品", "A", "件", Decimal("1"),
                       Decimal("15"), Decimal("15.00"), "13%", Decimal("1.95"))
    return replace(Candidate(
        page, page, "recognized", invoice_type="数电发票", number="26000000000000000005",
        issued_date="2026-11-29", total_amount=Decimal(total), seller_name="测试销售方",
        seller_tax_id="TAX-001", buyer_name="测试购买方", buyer_tax_id="TAX001",
        identity_reliable=True, items=(item,),
    ), **changes)


def fake_page(*, total=True, quantity=None, unit=None, price="未知", line_amount="15.00", tax="1.95"):
    text = "电子发票\n发票号码：26000000000000000005\n开票日期：2026年11月29日\n项目名称\n"
    if total:
        text += "价税合计（小写）¥16.95"
    words = []

    def add(value, x, y):
        if value is not None:
            words.append({"text": value, "x0": x, "x1": x + 5, "top": y})

    add("电子发票", 350, 12)
    add("名称：测试购买方", 15, 40)
    add("名称：测试销售方", 550, 40)
    add("统一社会信用代码/纳税人识别号：TAX001", 15, 50)
    add("统一社会信用代码/纳税人识别号：SELLER002", 550, 50)
    add("项目名称", 30, 85)
    add("*货品*示例商品", 30, 100)
    add(unit, 360, 100)
    add(quantity, 450, 100)
    add(price, 550, 100)
    add(line_amount, 690, 100)
    add("13%", 830, 100)
    add(tax, 925, 100)
    add("合计", 30, 140)
    if total:
        add("（小写）¥16.95", 800, 154)
    page = Mock(width=1000, height=220, images=[])
    page.extract_text.return_value = text
    page.extract_words.return_value = words
    return page


class RecognitionTests(unittest.TestCase):
    def test_explicit_numbered_continuation_keeps_pages_and_all_rows(self):
        rows = _group_pages([_Page(candidate(1, "33.90"), (1, 2)),
                             _Page(candidate(2, "33.90"), (2, 2))])
        self.assertEqual(len(rows), 1)
        result = rows[0]
        self.assertEqual((result.page_start, result.page_end, result.status), (1, 2, "recognized"))
        self.assertEqual([line.source_page for line in result.items], [1, 2])
        self.assertEqual((result.amount_excl, result.tax_amount), (Decimal("30.00"), Decimal("3.90")))

    def test_multipage_merges_known_buyer_and_preserves_conflicting_pages_for_review(self):
        first = _Page(candidate(1, "33.90", buyer_name="", buyer_tax_id=""), (1, 2))
        second = _Page(candidate(2, "33.90"), (2, 2))
        combined, = _group_pages([first, second])
        self.assertEqual((combined.buyer_name, combined.buyer_tax_id), ("测试购买方", "TAX001"))
        first = replace(first, marker=(1, 3))
        second = replace(second, marker=(2, 3))
        third = _Page(candidate(3, "33.90", buyer_name="另一购方"), (3, 3))
        self.assertEqual([r.status for r in _group_pages([first, second, third])], ["review"] * 3)

    def test_incomplete_or_conflicting_continuation_needs_review(self):
        rows = _group_pages([_Page(candidate(1), (1, 2)), _Page(candidate(3), (2, 2))])
        self.assertEqual([row.status for row in rows], ["review", "review"])
        self.assertEqual([(row.page_start, row.page_end) for row in rows], [(1, 1), (3, 3)])

    def test_independent_second_ticket_with_continuation_word_does_not_merge(self):
        first = _Page(candidate(1))
        second = _Page(candidate(2, number="26000000000000000006"))
        document = Mock(pages=[Mock(), Mock()])
        with patch("services.recognition.pdfplumber.open") as open_pdf, patch.object(
                Path, "is_file", return_value=True), patch("services.recognition._read_page",
                side_effect=[(first, False), (second, True)]):
            open_pdf.return_value.__enter__.return_value = document
            result = recognize(Path("combined.pdf"), Event())
        self.assertEqual([(row.number, row.page_start, row.page_end) for row in result.records],
                         [(first.candidate.number, 1, 1), (second.candidate.number, 2, 2)])

    def test_standalone_uncertain_continuation_preserves_page_evidence(self):
        first = _Page(candidate(1))
        unknown = _Page(candidate(2, number="", identity_reliable=False))
        document = Mock(pages=[Mock(), Mock()])
        with patch("services.recognition.pdfplumber.open") as open_pdf, patch.object(
                Path, "is_file", return_value=True), patch("services.recognition._read_page",
                side_effect=[(first, False), (unknown, True)]):
            open_pdf.return_value.__enter__.return_value = document
            result = recognize(Path("combined.pdf"), Event())
        self.assertEqual([row.page_end for row in result.records], [1, 2])
        self.assertEqual(result.records[1].status, "review")
        self.assertEqual(result.records[1].items, unknown.candidate.items)

    def test_native_pdf_text_and_words_share_one_pass_without_using_image_path(self):
        # A minimal PDF with actual native text and a single real pdfplumber Page.
        stream = b"BT /F1 12 Tf 25 300 Td (ordinary native PDF text) Tj ET"
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 400] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        ]
        content = bytearray(b"%PDF-1.4\n")
        offsets = []
        for index, obj in enumerate(objects, 1):
            offsets.append(len(content))
            content.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
        xref = len(content)
        content.extend(b"xref\n0 6\n0000000000 65535 f \n")
        for offset in offsets:
            content.extend(f"{offset:010} 00000 n \n".encode())
        content.extend(f"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n{xref}\n%%EOF\n".encode())
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "native.pdf"
            path.write_bytes(content)
            with patch.object(WordExtractor, "extract_wordmap", autospec=True,
                              side_effect=WordExtractor.extract_wordmap) as extraction, patch(
                    "services.recognition.Image.open") as image:
                result = recognize(path, Event())
            self.assertEqual((result.status, result.page_count), ("non_invoice", 1))
            self.assertEqual(extraction.call_count, 1)
            image.assert_not_called()

    def test_sparse_text_on_full_page_image_goes_to_ocr(self):
        scan = Mock(width=600, height=800, images=[dict(width=590, height=780)])
        scan.extract_text.return_value = "扫描文档"
        result, _ = _read_page(scan, Path("sample.pdf"), 1)
        self.assertEqual(result.candidate.status, "ocr")

    def test_missing_tax_ids_do_not_make_complete_text_invoice_partial(self):
        page = fake_page()
        words = page.extract_words.return_value
        words[:] = [word for word in words if "纳税人识别号" not in word["text"]]
        result, _ = _read_page(page, Path("without-tax.pdf"), 1)
        self.assertEqual((result.candidate.buyer_tax_id, result.candidate.seller_tax_id), ("", ""))
        self.assertEqual(result.candidate.status, "recognized")

    def test_seller_bank_from_remarks_excludes_buyer_numbers_and_line_numbers(self):
        page = fake_page()
        page.extract_text.return_value += (
            "\\n购方开户银行：另一银行；银行账号：998877"
            "\\n销方开户银行：示例银行东路支行；银行账号：00 0101；联行号：999000"
        )
        parsed, _ = _read_page(page, Path("remarks.pdf"), 1)
        self.assertEqual(stored_seller_payment(parsed.candidate.raw_fields),
                         ({"示例银行东路支行"}, {"000101"}))

    def test_seller_account_on_next_remark_line_and_buyer_only_text(self):
        evidence = extract_seller_payment("销方开户行：示例银行\n银行帐号：０００１０１", [], 800)
        self.assertEqual(evidence, {"banks": ["示例银行"], "accounts": ["000101"]})
        evidence = extract_seller_payment("购方开户银行：另一银行；银行账号：123456", [], 800)
        self.assertEqual(evidence, {"banks": [], "accounts": []})

    def test_buyer_and_amount_are_independent_of_recognition(self):
        matching = candidate(total="16.95")
        amount_bad = replace(matching, total_amount=Decimal("16.96"))
        self.assertEqual(amount_bad.status, "recognized")
        self.assertEqual(check_amount(amount_bad).state, "conflict")
        mismatch = replace(matching, printed_excl=Decimal("15.01"), printed_tax=Decimal("1.94"))
        self.assertEqual(check_amount(mismatch).state, "conflict")
        status = assess_invoice(matching, InvoiceSettings(BuyerStandard("另一单位", "TAX001")), "normal", excel=False)
        self.assertEqual((status.buyer_state, status.amount_state, status.business_state),
                         ("mismatch", "verified_total", "prohibited"))

    def test_shifted_and_split_headings_separate_fields_and_preserve_discount(self):
        page = fake_page()
        words = page.extract_words.return_value
        words[:] = [word for word in words if word["top"] == 50]
        page.extract_text.return_value = (
            "26000000000000000005 发票号码：\\n电子发票\\n项目名称 规格型号 单位 数量 单价 金额 税率 税额"
            "\\n开票日期：2026年11月29日\\n价税合计（小写）¥26.74"
        )

        def add(text, x0, x1, top):
            words.append(dict(text=text, x0=x0, x1=x1, top=top))

        add("发票号码:", 743, 803, 20)
        add("26000000000000000005", 816, 941, 17)
        add("名", 70, 84, 40)
        add("称", 91, 105, 40)
        add(":", 105, 113, 44)
        add("测试购买方", 116, 177, 40)
        for text, x0, x1 in (("项目名称", 95, 155), ("规格型号", 262, 322), ("单位", 384, 414),
                             ("数", 505, 520), ("量", 524, 539), ("单", 620, 635), ("价", 640, 654),
                             ("金", 738, 753), ("额", 761, 776), ("税率", 785, 865),
                             ("税", 931, 946), ("额", 954, 969)):
            add(text, x0, x1, 85)
        for top, values in ((100, ("26.46", "3.44")), (120, ("-2.80", "-0.36"))):
            add("*货品*示例", 40, 140, top)
            add(values[0], 743, 775, top)
            add("13%", 806, 824, top)
            add(values[1], 944, 971, top)
        add("个", 392, 404, 100)
        add("1", 532, 539, 100)
        add("26.46", 622, 654, 100)
        add("合计", 50, 75, 140)
        add("23.66", 680, 727, 140)
        add("3.08", 935, 971, 140)
        add("（小写）¥26.74", 766, 830, 154)

        entry, _ = _read_page(page, Path("shifted.pdf"), 1)
        result = entry.candidate
        self.assertEqual(result.number, "26000000000000000005")
        self.assertEqual(result.buyer_name, "测试购买方")
        first, discount = result.items
        self.assertEqual((first.quantity, first.unit_price, first.amount_excl, first.tax_rate, first.tax_amount),
                         (Decimal(1), Decimal("26.46"), Decimal("26.46"), "13%", Decimal("3.44")))
        self.assertEqual((discount.quantity, discount.unit_price, discount.amount_excl, discount.tax_rate,
                          discount.tax_amount), (None, None, Decimal("-2.80"), "13%", Decimal("-0.36")))
        self.assertEqual(check_amount(result).state, "verified_split")
        self.assertEqual(first.raw_fields["quantity_source"], "pdf_text")
        self.assertEqual(first.raw_fields["unit_source"], "pdf_text")
        self.assertEqual(discount.raw_fields["quantity_source"], "system_default")

    def test_glued_numeric_words_split_only_at_distinct_glyph_columns(self):
        page = fake_page(quantity=None, price=None, line_amount=None)
        words = page.extract_words.return_value
        words[:] = [word for word in words if word["text"] != "13%"]

        def merged(text, parts):
            chars = [dict(text=glyph, x0=start + index * 4, x1=start + index * 4 + 4, top=100)
                     for part, start in parts for index, glyph in enumerate(part)]
            words.append(dict(text=text, x0=chars[0]["x0"], x1=chars[-1]["x1"], top=100, chars=chars))

        merged("115.00", [("1", 495.1), ("15.00", 500.5)])
        merged("15.0013%", [("15.00", 730), ("13%", 751)])
        result, _ = _read_page(page, Path("glued.pdf"), 1)
        row, = result.candidate.items
        self.assertEqual((row.quantity, row.unit_price, row.amount_excl, row.tax_rate, row.tax_amount),
                         (Decimal(1), Decimal("15.00"), Decimal("15.00"), "13%", Decimal("1.95")))
        self.assertEqual(row.raw_fields["joined_numeric_words"], "115.00 | 15.0013%")
        self.assertEqual(check_amount(result.candidate).state, "verified_total")

    def test_passenger_invoice_reads_price_before_quantity_without_unit_or_spec_columns(self):
        page = fake_page()
        page.extract_words.return_value = [
            word for word in page.extract_words.return_value if word["top"] < 85
        ]
        page.extract_text.return_value = (
            "电子发票\n发票号码：26000000000000000005\n开票日期：2026年12月7日\n"
            "项目名称 单 价 数 量 金 额 税率/征收率 税 额\n价税合计（小写）¥10.61"
        )
        words = page.extract_words.return_value
        for text, x0, x1, top in (
            ("项目名称", 129, 190, 85), ("单", 320, 335, 85), ("价", 350, 365, 85),
            ("数", 470, 485, 85), ("量", 500, 515, 85), ("金", 603, 619, 85),
            ("额", 634, 649, 85), ("税率/征收率", 715, 798, 85),
            ("税", 931, 946, 85), ("额", 961, 976, 85),
            ("*交通运输服务*客运服务", 24, 190, 100), ("10.3", 335, 365, 100), ("1", 508, 515, 100),
            ("10.30", 611, 649, 100), ("3%", 749, 764, 100), ("0.31", 946, 976, 100),
            ("费", 24, 39, 112), ("合", 114, 129, 140), ("计", 160, 175, 140),
            ("¥10.30", 600, 649, 139), ("¥0.31", 935, 976, 139), ("（小写）¥10.61", 745, 830, 174),
        ):
            words.append(dict(text=text, x0=x0, x1=x1, top=top))

        result, _ = _read_page(page, Path("passenger.pdf"), 1)
        row, = result.candidate.items
        self.assertEqual((row.quantity, row.unit_price, row.amount_excl, row.tax_rate, row.tax_amount),
                         (Decimal(1), Decimal("10.3"), Decimal("10.30"), "3%", Decimal("0.31")))
        self.assertEqual((row.specification, row.unit), ("", ""))
        self.assertEqual(check_amount(result.candidate).state, "verified_split")

        words[:] = [word for word in words if word["text"] != "10.30"]
        missing, _ = _read_page(page, Path("passenger.pdf"), 1)
        self.assertIsNone(missing.candidate.items[0].amount_excl)
        self.assertEqual(check_amount(missing.candidate).state, "incomplete")

    def test_wrapped_discount_product_suffix_is_not_a_different_model(self):
        page = fake_page()
        words = page.extract_words.return_value
        words[:] = [word for word in words if word["top"] < 100]
        page.extract_text.return_value = page.extract_text.return_value.replace("16.95", "85.44")
        for text, x, y in (
            ("*电线电缆*示例通讯线", 28, 100), ("CM253", 215, 100), ("个", 350, 100),
            ("1", 452, 100), ("78.7610619", 551, 100), ("78.76", 685, 100), ("13%", 813, 100),
            ("10.24", 921, 100), ("工业级FT2", 28, 110),
            ("*电线电缆*示例通讯线", 28, 126), ("-3.15", 685, 126), ("13%", 813, 126),
            ("-0.41", 921, 126), ("工业级FT2", 28, 136),
            ("合计", 28, 165), ("¥75.61", 685, 161.5), ("¥9.83", 921, 161.5),
            ("（小写）¥85.44", 810, 179),
        ):
            words.append(dict(text=text, x0=x, x1=x + 6, top=y))

        ticket, _ = _read_page(page, Path("cable.pdf"), 1)
        original, discount = ticket.candidate.items
        self.assertEqual(discount.product_name, original.product_name)
        self.assertEqual((original.specification, discount.specification), ("CM253", ""))
        self.assertEqual(check_amount(ticket.candidate).state, "verified_split")
        net, issues = prepare_excel_rows(ticket.candidate)
        self.assertFalse(issues)
        self.assertEqual([(row.line.amount_excl, row.line.tax_amount) for row in net],
                         [(Decimal("75.61"), Decimal("9.83"))])

        words.append(dict(text="CM254", x0=215, x1=221, top=126))
        different, _ = _read_page(page, Path("cable.pdf"), 1)
        self.assertEqual(different.candidate.items[1].specification, "CM254")
        self.assertTrue(prepare_excel_rows(different.candidate)[1])

    def test_goods_name_wrap_and_slightly_offset_amount_stay_in_one_item(self):
        page = fake_page(quantity="1", price="15.0000")
        by_text = {w["text"]: w for w in page.extract_words.return_value}
        by_text["*货品*示例商品"]["text"] = "*实验材料*高纯石英管"
        for label in ("15.00", "1.95"):
            by_text[label]["top"] += 3
        page.extract_words.return_value.append(dict(text="AB205Z", x0=28, x1=64, top=110))

        result, _ = _read_page(page, Path("goods.pdf"), 1)
        row, = result.candidate.items
        self.assertTrue(row.product_name.endswith("AB205Z"))
        self.assertEqual(row.specification, "")
        self.assertEqual((row.amount_excl, row.tax_amount), (Decimal("15.00"), Decimal("1.95")))
        self.assertEqual(check_amount(result.candidate).state, "verified_total")

    def test_toll_vat_uses_travel_headings_and_requires_evidence_for_no_tax(self):
        page = fake_page()
        page.extract_words.return_value = [
            w for w in page.extract_words.return_value
            if w["top"] < 85 and w["x0"] < 500
        ]
        page.extract_text.return_value = (
            "电子发票\n发票号码：26000000000000000005\n开票日期：2026年12月7日\n"
            "项目名称 车牌号 类型 通行日期起 通行日期止 金额 税率 税额\n"
            "价税合计（小写）¥32.00"
        )
        words = page.extract_words.return_value
        for value, x, y in (
            ("项目名称", 145, 85), ("车牌号", 302, 85), ("类型", 420, 85), ("通行日期起", 503, 85),
            ("通行日期止", 603, 85), ("金额", 746, 85), ("税率", 846, 85), ("税额", 945, 85),
            ("*通行费*高速公路通行费", 30, 100), ("测试车牌", 301, 100), ("一型", 419, 100),
            ("20261201", 504, 100), ("20261201", 605, 100), ("32.00", 748, 100),
            ("不征", 834, 100), ("税", 855, 100), ("***", 943, 100), ("合计", 38, 140),
            ("¥32.00", 741, 140), ("（小写）¥32.00", 802, 154),
            ("名称：合成收款方", 75, 183), ("纳税人识别号：TOLL25", 75, 198),
        ):
            words.append(dict(text=value, x0=x, x1=x + 10, top=y))
        result, _ = _read_page(page, Path("toll.pdf"), 1)
        row, = result.candidate.items
        self.assertEqual(result.candidate.seller_name, "合成收款方")
        self.assertEqual((row.specification, row.unit, row.quantity), ("", "", None))
        self.assertEqual((row.amount_excl, row.tax_amount), (Decimal("32.00"), Decimal(0)))
        self.assertEqual(row.raw_fields["tax_amount_source"], "printed_no_tax")
        self.assertEqual(check_amount(result.candidate).state, "verified_total")

        words[:] = [word for word in words if not (word["top"] == 100 and 823 <= word["x0"] < 900)]
        words.append(dict(text="3%", x0=846, x1=865, top=100))
        taxable, _ = _read_page(page, Path("toll.pdf"), 1)
        self.assertIsNone(taxable.candidate.items[0].tax_amount)
        self.assertEqual(check_amount(taxable.candidate).state, "incomplete")
        next(word for word in words if word["text"] == "***")["text"] = "不征税"
        contradictory, _ = _read_page(page, Path("toll.pdf"), 1)
        self.assertEqual(check_amount(contradictory.candidate).state, "incomplete")

    def test_fiscal_toll_reads_official_format_without_tax_columns(self):
        page = fake_page()
        page.extract_text.return_value = (
            f"{FISCAL_TOLL_TYPE}（电子）\n票据代码：33029926 票据号码：0000000100\n"
            "交款人：测试购买方\n开票日期：2026-12-07\n项目名称 金额（元）\n金额合计（小写）¥12.50"
        )
        words = page.extract_words.return_value
        words.clear()
        for value, x, y in (
            ("票据代码：33029926", 120, 25), ("票据号码：0000000100", 650, 25),
            ("交款人统一社会信用代码：TAX001", 121, 37), ("开票日期：2026年12月7日", 650, 52),
            ("交款人：测试购买方", 120, 52), ("项目编码", 132, 85), ("项目名称", 347, 85),
            ("单位", 460, 85), ("数量", 539, 85), ("标准", 621, 85), ("金额（元）", 720, 85),
            ("备注", 840, 85), ("0001", 133, 100), ("高速公路通行费", 342, 100),
            ("次", 462, 100), ("1", 540, 100), ("12.50", 622, 100), ("12.50", 725, 100),
            ("金额合计（大写）", 120, 145), ("（小写）¥12.50", 705, 145),
            ("收款单位（章）：测试公路单位", 120, 193), ("复核人：合成", 650, 193),
        ):
            words.append(dict(text=value, x0=x, x1=x + 12, top=y))
        result, _ = _read_page(page, Path("fiscal.pdf"), 1)
        ticket = result.candidate
        item, = ticket.items
        self.assertEqual(ticket.identity_key, "fiscal-toll:33029926:0000000100")
        self.assertEqual(ticket.issued_date, "2026-12-07")
        self.assertEqual((ticket.buyer_name, ticket.seller_name), ("测试购买方", "测试公路单位"))
        self.assertEqual((item.product_name, item.amount_excl, item.tax_amount), ("高速公路通行费", Decimal("12.50"), Decimal(0)))
        self.assertEqual(item.raw_fields["tax_amount_source"], "fiscal_toll_without_tax_column")
        assessment = assess_invoice(ticket, InvoiceSettings(BuyerStandard("测试购买方", "TAX001")), "normal", excel=False)
        self.assertEqual((assessment.amount_state, assessment.business_state), ("verified_total", "usable"))

    def test_sparse_passenger_table_reads_amount_without_assuming_absent_tax_is_zero(self):
        page = fake_page()
        words = page.extract_words.return_value
        words[:] = [word for word in words if word["top"] < 85]
        for value, x, top in (
            ("项目名称", 125, 85), ("单价", 310, 85), ("数量", 470, 85), ("金额", 610, 85),
            ("*交通运输服务*客运服务费", 28, 100), ("15", 313, 100),
            ("1", 475, 100), ("15.00", 615, 100), ("合计", 40, 140),
            ("（小写）¥16.95", 814, 155),
        ):
            words.append(dict(text=value, x0=x, x1=x + 14, top=top))
        entry, _ = _read_page(page, Path("sparse-ride.pdf"), 1)
        line, = entry.candidate.items
        self.assertEqual((line.quantity, line.unit_price, line.amount_excl), (Decimal(1), Decimal(15), Decimal(15)))
        self.assertEqual((line.specification, line.unit, line.tax_amount), ("", "", None))
        self.assertEqual(check_amount(entry.candidate).state, "incomplete")

    def test_railway_reads_fare_independent_of_trip_and_original_invoice_number(self):
        page = fake_page()
        words = [
            ("电子发票（铁路电子客票）", 300, 15), ("发票号码：26000000000000000005", 35, 38),
            ("开票日期：2026-12-07", 665, 38), ("2026年12月03日 07:10开", 30, 86),
            ("票价：￥58.00", 35, 110), ("原发票号码：25000000000000000002", 540, 150),
            ("电子客票号：26000000000000001455", 35, 150),
            ("购买方名称：合成采购单位", 35, 171), ("统一社会信用代码：TEST00000000000001", 540, 171),
        ]
        page.extract_text.return_value = "\n".join(word[0] for word in words)
        page.extract_words.return_value = [dict(text=text, x0=x, x1=x+10, top=y) for text, x, y in words]
        entry, _ = _read_page(page, Path("rail.pdf"), 2)
        ticket = entry.candidate
        self.assertEqual((ticket.invoice_type, ticket.issued_date, ticket.total_amount),
                         ("铁路电子客票", "2026-12-07", Decimal("58.00")))
        self.assertEqual((ticket.number, ticket.buyer_name, ticket.buyer_tax_id),
                         ("26000000000000000005", "合成采购单位", "TEST00000000000001"))
        self.assertIsNone(ticket.tax_amount)
        self.assertFalse(ticket.items)
        self.assertEqual(check_amount(ticket).state, "incomplete")

        page.extract_words.return_value.extend(
            dict(text=value, x0=x, x1=x+20, top=124)
            for value, x in (("金额：￥53.21", 40), ("税率：9%", 155), ("税额：￥4.79", 280))
        )
        entry, _ = _read_page(page, Path("rail.pdf"), 2)
        self.assertEqual(check_amount(entry.candidate).state, "verified_split")
        self.assertEqual([row.source_page for row in entry.candidate.items], [2])
        self.assertEqual(entry.candidate.printed_tax, Decimal("4.79"))

        next(word for word in page.extract_words.return_value if "购买方名称" in word["text"])["text"] = "购买方名称："
        entry, _ = _read_page(page, Path("rail.pdf"), 2)
        self.assertEqual(entry.candidate.buyer_name, "")
        self.assertEqual(entry.candidate.buyer_tax_id, "TEST00000000000001")

    def test_airline_amounts_are_read_from_named_columns_and_exclude_insurance(self):
        page = fake_page()
        words = [
            ("电子发票（航空运输电子客票行程单）", 275, 15),
            ("发票号码：26000000000000000006", 720, 48), ("航班号", 440, 80),
            ("MU4021", 440, 96), ("票价", 210, 108), ("燃油附加费", 320, 108),
            ("增值税税率", 425, 108), ("增值税税额", 500, 108), ("民航发展基金", 610, 108),
            ("其他税费", 720, 108), ("合计", 830, 108),
            ("￥800.00", 213, 126), ("50.00", 325, 126), ("9%", 431, 126),
            ("76.50", 503, 126), ("50.00", 612, 126), ("0.00", 725, 126), ("￥976.50", 835, 126),
            ("保险费：30.00", 835, 144), ("填开单位：合成出票方", 330, 165),
            ("填开日期：2026年12月07日", 815, 165),
            ("购买方名称：合成采购单位", 30, 180), ("统一社会信用代码/纳税人识别号：TEST00000000000001", 525, 180),
        ]
        page.extract_text.return_value = "\n".join(word[0] for word in words)
        page.extract_words.return_value = [dict(text=text, x0=x, x1=x+8, top=y) for text, x, y in words]
        entry, _ = _read_page(page, Path("air.pdf"), 1)
        ticket = entry.candidate
        self.assertEqual((ticket.number, ticket.total_amount, ticket.tax_amount),
                         ("26000000000000000006", Decimal("976.50"), Decimal("76.50")))
        self.assertEqual((ticket.seller_name, ticket.issued_date, ticket.buyer_tax_id),
                         ("合成出票方", "2026-12-07", "TEST00000000000001"))
        self.assertEqual(ticket.raw_fields["passenger_amounts"]["fare"], "¥800.00")
        self.assertIsNone(ticket.amount_excl)
        self.assertEqual(check_amount(ticket).state, "incomplete")

        page.extract_words.return_value = [word for word in page.extract_words.return_value
                                           if word["text"] != "￥976.50"]
        entry, _ = _read_page(page, Path("air.pdf"), 1)
        self.assertIsNone(entry.candidate.total_amount)
        self.assertEqual(entry.candidate.tax_amount, Decimal("76.50"))

    def test_railway_title_on_vat_layout_keeps_actual_goods_lines(self):
        page = fake_page(quantity="1", unit="张")
        page.extract_text.return_value = page.extract_text.return_value.replace("电子发票", "电子发票（铁路电子客票）")
        entry, _ = _read_page(page, Path("rail-vat.pdf"), 1)
        self.assertEqual(entry.candidate.items[0].raw_name, "*货品*示例商品")
        self.assertEqual(check_amount(entry.candidate).state, "verified_total")

    def test_explicit_page_markers_without_consistent_amounts_stay_separate(self):
        pages = [_Page(candidate(1, "31.90"), (1, 2)), _Page(candidate(2, "31.90"), (2, 2))]
        records = _group_pages(pages)
        self.assertEqual([(r.page_start, r.page_end, r.status) for r in records],
                         [(1, 1, "review"), (2, 2, "review")])

    def test_multiple_numeric_tokens_in_one_lane_are_not_concatenated(self):
        page = fake_page(quantity="1", unit="件", price="26.46")
        page.extract_words.return_value.append(dict(text="1", x0=515, x1=522, top=100))
        entry, _ = _read_page(page, Path("ambiguous.pdf"), 1)
        self.assertIsNone(entry.candidate.items[0].unit_price)
        self.assertEqual(entry.candidate.items[0].raw_fields["unit_price"], "1 26.46")

    def test_preserves_incomplete_row_and_optional_invalid_price(self):
        entry, _ = _read_page(fake_page(), Path("synthetic.pdf"), 1)
        result = entry.candidate
        self.assertEqual(result.status, "recognized")
        row, = result.items
        self.assertIsNone(row.quantity)
        self.assertEqual(row.unit, "")
        self.assertEqual(row.raw_fields["quantity_source"], "system_default")
        self.assertEqual(row.raw_fields["unit_source"], "system_default")
        self.assertEqual(row.raw_fields["unit_price"], "未知")
        self.assertIsNone(row.unit_price)
        self.assertEqual(row.amount_excl, Decimal("15.00"))
        self.assertEqual(row.tax_amount, Decimal("1.95"))

    def test_unreadable_quantity_and_placeholder_unit_keep_their_original_evidence(self):
        entry, _ = _read_page(fake_page(quantity="读不清", unit="—", price=None), Path("synthetic.pdf"), 1)
        row, = entry.candidate.items
        self.assertEqual((row.quantity, row.unit), (None, ""))
        self.assertEqual((row.raw_fields["quantity"], row.raw_fields["unit"]), ("读不清", "—"))
        self.assertEqual((row.raw_fields["quantity_source"], row.raw_fields["unit_source"]),
                         ("system_default", "system_default"))
        self.assertEqual(entry.candidate.status, "recognized")
        self.assertEqual(check_amount(entry.candidate).state, "verified_total")

    def test_keeps_anchor_without_amount_and_leaves_blank_tax_as_missing(self):
        entry, _ = _read_page(fake_page(total=False, quantity="1", unit="件", line_amount=None, tax="—"),
                              Path("synthetic.pdf"), 1)
        result = entry.candidate
        self.assertEqual(result.number, "26000000000000000005")
        self.assertIsNone(result.total_amount)
        row, = result.items
        self.assertIsNone(row.amount_excl)
        self.assertEqual(row.raw_fields["tax_amount"], "—")
        self.assertIsNone(row.tax_amount)
        self.assertEqual(check_amount(result).state, "incomplete")

    def test_explicit_zero_preserved_and_optional_blank_does_not_prevent_use(self):
        entry, _ = _read_page(fake_page(quantity="1", unit="件", price=None, line_amount="16.95", tax="0.00"),
                              Path("synthetic.pdf"), 1)
        result = entry.candidate
        self.assertEqual(result.status, "recognized")
        self.assertEqual(result.items[0].tax_amount, Decimal(0))
        rule = InvoiceSettings(BuyerStandard("测试购买方", "TAX001"), "办公耗材")
        self.assertEqual(assess_invoice(result, rule, "normal").business_state, "usable")
