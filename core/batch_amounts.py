"""Read-only invoice reconciliation and batch totals using exact decimals."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext

from core.invoice_validation import check_amount


def exact_sum(values):
    with localcontext() as context:
        context.prec = 80
        return sum(values, Decimal(0))


def sum_complete(values):
    values = tuple(values)
    return exact_sum(values) if values and all(value is not None and value.is_finite() for value in values) else None


def money_label(value):
    return "—" if value is None or not value.is_finite() else f"{value:.2f}"


@dataclass(frozen=True)
class InvoiceAmounts:
    state: str
    printed: tuple[Decimal | None, ...]
    lines: tuple[Decimal | None, ...]
    differences: tuple[Decimal | None, ...]
    line_issues: tuple[str, ...]
    reasons: tuple[str, ...]


def invoice_amounts(candidate):
    check = check_amount(candidate)
    base = sum_complete(line.amount_excl for line in candidate.items)
    tax = sum_complete(line.tax_amount for line in candidate.items)
    totals = base, tax, sum_complete((base, tax))
    printed = candidate.printed_excl, candidate.printed_tax, candidate.total_amount
    deltas = tuple(exact_sum((left, right.copy_negate()))
                   if left is not None and right is not None and left.is_finite() and right.is_finite() else None
                   for left, right in zip(printed, totals))
    line_issues = [
        f"第 {index} 行缺少{label}"
        for index, line in enumerate(candidate.items, 1)
        for label, absent in (("未税金额", line.amount_excl is None), ("税额", line.tax_amount is None))
        if absent
    ]
    if any((line.amount_excl is not None and line.amount_excl.is_finite() and line.amount_excl < 0)
           or (line.tax_amount is not None and line.tax_amount.is_finite() and line.tax_amount < 0)
           for line in candidate.items):
        line_issues.append("原票含负数行。能唯一匹配同商品的抵减行在 Excel 中按净额填报。")
    if candidate.layout_uncertain:
        line_issues.append("商品行覆盖范围待核验。")
    if candidate.printed_excl is None or candidate.printed_tax is None:
        line_issues.append("票面缺少可独立比较的未税金额或税额。")
    return InvoiceAmounts(check.state, printed, totals, deltas, tuple(line_issues), check.reasons)


@dataclass(frozen=True)
class AmountBucket:
    count: int
    known: int
    amount: Decimal

    @property
    def missing(self):
        return self.count - self.known

    @property
    def display_amount(self):
        return money_label(None if self.count and not self.known else self.amount)


@dataclass(frozen=True)
class BatchAmounts:
    status: str
    groups: dict[str, AmountBucket]
    categories: tuple[tuple[str, str, AmountBucket], ...]
    classified: AmountBucket
    valid: AmountBucket
    ignored_inputs: int

    @property
    def count(self):
        return sum(bucket.count for bucket in self.groups.values())

    @property
    def missing(self):
        return sum(bucket.missing for bucket in self.groups.values())

    @property
    def balanced(self):
        return not self.valid.missing and self.valid.amount == exact_sum(
            (self.classified.amount, self.groups["unclassified"].amount))


def bucket(amounts):
    values = [value for value in amounts if value is not None and value.is_finite()]
    return AmountBucket(len(amounts), len(values), exact_sum(values))


def batch_amounts(status, rows):
    groups = {name: [] for name in ("classified", "unclassified", "pending", "prohibited", "released")}
    by_category = defaultdict(list)
    labels = {}
    ignored = 0
    for row in rows:
        if row["attempt_status"] == "rejected" and row["id"] is None:
            ignored += 1
            continue
        value = Decimal(row["total_amount"]) if row["total_amount"] is not None else None
        if row["import_state"] == "released" or status == "cancelled":
            group = "released"
        elif row["business_state"] == "prohibited":
            group = "prohibited"
        elif row["business_state"] != "usable":
            group = "pending"
        elif row["expense_code"] is None:
            group = "unclassified"
        else:
            group = "classified"
            code = row["expense_code"]
            labels[code] = row["expense_label"]
            by_category[code].append(value)
        groups[group].append(value)
    counts = {name: bucket(amounts) for name, amounts in groups.items()}
    categories = tuple((code, labels[code], bucket(by_category[code])) for code in sorted(by_category))
    return BatchAmounts(status, counts, categories, counts["classified"],
                        bucket(groups["classified"] + groups["unclassified"]), ignored)
