"""Auditable draft invoice workflow."""

def migrate_to_6(connection):
    connection.execute("""
        CREATE TABLE invoice_identity_decisions (
            id INTEGER PRIMARY KEY,
            invoice_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            matched_invoice_id INTEGER REFERENCES invoice_records(id) ON DELETE RESTRICT,
            action TEXT NOT NULL CHECK (action IN ('duplicate', 'distinct', 'defer', 'recheck')),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            occurred_at TEXT NOT NULL
        )
    """)
    connection.execute("CREATE INDEX invoice_identity_decision_record ON invoice_identity_decisions(invoice_id, id)")
    protect_history(connection, "invoice_identity_decisions")
    connection.execute("""
        CREATE TABLE invoice_expense_changes (
            id INTEGER PRIMARY KEY,
            invoice_root_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            invoice_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            previous_code TEXT REFERENCES expense_categories(code) ON DELETE RESTRICT,
            previous_source TEXT NOT NULL CHECK (previous_source IN ('default', 'manual')),
            next_code TEXT REFERENCES expense_categories(code) ON DELETE RESTRICT,
            next_source TEXT NOT NULL CHECK (next_source IN ('default', 'manual')),
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            occurred_at TEXT NOT NULL,
            CHECK (next_source != 'manual' OR next_code IS NOT NULL),
            CHECK (previous_source != 'manual' OR previous_code IS NOT NULL)
        )
    """)
    connection.execute("CREATE INDEX invoice_expense_changes_root ON invoice_expense_changes(invoice_root_id, id)")
    protect_history(connection, "invoice_expense_changes")
    connection.execute("""
        CREATE TABLE invoice_amount_notes (
            id INTEGER PRIMARY KEY,
            invoice_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
            evidence_json TEXT NOT NULL,
            occurred_at TEXT NOT NULL
        )
    """)
    connection.execute("CREATE INDEX invoice_amount_notes_record ON invoice_amount_notes(invoice_id, id)")
    protect_history(connection, "invoice_amount_notes")


def protect_history(connection, table):
    for action in ("UPDATE", "DELETE"):
        connection.execute(f"""
            CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} ON {table}
            BEGIN SELECT RAISE(ABORT, 'Invoice workflow history is immutable'); END
        """)
