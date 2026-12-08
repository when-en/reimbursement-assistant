from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json

from config.expense_template import EXCLUDED_SELF_PURCHASE_EXPENSES, NO_SELF_PURCHASE_ITEMS, WORD_EXPENSE_AMOUNT_CELLS
from core.batch_amounts import batch_amounts, exact_sum
from core.formal_invoice import (
    FormalInvoiceContext, FormalPreflight, MaterialRequest, PreflightIssue, WordTotals, applicable_material_kinds, word_issues,
)
from core.invoice_validation import BuyerStandard, InvoiceSettings, assess_invoice, check_amount, excel_issues
from core.invoices import Attempt, Candidate, Recognition, amount_text, compact
from core.invoice_review import FIELD_LABELS, LINE_LABELS
from core.models import ValidationError
from database.buyer_settings import read_invoice_settings
from database.connection import Database
from database.invoice_assessments import (
    candidate_from_row, insert_record, item_rows, rows_for_batch,
)
from storage.invoice_files import InvoiceStorage, StagedFile


RETRY_STATES = {"pending", "failed", "ocr", "review", "non_invoice", "recognized"}


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


class InvoiceRepository:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _require_draft(connection, batch_id: int) -> None:
        row = connection.execute(
            "SELECT status FROM reimbursement_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if row is None or row["status"] != "draft":
            raise ValidationError("该批次已离开草稿状态，无法修改发票。")

    def recover_orphans(self, storage: InvoiceStorage) -> None:
        with self.database.transaction(write=True) as connection:
            known = {row[0] for row in connection.execute("SELECT storage_name FROM invoice_files")}
            storage.quarantine_unregistered(known)

    def start_job(self, batch_id: int, kind: str, total: int) -> int:
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            settings = read_invoice_settings(connection)
            return connection.execute("""
                INSERT INTO invoice_jobs (batch_id, kind, state, required_buyer, total_inputs, started_at,
                                          buyer_version_id, excel_product_category)
                VALUES (?, ?, 'running', '', ?, ?, ?, ?)
            """, (batch_id, kind, total, timestamp(), settings.buyer.version_id,
                  settings.excel_category)).lastrowid

    def finish_job(self, job_id: int, state: str) -> None:
        with self.database.transaction(write=True) as connection:
            connection.execute("""
                UPDATE invoice_jobs SET state = ?, finished_at = ? WHERE id = ? AND state = 'running'
            """, (state, timestamp(), job_id))

    @staticmethod
    def _add_attempt(connection, job_id, import_id, name, status, storage_name=None, detail="") -> Attempt:
        previous = connection.execute(
            "SELECT current_attempt_id FROM invoice_imports WHERE id = ?", (import_id,)
        ).fetchone()[0]
        if previous is not None:
            connection.execute("""
                UPDATE invoice_attempts SET status = 'superseded', finished_at = ?
                WHERE id = ? AND status = 'pending'
            """, (timestamp(), previous))
        attempt_id = connection.execute("""
            INSERT INTO invoice_attempts (job_id, import_id, status, detail, finished_at)
            VALUES (?, ?, ?, ?, ?)
        """, (job_id, import_id, status, detail, None if status == "pending" else timestamp())).lastrowid
        connection.execute(
            "UPDATE invoice_imports SET current_attempt_id = ? WHERE id = ?", (attempt_id, import_id)
        )
        return Attempt(attempt_id, import_id, name, status, storage_name)

    @staticmethod
    def _add_import(connection, batch_id, file_id, name, state) -> int:
        return connection.execute("""
            INSERT INTO invoice_imports (batch_id, file_id, input_name, state, imported_at)
            VALUES (?, ?, ?, ?, ?)
        """, (batch_id, file_id, name, state, timestamp())).lastrowid

    def reject(self, batch_id: int, job_id: int, name: str, detail: str, status="rejected") -> Attempt:
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            import_id = self._add_import(connection, batch_id, None, name, "blocked")
            return self._add_attempt(connection, job_id, import_id, name, status, detail=detail)

    def register(self, batch_id: int, job_id: int, file: StagedFile, storage: InvoiceStorage) -> Attempt:
        published = None
        try:
            with self.database.transaction(write=True) as connection:
                self._require_draft(connection, batch_id)
                existing = connection.execute("""
                    SELECT f.id, f.storage_name, b.id AS owner_batch, b.title
                    FROM invoice_files f
                    LEFT JOIN invoice_imports i ON i.file_id = f.id AND i.state = 'active'
                    LEFT JOIN reimbursement_batches b ON b.id = i.batch_id
                    WHERE f.sha256 = ?
                """, (file.digest,)).fetchone()
                if existing and existing["owner_batch"] is not None:
                    duplicate = self._add_import(connection, batch_id, existing["id"], file.source_name, "blocked")
                    detail = f"原件内容完全相同，已由批次「{existing['title']}」占用。"
                    return self._add_attempt(connection, job_id, duplicate, file.source_name,
                                             "hash_duplicate", detail=detail)
                if existing:
                    file_id, stored = existing["id"], existing["storage_name"]
                    # A fresh copy of the same digest safely reconstitutes a released original.
                    storage.restore(file, stored)
                else:
                    stored = file.storage_name
                    file_id = connection.execute("""
                        INSERT INTO invoice_files (sha256, original_name, extension, byte_size,
                                                   storage_name, created_at, source_batch_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (file.digest, file.source_name, file.extension, file.size, stored,
                          timestamp(), batch_id)).lastrowid
                    published = storage.publish(file)
                import_id = self._add_import(connection, batch_id, file_id, file.source_name, "active")
                return self._add_attempt(connection, job_id, import_id, file.source_name, "pending", stored)
        except Exception:
            if published is not None:
                storage.discard(published)
            raise

    def retry(self, batch_id: int, job_id: int, import_id: int) -> Attempt:
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            row = connection.execute("""
                SELECT i.input_name, i.state, a.status, f.storage_name, f.sha256
                FROM invoice_imports i
                JOIN invoice_attempts a ON a.id = i.current_attempt_id
                JOIN invoice_files f ON f.id = i.file_id
                WHERE i.batch_id = ? AND i.id = ?
            """, (batch_id, import_id)).fetchone()
            if row is None or row["state"] != "active" or row["status"] not in RETRY_STATES:
                raise ValidationError("该导入记录当前无法重新识别。")
            revision = connection.execute("""
                SELECT i.review_attempt_id, c.result, c.acknowledged_at FROM invoice_imports i
                LEFT JOIN invoice_review_comparisons c ON c.attempt_id = i.review_attempt_id
                WHERE i.id = ? AND EXISTS (
                    SELECT 1 FROM invoice_records r WHERE r.attempt_id = i.current_attempt_id
                      AND ((r.duplicate_state = 'confirmed' AND EXISTS (
                            SELECT 1 FROM invoice_claims held WHERE held.identity_key=r.identity_key
                              AND held.released_at IS NULL AND held.invoice_id!=r.id))
                        OR EXISTS (SELECT 1 FROM invoice_review_edits e WHERE e.record_id = r.id)
                        OR EXISTS (SELECT 1 FROM invoice_identity_decisions d WHERE d.invoice_id = r.id)
                        OR EXISTS (SELECT 1 FROM invoice_expense_changes e WHERE e.invoice_root_id = r.id)
                        OR EXISTS (SELECT 1 FROM invoice_amount_notes n WHERE n.invoice_id = r.id))
                )
            """, (import_id,)).fetchone()
            if revision is not None:
                if revision["result"] == "different" and revision["acknowledged_at"] is None:
                    raise ValidationError("请先查看上一次重新识别差异。")
                if revision["review_attempt_id"] is not None:
                    connection.execute("""
                        UPDATE invoice_attempts SET status = 'superseded', finished_at = ?
                        WHERE id = ? AND status = 'pending'
                    """, (timestamp(), revision["review_attempt_id"]))
                attempt_id = connection.execute("""
                    INSERT INTO invoice_attempts (job_id, import_id, status) VALUES (?, ?, 'pending')
                """, (job_id, import_id)).lastrowid
                connection.execute("INSERT INTO invoice_review_comparisons (attempt_id) VALUES (?)", (attempt_id,))
                connection.execute("UPDATE invoice_imports SET review_attempt_id = ? WHERE id = ?",
                                   (attempt_id, import_id))
                return Attempt(attempt_id, import_id, row["input_name"], "pending",
                               row["storage_name"], row["sha256"])
            attempt = self._add_attempt(connection, job_id, import_id, row["input_name"],
                                        "pending", row["storage_name"])
            return replace(attempt, expected_digest=row["sha256"])

    @staticmethod
    def _conflict(candidate: Candidate, match) -> bool:
        pairs = (
            (candidate.issued_date, match["issued_date"]),
            (amount_text(candidate.total_amount), match["total_amount"]),
            (compact(candidate.seller_tax_id), match["seller_tax_key"]),
        )
        if any(left and right and left != right for left, right in pairs):
            return True
        if not (compact(candidate.seller_tax_id) and match["seller_tax_key"]):
            left, right = compact(candidate.seller_name), match["seller_name_key"]
            return bool(left and right and left != right)
        return False

    def _match(self, connection, attempt: Attempt, candidate: Candidate, seen: set[str], *, replacing=None):
        key = candidate.identity_key
        if key:
            claim = connection.execute("""
                SELECT r.*, c.import_id AS owner
                FROM invoice_claims c JOIN invoice_records r ON r.id = c.invoice_id
                WHERE c.identity_key = ? AND c.released_at IS NULL
            """, (key,)).fetchone()
            if claim and self._conflict(candidate, claim) and (replacing is None or claim['owner'] != attempt.import_id):
                return "suspected", claim["id"], "票据标识相同，但销方、日期或金额存在冲突。"
            if claim and (claim["owner"] != attempt.import_id or key in seen):
                return "confirmed", claim["id"], "该票据身份已被占用。"
            if claim:
                return "normal", None, ""

        number = compact(candidate.number)
        seller_tax = compact(candidate.seller_tax_id)
        seller_name = compact(candidate.seller_name)
        if number or (candidate.issued_date and candidate.total_amount is not None and (seller_tax or seller_name)):
            rows = connection.execute("""
                SELECT r.* FROM invoice_records r
                JOIN invoice_attempts a ON a.id = r.attempt_id
                JOIN invoice_imports i ON i.id = a.import_id
                WHERE i.state = 'active' AND (i.id != ? OR a.id = ?)
                  AND r.id != COALESCE(?, 0)
                  AND NOT EXISTS (SELECT 1 FROM invoice_review_edits e WHERE e.previous_record_id = r.id)
                  AND a.id = i.current_attempt_id AND r.duplicate_state != 'confirmed'
                  AND ((r.invoice_number != '' AND r.invoice_number = ?)
                    OR (r.issued_date = ? AND r.total_amount = ? AND
                        ((r.seller_tax_key != '' AND r.seller_tax_key = ?)
                         OR (r.seller_name_key != '' AND r.seller_name_key = ?))))
                ORDER BY r.id
            """, (attempt.import_id, attempt.id, replacing, number, candidate.issued_date,
                  amount_text(candidate.total_amount), seller_tax, seller_name))
            for row in rows:
                if key and row["identity_key"] and key != row["identity_key"]:
                    continue
                return "suspected", row["id"], "号码或销方、日期、金额接近，需人工核查。"
        if not key:
            return "unknown", None, "暂时无法确定完整票据身份。"
        return "normal", None, ""

    def store_recognition(self, attempt: Attempt, result: Recognition) -> bool:
        with self.database.transaction(write=True) as connection:
            current = connection.execute("""
                SELECT i.state, i.current_attempt_id, b.status, i.review_attempt_id, b.default_expense_code
                FROM invoice_imports i JOIN reimbursement_batches b ON b.id = i.batch_id
                WHERE i.id = ?
            """, (attempt.import_id,)).fetchone()
            if current is None or current["state"] != "active" or current["status"] != "draft":
                return False
            comparison = current["review_attempt_id"] == attempt.id
            if current["current_attempt_id"] != attempt.id and not comparison:
                return False
            pending = connection.execute("SELECT status FROM invoice_attempts WHERE id = ?", (attempt.id,)).fetchone()
            if pending is None or pending["status"] != "pending":
                return False
            job = connection.execute("""
                SELECT v.id, v.name, v.tax_id, j.excel_product_category, j.batch_id
                FROM invoice_attempts a JOIN invoice_jobs j ON j.id = a.job_id
                LEFT JOIN buyer_setting_versions v ON v.id = j.buyer_version_id
                WHERE a.id = ?
            """, (attempt.id,)).fetchone()
            settings = InvoiceSettings(BuyerStandard(job["name"] or "", job["tax_id"] or "", job["id"]),
                                       job["excel_product_category"])
            seen: set[str] = set()
            any_blocked = False
            for candidate in result.records:
                duplicate, matched, explanation = self._match(connection, attempt, candidate, seen)
                any_blocked |= duplicate != "normal"
                detail = " ".join(part for part in (candidate.detail, explanation) if part)
                assessment = assess_invoice(candidate, settings, duplicate,
                                            excel=current["default_expense_code"] not in EXCLUDED_SELF_PURCHASE_EXPENSES)
                invoice_id = insert_record(connection, attempt.id, candidate, duplicate, matched, detail, assessment)
                if not comparison and candidate.identity_key and duplicate == "normal":
                    connection.execute("""
                        INSERT INTO invoice_claims (identity_key, import_id, invoice_id, claimed_at)
                        SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                            SELECT 1 FROM invoice_claims WHERE identity_key = ? AND released_at IS NULL
                        )
                    """, (candidate.identity_key, attempt.import_id, invoice_id, timestamp(), candidate.identity_key))
                    seen.add(candidate.identity_key)
            status = "review" if result.status == "partial" or (result.status == "recognized" and any_blocked) else result.status
            connection.execute("""
                UPDATE invoice_attempts SET status = ?, detail = ?, page_count = ?, finished_at = ? WHERE id = ?
            """, (status, result.detail, result.page_count, timestamp(), attempt.id))
            if comparison:
                current_rows = [row for row in rows_for_batch(connection, job["batch_id"])
                                if row["import_id"] == attempt.import_id and row["id"] is not None]
                current_values = [candidate_from_row(connection, row) for row in current_rows]
                equal = Counter(map(self._comparison_fields, current_values)) == Counter(
                    map(self._comparison_fields, result.records)
                )
                connection.execute("UPDATE invoice_review_comparisons SET result = ? WHERE attempt_id = ?",
                                   ("same" if equal else "different", attempt.id))
            return True

    @staticmethod
    def _comparison_fields(candidate):
        return (
            candidate.page_start, candidate.page_end,
            tuple(getattr(candidate, field) for field in FIELD_LABELS),
            tuple(tuple(getattr(line, field) for field in LINE_LABELS if field not in
                        {"product_category", "cas_number", "capacity", "capacity_unit", "note"})
                  for line in candidate.items),
        )

    @staticmethod
    def _release(connection, batch_id: int, import_id: int | None) -> None:
        now = timestamp()
        predicate = "batch_id = ? AND state != 'released'"
        parameters = (batch_id,)
        if import_id is not None:
            predicate += " AND id = ?"
            parameters += (import_id,)
        connection.execute(f"""
            UPDATE invoice_claims SET released_at = ? WHERE released_at IS NULL
                AND import_id IN (SELECT id FROM invoice_imports WHERE {predicate})
        """, (now, *parameters))
        connection.execute(f"""
            UPDATE invoice_attempts SET status = 'cancelled', finished_at = ? WHERE status = 'pending'
                AND import_id IN (SELECT id FROM invoice_imports WHERE {predicate})
        """, (now, *parameters))
        updated = connection.execute(f"""
            UPDATE invoice_imports SET state = 'released', released_at = ? WHERE {predicate}
        """, (now, *parameters))
        if import_id is not None and updated.rowcount == 0:
            raise ValidationError("该导入记录已移除或不属于当前草稿。")
        action = "remove_import" if import_id is not None else "cancel_draft"
        connection.execute("""
            INSERT INTO invoice_events (batch_id, import_id, action, occurred_at) VALUES (?, ?, ?, ?)
        """, (batch_id, import_id, action, now))

    def remove_import(self, batch_id: int, import_id: int) -> None:
        self.remove_imports(batch_id, (import_id,))

    def remove_imports(self, batch_id: int, import_ids) -> None:
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            for import_id in dict.fromkeys(import_ids):
                self._release(connection, batch_id, import_id)

    def cancel_draft(self, batch_id: int) -> None:
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            self._release(connection, batch_id, None)
            connection.execute("""
                UPDATE invoice_jobs SET state = 'cancelled', finished_at = ?
                WHERE batch_id = ? AND state = 'running'
            """, (timestamp(), batch_id))
            connection.execute("""
                UPDATE reimbursement_batches SET status = 'cancelled', updated_at = ? WHERE id = ?
            """, (timestamp(), batch_id))

    @staticmethod
    def _batch_settings(connection, batch_id: int, *, frozen: bool) -> InvoiceSettings:
        if not frozen:
            return read_invoice_settings(connection)
        row = connection.execute("""
            SELECT v.id, v.name, v.tax_id, s.excel_product_category
            FROM reimbursement_batch_snapshots s LEFT JOIN buyer_setting_versions v ON v.id = s.buyer_version_id
            WHERE s.batch_id = ?
        """, (batch_id,)).fetchone()
        if row is None:
            return InvoiceSettings(BuyerStandard())
        return InvoiceSettings(BuyerStandard(row["name"] or "", row["tax_id"] or "", row["id"]),
                               row["excel_product_category"])

    def list_entries(self, batch_id: int) -> list[dict]:
        with self.database.transaction() as connection:
            return self._list_entries(connection, batch_id)

    def _list_entries(self, connection, batch_id: int, *, include_released=False, excel=True) -> list[dict]:
        rows = [dict(row) for row in rows_for_batch(connection, batch_id, include_released=include_released)]
        settings = self._batch_settings(connection, batch_id, frozen=bool(rows and rows[0]["batch_status"] != "draft"))
        frozen_ids = set()
        if rows and rows[0]["batch_status"] != "draft":
            snapshot = connection.execute("""
                SELECT invoice_context_json FROM reimbursement_batch_snapshots WHERE batch_id = ?
            """, (batch_id,)).fetchone()
            if snapshot and snapshot[0]:
                frozen_ids = set(json.loads(snapshot[0])["record_ids"])
        active_claims = self._active_claims(connection, batch_id)
        for row in rows:
            if row["id"] is not None:
                candidate = candidate_from_row(connection, row)
                if row["id"] in frozen_ids:
                    row.update(buyer_state="matched", amount_state=check_amount(candidate).state,
                               business_state="usable", reasons=())
                else:
                    assessment = assess_invoice(
                        candidate, settings, row["duplicate_state"],
                        excel=excel and row["expense_code"] not in EXCLUDED_SELF_PURCHASE_EXPENSES,
                        legacy=row["extraction_state"] is None,
                    )
                    row.update(asdict(assessment))
                    if (row["business_state"] == "usable" and
                            (row["import_id"], candidate.identity_key) not in active_claims):
                        row["business_state"] = "needs_review"
                        row["reasons"] = (*row["reasons"], "发票未持有有效身份占用。")
                if self.comparison_unresolved(row):
                    row["reasons"] = (*row["reasons"], "重新识别与人工版本有差异，请在核对窗口处理。")
                    if row["business_state"] != "prohibited":
                        row["business_state"] = "needs_review"
            else:
                prohibited = row["attempt_status"] in {"non_invoice", "hash_duplicate", "rejected"}
                row.update(business_state="prohibited" if prohibited else "needs_review",
                           buyer_state="not_evaluated", amount_state="incomplete", reasons=())
        return rows

    @staticmethod
    def comparison_unresolved(row) -> bool:
        return row["comparison_result"] == "different" and row["acknowledged_at"] is None

    def items(self, record_id: int) -> list[dict]:
        with self.database.transaction() as connection:
            return [dict(row) for row in item_rows(connection, record_id)]

    @staticmethod
    def _active_claims(connection, batch_id):
        return {(row["import_id"], row["identity_key"]) for row in connection.execute("""
            SELECT c.import_id, c.identity_key FROM invoice_claims c JOIN invoice_imports i ON i.id=c.import_id
            WHERE i.batch_id=? AND i.state='active' AND c.released_at IS NULL
        """, (batch_id,))}

    def amount_summary(self, batch_id):
        with self.database.transaction() as connection:
            batch = connection.execute("SELECT status FROM reimbursement_batches WHERE id=?", (batch_id,)).fetchone()
            if batch is None:
                raise ValidationError("找不到该报销批次。")
            return batch_amounts(batch["status"], self._list_entries(connection, batch_id,
                                                                    include_released=True, excel=False))

    def _preflight(self, connection, batch_id, request):
        batch = connection.execute(
            "SELECT status, updated_at, payment_method FROM reimbursement_batches WHERE id=?", (batch_id,)
        ).fetchone()
        if not request.kinds or not request.kinds <= {"excel", "word", "pdf", "invoice_pdf", "vendor"}:
            return FormalPreflight(None, (PreflightIssue("请选择支持的正式报销材料类型。"),))
        if batch is None or batch["status"] != "draft":
            return FormalPreflight(None, (PreflightIssue("只有草稿批次可以进行正式报销预检。"),))

        issues = []
        settings = read_invoice_settings(connection)
        if not settings.buyer.configured:
            issues.append(PreflightIssue("请先在系统设置填写标准购方名称。"))
        merchant = batch["payment_method"] == "direct_to_vendor"
        if "vendor" in request.kinds and not merchant:
            issues.append(PreflightIssue("对公材料仅适用于直接汇款给商家的批次。"))
        summary_kinds = request.kinds & {"word", "pdf"}
        summary_label = " / ".join(kind.upper() if kind == "pdf" else "Word" for kind in sorted(summary_kinds, reverse=True))
        if merchant and not request.payment.has_account and (summary_kinds or "vendor" in request.kinds):
            issues.append(PreflightIssue("请核实并补齐对公收款单位、开户银行及账号。",
                                         material=summary_label or "对公材料"))
        all_rows = list(rows_for_batch(connection, batch_id))
        rows = [row for row in all_rows if row["import_state"] == "active"]
        if not rows:
            issues.append(PreflightIssue("当前草稿没有可核验的发票。"))
        kinds = applicable_material_kinds(request.kinds, (row["expense_code"] for row in rows))
        if not kinds:
            return FormalPreflight(None, (PreflightIssue(NO_SELF_PURCHASE_ITEMS, material="Excel"),))
        if kinds != request.kinds:
            request = replace(request, kinds=kinds)
        for row in all_rows:
            if row["attempt_status"] == "hash_duplicate":
                issues.append(PreflightIssue("该原件已确认重复，请移除本次重复导入。", row["import_id"]))
        active_claims = self._active_claims(connection, batch_id)
        assignments = []
        seen = set()
        by_category = defaultdict(list)
        amounts = []
        excel_fields = dict(request.excel_fields)
        for row in rows:
            record_id, import_id, code = row["id"], row["import_id"], row["expense_code"]
            messages = []
            if self.comparison_unresolved(row):
                messages.append("请先处理重新识别与当前版本的差异。")
            if record_id is None:
                messages.append("存在尚未核验的发票原件。")
            else:
                candidate = candidate_from_row(connection, row)
                assessment = assess_invoice(candidate, settings, row["duplicate_state"],
                                            excel=False, legacy=row["extraction_state"] is None)
                messages.extend(assessment.reasons)
                if (import_id, candidate.identity_key) not in active_claims or candidate.identity_key in seen:
                    messages.append("发票未持有独立的有效身份占用，请重新核验。")
                seen.add(candidate.identity_key)
                if code is None:
                    messages.append("发票未分类，请设置费用项目。")
                elif code not in WORD_EXPENSE_AMOUNT_CELLS:
                    messages.append("当前费用项目没有已验证的模板映射。")
                if not messages and assessment.business_state == "usable":
                    assignments.append((record_id, code))
                    by_category[code].append(candidate.total_amount)
                    amounts.append(candidate.total_amount)
            issues.extend(PreflightIssue(message, import_id, record_id, code) for message in messages)
            if record_id is not None and "excel" in request.kinds and code not in EXCLUDED_SELF_PURCHASE_EXPENSES:
                issues.extend(PreflightIssue(message, import_id, record_id, code, "Excel")
                              for _, message in excel_issues(candidate, excel_fields.get(record_id, ())))

        total = exact_sum(amounts)
        category_totals = tuple((code, exact_sum(values)) for code, values in sorted(by_category.items()))
        if exact_sum(amount for _, amount in category_totals) != total:
            issues.append(PreflightIssue("批次总额与分类金额不一致。"))
        if summary_kinds:
            complete_totals = bool(rows) and len(assignments) == len(rows)
            if complete_totals and request.use_batch_totals and request.word_totals is None:
                request = replace(request, word_totals=WordTotals(total, category_totals))
            issues.extend(PreflightIssue(message, material=summary_label) for message in
                          word_issues(request, total, WORD_EXPENSE_AMOUNT_CELLS.keys(), merchant,
                                      check_totals=complete_totals))
            if (complete_totals and request.word_totals
                    and dict(request.word_totals.category_totals) != dict(category_totals)):
                issues.append(PreflightIssue("Word 分类金额与发票的实际费用项目分配不一致。",
                                             material=summary_label))
        context = None if issues else FormalInvoiceContext(
            batch_id, batch["updated_at"], tuple(record_id for record_id, _ in assignments), settings, request,
            total, tuple(assignments), category_totals
        )
        return FormalPreflight(context, tuple(dict.fromkeys(issues)))

    def preflight(self, batch_id: int, request: MaterialRequest) -> FormalPreflight:
        with self.database.transaction() as connection:
            return self._preflight(connection, batch_id, request)

    def _formal_context(self, connection, batch_id: int, request: MaterialRequest) -> FormalInvoiceContext:
        result = self._preflight(connection, batch_id, request)
        if not result.allowed:
            raise ValidationError(" ".join(dict.fromkeys(issue.message for issue in result.issues)))
        return result.context

    def prepare_formal_generation(self, batch_id: int, request: MaterialRequest) -> FormalInvoiceContext:
        with self.database.transaction() as connection:
            return self._formal_context(connection, batch_id, request)

    def freeze_after_verified_generation(self, context: FormalInvoiceContext, *, profile: dict,
                                         payment: dict, template: dict, verify_inputs=None) -> None:
        """Called by the formal writer only after its artifacts have been verified."""
        with self.database.transaction(write=True) as connection:
            if self._formal_context(connection, context.batch_id, context.request) != context:
                raise ValidationError("发票、批次或购方设置已变更，请重新核验后生成。")
            if verify_inputs is not None:
                verify_inputs(connection)
            now = timestamp()
            connection.execute("UPDATE reimbursement_batches SET status = 'generated', updated_at = ? WHERE id = ?",
                               (now, context.batch_id))
            connection.execute("""
                INSERT INTO reimbursement_batch_snapshots (
                    batch_id, frozen_at, profile_json, payment_json, template_json, buyer_version_id,
                    excel_product_category, invoice_context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (context.batch_id, now, *(json.dumps(value, ensure_ascii=False) for value in (profile, payment, template)),
                  context.settings.buyer.version_id, context.settings.excel_category,
                  json.dumps({"record_ids": context.record_ids, "materials": sorted(context.request.kinds),
                              "invoice_total": amount_text(context.invoice_total),
                              "assignments": context.assignments,
                              "category_totals": [(code, amount_text(amount)) for code, amount in context.category_totals]},
                             ensure_ascii=False)))

    def attempt_counts(self, attempt: Attempt) -> tuple[int, int, int, int, int, int, int]:
        with self.database.transaction() as connection:
            rows = connection.execute("""
                SELECT a.status AS attempt_status, r.id, r.invoice_number, r.status,
                       r.duplicate_state, r.extraction_state, r.assessed_json
                FROM invoice_attempts a LEFT JOIN invoice_records r ON r.attempt_id = a.id
                  AND NOT EXISTS (SELECT 1 FROM invoice_review_edits e WHERE e.record_id = r.id)
                WHERE a.id = ?
            """, (attempt.id,)).fetchall()
            if not rows or rows[0]["attempt_status"] in {"cancelled", "superseded"}:
                return 0, 0, 0, 0, 0, 0, 0
            status = rows[0]["attempt_status"]
            if rows[0]["id"] is None:
                return (0, 0, 0, int(status in {"failed", "ocr", "non_invoice", "rejected"}), 0,
                        int(status == "hash_duplicate"), int(status in {"failed", "ocr", "review"}))
            return (
                sum(bool(row["invoice_number"]) for row in rows),
                sum(row["extraction_state"] == "complete" for row in rows),
                sum(row["extraction_state"] == "partial" for row in rows),
                sum(row["status"] in {"failed", "ocr"} for row in rows),
                sum(row["duplicate_state"] == "suspected" for row in rows),
                sum(row["duplicate_state"] == "confirmed" for row in rows),
                sum(json.loads(row["assessed_json"])["business_state"] in {"needs_review", "needs_data"}
                    for row in rows),
            )
