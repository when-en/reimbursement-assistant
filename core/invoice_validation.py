"""Field, amount, purchaser and material rules independent of extraction."""
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
import re

from config.invoice_fields import DEFAULT_PACKAGE_UNIT, DEFAULT_PRODUCT_CATEGORY, DEFAULT_QUANTITY, MAX_QUANTITY
from core.invoices import Candidate, InvoiceLine, NO_TAX_LABELS, compact


EXCEL_CATEGORIES = ("化学试剂", "生物试剂", "实验材料", "办公耗材")
EXCEL_UNITS = frozenset("箱 片 对 个 支 包 张 盒 袋 瓶 桶 台 套 卷 块 bp BL EA EG na 吨 双 只 KG g 批 件 万张 毫克 毫升".split())
UNIT_ALIASES = {
    "千克": "KG", "公斤": "KG", "kg": "KG", "克": "g",
    "mg": "毫克", "ml": "毫升", "mL": "毫升", "ML": "毫升", "ea": "EA",
}
MAX_MONEY = Decimal("99999999.99")
CENT = Decimal("0.01")
PRIORITY = {"usable": 0, "needs_data": 1, "needs_review": 2, "prohibited": 3}


def name_key(value: str) -> str:
    spaced = " ".join(value.split())
    return re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", spaced)


def tax_key(value: str) -> str:
    return "".join(value.split())


@dataclass(frozen=True)
class BuyerStandard:
    name: str = ""
    tax_id: str = ""
    version_id: int | None = None

    @property
    def configured(self) -> bool:
        return bool(name_key(self.name))


@dataclass(frozen=True)
class InvoiceSettings:
    buyer: BuyerStandard
    excel_category: str = ""


@dataclass(frozen=True)
class BuyerCheck:
    state: str
    reasons: tuple[str, ...] = ()


def check_buyer(standard: BuyerStandard, name: str, tax_id: str) -> BuyerCheck:
    if not standard.configured:
        return BuyerCheck("unconfigured", ("请在系统设置填写标准购方名称。",))
    actual_name = name_key(name)
    pairs = ((actual_name, name_key(standard.name), "名称"),
             (tax_key(tax_id), tax_key(standard.tax_id), "税号"))
    mismatches = tuple(f"购方{label}与标准值不一致，须核对原票并重新校验。"
                       for actual, expected, label in pairs if actual and expected and actual != expected)
    missing = () if actual_name else ("未取得可核验的购方名称。",)
    if mismatches:
        return BuyerCheck("mismatch", mismatches + missing)
    if missing:
        return BuyerCheck("missing", missing)
    return BuyerCheck("matched")


@dataclass(frozen=True)
class AmountCheck:
    state: str
    reasons: tuple[str, ...] = ()


def currency_precision(value: Decimal) -> bool:
    return value.is_finite() and abs(value) < Decimal("1e22") and value == value.quantize(CENT)


def check_amount(candidate: Candidate) -> AmountCheck:
    if candidate.total_amount is None or not candidate.items:
        return AmountCheck("incomplete", ("票面价税合计或明细未能完整提取，暂无法对账。",))
    missing = [index for index, row in enumerate(candidate.items, 1)
               if row.amount_excl is None or row.tax_amount is None]
    if missing:
        return AmountCheck("incomplete", tuple(f"第 {index} 行缺少未税金额或税额。" for index in missing))
    amounts = [candidate.total_amount, candidate.printed_excl, candidate.printed_tax]
    for row in candidate.items:
        amounts.extend((row.amount_excl, row.tax_amount))
    if any(value is not None and (not value.is_finite() or not currency_precision(value)) for value in amounts):
        return AmountCheck("conflict", ("金额精度或格式异常，需核对票面。",))
    if any(compact(row.tax_rate) in NO_TAX_LABELS and row.tax_amount != 0 for row in candidate.items):
        return AmountCheck("conflict", ("票面免税或不征税标记与明细税额不一致。",))
    base = sum((row.amount_excl for row in candidate.items), Decimal(0))
    tax = sum((row.tax_amount for row in candidate.items), Decimal(0))
    reasons = []
    if base + tax != candidate.total_amount:
        reasons.append("明细未税金额与税额之和不等于票面价税合计。")
    if candidate.printed_excl is not None and candidate.printed_excl != base:
        reasons.append("票面未税合计与明细未税金额不一致。")
    if candidate.printed_tax is not None and candidate.printed_tax != tax:
        reasons.append("票面税额合计与明细税额不一致。")
    if reasons:
        return AmountCheck("conflict", tuple(reasons))
    if candidate.printed_excl is not None and candidate.printed_tax is not None:
        return AmountCheck("verified_split")
    return AmountCheck("verified_total")


@dataclass(frozen=True)
class ExcelFields:
    category: str = ""
    cas_number: str = ""
    capacity: Decimal | None = None
    capacity_unit: str = ""


@dataclass(frozen=True)
class ExcelGoods:
    category: str
    quantity: Decimal
    unit: str
    sources: dict[str, str]


def recognized_package_unit(value: str) -> str:
    value = value.strip()
    if value.casefold() in {"", "-", "--", "—", "–", "/", "／", "未知", "未识别", "n/a"}:
        return ""
    if re.fullmatch(r"[0-9.,+\-\s]+", value):
        return ""
    return value


def excel_number(value: Decimal | None) -> bool:
    if value is None or value == 0:
        return True
    if not value.is_finite():
        return False
    digits = value.as_tuple().digits
    trailing_zeros = next(index for index, digit in enumerate(reversed(digits)) if digit)
    return len(digits) - trailing_zeros <= 15 and -307 <= value.adjusted() <= 307


def resolve_excel_goods(line: InvoiceLine, override: ExcelFields | None = None) -> ExcelGoods:
    category = (override.category if override else "") or line.product_category
    category_valid = category in EXCEL_CATEGORIES
    quantity = line.quantity
    quantity_valid = quantity is not None and excel_number(quantity) and Decimal(0) <= quantity <= MAX_QUANTITY
    unit = recognized_package_unit(line.unit)
    mapped_unit = unit if unit in EXCEL_UNITS else UNIT_ALIASES.get(unit)
    return ExcelGoods(
        category if category_valid else DEFAULT_PRODUCT_CATEGORY,
        quantity if quantity_valid else DEFAULT_QUANTITY,
        mapped_unit if mapped_unit else DEFAULT_PACKAGE_UNIT,
        {
            "product_category": "manual" if category_valid else "system_default",
            "quantity": line.raw_fields.get("quantity_source", "recorded") if quantity_valid else "system_default",
            "unit": line.raw_fields.get("unit_source", "recorded") if mapped_unit else "system_default",
        },
    )


@dataclass(frozen=True)
class ExcelRow:
    line_number: int
    line: InvoiceLine
    adjustments: tuple[int, ...] = ()


def restored_discount_name(line: InvoiceLine) -> str:
    # Older extraction could move the final wrapped name fragment into the
    # specification. A saved review may clear that field but keep the short name.
    fragment = line.raw_fields.get("specification", "")
    original_name = name_key(line.raw_name.lstrip("*").strip())
    if not line.specification and fragment and original_name and name_key(line.product_name) == original_name:
        return name_key(f"{line.product_name} {fragment}")
    return ""


def prepare_excel_rows(candidate: Candidate, fields: tuple[ExcelFields, ...] = ()):
    rows = [ExcelRow(index, row) for index, row in enumerate(candidate.items, 1)]
    negatives = [
        row for row in rows
        if any(value is not None and value.is_finite() and value < 0
               for value in (row.line.amount_excl, row.line.tax_amount))
    ]
    if negatives and check_amount(candidate).state in {"verified_split", "verified_total"}:
        goods_by_name = defaultdict(list)
        for row in rows:
            line = row.line
            if line.amount_excl > 0 and line.tax_amount >= 0 and name_key(line.product_name):
                goods_by_name[name_key(line.product_name)].append(row)

        adjustments = defaultdict(list)
        for row in negatives:
            line = row.line
            if (line.amount_excl > 0 or line.tax_amount > 0
                    or line.quantity not in (None, 0) or line.unit_price not in (None, 0)):
                continue
            exact_name = name_key(line.product_name)
            restored_name = restored_discount_name(line)
            matching_names = list(goods_by_name[exact_name])
            if restored_name and restored_name != exact_name:
                matching_names.extend(good for good in goods_by_name[restored_name]
                                      if good.line.source_page == line.source_page)
            options = [
                good for good in matching_names
                if (not compact(line.specification) or compact(line.specification) == compact(good.line.specification))
                and (not compact(line.unit) or compact(line.unit) == compact(good.line.unit))
                and (not compact(line.tax_rate) or compact(line.tax_rate) == compact(good.line.tax_rate))
            ]
            if len(options) != 1:
                continue
            target, = options
            source_fields = fields[row.line_number - 1] if row.line_number <= len(fields) else None
            target_fields = fields[target.line_number - 1] if target.line_number <= len(fields) else None
            source_category = (source_fields.category if source_fields else "") or line.product_category
            if source_category and source_category != resolve_excel_goods(target.line, target_fields).category:
                continue
            adjustments[target.line_number].append(row)

        merged = {}
        absorbed = set()
        for target, sources in adjustments.items():
            line = candidate.items[target - 1]
            amount = line.amount_excl + sum(row.line.amount_excl for row in sources)
            tax = line.tax_amount + sum(row.line.tax_amount for row in sources)
            if amount >= 0 and tax >= 0:
                numbers = tuple(row.line_number for row in sources)
                merged[target] = ExcelRow(target, replace(line, amount_excl=amount, tax_amount=tax), numbers)
                absorbed.update(numbers)
        rows = [merged.get(row.line_number, row) for row in rows if row.line_number not in absorbed]

    issues = []
    for row in rows:
        index, line = row.line_number, row.line
        if not line.product_name.strip():
            issues.append(("needs_data", f"第 {index} 行缺少商品名称。"))
        for value, label in ((line.amount_excl, "未税金额"), (line.tax_amount, "税额")):
            if value is not None and value.is_finite():
                if value < 0:
                    issues.append(("needs_review", f"第 {index} 行{label}为负数，无法安全并入同商品行。"))
                elif value > MAX_MONEY:
                    issues.append(("needs_review", f"第 {index} 行{label}超出 Excel 模板上限。"))
    return rows, issues


def excel_issues(candidate: Candidate, fields: tuple[ExcelFields, ...] = ()) -> list[tuple[str, str]]:
    return prepare_excel_rows(candidate, fields)[1]


@dataclass(frozen=True)
class Assessment:
    buyer_state: str
    amount_state: str
    business_state: str
    reasons: tuple[str, ...]


def assess_invoice(candidate: Candidate, settings: InvoiceSettings, duplicate: str, *,
                   excel: bool = True, excel_fields: tuple[ExcelFields, ...] = (),
                   legacy: bool = False) -> Assessment:
    buyer = check_buyer(settings.buyer, candidate.buyer_name, candidate.buyer_tax_id)
    amount = check_amount(candidate)
    issues = []
    if duplicate == "confirmed":
        issues.append(("prohibited", "确认重复的票据禁止使用。"))
    elif duplicate in {"suspected", "unknown"} or candidate.identity_key is None:
        issues.append(("needs_review", "票据身份不完整或存在重复风险。"))
    if buyer.state != "matched":
        state = "prohibited" if buyer.state == "mismatch" else "needs_review"
        issues.extend((state, reason) for reason in buyer.reasons)
    if amount.state in {"incomplete", "conflict"}:
        issues.extend(("needs_review" if amount.state == "conflict" else "needs_data", reason)
                      for reason in amount.reasons)
    if candidate.status in {"review", "failed", "ocr"} or candidate.layout_uncertain or legacy:
        issues.append(("needs_review", "明细、原件或旧版识别证据需核验后重新校验。"))
    if (candidate.total_amount is not None and candidate.total_amount.is_finite()
            and candidate.total_amount < 0):
        issues.append(("needs_review", "整张发票的价税合计为负数，红字票报销口径待核验。"))
    if excel:
        issues.extend(excel_issues(candidate, excel_fields))
    if amount.state in {"conflict", "incomplete"} and any(
        value is not None and value.is_finite() and value < 0
        for row in candidate.items for value in (row.amount_excl, row.tax_amount)
    ):
        issues.append(("needs_review", "原票含负数或折扣行，且金额尚未核验，请核对原票。"))
    business = max((state for state, _ in issues), key=PRIORITY.get, default="usable")
    return Assessment(buyer.state, amount.state, business, tuple(dict.fromkeys(reason for _, reason in issues)))
