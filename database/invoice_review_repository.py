from dataclasses import dataclass
import json
from threading import Event

from config.expense_template import EXCLUDED_SELF_PURCHASE_EXPENSES
from core.invoice_review import ReviewKey, ReviewSubmission, apply_review
from core.invoice_validation import assess_invoice
from core.invoices import Attempt, Candidate
from core.models import ValidationError
from database.buyer_settings import read_invoice_settings
from database.invoice_assessments import candidate_from_row, insert_record, rows_for_batch
from database.invoice_repository import InvoiceRepository, timestamp
from storage.invoice_files import InvoiceStorage


@dataclass(frozen=True)
class ReviewDocument:
    key: ReviewKey
    candidate: Candidate
    row: dict


class InvoiceReviewRepository(InvoiceRepository):
    @staticmethod
    def key_for(row) -> ReviewKey:
        return ReviewKey(row["import_id"], row["attempt_id"], row["id"])

    @staticmethod
    def _editable(row) -> bool:
        return row["import_state"] == "active" and bool(row["storage_name"]) and row["attempt_status"] != "pending"

    def keys(self, batch_id: int) -> list[ReviewKey]:
        with self.database.transaction() as connection:
            return [self.key_for(row) for row in rows_for_batch(connection, batch_id) if self._editable(row)]

    def _get(self, connection, batch_id: int, key: ReviewKey):
        row = next((row for row in rows_for_batch(connection, batch_id) if self.key_for(row) == key), None)
        if row is None or not self._editable(row):
            raise ValidationError("这张发票已变更、移除或正在识别，请返回列表刷新。")
        return row

    @staticmethod
    def _candidate(connection, row, page_count=None) -> Candidate:
        if row["id"] is not None:
            return candidate_from_row(connection, row)
        return Candidate(1, page_count or row["page_count"] or 1, "partial")

    def load_review(self, batch_id: int, key: ReviewKey) -> ReviewDocument:
        with self.database.transaction() as connection:
            row = self._get(connection, batch_id, key)
            candidate = self._candidate(connection, row)
        display = next((item for item in self.list_entries(batch_id) if self.key_for(item) == key), None)
        if display is None:
            raise ValidationError("这张发票已变更，请重新打开。")
        return ReviewDocument(key, candidate, display)

    def save_review(self, batch_id: int, key: ReviewKey, submission: ReviewSubmission,
                    page_count: int, storage: InvoiceStorage) -> ReviewKey:
        with self.database.transaction() as connection:
            row = self._get(connection, batch_id, key)
        InvoiceStorage.verify(storage.path(row["storage_name"]), row["sha256"], Event())
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            row = self._get(connection, batch_id, key)
            if page_count < 1 or (row["page_count"] is not None and row["page_count"] != page_count):
                raise ValidationError("原件页数与当前记录不一致，请重新打开核对。")
            previous = self._candidate(connection, row, page_count)
            updated = apply_review(previous, submission, page_count)
            siblings = [item for item in rows_for_batch(connection, batch_id)
                        if item["import_id"] == key.import_id and item["id"] not in (None, key.record_id)]
            sibling_keys = {item["identity_key"] for item in siblings if item["identity_key"]}
            revision = connection.execute(
                "SELECT * FROM invoice_review_edits WHERE record_id = ?", (key.record_id,)
            ).fetchone()
            before_key = revision["held_key"] if revision else previous.identity_key
            owner = connection.execute("""
                SELECT import_id FROM invoice_claims WHERE identity_key = ? AND released_at IS NULL
            """, (before_key,)).fetchone()
            if not owner or owner[0] != key.import_id:
                before_key = None

            attempt = Attempt(key.attempt_id, key.import_id, row["input_name"], row["attempt_status"], row["storage_name"])
            duplicate, matched, reason = self._match(connection, attempt, updated, sibling_keys, replacing=key.record_id)
            sibling = next((item for item in siblings if updated.identity_key and
                            item["identity_key"] == updated.identity_key), None)
            if sibling is not None:
                duplicate = "suspected" if self._conflict(updated, sibling) else "confirmed"
                matched, reason = sibling["id"], "同一原件内另有相同票据身份。"
            if row["duplicate_state"] == "confirmed":
                duplicate, matched = "confirmed", row["matched_invoice_id"]
                reason = "原记录已确认重复，本次人工修订不解除禁用。"

            settings = read_invoice_settings(connection)
            assessment = assess_invoice(updated, settings, duplicate,
                                        excel=row["expense_code"] not in EXCLUDED_SELF_PURCHASE_EXPENSES)
            new_id = insert_record(connection, key.attempt_id, updated, duplicate, matched, reason, assessment)
            held_key = before_key
            if updated.identity_key and duplicate == "normal":
                now = timestamp()
                for release in {before_key, updated.identity_key} - sibling_keys - {None}:
                    connection.execute("""
                        UPDATE invoice_claims SET released_at = ?
                        WHERE identity_key = ? AND import_id = ? AND released_at IS NULL
                    """, (now, release, key.import_id))
                connection.execute("""
                    INSERT INTO invoice_claims (identity_key, import_id, invoice_id, claimed_at)
                    VALUES (?, ?, ?, ?)
                """, (updated.identity_key, key.import_id, new_id, now))
                held_key = updated.identity_key

            connection.execute("""
                INSERT INTO invoice_review_edits (record_id, previous_record_id, original_record_id, held_key,
                                                  line_links_json, buyer_version_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (new_id, key.record_id, revision["original_record_id"] if revision else key.record_id, held_key,
                  json.dumps([line.previous_line for line in submission.lines]), settings.buyer.version_id, timestamp()))
            return ReviewKey(key.import_id, key.attempt_id, new_id)

    def history(self, batch_id: int, key: ReviewKey) -> list[tuple[str, Candidate | None, Candidate, list]]:
        with self.database.transaction() as connection:
            self._get(connection, batch_id, key)
            result = []
            record_id = key.record_id
            while record_id is not None:
                edit = connection.execute("SELECT * FROM invoice_review_edits WHERE record_id = ?", (record_id,)).fetchone()
                if edit is None:
                    break
                before = connection.execute("SELECT * FROM invoice_records WHERE id = ?",
                                            (edit["previous_record_id"],)).fetchone()
                after = connection.execute("SELECT * FROM invoice_records WHERE id = ?", (record_id,)).fetchone()
                result.append((edit["created_at"], candidate_from_row(connection, before) if before else None,
                               candidate_from_row(connection, after), json.loads(edit["line_links_json"])))
                record_id = edit["previous_record_id"]
            return result

    def comparison(self, batch_id: int, key: ReviewKey) -> tuple[str, list[Candidate], list[Candidate]]:
        with self.database.transaction() as connection:
            row = self._get(connection, batch_id, key)
            attempt = connection.execute("SELECT * FROM invoice_attempts WHERE id = ?", (row["comparison_id"],)).fetchone()
            if not attempt:
                raise ValidationError("当前没有可查看的重新识别结果。")
            candidates = [candidate_from_row(connection, entry) for entry in connection.execute("""
                SELECT * FROM invoice_records WHERE attempt_id = ? ORDER BY page_start, id
            """, (row["comparison_id"],))]
            current = [candidate_from_row(connection, entry) for entry in rows_for_batch(connection, batch_id)
                       if entry["import_id"] == key.import_id and entry["id"] is not None]
            return attempt["detail"], candidates, current

    def keep_manual(self, batch_id: int, key: ReviewKey, comparison_id: int) -> None:
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            row = self._get(connection, batch_id, key)
            if row["comparison_id"] != comparison_id or not self.comparison_unresolved(row):
                raise ValidationError("重新识别结果已更新，请返回列表刷新。")
            connection.execute("""
                UPDATE invoice_review_comparisons SET acknowledged_at = ? WHERE attempt_id = ?
            """, (timestamp(), comparison_id))
