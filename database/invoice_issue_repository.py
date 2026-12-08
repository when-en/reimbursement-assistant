"""Inspect identity evidence and record draft exception decisions."""
import json
from threading import Event

from core.invoices import Attempt, compact
from core.models import ValidationError
from database.invoice_assessments import rows_for_batch
from database.invoice_review_repository import InvoiceReviewRepository
from database.invoice_repository import timestamp
from storage.invoice_files import InvoiceStorage


COMPARE_FIELDS = {
    "invoice_number": "发票号码", "invoice_code": "发票代码", "seller_name": "销售方",
    "seller_tax_id": "销售方税号", "issued_date": "开票日期", "printed_excl": "票面未税金额",
    "printed_tax": "票面税额", "total_amount": "价税合计", "input_name": "原始文件",
    "original_name": "首次保存文件名", "profile_name": "报销人", "batch_title": "所属批次",
    "occupancy": "当前占用", "batch_status_label": "批次状态",
}
IDENTITY_FIELDS = ("invoice_number", "invoice_code", "seller_name", "seller_tax_id", "issued_date",
                   "total_amount", "identity_key", "import_id", "batch_title")


def state_for(row):
    if row["attempt_status"] == "hash_duplicate":
        return "confirmed"
    if row["duplicate_state"]:
        return row["duplicate_state"]
    if row["import_state"] == "active" and row["attempt_status"] != "pending":
        return "unknown"
    return None


def missing_identity(row):
    missing = []
    if not row["identity_key"]:
        missing.append("可靠的发票号码，或适用票种的代码及号码")
    if not row["seller_name"] and not row["seller_tax_id"]:
        missing.append("销售方名称或税号")
    if not row["issued_date"]:
        missing.append("开票日期")
    if row["total_amount"] is None:
        missing.append("价税合计")
    return tuple(missing)


class InvoiceIssueRepository(InvoiceReviewRepository):
    @staticmethod
    def _evidence(connection, *, record_id=None, import_id=None):
        row = connection.execute("""
            SELECT r.*, i.id AS import_id, i.batch_id, i.state AS import_state,
                   i.input_name, f.original_name, f.storage_name, f.sha256,
                   b.title AS batch_title, b.status AS batch_status, p.name AS profile_name,
                   EXISTS (SELECT 1 FROM invoice_claims c
                           WHERE c.import_id=i.id AND c.identity_key=r.identity_key AND c.released_at IS NULL) AS held
            FROM invoice_imports i
            JOIN reimbursement_batches b ON b.id=i.batch_id
            JOIN profiles p ON p.id=b.profile_id
            LEFT JOIN invoice_files f ON f.id=i.file_id
            LEFT JOIN invoice_attempts a ON a.id=i.current_attempt_id
            LEFT JOIN invoice_records r ON (r.attempt_id=a.id AND ? IS NULL
                       AND NOT EXISTS (SELECT 1 FROM invoice_review_edits e WHERE e.previous_record_id=r.id))
                       OR (r.id=? AND r.attempt_id IN (SELECT id FROM invoice_attempts WHERE import_id=i.id))
            WHERE (r.id=? OR i.id=?)
            ORDER BY r.page_start, r.id
            LIMIT 1
        """, (record_id, record_id, record_id, import_id)).fetchone()
        if not row:
            return None
        data = dict(row)
        evidence = json.loads(data["evidence_json"] or "{}")
        data.update(printed_excl=evidence.get("printed_excl"), printed_tax=evidence.get("printed_tax"),
                    occupancy="身份占用中" if data["held"] else
                    "原件占用中" if data["import_state"] == "active" else "未持有占用",
                    batch_status_label={"draft": "草稿", "generated": "已生成", "submitted": "已提交",
                                        "completed": "已完成", "cancelled": "已取消", "voided": "已作废"
                                        }.get(data["batch_status"], data["batch_status"]))
        return data

    @staticmethod
    def _issue_row(connection, batch_id, key):
        row = next((row for row in rows_for_batch(connection, batch_id)
                    if InvoiceReviewRepository.key_for(row) == key), None)
        if row is None:
            raise ValidationError("记录已更新或移除，请刷新发票列表。")
        return row

    def _case(self, connection, row):
        current = self._evidence(connection, record_id=row["id"], import_id=None if row["id"] else row["import_id"])
        if row["attempt_status"] == "hash_duplicate":
            linked = connection.execute("""
                SELECT src.id FROM invoice_imports i JOIN invoice_imports src ON src.file_id=i.file_id
                WHERE i.id=? AND src.id!=i.id AND src.state IN ('active','released')
                ORDER BY src.state='active' DESC, src.id LIMIT 1
            """, (row["import_id"],)).fetchone()
            other = self._evidence(connection, import_id=linked[0]) if linked else None
            if current:
                for field in ("invoice_number", "invoice_code", "seller_name", "seller_tax_id", "issued_date",
                              "printed_excl", "printed_tax", "total_amount"):
                    current[field] = None
            explanation = "SHA-256 一致，原件内容完全相同。"
        else:
            other = self._evidence(connection, record_id=row["identity_match"]) if row["identity_match"] else None
            explanation = row["detail"] or row["attempt_detail"]
            if other:
                if current["identity_key"] and current["identity_key"] == other["identity_key"]:
                    explanation += " 匹配依据：可靠票据标识相同。"
                elif compact(current["invoice_number"]) and compact(current["invoice_number"]) == compact(other["invoice_number"]):
                    explanation += " 匹配依据：发票号码相同。"
                elif current["issued_date"] and current["total_amount"] and current["issued_date"] == other["issued_date"] and current["total_amount"] == other["total_amount"]:
                    explanation += " 匹配依据：销售方、日期和价税合计接近。"
        if other and other["id"] and not other["held"]:
            owner = connection.execute("""
                SELECT i.id FROM invoice_claims c JOIN invoice_imports i ON i.id=c.import_id
                WHERE c.identity_key=? AND c.released_at IS NULL
            """, (other["identity_key"],)).fetchone()
            if owner and owner[0] != other["import_id"]:
                now = self._evidence(connection, import_id=owner[0])
                other["occupancy"] = f"身份现由「{now['batch_title']}」占用"
        return current, other, explanation.strip()

    def identity_case(self, batch_id, key):
        with self.database.transaction() as connection:
            row = self._issue_row(connection, batch_id, key)
            current, other, explanation = self._case(connection, row)
            if other:
                latest = self._latest_counterpart(connection, other)
                other["distinct_eligible"] = self._independent(current, latest)
            return current, other, explanation

    def identity_history(self, batch_id, key):
        with self.database.transaction() as connection:
            row = self._issue_row(connection, batch_id, key)
            return [dict(entry) for entry in connection.execute("""
                WITH RECURSIVE lineage(id) AS (
                    SELECT ?
                    UNION ALL
                    SELECT e.previous_record_id FROM invoice_review_edits e JOIN lineage l ON l.id=e.record_id
                    WHERE e.previous_record_id IS NOT NULL
                )
                SELECT d.* FROM invoice_identity_decisions d JOIN lineage l ON l.id=d.invoice_id
                ORDER BY d.id DESC
            """, (row["id"],))]

    def resolve_identity(self, batch_id, key, action, reason, matched_id=None):
        if action not in {"duplicate", "distinct", "defer", "recheck"} or not reason.strip():
            raise ValidationError("请填写处理理由。")
        with self.database.transaction(write=True) as connection:
            self._require_draft(connection, batch_id)
            row = self._issue_row(connection, batch_id, key)
            if not self._editable(row) or row["id"] is None or state_for(row) == "confirmed":
                raise ValidationError("当前记录无法修改身份处置。")
            current, other, _ = self._case(connection, row)
            if (other["id"] if other else None) != matched_id:
                raise ValidationError("匹配原件已变更，请重新进行对照。")
            state = state_for(row)
            if action == "duplicate":
                if state != "suspected" or other is None:
                    raise ValidationError("请先取得可对照的疑似匹配原件。")
                state = "confirmed"
            if action == "distinct":
                if other is None:
                    raise ValidationError("请先核实双方的独立票据标识。")
                # Check the latest counterpart instead of trusting its historical displayed identity.
                latest = self._latest_counterpart(connection, other)
                candidate = self._candidate(connection, row)
                if not self._independent(current, latest):
                    raise ValidationError("双方须有完整且不同的可靠身份，请先核对原票并修正信息。")
                attempt = Attempt(key.attempt_id, key.import_id, row["input_name"], row["attempt_status"], row["storage_name"])
                duplicate, _, _ = self._match(connection, attempt, candidate, set(), replacing=key.record_id)
                if duplicate != "normal":
                    raise ValidationError("数据库重新查重仍有占用或身份冲突，请人工核对。")
                claim = connection.execute(
                    "SELECT invoice_id FROM invoice_claims WHERE identity_key=? AND released_at IS NULL",
                    (candidate.identity_key,)).fetchone()
                if claim and claim[0] != key.record_id:
                    raise ValidationError("该身份已被其他发票记录占用。")
                state = "normal"
                connection.execute("""
                    INSERT INTO invoice_claims (identity_key, import_id, invoice_id, claimed_at)
                    SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                        SELECT 1 FROM invoice_claims WHERE identity_key=? AND released_at IS NULL)
                """, (candidate.identity_key, key.import_id, key.record_id, timestamp(), candidate.identity_key))
            if action in {"duplicate", "distinct"}:
                storage = InvoiceStorage(self.database.path.parent / "invoices")
                for item in (current, other):
                    storage.verify(storage.path(item["storage_name"]), item["sha256"], Event())
            before = {"current": {field: current[field] for field in IDENTITY_FIELDS},
                      "match": {field: other[field] for field in IDENTITY_FIELDS} if other else None,
                      "state": state_for(row)}
            after = {**before, "state": state}
            if action == "distinct":
                after["match"] = {field: latest[field] for field in IDENTITY_FIELDS}
            connection.execute("""
                INSERT INTO invoice_identity_decisions
                    (invoice_id, matched_invoice_id, action, reason, before_json, after_json, occurred_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (key.record_id, matched_id, action, reason.strip(), json.dumps(before, ensure_ascii=False),
                  json.dumps(after, ensure_ascii=False), timestamp()))

    @staticmethod
    def _independent(current, latest):
        return bool(latest and latest["duplicate_state"] != "confirmed" and latest["identity_key"]
                    and current["identity_key"] and current["identity_key"] != latest["identity_key"]
                    and not missing_identity(current) and not missing_identity(latest))

    @staticmethod
    def _latest_counterpart(connection, source):
        successors = {row[0] for row in connection.execute("""
            WITH RECURSIVE lineage(id) AS (
                SELECT ? UNION ALL
                SELECT e.record_id FROM invoice_review_edits e JOIN lineage l ON l.id=e.previous_record_id
            ) SELECT id FROM lineage
        """, (source["id"],))}
        return next((row for row in rows_for_batch(connection, source["batch_id"])
                     if row["import_id"] == source["import_id"] and row["id"] in successors), None)
