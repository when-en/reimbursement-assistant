"""Preflight, generate, verify and archive formal desktop reimbursement materials."""
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from hashlib import sha256 as sha256_hash
from itertools import count
import json
import os
from pathlib import Path
import re
from shutil import copyfile, rmtree
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

from config.expense_template import EXCLUDED_SELF_PURCHASE_EXPENSES, NO_SELF_PURCHASE_ITEMS, WORD_EXPENSE_AMOUNT_CELLS
from config.material_templates import BANK_OPTIONS, BUNDLED_TEMPLATES, VERIFY_TEMPLATES
from core.formal_invoice import (
    FormalInvoiceContext, MaterialRequest, PaymentDetails, PreflightIssue, WordTotals, applicable_material_kinds, word_issues,
)
from core.invoice_validation import excel_issues, name_key, tax_key
from core.models import ValidationError
from database.batch_history import BatchHistory, history_events, record_event, snapshot_for_batch
from database.invoice_assessments import candidate_from_row, rows_for_batch
from database.invoice_repository import InvoiceRepository, timestamp
from services.invoice_print_pdf import write_invoice_pdf
from services.material_writers import bank_option, write_excel, write_word
from services.vendor_payment import has_seller_payment_evidence, stored_seller_payment
from storage.invoice_files import InvoiceStorage


def sha256(path):
    digest = sha256_hash()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def confirmed_template_digest(kind, path):
    _, name = BUNDLED_TEMPLATES[kind]
    approved = {digest for digest, filename in (VERIFY_TEMPLATES[kind], BUNDLED_TEMPLATES[kind])
                if path.suffix.lower() == Path(filename).suffix}
    if not approved:
        raise ValidationError(f"请选择已核验的模板「{name}」。")
    try:
        value = sha256(path)
    except OSError:
        raise ValidationError(f"无法读取「{name}」，请选择本机可读的模板。") from None
    if value not in approved:
        raise ValidationError(f"「{name}」的文件版本与已核验映射不同，需重新核验模板。")
    return value


class TemplateSettings:
    def __init__(self, root):
        self.path = root / "material-templates.json"

    def _stored(self):
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                return {kind: Path(stored[kind]) for kind in VERIFY_TEMPLATES if isinstance(stored.get(kind), str)}
        except (OSError, ValueError):
            pass
        return {}

    def read(self):
        assets = Path(__file__).resolve().parents[1] / "assets" / "bundled_templates"
        bundled = {kind: assets / name for kind, (_, name) in BUNDLED_TEMPLATES.items()}
        paths = self._stored()
        for kind, path in bundled.items():
            if path.is_file() and (kind not in paths or not paths[kind].is_file()):
                paths[kind] = path
        return paths

    def save(self, templates):
        temporary = self.path.with_name(f".{uuid4().hex}.tmp")
        try:
            # Preserve the other format when changing one of the two templates.
            selected = {**self._stored(), **templates}
            for kind, path in selected.items():
                if kind in templates:
                    confirmed_template_digest(kind, path)
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump({kind: str(path) for kind, path in selected.items()}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except OSError:
            raise ValidationError("无法保存本机模板设置。") from None
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class MaterialPlan:
    context: FormalInvoiceContext
    profile: dict = field(repr=False)
    templates: dict
    sources: tuple = field(repr=False)
    bank: str | None
    bank_confirmed: bool
    pdf: bool
    vendor_evidence: str = field(default="", repr=False)
    output_directory: Path | None = None
    output_name: str = ""


@dataclass(frozen=True)
class MaterialInspection:
    plan: MaterialPlan | None
    issues: tuple[PreflightIssue, ...]


class FormalMaterials:
    def __init__(self, repository: InvoiceRepository):
        self.repository = repository
        self.history = BatchHistory(repository.database)
        root = repository.database.path.parent
        self.directory = root / "materials"
        self.templates = TemplateSettings(root)
        self.originals = InvoiceStorage(root / "invoices")
        self._seller_payment_cache = {}

    @staticmethod
    def profile_values(connection, batch_id):
        info = connection.execute("""
            SELECT p.id, p.name, p.employee_student_id, p.organization, p.department, p.phone,
                   p.revision, p.active, b.payment_method, a.bank_name, a.card_number
            FROM reimbursement_batches b JOIN profiles p ON p.id=b.profile_id
            LEFT JOIN bank_accounts a ON a.profile_id=p.id AND a.is_default=1
            WHERE b.id=?
        """, (batch_id,)).fetchone()
        if info is None:
            raise ValidationError("找不到该报销批次。")
        payment = PaymentDetails(info["name"], info["bank_name"] or "", info["card_number"] or "",
                                 info["employee_student_id"])
        profile = {key: info[key] for key in ("id", "name", "employee_student_id", "organization",
                                             "department", "phone", "revision", "active", "payment_method")}
        return profile, payment

    def _vendor_sources(self, connection, batch_id):
        sources = []
        for row in rows_for_batch(connection, batch_id):
            if row["import_state"] != "active" or row["id"] is None:
                continue
            raw = json.loads(row["evidence_json"]).get("raw_fields", {})
            if (row["storage_name"] or "").lower().endswith(".pdf") and not has_seller_payment_evidence(raw):
                key = (row["storage_name"], row["sha256"], row["page_start"], row["page_end"], row["identity_key"])
                if key not in self._seller_payment_cache:
                    from services.recognition import read_seller_payment

                    path = self.originals.path(key[0])
                    self.originals.verify(path, key[1], Event())
                    self._seller_payment_cache[key] = read_seller_payment(path, *key[2:])
                banks, accounts = self._seller_payment_cache[key]
            else:
                banks, accounts = stored_seller_payment(raw)
            sources.append((row, {name_key(value) for value in banks}, {"".join(value.split()) for value in accounts}))
        return sources

    @staticmethod
    def _vendor_hint(sources):
        sellers = {name_key(row["seller_name"]) for row, _, _ in sources}
        tax_ids = {tax_key(row["seller_tax_id"]) for row, _, _ in sources if row["seller_tax_id"]}
        if len(sellers) != 1 or "" in sellers or len(tax_ids) > 1:
            return PaymentDetails()
        banks = {value for _, found, _ in sources for value in found}
        accounts = {value for _, _, found in sources for value in found}
        return PaymentDetails(sources[0][0]["seller_name"],
                              next(iter(banks)) if len(banks) == 1 else "",
                              next(iter(accounts)) if len(accounts) == 1 else "")

    def vendor_hint(self, batch_id):
        with self.repository.database.transaction() as connection:
            return self._vendor_hint(self._vendor_sources(connection, batch_id))

    def inspect(self, batch_id, kinds, templates, *, bank=None, pdf=False, vendor_payment=None,
                vendor_evidence="", output_directory=None, output_name=""):
        problems = []
        kinds = frozenset(kinds) | ({"pdf"} if pdf else set())
        if not kinds or not kinds <= MATERIAL_FILES.keys():
            return MaterialInspection(None, (PreflightIssue("请选择要正式生成的材料。"),))
        try:
            output_directory = checked_directory(output_directory)
            if output_directory is not None:
                output_name = checked_output_name(output_name)
        except ValidationError as error:
            problems.append(PreflightIssue(str(error)))
        summary_kinds = kinds & {"word", "pdf"}
        summary_label = " / ".join(kind.upper() if kind == "pdf" else "Word" for kind in sorted(summary_kinds, reverse=True))
        with self.repository.database.transaction() as connection:
            profile, payment = self.profile_values(connection, batch_id)
            vendor = profile["payment_method"] == "direct_to_vendor"
            if vendor and summary_kinds:
                sources = self._vendor_sources(connection, batch_id)
                hint = self._vendor_hint(sources)
                entered = vendor_payment or PaymentDetails()
                payment = PaymentDetails(entered.name.strip() or hint.name, entered.bank.strip() or hint.bank,
                                         "".join(entered.account.split()) or hint.account)
                vendor_evidence = vendor_evidence.strip()
                sellers = {name_key(row["seller_name"]) for row, _, _ in sources if row["seller_name"]}
                tax_ids = {tax_key(row["seller_tax_id"]) for row, _, _ in sources if row["seller_tax_id"]}
                if len(sellers) > 1 or len(tax_ids) > 1:
                    problems.append(PreflightIssue("检测到多个销售方，请按一个收款商家一个批次分别核对。", material=summary_label))
                if payment.has_account and not vendor_evidence:
                    matches_invoice = (hint.has_account and name_key(payment.name) == name_key(hint.name)
                                       and name_key(payment.bank) == name_key(hint.bank) and payment.account == hint.account
                                       and any(banks and accounts for _, banks, accounts in sources))
                    if matches_invoice:
                        vendor_evidence = "从发票票面读取销方开户行和账号"
                    else:
                        problems.append(PreflightIssue("请填写人工补充收款信息的核对依据。", material=summary_label))
                if not payment.bank:
                    problems.append(PreflightIssue("票面未取得唯一的销方开户银行，请核对收款资料。", material=summary_label))
                if not re.fullmatch(r"[0-9]+", payment.account):
                    problems.append(PreflightIssue("票面未取得唯一的销方银行账号，请核对并填写数字账号。", material=summary_label))
                for row, banks, accounts in sources:
                    if not row["seller_name"] or name_key(row["seller_name"]) != name_key(payment.name):
                        problems.append(PreflightIssue("收款商家与该发票销售方不一致或票面销方缺失。",
                                                      row["import_id"], row["id"], row["expense_code"], summary_label))
                    if banks - {name_key(payment.bank)} or accounts - {payment.account}:
                        problems.append(PreflightIssue("销方银行信息有差异，请核对原票。",
                                                      row["import_id"], row["id"], row["expense_code"], summary_label))
                bank = None
            else:
                vendor_evidence = ""
                if vendor:
                    payment = PaymentDetails()
            if not profile["active"]:
                problems.append(PreflightIssue("请为当前批次选择仍在使用的报销人档案。"))
            auto = bank_option(payment.bank) if summary_kinds and not vendor else None
            if summary_kinds and not vendor:
                if auto and bank is not None and bank != auto:
                    problems.append(PreflightIssue("手动选择的银行与已匹配的档案开户行不一致。", material=summary_label))
                elif payment.has_account and not auto and bank not in BANK_OPTIONS:
                    problems.append(PreflightIssue("开户银行未匹配到模板选项，请核对档案并明确选择。", material=summary_label))
            if summary_kinds and any(
                character in value for value in (payment.name, payment.bank, payment.account, payment.employee_id)
                for character in "\r\n\t"
            ):
                problems.append(PreflightIssue("收款字段中有换行或制表符，请核对原始输入。", material=summary_label))
            request = MaterialRequest(kinds, payment, use_batch_totals=True)
            result = self.repository._preflight(connection, batch_id, request)
            problems.extend(result.issues)
            if problems or not result.context:
                return MaterialInspection(None, tuple(dict.fromkeys(problems)))

            kinds = result.context.request.kinds
            template_kinds = (kinds & {"excel", "word"}) | ({"word"} if "pdf" in kinds else set())
            checked = {}
            for kind in sorted(template_kinds):
                path = templates.get(kind)
                try:
                    if path is None:
                        raise ValidationError(f"请选择已核验的模板「{VERIFY_TEMPLATES[kind][1]}」。")
                    checked[kind] = (path.resolve(), confirmed_template_digest(kind, path))
                except (ValidationError, OSError) as error:
                    problems.append(PreflightIssue(str(error) if isinstance(error, ValidationError) else "无法定位模板。",
                                                   material="Excel" if kind == "excel" else summary_label))
            if problems:
                return MaterialInspection(None, tuple(problems))

            ids = set(result.context.record_ids)
            records = tuple((row["id"], row["input_name"], candidate_from_row(connection, row),
                             row["storage_name"], row["sha256"])
                            for row in rows_for_batch(connection, batch_id) if row["id"] in ids)
            return MaterialInspection(MaterialPlan(result.context, profile, checked, records,
                                                   (auto or bank) if summary_kinds else None,
                                                   bool(summary_kinds and bank and not auto), "pdf" in kinds,
                                                   vendor_evidence, output_directory, output_name if output_directory else ""), ())

    def verify_originals(self, plan):
        for stored, digest in {(name, digest) for _, _, _, name, digest in plan.sources}:
            self.originals.verify(self.originals.path(stored), digest, Event())

    def generate(self, plan):
        context = plan.context
        refreshed = self.inspect(context.batch_id, context.request.kinds, {
            kind: source for kind, (source, _) in plan.templates.items()
        }, bank=plan.bank, pdf=plan.pdf,
           vendor_payment=context.request.payment if plan.vendor_evidence else None,
           vendor_evidence=plan.vendor_evidence, output_directory=plan.output_directory, output_name=plan.output_name)
        if refreshed.plan != plan:
            if any("输出位置" in issue.message for issue in refreshed.issues):
                raise ValidationError("输出位置已不可用，请重新选择文件夹。")
            raise ValidationError("预检后数据或模板发生变化，请重新核验。")

        def commit(manifest, publish):
            def validate_and_publish(connection):
                current_profile, current_payment = self.profile_values(connection, context.batch_id)
                if (current_profile != plan.profile or
                        (plan.profile["payment_method"] != "direct_to_vendor" and current_payment != context.request.payment)):
                    raise ValidationError("报销人档案或默认银行卡已变更，请重新核验。")
                publish()

            self.repository.freeze_after_verified_generation(
                context, profile=plan.profile, payment={
                    **asdict(context.request.payment), "bank_option": plan.bank,
                    "bank_option_confirmed": plan.bank_confirmed,
                    "vendor_evidence": plan.vendor_evidence,
                }, template=manifest, verify_inputs=validate_and_publish,
            )

        return self._publish_package(plan, commit)

    def _publish_package(self, plan, commit):
        context = plan.context
        self.verify_originals(plan)
        if self.directory.is_symlink():
            raise ValidationError("材料目录不可为符号链接。")
        package = uuid4().hex
        published = self.directory / package
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with ExitStack() as rollback, ExitStack() as staging:
                folder = Path(staging.enter_context(TemporaryDirectory(prefix=".pending-", dir=self.directory)))
                copies = {}
                for kind, (source, digest) in plan.templates.items():
                    filename = "模板-" + Path(BUNDLED_TEMPLATES[kind][1]).with_suffix(source.suffix.lower()).name
                    copyfile(source, folder / filename)
                    if sha256(folder / filename) != digest:
                        raise ValidationError("复制时模板发生变化，请重新选择。")
                    copies[kind] = {"file": filename, "sha256": digest, "original_name": source.name}
                files = []
                lines = []
                if "excel" in copies:
                    path = folder / "自购明细.xlsx"
                    excel_ids = context.excel_record_ids
                    lines = write_excel(folder / copies["excel"]["file"], path, context,
                                        (entry[:3] for entry in plan.sources if entry[0] in excel_ids))
                    files.append(path)
                if "word" in copies:
                    word = folder / "报销汇总单.docx"
                    pdf = folder / "报销汇总单.pdf" if plan.pdf else None
                    write_word(folder / copies["word"]["file"], word, pdf, context, plan.bank,
                               vendor=plan.profile["payment_method"] == "direct_to_vendor")
                    if "word" in context.request.kinds:
                        files.append(word)
                    else:
                        word.unlink()
                    if pdf:
                        files.append(pdf)
                if "invoice_pdf" in context.request.kinds:
                    path = folder / MATERIAL_FILES["invoice_pdf"]
                    write_invoice_pdf(path, plan.sources, self.originals)
                    files.append(path)
                manifest = {"package": package, "generated_at": timestamp(), "templates": copies,
                            "files": [{"file": f.name, "sha256": sha256(f), "bytes": f.stat().st_size} for f in files],
                            "line_sources": lines, "validation": "preflight_and_saved_artifact_readback",
                            "invoice_sources": [{"invoice_id": entry[0], "sha256": entry[4]} for entry in plan.sources]}
                export_folder = None
                if plan.output_directory is not None:
                    try:
                        export_folder = Path(staging.enter_context(
                            TemporaryDirectory(prefix=".reimbursement-pending-", dir=plan.output_directory)
                        ))
                        for file, entry in zip(files, manifest["files"], strict=True):
                            target = export_folder / entry["file"]
                            copyfile(file, target)
                            if sha256(target) != entry["sha256"]:
                                raise ValidationError("输出文件回读校验失败，请重新选择输出位置或重试。")
                    except OSError:
                        raise ValidationError("无法写入所选输出位置，请检查文件夹权限和剩余空间。") from None
                self.verify_originals(plan)

                def publish():
                    os.rename(folder, published)
                    rollback.callback(rmtree, published, ignore_errors=True)
                    if export_folder is not None:
                        try:
                            output = publish_output(export_folder, plan.output_directory, plan.output_name, rollback)
                        except OSError:
                            raise ValidationError("无法发布到所选输出位置，请重新选择文件夹或重试。") from None
                        manifest["output_directory"] = str(output)

                commit(manifest, publish)
                rollback.pop_all()
            return PublishedMaterials(context.batch_id, "", manifest)
        except OSError:
            raise ValidationError("无法保存或回读本机材料，请检查文件访问权限和磁盘空间。") from None

    def supplement(self, batch_id, kinds, output_directory=None, output_name=""):
        kinds = frozenset(kinds)
        if not kinds or not kinds <= MATERIAL_FILES.keys():
            raise ValidationError("请选择要补生成的材料格式。")
        output_directory = checked_directory(output_directory)
        with self.repository.database.transaction() as connection:
            source = self._published_batch(connection, batch_id)
            if source.status == "voided" or kinds & source.kinds:
                raise ValidationError("只可为有效批次补生成尚未生成的格式，请刷新列表。")
            frozen = snapshot_for_batch(connection, batch_id)
            name = checked_output_name(output_name) if output_directory else ""
            plan = self._supplement_plan(connection, batch_id, source, frozen, kinds, output_directory, name)

        def commit(manifest, publish):
            with self.repository.database.transaction(write=True) as connection:
                current = self._published_batch(connection, batch_id)
                if current.status == "voided" or kinds & current.kinds:
                    raise ValidationError("批次已作废或所选格式已经生成，请刷新列表。")
                publish()
                record_event(connection, batch_id, "supplemented", payload=manifest)

        return self._publish_package(plan, commit)

    def _supplement_plan(self, connection, batch_id, source, frozen, kinds, output_directory, output_name):
        data = json.loads(frozen["invoice_context_json"] or "{}")
        profile = json.loads(frozen["profile_json"])
        payer = json.loads(frozen["payment_json"])
        if (not data.get("record_ids") or not {"invoice_total", "category_totals", "assignments"} <= data.keys()
                or "payment_method" not in profile):
            raise ValidationError("此归档没有可供补生成的完整冻结快照。")
        payment = PaymentDetails(*(payer.get(key, "") for key in ("name", "bank", "account", "employee_id")))
        total = Decimal(data["invoice_total"])
        category_totals = tuple((code, Decimal(amount)) for code, amount in data["category_totals"])
        assignments = tuple(tuple(item) for item in data["assignments"])
        kinds = applicable_material_kinds(kinds, (code for _, code in assignments))
        if not kinds:
            raise ValidationError(NO_SELF_PURCHASE_ITEMS)
        request = MaterialRequest(kinds, payment, WordTotals(total, category_totals))
        rows = [row for row in rows_for_batch(connection, batch_id)
                if row["import_state"] == "active" and row["id"] in data["record_ids"]]
        active_claims = self.repository._active_claims(connection, batch_id)
        if ({row["id"] for row in rows} != set(data["record_ids"])
                or active_claims != {(row["import_id"], row["identity_key"]) for row in rows}):
            raise ValidationError("冻结发票与当前占用无法对应。")
        records = tuple((row["id"], row["input_name"], candidate_from_row(connection, row),
                         row["storage_name"], row["sha256"]) for row in rows)
        merchant = profile["payment_method"] == "direct_to_vendor"
        selected_bank = payer.get("bank_option") or (None if merchant else bank_option(payment.bank))
        problems = []
        if kinds & {"word", "pdf"}:
            problems.extend(word_issues(request, total, WORD_EXPENSE_AMOUNT_CELLS.keys(), merchant))
            if not merchant and selected_bank not in BANK_OPTIONS:
                problems.append("冻结快照缺少已确认的银行选项。")
        if "excel" in kinds:
            codes = dict(assignments)
            problems.extend(message for record_id, _, candidate, _, _ in records
                            if codes.get(record_id) not in EXCLUDED_SELF_PURCHASE_EXPENSES
                            for _, message in excel_issues(candidate))
        if problems:
            raise ValidationError("冻结快照无法补生成所选格式。" + " ".join(dict.fromkeys(problems)))
        context = FormalInvoiceContext(batch_id, frozen["updated_at"], tuple(data["record_ids"]),
                                       self.repository._batch_settings(connection, batch_id, frozen=True), request,
                                       total, assignments, category_totals)
        templates = {}
        settings = self.templates.read()
        for kind in ({"excel"} if "excel" in kinds else set()) | ({"word"} if kinds & {"word", "pdf"} else set()):
            copies = [(package, package["templates"][kind]) for package in source.packages
                      if kind in package.get("templates", {})]
            if copies:
                package, template = copies[0]
                folder = self._package_folder(package)
                path = folder / template["file"]
                try:
                    allowed_names = {"模板-" + version[kind][1] for version in (VERIFY_TEMPLATES, BUNDLED_TEMPLATES)}
                    if (template["file"] not in allowed_names
                            or path.resolve().parent != self.directory.resolve() / folder.name
                            or sha256(path) != template["sha256"]):
                        raise ValidationError("归档中的模板校验失败。")
                except OSError:
                    raise ValidationError("归档中的模板缺失或不可读。") from None
                templates[kind] = (path, template["sha256"])
            else:
                path = settings.get(kind)
                if path is None:
                    raise ValidationError(f"请先在统一模板设置中选择「{VERIFY_TEMPLATES[kind][1]}」。")
                templates[kind] = (path.resolve(), confirmed_template_digest(kind, path))
        return MaterialPlan(context, profile, templates, records, selected_bank,
                            bool(payer.get("bank_option_confirmed")), "pdf" in kinds,
                            payer.get("vendor_evidence", ""), output_directory, output_name)

    def reexport(self, batch_id, directory, output_name=""):
        directory = checked_directory(directory)
        if directory is None:
            raise ValidationError("请选择重新导出的文件夹。")
        with self.repository.database.transaction() as connection:
            entry = self._published_batch(connection, batch_id)
        if entry.status == "voided":
            raise ValidationError("已作废材料仅可从软件归档查看。")
        files = self.verified_files(entry)
        name = checked_output_name(output_name)
        try:
            with ExitStack() as rollback, TemporaryDirectory(prefix=".reimbursement-pending-", dir=directory) as pending:
                temporary = Path(pending)
                for source, details in zip(files, entry.file_entries, strict=True):
                    target = temporary / source.name
                    copyfile(source, target)
                    if sha256(target) != details["sha256"]:
                        raise ValidationError("重新导出的材料校验失败。")
                with self.repository.database.transaction(write=True) as connection:
                    current = self._published_batch(connection, batch_id)
                    if current.status == "voided" or current.packages != entry.packages:
                        raise ValidationError("批次或材料已经变化，请刷新后重新导出。")
                    output = publish_output(temporary, directory, name, rollback)
                    record_event(connection, batch_id, "exported", payload={"output_directory": str(output)})
                rollback.pop_all()
        except OSError:
            raise ValidationError("无法重新导出，请检查输出位置和剩余空间。") from None
        return output

    def _published_batch(self, connection, batch_id):
        row = snapshot_for_batch(connection, batch_id)
        manifest = json.loads(row["template_json"])
        if not manifest.get("package") or not manifest.get("files"):
            raise ValidationError("该记录没有可打开的材料归档。")
        hidden, additions, output, replacement, reason = False, [], None, None, ""
        for event in history_events(connection, batch_id):
            kind = event["kind"]
            if kind in {"hidden", "shown"}:
                hidden = kind == "hidden"
            elif kind == "reopened":
                replacement, reason = event["related_batch_id"], event["reason"]
            elif kind in {"exported", "supplemented"}:
                payload = json.loads(event["payload_json"])
                if kind == "supplemented":
                    additions.append(payload)
                if payload.get("output_directory"):
                    output = payload["output_directory"]
        total = json.loads(row["invoice_context_json"] or "{}").get("invoice_total", "")
        return PublishedMaterials(batch_id, row["title"], manifest, row["status"], total, hidden,
                                  tuple(additions), output, replacement, reason)

    def published(self, *, include_hidden=False):
        with self.repository.database.transaction() as connection:
            rows = connection.execute("""
                SELECT b.id, s.template_json FROM reimbursement_batch_snapshots s
                JOIN reimbursement_batches b ON b.id=s.batch_id
                WHERE b.status IN ('generated','submitted','completed','voided') ORDER BY s.frozen_at DESC
            """).fetchall()
            entries = []
            for row in rows:
                manifest = json.loads(row["template_json"])
                if not isinstance(manifest, dict) or not manifest.get("package") or not manifest.get("files"):
                    continue
                entry = self._published_batch(connection, row["id"])
                if include_hidden or (not entry.hidden and entry.status != "voided"):
                    entries.append(entry)
            return entries

    def _package_folder(self, manifest):
        package = manifest.get("package", "")
        if not re.fullmatch(r"[a-f0-9]{32}", package):
            raise ValidationError("材料归档标识无效。")
        return self.directory / package

    def verified_files(self, materials):
        files = []
        for manifest in materials.packages:
            folder = self._package_folder(manifest)
            for entry in manifest["files"]:
                name = entry["file"]
                if name not in MATERIAL_FILES.values():
                    raise ValidationError("归档材料文件名无效。")
                path = folder / name
                try:
                    if path.resolve().parent != self.directory.resolve() / folder.name or sha256(path) != entry["sha256"]:
                        raise ValidationError("归档文件完整性检查失败。")
                except OSError:
                    raise ValidationError("归档材料缺失或不可读。") from None
                files.append(path)
        return files


MATERIAL_FILES = {"excel": "自购明细.xlsx", "word": "报销汇总单.docx", "pdf": "报销汇总单.pdf",
                  "invoice_pdf": "发票合并.pdf"}
INVALID_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_FOLDER = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³])(?: *\.|$)")
FOLDER_NAME_LIMIT = 80


def checked_output_name(value):
    name = value.strip()
    if name and (INVALID_FOLDER_CHARS.search(name) or RESERVED_FOLDER.match(name)
                 or name.endswith(".") or len(name) > FOLDER_NAME_LIMIT):
        raise ValidationError("输出文件夹名称需为 80 字以内的有效 Windows 文件夹名。请检查特殊字符及末尾句点。")
    return name


def move_to_available(source, directory, stem, suffix=""):
    for number in count(1):
        numbered = stem if number == 1 else f"{stem} ({number})"
        target = directory / (numbered + suffix)
        if not target.exists() and not target.is_symlink():
            try:
                os.rename(source, target)
                return target
            except FileExistsError:
                continue


def publish_output(staging, directory, name, rollback):
    if name:
        target = move_to_available(staging, directory, name)
        rollback.callback(rmtree, target, ignore_errors=True)
        return target
    for source in sorted(staging.iterdir()):
        target = move_to_available(source, directory, source.stem, source.suffix)
        rollback.callback(target.unlink, missing_ok=True)
    return directory


def checked_directory(value):
    if value is None:
        return None
    try:
        directory = Path(value).resolve(strict=True)
        if directory.is_dir():
            return directory
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValidationError("输出位置不可用，请选择可访问的文件夹。")


@dataclass(frozen=True)
class PublishedMaterials:
    batch_id: int
    title: str
    manifest: dict
    status: str = "generated"
    total: str = ""
    hidden: bool = False
    additions: tuple = ()
    last_output: str | None = None
    replacement: int | None = None
    void_reason: str = ""

    @property
    def packages(self):
        return (self.manifest, *self.additions)

    @property
    def file_entries(self):
        return tuple(item for package in self.packages for item in package["files"])

    @property
    def kinds(self):
        names = {entry["file"] for entry in self.file_entries}
        return frozenset(kind for kind, name in MATERIAL_FILES.items() if name in names)

    @property
    def output_directory(self) -> Path | None:
        value = self.last_output or self.manifest.get("output_directory")
        return Path(value) if value else None
