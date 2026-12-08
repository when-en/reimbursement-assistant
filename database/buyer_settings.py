from datetime import datetime, timezone

from core.invoice_validation import BuyerStandard, EXCEL_CATEGORIES, InvoiceSettings, name_key, tax_key
from core.models import ValidationError


def read_invoice_settings(connection) -> InvoiceSettings:
    row = connection.execute("""
        SELECT v.id, v.name, v.tax_id, p.excel_product_category
        FROM app_preferences p LEFT JOIN buyer_setting_versions v ON v.id = p.buyer_version_id
        WHERE p.id = 1
    """).fetchone()
    return InvoiceSettings(BuyerStandard(row["name"] or "", row["tax_id"] or "", row["id"]),
                           row["excel_product_category"])


class BuyerSettingsRepository:
    def __init__(self, database):
        self.database = database

    def current(self) -> InvoiceSettings:
        with self.database.transaction() as connection:
            return read_invoice_settings(connection)

    def save(self, name: str, tax_id: str, category: str, *, original: InvoiceSettings) -> InvoiceSettings:
        name, tax_id = name_key(name), tax_key(tax_id)
        if category and category not in EXCEL_CATEGORIES:
            raise ValidationError("请选择自购模板的产品分类。")
        with self.database.transaction(write=True) as connection:
            current = read_invoice_settings(connection)
            if current != original:
                raise ValidationError("发票设置已在其他窗口修改，请重新打开设置。")
            version = current.buyer.version_id
            if (name, tax_id) != (current.buyer.name, current.buyer.tax_id):
                version = connection.execute("""
                    INSERT INTO buyer_setting_versions (name, tax_id, created_at) VALUES (?, ?, ?)
                """, (name, tax_id, datetime.now(timezone.utc).isoformat())).lastrowid
            connection.execute("""
                UPDATE app_preferences SET buyer_version_id = ?, excel_product_category = ? WHERE id = 1
            """, (version, category))
            return read_invoice_settings(connection)

    def frozen_for_batch(self, batch_id: int) -> BuyerStandard | None:
        with self.database.transaction() as connection:
            row = connection.execute("""
                SELECT v.* FROM reimbursement_batch_snapshots s
                JOIN buyer_setting_versions v ON v.id = s.buyer_version_id WHERE s.batch_id = ?
            """, (batch_id,)).fetchone()
            return BuyerStandard(row["name"], row["tax_id"], row["id"]) if row else None
