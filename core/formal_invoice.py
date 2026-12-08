"""Data required by the future formal writer's preflight and commit."""
from dataclasses import dataclass, field
from decimal import Decimal

from config.expense_template import EXCLUDED_SELF_PURCHASE_EXPENSES
from core.invoice_validation import ExcelFields, InvoiceSettings, currency_precision


def applicable_material_kinds(kinds: frozenset[str], expense_codes) -> frozenset[str]:
    codes = set(expense_codes)
    return kinds - {"excel"} if codes and codes <= EXCLUDED_SELF_PURCHASE_EXPENSES else kinds


@dataclass(frozen=True)
class PaymentDetails:
    name: str = ""
    bank: str = ""
    account: str = field(default="", repr=False)
    employee_id: str = ""

    @property
    def has_account(self) -> bool:
        return all(part.strip() for part in (self.name, self.bank, self.account))


@dataclass(frozen=True)
class WordTotals:
    batch_total: Decimal
    category_totals: tuple[tuple[str, Decimal], ...]


@dataclass(frozen=True)
class MaterialRequest:
    kinds: frozenset[str]
    payment: PaymentDetails = field(default_factory=PaymentDetails, repr=False)
    word_totals: WordTotals | None = None
    excel_fields: tuple[tuple[int, tuple[ExcelFields, ...]], ...] = ()
    use_batch_totals: bool = False


@dataclass(frozen=True)
class FormalInvoiceContext:
    batch_id: int
    updated_at: str
    record_ids: tuple[int, ...]
    settings: InvoiceSettings
    request: MaterialRequest
    invoice_total: Decimal
    assignments: tuple[tuple[int, str], ...]
    category_totals: tuple[tuple[str, Decimal], ...]

    @property
    def excel_record_ids(self) -> frozenset[int]:
        return frozenset(record_id for record_id, code in self.assignments
                         if code not in EXCLUDED_SELF_PURCHASE_EXPENSES)


@dataclass(frozen=True)
class PreflightIssue:
    message: str
    import_id: int | None = None
    record_id: int | None = None
    category_code: str | None = None
    material: str = ""


@dataclass(frozen=True)
class FormalPreflight:
    context: FormalInvoiceContext | None
    issues: tuple[PreflightIssue, ...]

    @property
    def allowed(self) -> bool:
        return self.context is not None and not self.issues


def word_issues(request: MaterialRequest, total: Decimal, category_codes: set[str],
                merchant: bool, *, check_totals: bool = True) -> tuple[str, ...]:
    problems = []
    if not request.payment.has_account or not (merchant or request.payment.employee_id.strip()):
        problems.append("Word 汇总单所需的收款信息不完整。")
    if not check_totals:
        return tuple(problems)
    sums = request.word_totals
    if sums is None or not sums.category_totals:
        problems.append("请提供 Word 批次总额及费用项目金额。")
    else:
        codes = [code for code, _ in sums.category_totals]
        values = [value for _, value in sums.category_totals]
        if len(set(codes)) != len(codes) or not set(codes) <= category_codes:
            problems.append("Word 费用项目映射无效。")
        if (not all(currency_precision(value) for value in [sums.batch_total, *values])
                or sum(values, Decimal(0)) != total or sums.batch_total != total):
            problems.append("Word 批次总额、分类金额与发票价税合计不一致。")
    return tuple(problems)
