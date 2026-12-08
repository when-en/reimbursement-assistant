"""Per-invoice expense assignments and audit history."""
from core.models import ValidationError
from database.invoice_assessments import rows_for_batch
from database.invoice_repository import InvoiceRepository, timestamp


def category_state(row):
    return row["expense_code"], row["expense_source"]


def can_classify(row):
    return row["id"] is not None and row["import_state"] == "active" and row["batch_status"] == "draft"


def expense_changes(connection, rows, code, source, reason):
    now = timestamp()
    connection.executemany("""
        INSERT INTO invoice_expense_changes
            (invoice_root_id, invoice_id, previous_code, previous_source,
             next_code, next_source, reason, occurred_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, ((row["identity_root"], row["id"], *category_state(row), code, source, reason, now)
          for row in rows if category_state(row) != (code, source)))


def record_default_change(connection, batch_id, new_code):
    inherited = [row for row in rows_for_batch(connection, batch_id)
                 if can_classify(row) and row["expense_source"] == "default"]
    expense_changes(connection, inherited, new_code, "default", "修改批次默认费用项目")


class InvoiceExpenses:
    def __init__(self, database):
        self.database = database

    def set_categories(self, batch_id, decisions, code, *, reason, expected_default=...):
        """Apply one category to the current invoice keys in a single transaction."""
        if not decisions or not reason.strip():
            raise ValidationError("请选中至少一张发票并填写分类操作原因。")
        with self.database.transaction(write=True) as connection:
            InvoiceRepository._require_draft(connection, batch_id)
            if code is not None and not connection.execute(
                "SELECT 1 FROM expense_categories WHERE code = ?", (code,)
            ).fetchone():
                raise ValidationError("费用项目无效。")
            rows = {(row["import_id"], row["attempt_id"], row["id"]): row
                    for row in rows_for_batch(connection, batch_id) if can_classify(row)}
            selected = []
            for key, expected in decisions.items():
                row = rows.get((key.import_id, key.attempt_id, key.record_id))
                if row is None or category_state(row) != expected:
                    raise ValidationError("发票或费用项目已更新，请刷新后重新选择。")
                selected.append(row)
            if code is None and expected_default is not ... and selected[0]["batch_default_expense"] != expected_default:
                raise ValidationError("批次默认费用项目已变更，请刷新后重新设置。")
            source = "manual" if code is not None else "default"
            assignment = code if code is not None else selected[0]["batch_default_expense"]
            expense_changes(connection, selected, assignment, source, reason.strip())

    def history(self, batch_id, key):
        with self.database.transaction() as connection:
            row = next((row for row in rows_for_batch(connection, batch_id)
                        if (row["import_id"], row["attempt_id"], row["id"]) ==
                        (key.import_id, key.attempt_id, key.record_id)), None)
            if row is None:
                raise ValidationError("发票记录已更新，请刷新。")
            return [dict(entry) for entry in connection.execute("""
                SELECT c.*, pc.label AS previous_label, nc.label AS next_label
                FROM invoice_expense_changes c
                LEFT JOIN expense_categories pc ON pc.code=c.previous_code
                LEFT JOIN expense_categories nc ON nc.code=c.next_code
                WHERE c.invoice_root_id=? ORDER BY c.id DESC
            """, (row["identity_root"],))]
