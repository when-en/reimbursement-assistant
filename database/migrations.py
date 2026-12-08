"""SQL migrations applied in order within one transaction."""

from database.batch_history_schema import migrate_to_7
from database.invoice_quality_schema import migrate_to_4
from database.invoice_schema import migrate_to_3
from database.invoice_review_schema import migrate_to_5
from database.invoice_workflow_schema import migrate_to_6

EXPENSE_CATEGORIES = (
    ("local_transport", "市内交通费"),
    ("office_goods", "办公用品"),
    ("special_materials", "专用材料购置费"),
    ("lab_materials", "实验材料购置费"),
    ("sports_goods", "体育用品购置费"),
    ("copying", "资料复印费"),
    ("printing", "版面印刷费"),
    ("materials_testing", "材料测试加工费"),
    ("internships", "实习费"),
    ("student_activities", "学生活动费"),
    ("communications", "通讯费"),
    ("postage", "邮寄费"),
    ("private_vehicle", "自备车费用"),
    ("vehicle_repairs", "机动车辆维修费"),
    ("office_equipment_repairs", "办公设备维修费"),
    ("instrument_repairs", "仪器设备维修费"),
    ("training", "培训费"),
    ("hospitality", "招待费"),
    ("fixed_assets", "固定资产购建费"),
    ("banners", "横幅"),
    ("other", "其他"),
)


def migrate_to_1(connection):
    connection.execute("""
        CREATE TABLE profiles (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL CHECK (length(trim(name)) > 0),
            employee_student_id TEXT NOT NULL DEFAULT '',
            organization TEXT NOT NULL DEFAULT '',
            department TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            revision INTEGER NOT NULL DEFAULT 0
        )
    """)
    connection.execute("""
        CREATE TABLE bank_accounts (
            id INTEGER PRIMARY KEY,
            profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE RESTRICT,
            bank_name TEXT NOT NULL CHECK (length(trim(bank_name)) > 0),
            card_number TEXT NOT NULL CHECK (
                length(card_number) > 0 AND card_number NOT GLOB '*[^0-9]*'
            ),
            is_default INTEGER NOT NULL CHECK (is_default IN (0, 1))
        )
    """)
    connection.execute("""
        CREATE UNIQUE INDEX one_default_bank_account
        ON bank_accounts(profile_id) WHERE is_default = 1
    """)
    connection.execute("""
        CREATE TABLE app_preferences (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            current_profile_id INTEGER REFERENCES profiles(id) ON DELETE RESTRICT
        )
    """)
    connection.execute("INSERT INTO app_preferences (id) VALUES (1)")
    connection.execute("""
        CREATE TABLE expense_categories (
            code TEXT PRIMARY KEY NOT NULL,
            label TEXT NOT NULL UNIQUE,
            sort_order INTEGER NOT NULL UNIQUE
        )
    """)
    connection.executemany(
        "INSERT INTO expense_categories (code, label, sort_order) VALUES (?, ?, ?)",
        ((code, label, order) for order, (code, label) in enumerate(EXPENSE_CATEGORIES, 1)),
    )
    connection.execute("""
        CREATE TABLE reimbursement_batches (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL CHECK (length(trim(title)) > 0),
            profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE RESTRICT,
            payment_method TEXT NOT NULL CHECK (
                payment_method IN ('personal_advance', 'direct_to_vendor')
            ),
            default_expense_code TEXT REFERENCES expense_categories(code) ON DELETE RESTRICT,
            status TEXT NOT NULL DEFAULT 'draft' CHECK (
                status IN ('draft', 'generated', 'submitted', 'completed', 'voided', 'cancelled')
            ),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX batches_by_status_and_update
        ON reimbursement_batches (status, updated_at DESC, id DESC)
    """)


def migrate_to_2(connection):
    connection.execute("""
        CREATE TABLE reimbursement_batch_snapshots (
            batch_id INTEGER PRIMARY KEY REFERENCES reimbursement_batches(id) ON DELETE RESTRICT,
            frozen_at TEXT NOT NULL,
            profile_json TEXT NOT NULL CHECK (length(profile_json) > 0),
            payment_json TEXT NOT NULL CHECK (length(payment_json) > 0),
            template_json TEXT NOT NULL CHECK (length(template_json) > 0)
        )
    """)
    connection.execute("""
        CREATE TRIGGER snapshot_requires_generated_batch
        BEFORE INSERT ON reimbursement_batch_snapshots
        WHEN COALESCE((SELECT status FROM reimbursement_batches WHERE id = NEW.batch_id), '') != 'generated'
             OR EXISTS (SELECT 1 FROM reimbursement_batch_snapshots WHERE batch_id = NEW.batch_id)
        BEGIN
            SELECT RAISE(ABORT, 'Snapshot requires a generated batch without a snapshot');
        END
    """)
    connection.execute("""
        CREATE TRIGGER frozen_snapshot_no_update
        BEFORE UPDATE ON reimbursement_batch_snapshots
        BEGIN
            SELECT RAISE(ABORT, 'Frozen snapshot is immutable');
        END
    """)
    connection.execute("""
        CREATE TRIGGER frozen_snapshot_no_delete
        BEFORE DELETE ON reimbursement_batch_snapshots
        BEGIN
            SELECT RAISE(ABORT, 'Frozen snapshot cannot be deleted');
        END
    """)


MIGRATIONS = (migrate_to_1, migrate_to_2, migrate_to_3, migrate_to_4, migrate_to_5, migrate_to_6, migrate_to_7)
