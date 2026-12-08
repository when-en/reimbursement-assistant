"""Stage 2A additions to the local reimbursement database."""


def migrate_to_3(connection):
    statements = (
        """
        CREATE TABLE invoice_files (
            id INTEGER PRIMARY KEY,
            sha256 TEXT NOT NULL UNIQUE CHECK (length(sha256) = 64),
            original_name TEXT NOT NULL,
            extension TEXT NOT NULL CHECK (extension IN ('pdf', 'jpg', 'jpeg', 'png')),
            byte_size INTEGER NOT NULL CHECK (byte_size > 0),
            storage_name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            source_batch_id INTEGER NOT NULL REFERENCES reimbursement_batches(id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE TABLE invoice_jobs (
            id INTEGER PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES reimbursement_batches(id) ON DELETE RESTRICT,
            kind TEXT NOT NULL CHECK (kind IN ('import', 'retry')),
            state TEXT NOT NULL CHECK (state IN ('running', 'finished', 'cancelled', 'failed')),
            required_buyer TEXT NOT NULL,
            total_inputs INTEGER NOT NULL CHECK (total_inputs >= 0),
            started_at TEXT NOT NULL,
            finished_at TEXT
        )
        """,
        """
        CREATE TABLE invoice_imports (
            id INTEGER PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES reimbursement_batches(id) ON DELETE RESTRICT,
            file_id INTEGER REFERENCES invoice_files(id) ON DELETE RESTRICT,
            input_name TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('active', 'blocked', 'released')),
            imported_at TEXT NOT NULL,
            released_at TEXT,
            current_attempt_id INTEGER REFERENCES invoice_attempts(id) ON DELETE RESTRICT,
            CHECK (state != 'active' OR file_id IS NOT NULL)
        )
        """,
        """
        CREATE UNIQUE INDEX one_active_invoice_file
        ON invoice_imports(file_id) WHERE state = 'active'
        """,
        """
        CREATE INDEX invoice_imports_batch ON invoice_imports(batch_id, id)
        """,
        """
        CREATE TABLE invoice_attempts (
            id INTEGER PRIMARY KEY,
            job_id INTEGER NOT NULL REFERENCES invoice_jobs(id) ON DELETE RESTRICT,
            import_id INTEGER NOT NULL REFERENCES invoice_imports(id) ON DELETE RESTRICT,
            status TEXT NOT NULL CHECK (status IN (
                'pending', 'recognized', 'failed', 'ocr', 'review', 'non_invoice', 'hash_duplicate',
                'rejected', 'cancelled', 'superseded'
            )),
            detail TEXT NOT NULL DEFAULT '',
            page_count INTEGER CHECK (page_count > 0),
            finished_at TEXT
        )
        """,
        """
        CREATE INDEX invoice_attempts_import ON invoice_attempts(import_id, id)
        """,
        """
        CREATE TABLE invoice_records (
            id INTEGER PRIMARY KEY,
            attempt_id INTEGER NOT NULL REFERENCES invoice_attempts(id) ON DELETE RESTRICT,
            page_start INTEGER NOT NULL CHECK (page_start > 0),
            page_end INTEGER NOT NULL CHECK (page_end >= page_start),
            invoice_type TEXT NOT NULL,
            invoice_number TEXT NOT NULL,
            invoice_code TEXT NOT NULL,
            digital_number TEXT NOT NULL,
            issued_date TEXT NOT NULL,
            seller_name TEXT NOT NULL,
            seller_tax_id TEXT NOT NULL,
            buyer_name TEXT NOT NULL,
            buyer_tax_id TEXT NOT NULL,
            amount_excl TEXT,
            tax_amount TEXT,
            total_amount TEXT,
            status TEXT NOT NULL CHECK (status IN ('recognized', 'failed', 'ocr', 'review')),
            duplicate_state TEXT NOT NULL CHECK (duplicate_state IN ('normal', 'confirmed', 'suspected', 'unknown')),
            detail TEXT NOT NULL,
            identity_key TEXT,
            seller_name_key TEXT NOT NULL,
            seller_tax_key TEXT NOT NULL,
            matched_invoice_id INTEGER REFERENCES invoice_records(id) ON DELETE RESTRICT
        )
        """,
        """
        CREATE INDEX invoice_records_number ON invoice_records(invoice_number)
        """,
        """
        CREATE INDEX invoice_records_fingerprint ON invoice_records(issued_date, total_amount)
        """,
        """
        CREATE TABLE invoice_items (
            invoice_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            line_number INTEGER NOT NULL CHECK (line_number > 0),
            source_page INTEGER NOT NULL CHECK (source_page > 0),
            raw_name TEXT NOT NULL,
            product_name TEXT NOT NULL,
            specification TEXT NOT NULL,
            unit TEXT NOT NULL,
            quantity TEXT NOT NULL,
            unit_price TEXT,
            amount_excl TEXT NOT NULL,
            tax_rate TEXT NOT NULL,
            tax_amount TEXT NOT NULL,
            PRIMARY KEY (invoice_id, line_number)
        )
        """,
        """
        CREATE TABLE invoice_claims (
            id INTEGER PRIMARY KEY,
            identity_key TEXT NOT NULL,
            import_id INTEGER NOT NULL REFERENCES invoice_imports(id) ON DELETE RESTRICT,
            invoice_id INTEGER NOT NULL REFERENCES invoice_records(id) ON DELETE RESTRICT,
            claimed_at TEXT NOT NULL,
            released_at TEXT
        )
        """,
        """
        CREATE UNIQUE INDEX one_active_invoice_identity
        ON invoice_claims(identity_key) WHERE released_at IS NULL
        """,
        """
        CREATE INDEX invoice_claims_import ON invoice_claims(import_id)
        """,
        """
        CREATE TABLE invoice_events (
            id INTEGER PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES reimbursement_batches(id) ON DELETE RESTRICT,
            import_id INTEGER REFERENCES invoice_imports(id) ON DELETE RESTRICT,
            action TEXT NOT NULL CHECK (action IN ('remove_import', 'cancel_draft')),
            occurred_at TEXT NOT NULL
        )
        """,
    )
    for statement in statements:
        connection.execute(statement)
