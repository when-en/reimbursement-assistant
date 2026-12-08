from datetime import datetime, timezone

from core.models import (
    Draft,
    DraftForm,
    ExpenseCategory,
    PaymentMethod,
    Profile,
    ProfileForm,
    ValidationError,
    mask_card_suffix,
)
from database.connection import Database
from database.invoice_expenses import record_default_change


PROFILE_QUERY = """
    SELECT p.*, COALESCE(a.bank_name, '') AS bank_name,
           CASE
               WHEN length(a.card_number) > 4 THEN substr(a.card_number, -4)
               WHEN a.card_number IS NOT NULL THEN ''
           END AS card_suffix
    FROM profiles AS p
    LEFT JOIN bank_accounts AS a ON a.profile_id = p.id AND a.is_default = 1
"""

DRAFT_QUERY = """
    SELECT b.id, b.title, b.profile_id, p.name AS profile_name, p.active AS profile_active,
           b.payment_method, b.default_expense_code,
           COALESCE(e.label, '') AS default_expense_label, b.updated_at
    FROM reimbursement_batches AS b
    JOIN profiles AS p ON p.id = b.profile_id
    LEFT JOIN expense_categories AS e ON e.code = b.default_expense_code
    WHERE b.status = 'draft'
"""


class Repository:
    def __init__(self, database: Database):
        self.database = database

    def list_profiles(self) -> list[Profile]:
        with self.database.transaction() as connection:
            rows = connection.execute(PROFILE_QUERY + " ORDER BY p.active DESC, p.id")
            return [
                Profile(
                    id=row["id"],
                    name=row["name"],
                    employee_student_id=row["employee_student_id"],
                    organization=row["organization"],
                    department=row["department"],
                    phone=row["phone"],
                    active=bool(row["active"]),
                    revision=row["revision"],
                    bank_name=row["bank_name"],
                    masked_card_number=mask_card_suffix(row["card_suffix"]),
                )
                for row in rows
            ]

    def save_profile(self, form: ProfileForm, original: Profile | None = None) -> int:
        values = form.identity_values()
        with self.database.transaction(write=True) as connection:
            if original is None:
                profile_id = connection.execute("""
                    INSERT INTO profiles (name, employee_student_id, organization, department, phone)
                    VALUES (?, ?, ?, ?, ?)
                """, values).lastrowid
            else:
                profile_id = original.id
                updated = connection.execute("""
                    UPDATE profiles SET name = ?, employee_student_id = ?, organization = ?,
                                        department = ?, phone = ?, revision = revision + 1
                    WHERE id = ? AND revision = ?
                """, (*values, profile_id, original.revision))
                if updated.rowcount == 0:
                    raise ValidationError("该个人档案已被修改，请关闭窗口后重新打开。")

            current = connection.execute("""
                SELECT id, card_number FROM bank_accounts
                WHERE profile_id = ? AND is_default = 1
            """, (profile_id,)).fetchone()
            account = form.default_account(current["card_number"] if current else "")
            if account is None and current:
                connection.execute("DELETE FROM bank_accounts WHERE id = ?", (current["id"],))
            elif account and current:
                connection.execute("""
                    UPDATE bank_accounts SET bank_name = ?, card_number = ? WHERE id = ?
                """, (*account, current["id"]))
            elif account:
                connection.execute("""
                    INSERT INTO bank_accounts (profile_id, bank_name, card_number, is_default)
                    VALUES (?, ?, ?, 1)
                """, (profile_id, *account))
            return profile_id

    def current_profile_id(self) -> int | None:
        with self.database.transaction() as connection:
            return connection.execute("""
                SELECT p.id FROM app_preferences AS a
                LEFT JOIN profiles AS p ON p.id = a.current_profile_id AND p.active = 1
                WHERE a.id = 1
            """).fetchone()[0]

    def set_current_profile(self, profile_id: int) -> None:
        with self.database.transaction(write=True) as connection:
            updated = connection.execute("""
                UPDATE app_preferences SET current_profile_id = ?
                WHERE id = 1 AND EXISTS (SELECT 1 FROM profiles WHERE id = ? AND active = 1)
            """, (profile_id, profile_id))
            if updated.rowcount == 0:
                raise ValidationError("请选择仍在使用的个人档案。")

    def set_profile_active(self, profile_id: int, active: bool) -> None:
        with self.database.transaction(write=True) as connection:
            updated = connection.execute(
                "UPDATE profiles SET active = ?, revision = revision + 1 WHERE id = ?",
                (int(active), profile_id),
            )
            if updated.rowcount == 0:
                raise ValidationError("该个人档案已无法找到，请刷新后重试。")
            if not active:
                connection.execute("""
                    UPDATE app_preferences SET current_profile_id = NULL
                    WHERE current_profile_id = ?
                """, (profile_id,))

    def list_expense_categories(self) -> list[ExpenseCategory]:
        with self.database.transaction() as connection:
            rows = connection.execute("SELECT code, label FROM expense_categories ORDER BY sort_order")
            return [ExpenseCategory(**dict(row)) for row in rows]

    @staticmethod
    def _draft_from_row(row) -> Draft:
        values = dict(row)
        values["payment_method"] = PaymentMethod(values["payment_method"])
        values["profile_active"] = bool(values["profile_active"])
        return Draft(**values)

    def list_drafts(self, *, limit: int = -1) -> list[Draft]:
        with self.database.transaction() as connection:
            rows = connection.execute(
                DRAFT_QUERY + " ORDER BY b.updated_at DESC, b.id DESC LIMIT ?", (limit,)
            )
            return [self._draft_from_row(row) for row in rows]

    def count_drafts(self) -> int:
        with self.database.transaction() as connection:
            return connection.execute(
                "SELECT count(*) FROM reimbursement_batches WHERE status = 'draft'"
            ).fetchone()[0]

    def get_draft(self, draft_id: int) -> Draft:
        with self.database.transaction() as connection:
            row = connection.execute(DRAFT_QUERY + " AND b.id = ?", (draft_id,)).fetchone()
            if row is None:
                raise ValidationError("该批次已无法作为草稿打开。")
            return self._draft_from_row(row)

    def save_draft(self, form: DraftForm, original: Draft | None = None) -> int:
        title, profile_id, method, expense_code = form.validated_values()
        with self.database.transaction(write=True) as connection:
            active = connection.execute(
                "SELECT active FROM profiles WHERE id = ?", (profile_id,)
            ).fetchone()
            if active is None or (not active[0] and (original is None or original.profile_id != profile_id)):
                raise ValidationError("请选择仍在使用的报销人。")
            if expense_code is not None and not connection.execute(
                "SELECT 1 FROM expense_categories WHERE code = ?", (expense_code,)
            ).fetchone():
                raise ValidationError("所选费用项目已不可用，请重新选择。")
            now = datetime.now(timezone.utc).isoformat()
            values = title, profile_id, method, expense_code
            if original is None:
                return connection.execute("""
                    INSERT INTO reimbursement_batches (
                        title, profile_id, payment_method, default_expense_code, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (*values, now, now)).lastrowid

            if expense_code != original.default_expense_code:
                record_default_change(connection, original.id, expense_code)

            updated = connection.execute("""
                UPDATE reimbursement_batches SET title = ?, profile_id = ?, payment_method = ?,
                                                 default_expense_code = ?, updated_at = ?
                WHERE id = ? AND status = 'draft' AND updated_at = ?
            """, (*values, now, original.id, original.updated_at))
            if updated.rowcount == 0:
                raise ValidationError("该草稿已被其他窗口修改或已离开草稿状态，请重新打开。")
            return original.id
