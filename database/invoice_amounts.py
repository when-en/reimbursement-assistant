"""Read and annotate the evidence behind an invoice amount comparison."""
from dataclasses import asdict
import json

from core.batch_amounts import invoice_amounts
from core.models import ValidationError
from database.invoice_review_repository import InvoiceReviewRepository
from database.invoice_repository import timestamp


class InvoiceAmountRepository(InvoiceReviewRepository):
    def evidence(self, batch_id, key):
        with self.database.transaction() as connection:
            row = self._get(connection, batch_id, key)
            evidence = invoice_amounts(self._candidate(connection, row))
            notes = [dict(note) for note in connection.execute("""
                WITH RECURSIVE lineage(id) AS (
                    SELECT ? UNION ALL
                    SELECT e.previous_record_id FROM invoice_review_edits e JOIN lineage l ON l.id=e.record_id
                    WHERE e.previous_record_id IS NOT NULL
                )
                SELECT n.* FROM invoice_amount_notes n JOIN lineage l ON l.id=n.invoice_id ORDER BY n.id DESC
            """, (row["id"],))]
            return evidence, notes

    def record_amount_note(self, batch_id, key, reason):
        if not reason.strip():
            raise ValidationError("请填写金额核对说明。")
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            row = self._get(connection, batch_id, key)
            if row["id"] is None:
                raise ValidationError("请先补录可以对照的票面字段。")
            evidence = invoice_amounts(self._candidate(connection, row))
            connection.execute("""
                INSERT INTO invoice_amount_notes (invoice_id, reason, evidence_json, occurred_at)
                VALUES (?, ?, ?, ?)
            """, (row["id"], reason.strip(), json.dumps(asdict(evidence), default=str, ensure_ascii=False), timestamp()))
