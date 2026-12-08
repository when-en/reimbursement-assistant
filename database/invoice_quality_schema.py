"""Stage 2A.1 separates extraction evidence, validation and buyer settings."""


def migrate_to_4(connection):
    connection.execute("""
        CREATE TABLE buyer_setting_versions (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            tax_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    for action in ("UPDATE", "DELETE"):
        connection.execute(f"""
            CREATE TRIGGER buyer_versions_no_{action.lower()}
            BEFORE {action} ON buyer_setting_versions
            BEGIN SELECT RAISE(ABORT, 'Buyer settings version is immutable'); END
        """)
    connection.execute("""
        CREATE TRIGGER buyer_versions_no_replace
        BEFORE INSERT ON buyer_setting_versions
        WHEN EXISTS (SELECT 1 FROM buyer_setting_versions WHERE id = NEW.id)
        BEGIN SELECT RAISE(ABORT, 'Buyer settings version already exists'); END
    """)
    for table in ("app_preferences", "invoice_jobs", "reimbursement_batch_snapshots"):
        connection.execute(f"""
            ALTER TABLE {table} ADD COLUMN buyer_version_id INTEGER
                REFERENCES buyer_setting_versions(id) ON DELETE RESTRICT
        """)
    connection.execute("ALTER TABLE app_preferences ADD COLUMN excel_product_category TEXT NOT NULL DEFAULT ''")
    connection.execute("ALTER TABLE invoice_jobs ADD COLUMN excel_product_category TEXT NOT NULL DEFAULT ''")
    connection.execute("ALTER TABLE reimbursement_batch_snapshots ADD COLUMN excel_product_category TEXT NOT NULL DEFAULT ''")
    connection.execute("ALTER TABLE reimbursement_batch_snapshots ADD COLUMN invoice_context_json TEXT")
    connection.execute("""
        ALTER TABLE invoice_records ADD COLUMN extraction_state TEXT
            CHECK (extraction_state IN ('complete', 'partial', 'failed', 'ocr', 'review'))
    """)
    connection.execute("ALTER TABLE invoice_records ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '{}'")
    connection.execute("ALTER TABLE invoice_records ADD COLUMN assessed_json TEXT")
    connection.execute("""
        CREATE TABLE invoice_items_v4 (
            invoice_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            line_number INTEGER NOT NULL CHECK (line_number > 0),
            source_page INTEGER NOT NULL CHECK (source_page > 0),
            raw_name TEXT NOT NULL,
            product_name TEXT NOT NULL,
            specification TEXT NOT NULL,
            unit TEXT NOT NULL,
            quantity TEXT,
            unit_price TEXT,
            amount_excl TEXT,
            tax_rate TEXT NOT NULL,
            tax_amount TEXT,
            raw_fields_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (invoice_id, line_number)
        )
    """)
    columns = ("invoice_id, line_number, source_page, raw_name, product_name, specification, "
               "unit, quantity, unit_price, amount_excl, tax_rate, tax_amount")
    connection.execute(f"INSERT INTO invoice_items_v4 ({columns}) SELECT {columns} FROM invoice_items")
    connection.execute("DROP TABLE invoice_items")
    connection.execute("ALTER TABLE invoice_items_v4 RENAME TO invoice_items")
