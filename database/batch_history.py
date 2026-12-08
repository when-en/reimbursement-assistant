"""Operations that preserve formal snapshots and invoice ownership."""

import json

from config.expense_template import EXCLUDED_SELF_PURCHASE_EXPENSES
from core.invoice_validation import assess_invoice
from core.models import ValidationError
from database.buyer_settings import read_invoice_settings
from database.invoice_assessments import candidate_from_row, insert_record, rows_for_batch
from database.invoice_repository import InvoiceRepository, timestamp


FORMAL_STATES = frozenset({"generated", "submitted", "completed", "voided"})


def record_event(connection, batch_id, kind, *, related=None, reason="", payload=None):
    connection.execute("""
        INSERT INTO batch_history_events (batch_id, kind, related_batch_id, reason, payload_json, occurred_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (batch_id, kind, related, reason, json.dumps(payload or {}, ensure_ascii=False), timestamp()))


def snapshot_for_batch(connection, batch_id):
    row = connection.execute("""
        SELECT b.status, b.title, b.updated_at, b.profile_id, b.payment_method, b.default_expense_code,
               s.profile_json, s.payment_json, s.template_json, s.invoice_context_json, s.frozen_at
        FROM reimbursement_batches b JOIN reimbursement_batch_snapshots s ON s.batch_id=b.id
        WHERE b.id=?
    """, (batch_id,)).fetchone()
    if row is None or row["status"] not in FORMAL_STATES:
        raise ValidationError("该批次没有可用的正式归档。")
    return row


def history_events(connection, batch_id):
    return connection.execute("SELECT * FROM batch_history_events WHERE batch_id=? ORDER BY id", (batch_id,)).fetchall()


class BatchHistory:
    def __init__(self, database):
        self.database = database

    def mark_submitted(self, batch_id):
        with self.database.transaction(write=True) as connection:
            if snapshot_for_batch(connection, batch_id)["status"] != "generated":
                raise ValidationError("只有已生成、未提交的批次可以标记为已提交。")
            connection.execute("UPDATE reimbursement_batches SET status='submitted', updated_at=? WHERE id=?",
                               (timestamp(), batch_id))
            record_event(connection, batch_id, "submitted")

    def set_hidden(self, batch_id, hidden):
        with self.database.transaction(write=True) as connection:
            snapshot_for_batch(connection, batch_id)
            record_event(connection, batch_id, "hidden" if hidden else "shown")

    def reopen(self, batch_id, reason: str = "", *, confirmed_unsubmitted=False):
        if not confirmed_unsubmitted:
            raise ValidationError("请确认旧材料尚未提交。")
        history_note = reason.strip() or "确认未提交，转入新草稿"
        with self.database.transaction(write=True) as connection:
            batch = snapshot_for_batch(connection, batch_id)
            if batch["status"] != "generated":
                raise ValidationError("只有已生成、未提交的批次可以作废重开。")
            frozen = json.loads(batch["invoice_context_json"] or "{}")
            rows = [row for row in rows_for_batch(connection, batch_id) if row["import_state"] == "active"]
            locked = InvoiceRepository._active_claims(connection, batch_id)
            if (not rows or {row["id"] for row in rows} != set(frozen.get("record_ids", ()))
                    or locked != {(row["import_id"], row["identity_key"]) for row in rows}
                    or any(not row["identity_key"] or row["duplicate_state"] != "normal" for row in rows)):
                raise ValidationError("冻结发票与当前占用无法对应，批次未作废。")
            source_imports = {}
            for row in rows:
                source_imports.setdefault(row["import_id"], []).append(row)
            now = timestamp()
            new_batch = connection.execute("""
                INSERT INTO reimbursement_batches (
                    title, profile_id, payment_method, default_expense_code, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (batch["title"], batch["profile_id"], batch["payment_method"], batch["default_expense_code"],
                  now, now)).lastrowid
            settings = read_invoice_settings(connection)
            job = connection.execute("""
                INSERT INTO invoice_jobs (batch_id, kind, state, required_buyer, total_inputs, started_at,
                                          finished_at, buyer_version_id, excel_product_category)
                VALUES (?, 'import', 'finished', '', ?, ?, ?, ?, ?)
            """, (new_batch, len(source_imports), now, now, settings.buyer.version_id, settings.excel_category)).lastrowid
            connection.execute("""
                UPDATE invoice_claims SET released_at=?
                WHERE released_at IS NULL AND import_id IN (SELECT id FROM invoice_imports WHERE batch_id=?)
            """, (now, batch_id))
            connection.execute("""
                UPDATE invoice_imports SET state='released', released_at=?
                WHERE batch_id=? AND state='active'
            """, (now, batch_id))
            for import_id, records in source_imports.items():
                imported = connection.execute("SELECT * FROM invoice_imports WHERE id=?", (import_id,)).fetchone()
                source = records[0]
                new_import = InvoiceRepository._add_import(
                    connection, new_batch, imported["file_id"], source["input_name"], "active"
                )
                attempt = InvoiceRepository._add_attempt(connection, job, new_import, source["input_name"],
                                                         source["attempt_status"], detail=source["attempt_detail"])
                connection.execute("UPDATE invoice_attempts SET page_count=? WHERE id=?", (source["page_count"], attempt.id))
                for row in records:
                    new_record = self._copy_review_chain(connection, attempt.id, row, settings)
                    connection.execute("""
                        INSERT INTO invoice_claims (identity_key, import_id, invoice_id, claimed_at)
                        VALUES (?, ?, ?, ?)
                    """, (row["identity_key"], new_import, new_record, now))
            connection.execute("UPDATE reimbursement_batches SET status='voided', updated_at=? WHERE id=?",
                               (now, batch_id))
            record_event(connection, batch_id, "reopened", related=new_batch, reason=history_note)
            return new_batch

    @staticmethod
    def _copy_review_chain(connection, attempt_id, effective, settings):
        chain = []
        row = effective
        while row is not None:
            edit = connection.execute("SELECT * FROM invoice_review_edits WHERE record_id=?", (row["id"],)).fetchone()
            chain.append((row, edit))
            previous = edit["previous_record_id"] if edit else None
            row = connection.execute("SELECT * FROM invoice_records WHERE id=?", (previous,)).fetchone() if previous else None

        mapped = {}
        for row, edit in reversed(chain):
            candidate = candidate_from_row(connection, row)
            state = row["duplicate_state"]
            assessed = assess_invoice(candidate, settings, state,
                                      excel=effective["expense_code"] not in EXCLUDED_SELF_PURCHASE_EXPENSES)
            mapped[row["id"]] = insert_record(connection, attempt_id, candidate, state,
                                              row["matched_invoice_id"], row["detail"], assessed)
            if edit is not None:
                connection.execute("""
                    INSERT INTO invoice_review_edits (record_id, previous_record_id, original_record_id, held_key,
                                                      line_links_json, buyer_version_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (mapped[row["id"]], mapped.get(edit["previous_record_id"]), mapped.get(edit["original_record_id"]),
                      edit["held_key"], edit["line_links_json"], edit["buyer_version_id"], edit["created_at"]))
        new_record = mapped[effective["id"]]
        root = mapped[chain[-1][0]["id"]]
        if effective["expense_source"] == "manual":
            connection.execute("""
                INSERT INTO invoice_expense_changes (invoice_root_id, invoice_id, previous_source, next_code,
                                                     next_source, reason, occurred_at)
                VALUES (?, ?, 'default', ?, 'manual', '沿用作废批次的费用项目', ?)
            """, (root, new_record, effective["expense_code"], timestamp()))
        connection.executemany("""
            INSERT INTO invoice_amount_notes (invoice_id, reason, evidence_json, occurred_at) VALUES (?, ?, ?, ?)
        """, ((mapped[row["id"]], note["reason"], note["evidence_json"], note["occurred_at"])
              for row, _ in chain for note in connection.execute("""
                  SELECT reason, evidence_json, occurred_at FROM invoice_amount_notes WHERE invoice_id=? ORDER BY id
              """, (row["id"],))))
        return new_record
