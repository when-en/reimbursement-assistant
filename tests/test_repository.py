import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.models import DraftForm, PaymentMethod, ProfileForm, StorageError, ValidationError
from database.connection import Database
from database.migrations import MIGRATIONS, migrate_to_1
from database.repository import Repository


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "data" / "reimbursements.sqlite3")
        self.database.initialize()
        self.repo = Repository(self.database)

    def test_new_database_and_template_expense_labels(self):
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        categories = self.repo.list_expense_categories()
        self.assertEqual(len(categories), 21)
        self.assertEqual(len({category.code for category in categories}), 21)
        self.assertIn("办公用品", {category.label for category in categories})
        self.assertIn("机动车辆维修费", {category.label for category in categories})
        self.assertIsNone(self.repo.current_profile_id())
        self.assertEqual(self.repo.count_drafts(), 0)

    def test_migrate_existing_version_one_preserving_rows(self):
        old_database = Database(self.database.path.with_name("v1.sqlite3"))
        with old_database.transaction(write=True) as connection:
            migrate_to_1(connection)
            connection.execute("PRAGMA user_version = 1")
        old_repo = Repository(old_database)
        person = old_repo.save_profile(ProfileForm("迁移测试", "00008", bank_name="甲银行",
                                                   new_card_number="000012345678"))
        old_repo.set_current_profile(person)
        saved = old_repo.save_draft(DraftForm("迁移草稿", person, PaymentMethod.PERSONAL_ADVANCE))
        old_database.initialize()
        old_database.initialize()
        with old_database.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
            self.assertEqual(
                connection.execute("SELECT count(*) FROM reimbursement_batch_snapshots").fetchone()[0], 0
            )
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(old_repo.get_draft(saved).title, "迁移草稿")
        self.assertEqual(old_repo.current_profile_id(), person)
        self.assertEqual(old_repo.list_profiles()[0].employee_student_id, "00008")
        self.assertEqual(old_repo.list_profiles()[0].masked_card_number, "•••• 5678")

    def test_failed_migration_rolls_back_and_newer_schema_is_rejected(self):
        def fail(connection):
            connection.execute("CREATE TABLE migration_should_rollback (data TEXT)")
            connection.execute("SELECT * FROM missing_table")

        with patch("database.connection.MIGRATIONS", (*MIGRATIONS, fail)):
            with self.assertRaises(StorageError):
                self.database.initialize()
        with self.database.transaction(write=True) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'migration_should_rollback'"
            ).fetchone())
            connection.execute("PRAGMA user_version = 99")
        with self.assertRaisesRegex(StorageError, "较新版本"):
            self.database.initialize()

    def test_busy_database_reports_retry_without_losing_data(self):
        controller = sqlite3.connect(self.database.path)
        self.addCleanup(controller.close)
        controller.execute("BEGIN IMMEDIATE")
        real_connect = sqlite3.connect
        with patch("database.connection.sqlite3.connect", side_effect=lambda path, **kw: real_connect(path, timeout=0.01)):
            with self.assertRaisesRegex(StorageError, "数据库正忙"):
                self.repo.save_profile(ProfileForm("临时写入"))
        controller.rollback()
        self.assertEqual(self.repo.list_profiles(), [])

    def test_profile_switch_deactivate_and_default_card(self):
        first = self.repo.save_profile(ProfileForm("测试甲", "00012", bank_name="甲银行",
                                                     new_card_number="0001 2345-6789"))
        second = self.repo.save_profile(ProfileForm("测试乙"))
        self.repo.set_current_profile(second)
        self.repo.set_current_profile(first)
        self.assertEqual(self.repo.current_profile_id(), first)
        profile = self.repo.list_profiles()[0]
        self.assertEqual(profile.masked_card_number, "•••• 6789")
        self.assertEqual(profile.employee_student_id, "00012")
        self.repo.save_profile(ProfileForm("测试甲（修改）", "00012", bank_name="乙银行"), profile)
        updated = self.repo.list_profiles()[0]
        self.assertEqual(updated.name, "测试甲（修改）")
        self.assertEqual(updated.bank_name, "乙银行")
        self.assertEqual(updated.masked_card_number, "•••• 6789")
        with self.assertRaises(ValidationError):
            self.repo.save_profile(ProfileForm("旧窗口保存"), profile)
        self.repo.save_profile(ProfileForm(updated.name, updated.employee_student_id, remove_card=True), updated)
        self.assertEqual(self.repo.list_profiles()[0].masked_card_number, "")
        self.repo.set_profile_active(first, False)
        self.assertIsNone(self.repo.current_profile_id())
        with self.assertRaises(ValidationError):
            self.repo.set_current_profile(first)
        self.assertFalse(next(profile for profile in self.repo.list_profiles() if profile.id == first).active)
        self.repo.set_profile_active(first, True)
        self.repo.set_current_profile(first)
        self.assertEqual(self.repo.current_profile_id(), first)

    def test_profile_bank_validation_and_database_uniqueness(self):
        with self.assertRaises(ValidationError):
            self.repo.save_profile(ProfileForm("填写不完整", bank_name="甲银行"))
        self.assertEqual(self.repo.list_profiles(), [])
        person = self.repo.save_profile(ProfileForm("测试甲", "00008", bank_name="甲银行",
                                                    new_card_number="00009999"))
        with self.database.transaction() as connection:
            row = connection.execute("SELECT card_number, typeof(card_number) FROM bank_accounts").fetchone()
            self.assertEqual(tuple(row), ("00009999", "text"))
            row = connection.execute("SELECT employee_student_id, typeof(employee_student_id) FROM profiles").fetchone()
            self.assertEqual(tuple(row), ("00008", "text"))
        with self.assertRaises(StorageError), self.database.transaction(write=True) as connection:
            connection.execute(
                "INSERT INTO bank_accounts (profile_id, bank_name, card_number, is_default) VALUES (?, '乙', '3', 1)",
                (person,),
            )

    def test_save_reopen_update_draft_and_expense(self):
        person = self.repo.save_profile(ProfileForm("测试甲"))
        draft_id = self.repo.save_draft(DraftForm("采购", person, PaymentMethod.PERSONAL_ADVANCE,
                                                  "lab_materials"))
        reopened = Repository(Database(self.database.path))
        draft = reopened.get_draft(draft_id)
        self.assertEqual(draft.default_expense_label, "实验材料购置费")
        reopened.save_draft(DraftForm("采购调整", person, PaymentMethod.DIRECT_TO_VENDOR), draft)
        updated = self.repo.get_draft(draft_id)
        self.assertEqual(updated.title, "采购调整")
        self.assertIs(updated.payment_method, PaymentMethod.DIRECT_TO_VENDOR)
        self.assertIsNone(updated.default_expense_code)
        with self.assertRaises(ValidationError):
            self.repo.save_draft(DraftForm("旧窗口保存", person, PaymentMethod.PERSONAL_ADVANCE), draft)
        with self.assertRaises(ValidationError):
            self.repo.save_draft(DraftForm("未选付款", person, None))
        with self.assertRaises(ValidationError):
            self.repo.save_draft(DraftForm("无效分类", person, PaymentMethod.PERSONAL_ADVANCE, "missing"))
        with self.assertRaises(StorageError), self.database.transaction(write=True) as connection:
            connection.execute(
                "UPDATE reimbursement_batches SET payment_method = 'personal_advance,direct_to_vendor'"
            )
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM reimbursement_batch_snapshots").fetchone()[0], 0)
        self.assertEqual(self.repo.count_drafts(), 1)

    def test_stopped_profile_keeps_draft_reference_and_can_be_reassigned(self):
        person = self.repo.save_profile(ProfileForm("测试甲"))
        other = self.repo.save_profile(ProfileForm("测试乙"))
        batch = self.repo.save_draft(DraftForm("停用前保存", person, PaymentMethod.PERSONAL_ADVANCE))
        self.repo.set_profile_active(person, False)
        draft = self.repo.get_draft(batch)
        self.assertFalse(draft.profile_active)
        with self.assertRaises(ValidationError):
            self.repo.save_draft(DraftForm("停用后新建", person, PaymentMethod.PERSONAL_ADVANCE))
        self.repo.save_draft(DraftForm("停用后打开已有草稿", person, PaymentMethod.PERSONAL_ADVANCE), draft)
        self.repo.save_draft(DraftForm("改由其他报销人处理", other, PaymentMethod.PERSONAL_ADVANCE),
                             self.repo.get_draft(batch))
        self.assertEqual(self.repo.get_draft(batch).profile_id, other)

    def test_snapshot_is_independent_immutable_and_requires_formal_state(self):
        person = self.repo.save_profile(ProfileForm("测试原名", "00007"))
        batch = self.repo.save_draft(DraftForm("已生成示例", person, PaymentMethod.PERSONAL_ADVANCE))
        sql = """
            INSERT INTO reimbursement_batch_snapshots
                (batch_id, frozen_at, profile_json, payment_json, template_json) VALUES (?, ?, ?, '{}', '{}')
        """
        payload = json.dumps({"name": "测试原名", "employee_student_id": "00007"})
        data = (batch, "2026-11-29T00:00:00+00:00", payload)
        with self.assertRaises(StorageError), self.database.transaction(write=True) as connection:
            connection.execute(sql, data)
        with self.database.transaction(write=True) as connection:
            connection.execute("UPDATE reimbursement_batches SET status = 'generated' WHERE id = ?", (batch,))
            connection.execute(sql, data)
        self.repo.save_profile(ProfileForm("测试新名", "00009"), self.repo.list_profiles()[0])
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT name FROM profiles").fetchone()[0], "测试新名")
            row = connection.execute("SELECT profile_json FROM reimbursement_batch_snapshots").fetchone()
            self.assertEqual(json.loads(row[0]), {"name": "测试原名", "employee_student_id": "00007"})
        for statement, params in (
            ("DELETE FROM profiles", ()),
            ("DELETE FROM reimbursement_batch_snapshots", ()),
            ("UPDATE reimbursement_batch_snapshots SET profile_json = '{}'", ()),
            (sql.replace("INSERT INTO", "INSERT OR REPLACE INTO"), data),
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(StorageError), self.database.transaction(write=True) as connection:
                    connection.execute(statement, params)
        with self.assertRaises(ValidationError):
            self.repo.get_draft(batch)


if __name__ == "__main__":
    unittest.main()
