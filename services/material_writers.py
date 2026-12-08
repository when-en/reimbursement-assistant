"""Adapt validated desktop invoices to the established Excel and Word COM writers."""
from base64 import b64encode
import ctypes
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from openpyxl import load_workbook
import pdfplumber

from config.expense_template import WORD_EXPENSE_AMOUNT_CELLS
from config.material_templates import BANK_OPTIONS, COMMITMENTS, PAYMENT_CELLS, TOTAL_ANCHOR, TOTAL_CELL, VENDOR_FIRST_PARAGRAPH, VENDOR_LABELS
from core.invoice_validation import prepare_excel_rows, resolve_excel_goods
from core.invoices import amount_text
from core.models import ValidationError
from database.migrations import EXPENSE_CATEGORIES
from reimbursement_automation import (
    Invoice, InvoiceItem, ReimbursementError, build_self_purchase_workbook, chinese_currency_upper,
)


def write_excel(template, output, context, invoices):
    logical = []
    sources = []
    overrides = dict(context.request.excel_fields)
    for record_id, original_name, candidate in invoices:
        items = []
        details = overrides.get(record_id, ())
        rows, issues = prepare_excel_rows(candidate, details)
        if issues:
            raise ValidationError(" ".join(message for _, message in issues))
        for row in rows:
            row_index, line = row.line_number, row.line
            override = details[row_index - 1] if row_index <= len(details) else None
            goods = resolve_excel_goods(line, override)
            item = InvoiceItem(
                line.raw_name, line.product_name, "", goods.unit,
                goods.quantity, None, line.amount_excl, line.tax_rate, line.tax_amount, line.source_page,
                product_category=goods.category,
            )
            items.append(item)
            source = {"invoice_id": record_id, "line": row_index, "page": line.source_page,
                      "excel_row": len(sources) + 2, "field_sources": goods.sources,
                      "units": {"recognized": line.raw_fields.get("unit", line.unit), "exported": goods.unit,
                                "source": goods.sources["unit"]},
                      "price_omitted": line.unit_price is not None}
            if line.tax_amount == 0 and line.raw_fields.get("tax_amount_source"):
                source["field_sources"]["tax_amount"] = line.raw_fields["tax_amount_source"]
            if row.adjustments:
                source["adjustments"] = [
                    {"line": number, "page": candidate.items[number - 1].source_page,
                     "amount_excl": amount_text(candidate.items[number - 1].amount_excl),
                     "tax_amount": amount_text(candidate.items[number - 1].tax_amount)}
                    for number in row.adjustments
                ]
            sources.append(source)
        logical.append(Invoice(
            original_name, candidate.page_start, candidate.invoice_type, candidate.number, candidate.issued_date,
            candidate.buyer_name, candidate.buyer_tax_id, candidate.seller_name, candidate.seller_tax_id,
            candidate.total_amount, "", items,
        ))
    try:
        build_self_purchase_workbook(template, output, logical, verified_desktop=True)
        workbook = load_workbook(output, read_only=True, data_only=False)
        try:
            rows = workbook["导入"].iter_rows(min_row=2, max_row=len(sources) + 1, max_col=12)
            for saved, item in zip(rows, (item for invoice in logical for item in invoice.items), strict=True):
                values = (item.product_category, item.product_name, None, None,
                          item.quantity, item.unit, item.amount_excl, item.tax_amount, None, None, None, None)
                for cell, expected in zip(saved, values, strict=True):
                    actual = cell.value
                    if isinstance(expected, Decimal) and actual is not None:
                        actual = Decimal(str(actual))
                    if actual != expected or cell.data_type == "f":
                        raise ValidationError("Excel 保存后有商品字段回读不一致。")
        finally:
            workbook.close()
    except ReimbursementError as error:
        raise ValidationError(str(error)) from None
    return sources


def bank_option(name):
    return next((key for key, aliases in BANK_OPTIONS.items() if "".join(name.split()) in aliases), None)


def run_word_script(script, payload):
    executable = Path(os.environ.get("SystemRoot", r"C:\\Windows"))
    executable /= "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [str(executable), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    options = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
               "creationflags": subprocess.CREATE_NO_WINDOW}
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        # Let the system PowerShell and Office find their own runtime DLLs.
        set_dll_directory = ctypes.windll.kernel32.SetDllDirectoryW
        set_dll_directory.argtypes = (ctypes.c_wchar_p,)
        set_dll_directory(None)
        try:
            process = subprocess.Popen(command, **options)
        finally:
            set_dll_directory(bundled)
    else:
        process = subprocess.Popen(command, **options)
    with process:
        try:
            stdout, _ = process.communicate(payload, timeout=120)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        return stdout, process.returncode


def write_word(template, output, pdf, context, selected_bank, *, vendor=False):
    categories = dict(context.category_totals)
    box, tick = "□", "√"
    bank = "银行（" + "".join(key + box for key in BANK_OPTIONS) + "）"
    payment = context.request.payment
    total = f"{context.invoice_total:.2f}"
    values = {"name": payment.name, "employee_id": payment.employee_id,
              "account": payment.account, "transfer": total}
    vendor_values = ()
    if vendor:
        values = dict.fromkeys(values, "")
        vendor_values = tuple(label + value for label, value in zip(
            VENDOR_LABELS, (payment.name, payment.bank, payment.account), strict=True))
    upper = chinese_currency_upper(context.invoice_total)
    data = {
        "template": str(template), "docx": str(output), "pdf": str(pdf) if pdf else "",
        "categories": [
            {"row": row, "column": col, "label": label,
             "value": f"{categories[key]:.2f}" if key in categories else ""}
            for key, label in EXPENSE_CATEGORIES for row, col in (WORD_EXPENSE_AMOUNT_CELLS[key],)
        ],
        "payment": [{"row": row, "column": col, "label": label, "value": values[key]}
                    for key, (row, col, label) in PAYMENT_CELLS.items()],
        "total": {"row": TOTAL_CELL[0], "column": TOTAL_CELL[1], "label": TOTAL_ANCHOR[2],
                  "upper": upper, "value": total, "prefix": "¥："},
        "bank": {"row": 12, "column": 4, "selected": selected_bank, "before": bank,
                 "after": bank.replace(selected_bank + box, selected_bank + tick, 1) if selected_bank else bank},
        "vendor": vendor_values, "vendor_offset": VENDOR_FIRST_PARAGRAPH,
        "commitments": COMMITMENTS, "box": box, "tick": tick,
    }
    script = Path(__file__).with_name("fill_desktop_word.ps1")
    try:
        answer_bytes, return_code = run_word_script(
            script, b64encode(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValidationError("无法启动 Word COM 或生成超时，请确认桌面版 Microsoft Word 可正常打开。") from None
    answer = answer_bytes.decode("ascii", errors="ignore").strip()
    ok = re.search(r"(?m)^OK:(\d+)\s*$", answer)
    if return_code or not ok or not output.is_file():
        stage = re.search(r"(?m)^FAILED:(word|template|marks|readback_[a-z]+|vendor|pdf|input)\s*$", answer)
        detail = {"word": "启动 Word", "template": "校验或填写模板", "marks": "勾选承诺或银行",
                  "readback_pages": "回读 Word 页数", "readback_cells": "回读 Word 表内字段",
                  "readback_total": "回读 Word 大小写金额", "readback_marks": "回读 Word 勾选标记", "vendor": "写入对公收款栏",
                  "readback_vendor": "回读对公收款栏", "pdf": "导出 PDF", "input": "载入生成参数"}
        name = detail.get(stage[1], "生成 Word") if stage else "生成 Word"
        raise ValidationError(f"{name}失败，材料未发布。请检查模板和桌面版 Microsoft Word。")
    if pdf:
        people = (tuple(zip(("收款名称", "销方开户银行", "银行账号"), vendor_values, strict=True)) if vendor else
                  (("姓名", payment.name), ("工（学）号", payment.employee_id), ("银行卡号", payment.account)))
        expected = (*people, ("小写合计", total), ("大写合计", upper), ("银行选项", data["bank"]["after"]),
                    *(("承诺勾选", tick + item) for item in COMMITMENTS),
                    *(("分类金额", f"{amount:.2f}") for amount in categories.values()))
        try:
            with pdfplumber.open(pdf) as document:
                content = "".join("".join((page.extract_text() or "").split()) for page in document.pages)
                # Wrapped values in adjacent columns can interleave in the page text.
                # The ruled cells keep each value together when a name spans two lines.
                cells = ["".join(text.split()) for page in document.pages for table in page.extract_tables()
                         for row in table for text in row if text]
                regions = [content, *cells]
                if len(document.pages) != int(ok[1]):
                    raise ValidationError("PDF 页数与已验证的 Word 不一致。")
                missing = {label for label, token in expected
                           if not any("".join(token.split()) in region for region in regions)}
                if missing:
                    raise ValidationError("PDF 关键字段回读失败。请检查 " + "、".join(sorted(missing)) + "。")
        except (OSError, ValueError):
            raise ValidationError("导出的 PDF 无法回读。") from None
