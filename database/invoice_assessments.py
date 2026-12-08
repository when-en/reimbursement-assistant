from dataclasses import asdict
from decimal import Decimal
import json

from core.invoices import Candidate, InvoiceLine, amount_text, compact, decimal_text


EXTRACTION_STATES = {"recognized": "complete", "partial": "partial", "failed": "failed",
                     "ocr": "ocr", "review": "review"}
CANDIDATE_STATES = {value: key for key, value in EXTRACTION_STATES.items()}


def candidate_evidence(candidate: Candidate) -> str:
    return json.dumps({
        "printed_excl": decimal_text(candidate.printed_excl),
        "printed_tax": decimal_text(candidate.printed_tax),
        "layout_uncertain": candidate.layout_uncertain,
        "raw_fields": candidate.raw_fields,
    }, ensure_ascii=False)


def assessment_json(assessment) -> str:
    return json.dumps(asdict(assessment), ensure_ascii=False)


def rows_for_batch(connection, batch_id: int, *, include_released=False):
    return connection.execute("""
        WITH RECURSIVE lineage(record_id, root_id) AS (
            SELECT r.id, r.id FROM invoice_records r
            JOIN invoice_attempts a ON a.id=r.attempt_id
            JOIN invoice_imports i ON i.id=a.import_id AND i.current_attempt_id=a.id
            WHERE i.batch_id=? AND NOT EXISTS (
                SELECT 1 FROM invoice_review_edits e WHERE e.record_id=r.id AND e.previous_record_id IS NOT NULL)
            UNION ALL
            SELECT e.record_id, l.root_id FROM invoice_review_edits e JOIN lineage l ON l.record_id=e.previous_record_id
        )
        SELECT i.id AS import_id, i.input_name, i.state AS import_state,
               b.title AS batch_title, p.name AS profile_name, b.status AS batch_status, b.payment_method AS batch_payment_method,
               a.id AS attempt_id, a.status AS attempt_status, a.detail AS attempt_detail, a.page_count,
               j.buyer_version_id AS recognized_buyer_version_id, j.excel_product_category AS recognized_category,
               f.storage_name, f.sha256,
               rev.record_id AS manual_id, rev.created_at AS reviewed_at,
               CASE WHEN rev.record_id IS NULL THEN COALESCE(r.extraction_state, r.status, a.status)
                    ELSE COALESCE(base.extraction_state, base.status, a.status) END AS original_extraction_state,
               c.attempt_id AS comparison_id, c.result AS comparison_result, c.acknowledged_at,
               CASE outcome.action WHEN 'duplicate' THEN 'confirmed' WHEN 'distinct' THEN 'normal'
                    ELSE r.duplicate_state END AS duplicate_state,
               outcome.action AS identity_resolution,
               COALESCE(r.matched_invoice_id, outcome.matched_invoice_id, base.matched_invoice_id) AS identity_match,
               lineage.root_id AS identity_root, base.duplicate_state AS prior_identity_state,
               b.default_expense_code AS batch_default_expense, assignment.id AS expense_revision,
               category.code AS expense_code, category.label AS expense_label,
               COALESCE(assignment.next_source, 'default') AS expense_source,
               COALESCE(
                   (SELECT bb.title FROM invoice_imports ii JOIN reimbursement_batches bb ON bb.id=ii.batch_id
                    WHERE a.status='hash_duplicate' AND ii.file_id=i.file_id AND ii.state IN ('active','released')
                    ORDER BY ii.state='active' DESC, ii.id LIMIT 1),
                   (SELECT bb.title FROM invoice_records rr JOIN invoice_attempts aa ON aa.id=rr.attempt_id
                    JOIN invoice_imports ii ON ii.id=aa.import_id JOIN reimbursement_batches bb ON bb.id=ii.batch_id
                    WHERE rr.id=COALESCE(r.matched_invoice_id, outcome.matched_invoice_id, base.matched_invoice_id))
               ) AS identity_batch,
               (SELECT d.action FROM invoice_identity_decisions d
                 WHERE d.invoice_id IN (r.id, rev.previous_record_id, rev.original_record_id)
                 ORDER BY d.id DESC LIMIT 1) AS identity_action,
               r.*
        FROM invoice_imports i
        JOIN reimbursement_batches b ON b.id = i.batch_id
        JOIN profiles p ON p.id = b.profile_id
        JOIN invoice_attempts a ON a.id = i.current_attempt_id
        JOIN invoice_jobs j ON j.id = a.job_id
        LEFT JOIN invoice_files f ON f.id = i.file_id
        LEFT JOIN invoice_review_comparisons c ON c.attempt_id = i.review_attempt_id
        LEFT JOIN invoice_records r ON r.attempt_id = a.id
            AND NOT EXISTS (SELECT 1 FROM invoice_review_edits e WHERE e.previous_record_id = r.id)
        LEFT JOIN lineage ON lineage.record_id=r.id
        LEFT JOIN invoice_expense_changes assignment ON assignment.id=(
            SELECT e.id FROM invoice_expense_changes e WHERE e.invoice_root_id=lineage.root_id
            ORDER BY e.id DESC LIMIT 1)
        LEFT JOIN expense_categories category ON category.code=
            CASE assignment.next_source WHEN 'manual' THEN assignment.next_code ELSE b.default_expense_code END
            AND r.id IS NOT NULL
        LEFT JOIN invoice_review_edits rev ON rev.record_id = r.id
        LEFT JOIN invoice_records base ON base.id = rev.original_record_id
        LEFT JOIN invoice_identity_decisions outcome ON outcome.id = (
            SELECT d.id FROM invoice_identity_decisions d WHERE d.invoice_id = r.id AND d.action IN ('duplicate','distinct')
            ORDER BY d.id DESC LIMIT 1
        )
        WHERE i.batch_id = ? AND (? OR i.state != 'released')
        ORDER BY i.id, r.page_start, COALESCE(rev.original_record_id, r.id)
    """, (batch_id, batch_id, include_released))


def item_rows(connection, record_id):
    return connection.execute("""
        SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY line_number
    """, (record_id,))


def _decimal(value):
    return Decimal(value) if value is not None else None


def candidate_from_row(connection, row) -> Candidate:
    items = tuple(InvoiceLine(
        item["source_page"], item["raw_name"], item["product_name"], item["specification"],
        item["unit"], _decimal(item["quantity"]), _decimal(item["unit_price"]),
        _decimal(item["amount_excl"]), item["tax_rate"], _decimal(item["tax_amount"]),
        json.loads(item["raw_fields_json"]), item["product_category"], item["cas_number"],
        _decimal(item["capacity"]), item["capacity_unit"], item["note"],
    ) for item in item_rows(connection, row["id"]))
    evidence = json.loads(row["evidence_json"])
    return Candidate(
        page_start=row["page_start"], page_end=row["page_end"],
        status=CANDIDATE_STATES.get(row["extraction_state"], row["status"]),
        detail=row["detail"], invoice_type=row["invoice_type"], number=row["invoice_number"],
        code=row["invoice_code"], issued_date=row["issued_date"], seller_name=row["seller_name"],
        seller_tax_id=row["seller_tax_id"], buyer_name=row["buyer_name"], buyer_tax_id=row["buyer_tax_id"],
        amount_excl=_decimal(row["amount_excl"]), tax_amount=_decimal(row["tax_amount"]),
        total_amount=_decimal(row["total_amount"]), identity_reliable=bool(row["identity_key"]),
        items=items, printed_excl=_decimal(evidence.get("printed_excl")),
        printed_tax=_decimal(evidence.get("printed_tax")), layout_uncertain=evidence.get("layout_uncertain", False),
        raw_fields=evidence.get("raw_fields", {}),
    )


def insert_record(connection, attempt, candidate, duplicate, matched, detail, assessment) -> int:
    storage_status = "review" if candidate.status == "partial" else candidate.status
    invoice_id = connection.execute("""
        INSERT INTO invoice_records (
            attempt_id, page_start, page_end, invoice_type, invoice_number, invoice_code,
            digital_number, issued_date, seller_name, seller_tax_id, buyer_name, buyer_tax_id,
            amount_excl, tax_amount, total_amount, status, duplicate_state, detail, identity_key,
            seller_name_key, seller_tax_key, matched_invoice_id, extraction_state,
            evidence_json, assessed_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        attempt, candidate.page_start, candidate.page_end, candidate.invoice_type,
        compact(candidate.number), compact(candidate.code), candidate.digital_number,
        candidate.issued_date, candidate.seller_name, candidate.seller_tax_id, candidate.buyer_name,
        candidate.buyer_tax_id, amount_text(candidate.amount_excl), amount_text(candidate.tax_amount),
        amount_text(candidate.total_amount), storage_status, duplicate, detail, candidate.identity_key,
        compact(candidate.seller_name), compact(candidate.seller_tax_id), matched,
        EXTRACTION_STATES[candidate.status], candidate_evidence(candidate), assessment_json(assessment),
    )).lastrowid
    connection.executemany("""
        INSERT INTO invoice_items (invoice_id, line_number, source_page, raw_name, product_name,
                                   specification, unit, quantity, unit_price, amount_excl,
                                   tax_rate, tax_amount, raw_fields_json, product_category, cas_number, capacity,
                                   capacity_unit, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        (invoice_id, count, item.source_page, item.raw_name, item.product_name,
         item.specification, item.unit, decimal_text(item.quantity), decimal_text(item.unit_price),
         decimal_text(item.amount_excl), item.tax_rate, decimal_text(item.tax_amount),
         json.dumps(item.raw_fields, ensure_ascii=False), item.product_category, item.cas_number,
         decimal_text(item.capacity), item.capacity_unit, item.note)
        for count, item in enumerate(candidate.items, 1)
    ))
    return invoice_id
