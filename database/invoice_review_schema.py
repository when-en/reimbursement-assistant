"""Append-only invoice review history and detached recognition comparisons."""


def migrate_to_5(connection):
    for name, definition in (
        ("product_category", "TEXT NOT NULL DEFAULT ''"),
        ("cas_number", "TEXT NOT NULL DEFAULT ''"),
        ("capacity", "TEXT"),
        ("capacity_unit", "TEXT NOT NULL DEFAULT ''"),
        ("note", "TEXT NOT NULL DEFAULT ''"),
    ):
        connection.execute(f"ALTER TABLE invoice_items ADD COLUMN {name} {definition}")
    connection.execute("""
        CREATE TABLE invoice_review_edits (
            record_id INTEGER PRIMARY KEY REFERENCES invoice_records(id) ON DELETE RESTRICT,
            previous_record_id INTEGER UNIQUE REFERENCES invoice_records(id) ON DELETE RESTRICT,
            original_record_id INTEGER REFERENCES invoice_records(id) ON DELETE RESTRICT,
            held_key TEXT,
            line_links_json TEXT NOT NULL,
            buyer_version_id INTEGER REFERENCES buyer_setting_versions(id) ON DELETE RESTRICT,
            created_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE invoice_review_comparisons (
            attempt_id INTEGER PRIMARY KEY REFERENCES invoice_attempts(id) ON DELETE RESTRICT,
            result TEXT CHECK (result IN ('same', 'different')),
            acknowledged_at TEXT
        )
    """)
    connection.execute("""
        ALTER TABLE invoice_imports ADD COLUMN review_attempt_id INTEGER
            REFERENCES invoice_review_comparisons(attempt_id) ON DELETE RESTRICT
    """)
    for action in ("UPDATE", "DELETE"):
        connection.execute(f"""
            CREATE TRIGGER review_edits_no_{action.lower()}
            BEFORE {action} ON invoice_review_edits
            BEGIN SELECT RAISE(ABORT, 'Invoice review history is immutable'); END
        """)
