"""Append-only actions on formally generated reimbursement batches."""

from database.invoice_workflow_schema import protect_history


def migrate_to_7(connection):
    connection.execute("""
        CREATE TABLE batch_history_events (
            id INTEGER PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES reimbursement_batches(id) ON DELETE RESTRICT,
            kind TEXT NOT NULL CHECK (kind IN ('submitted', 'hidden', 'shown', 'reopened', 'supplemented', 'exported')),
            related_batch_id INTEGER REFERENCES reimbursement_batches(id) ON DELETE RESTRICT,
            reason TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            occurred_at TEXT NOT NULL,
            CHECK (kind != 'reopened' OR (related_batch_id IS NOT NULL AND length(trim(reason)) > 0))
        )
    """)
    connection.execute("CREATE INDEX batch_history_events_batch ON batch_history_events(batch_id, kind, id)")
    protect_history(connection, "batch_history_events")
