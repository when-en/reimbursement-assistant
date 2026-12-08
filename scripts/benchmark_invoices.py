"""Measure the desktop import pipeline on local PDF samples without exposing invoice data."""

import argparse
from collections import Counter
from contextlib import ExitStack
from decimal import Decimal
from functools import wraps
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from unittest.mock import patch

# Permit direct execution from a source checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pdfplumber.page import Page
from pdfplumber.utils.text import WordExtractor, WordMap
from core.invoice_validation import check_amount, name_key, tax_key
from core.invoices import compact, decimal_text
from core.models import DraftForm, PaymentMethod, ProfileForm
from database.connection import Database
from database.invoice_repository import InvoiceRepository
from database.repository import Repository
from services import invoice_import, recognition
from storage.invoice_files import InvoiceStorage


def measure(paths):
    times, counts, results, shape = Counter(), Counter(), Counter(), Counter()
    extracted_fields = sha256()
    counts["ocr_engine_calls"] = 0
    times["ocr"] = 0

    def instrument(stack, owner, name, key, observe=None):
        original = getattr(owner, name)

        @wraps(original)
        def profile(*args, **kwargs):
            start = perf_counter()
            try:
                result = original(*args, **kwargs)
                if observe:
                    observe(result)
                return result
            finally:
                counts[key] += 1
                times[key] += perf_counter() - start

        stack.enter_context(patch.object(owner, name, profile))

    def record(result):
        results["file:" + result.status] += 1
        counts["pages"] += result.page_count
        shape["multipage_files"] += result.page_count > 1
        for invoice in result.records:
            results["record:" + invoice.status] += 1
            results["amount:" + check_amount(invoice).state] += 1
            totals = {
                "identity_present": invoice.identity_key is not None,
                "buyer_fields_present": bool(invoice.buyer_name and invoice.buyer_tax_id),
                "lines": len(invoice.items),
                "complex_records_3plus_lines": len(invoice.items) >= 3,
                "lines_with_name": sum(bool(line.product_name) for line in invoice.items),
                "lines_with_net": sum(line.amount_excl is not None for line in invoice.items),
                "lines_with_tax": sum(line.tax_amount is not None for line in invoice.items),
                "negative_lines": sum(line.amount_excl is not None and line.amount_excl < 0 for line in invoice.items),
            }
            shape.update(totals)
            fields = [invoice.number, invoice.code, invoice.page_start, invoice.page_end, invoice.issued_date,
                      invoice.buyer_name, invoice.buyer_tax_id, invoice.seller_name, invoice.seller_tax_id,
                      decimal_text(invoice.total_amount), decimal_text(invoice.printed_excl), decimal_text(invoice.printed_tax),
                      [[line.product_name, line.specification, line.unit, decimal_text(line.quantity),
                        decimal_text(line.unit_price), decimal_text(line.amount_excl), line.tax_rate,
                        decimal_text(line.tax_amount), line.source_page] for line in invoice.items]]
            extracted_fields.update(json.dumps(fields, ensure_ascii=False).encode("utf-8"))

    with TemporaryDirectory(prefix="invoice-benchmark-") as root, ExitStack() as stack:
        db = Database(Path(root) / "benchmark.sqlite3")
        db.initialize()
        repository = Repository(db)
        person = repository.save_profile(ProfileForm("Benchmark"))
        batch = repository.save_draft(DraftForm("Benchmark", person, PaymentMethod.PERSONAL_ADVANCE, "lab_materials"))
        import_service = invoice_import.InvoiceImportService(InvoiceRepository(db), InvoiceStorage(Path(root) / "invoices"))
        for name in ("extract_wordmap", "extract_words"):
            instrument(stack, WordExtractor, name, "native_word_pass")
        instrument(stack, Page, "parse_objects", "native_page_objects")
        instrument(stack, WordMap, "to_textmap", "native_text_map")
        instrument(stack, recognition, "_read_page", "page")
        instrument(stack, recognition, "extract_lines", "line")
        for name in ("register", "store_recognition", "attempt_counts"):
            instrument(stack, InvoiceRepository, name, name)
        instrument(stack, InvoiceStorage, "verify", "verify")
        instrument(stack, invoice_import, "recognize", "file", record)
        start = perf_counter()
        progress = import_service.execute(batch, paths, retry=False, stop=Event(), progress=lambda _: None)
        elapsed = perf_counter() - start
        if progress.errors:
            raise RuntimeError("Some import operations failed. Review the isolated test environment.")
    return {
        "input_files": len(paths), "counts": dict(counts), "results": dict(results), "shape": dict(shape),
        "extracted_field_fingerprint": extracted_fields.hexdigest(),
        "seconds": {**{key: round(value, 4) for key, value in times.items()}, "batch": round(elapsed, 4)},
        "batch_seconds_per_file": round(elapsed / len(paths), 5),
        "batch_seconds_per_page": round(elapsed / max(counts["pages"], 1), 5),
    }


def evaluate_labels(folder, labels):
    # Only fields with externally supplied values enter the denominator.
    tested, correct = Counter(), Counter()

    def verify(key, actual, expected):
        tested[key] += 1
        correct[key] += actual == expected

    for filename, expected_records in labels.items():
        path = (folder / filename).resolve()
        if not path.is_relative_to(folder) or not path.is_file():
            raise ValueError("Label paths must point to files inside the sample folder.")
        result = recognition.recognize(path, Event())
        verify("records_per_file", len(result.records), len(expected_records))
        for expected in expected_records:
            record = next((record for record in result.records if record.page_start == expected["page_start"]), None)
            if "page_end" in expected:
                verify("page_range", record.page_end if record else None, expected["page_end"])
            for field in ("number", "code", "buyer_name", "buyer_tax_id", "total_amount"):
                if field in expected:
                    actual = getattr(record, field) if record else None
                    normalize = {"buyer_name": name_key, "buyer_tax_id": tax_key}.get(field, str)
                    if field == "total_amount":
                        normalize = Decimal
                    verify(field, normalize(actual) if actual is not None else None,
                           normalize(expected[field]) if expected[field] is not None else None)
            if "lines" in expected:
                actual = record.items if record else ()
                verify("lines_per_record", len(actual), len(expected["lines"]))
                for index, line in enumerate(expected["lines"]):
                    for field in ("product_name", "amount_excl", "tax_amount"):
                        if field in line:
                            value = getattr(actual[index], field) if index < len(actual) else None
                            reference = line[field]
                            if field == "product_name":
                                value = compact(value) if value is not None else None
                                reference = compact(reference) if reference is not None else None
                            elif reference is not None:
                                reference = Decimal(reference)
                            verify(field, value, reference)
    return {field: {"correct": correct[field], "tested": tested[field]} for field in sorted(tested)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--exclude", action="append", default=[], help="Directory names to omit")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--labels", type=Path, help="Optional private JSON truth labels keyed by relative PDF path")
    args = parser.parse_args()
    folder = args.folder.resolve()
    paths = sorted(
        path for path in folder.rglob("*") if path.is_file() and path.suffix.lower() == ".pdf"
        and not (set(path.relative_to(folder).parts[:-1]) & set(args.exclude))
    )
    if not paths or args.repeat < 1:
        parser.error("Provide a folder with PDFs and a positive repeat count.")
    for _ in range(args.repeat):
        print(json.dumps(measure(paths), sort_keys=True), flush=True)
    if args.labels:
        labels = json.loads(args.labels.read_text(encoding="utf-8-sig"))
        print(json.dumps({"manual_labels": evaluate_labels(folder, labels)}, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
