"""Editable invoice data and validation for one physical invoice."""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
import re

from core.invoice_validation import recognized_package_unit
from core.invoices import Candidate, InvoiceLine, compact
from core.models import ValidationError


FIELD_LABELS = {
    "number": "发票号码", "code": "发票代码", "issued_date": "开票日期", "seller_name": "销方名称",
    "seller_tax_id": "销方税号", "buyer_name": "购方名称", "buyer_tax_id": "购方税号",
    "printed_excl": "未税金额", "printed_tax": "税额", "total_amount": "价税合计",
}
LINE_LABELS = {
    "product_name": "商品名称", "specification": "规格型号", "unit": "包装单位", "quantity": "数量",
    "unit_price": "单价", "amount_excl": "未税金额", "tax_rate": "税率", "tax_amount": "税额",
    "source_page": "原始页", "product_category": "产品分类", "cas_number": "CAS",
    "capacity": "容量", "capacity_unit": "容量单位", "note": "备注",
}
AMOUNT_FIELDS = {"printed_excl", "printed_tax", "total_amount", "quantity", "unit_price",
                 "amount_excl", "tax_amount", "capacity"}


@dataclass(frozen=True)
class ReviewKey:
    import_id: int
    attempt_id: int
    record_id: int | None


@dataclass(frozen=True)
class LineEdit:
    values: dict[str, str]
    previous_line: int | None = None


@dataclass(frozen=True)
class ReviewSubmission:
    fields: dict[str, str]
    lines: tuple[LineEdit, ...]
    confirmed: bool


def _decimal(text: str, label: str) -> Decimal | None:
    text = text.strip()
    if not text:
        return None
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", text) or len(text) > 60:
        raise ValidationError(f"{label}应为十进制数字，或留空。")
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValidationError(f"{label}无法解析。") from None


def _fields(values, labels):
    return {field: _decimal(values.get(field, ""), name) if field in AMOUNT_FIELDS else values.get(field, "").strip()
            for field, name in labels.items()}


def apply_review(previous: Candidate, submission: ReviewSubmission, page_count: int) -> Candidate:
    if not submission.confirmed:
        raise ValidationError("保存前请对照原件核对票面字段和商品行。")
    fields = _fields(submission.fields, FIELD_LABELS)
    if not any(value not in ("", None) for value in fields.values()) and not submission.lines:
        raise ValidationError("请填写可在原件上确认的字段或商品明细。")
    if fields["issued_date"]:
        try:
            fields["issued_date"] = date.fromisoformat(fields["issued_date"]).isoformat()
        except ValueError:
            raise ValidationError("开票日期应为有效的 YYYY-MM-DD 日期，或留空。") from None
    # Keep unrecognized identifier formats; they cannot establish an identity key.
    number, code = compact(fields["number"]), compact(fields["code"])
    fields.update(number=number, code=code,
                  amount_excl=fields["printed_excl"], tax_amount=fields["printed_tax"])
    lines = []
    seen = set()
    for position, edit in enumerate(submission.lines, 1):
        prior = edit.previous_line
        if prior is not None and (prior in seen or not 1 <= prior <= len(previous.items)):
            raise ValidationError("商品行来源已失效，请重新打开发票。")
        seen.add(prior)
        values = _fields(edit.values, {key: f"第 {position} 行{label}" for key, label in LINE_LABELS.items()})
        values["unit"] = recognized_package_unit(values["unit"])
        page_text = values["source_page"]
        if not page_text.isascii() or not page_text.isdecimal() or len(page_text) > 9:
            raise ValidationError(f"第 {position} 行须填写有效的原始页码。")
        page = int(page_text)
        if not 1 <= page <= page_count:
            raise ValidationError(f"第 {position} 行页码应在 1 至 {page_count} 之间。")
        if not previous.page_start <= page <= previous.page_end:
            raise ValidationError(f"第 {position} 行页码应位于这张票关联的第 "
                                  f"{previous.page_start} 至 {previous.page_end} 页。")
        if not any(value not in ("", None) for key, value in values.items() if key != "source_page"):
            raise ValidationError(f"第 {position} 行为空，请填写原票内容或移除此空行。")
        values["source_page"] = page
        original = previous.items[prior - 1] if prior is not None else None
        raw = dict(original.raw_fields) if original else {}
        for key in ("quantity", "unit"):
            value = values[key]
            if value in ("", None):
                raw[f"{key}_source"] = "system_default"
            elif original is None or value != getattr(original, key):
                raw[f"{key}_source"] = "manual"
        lines.append(InvoiceLine(raw_name=original.raw_name if original else "", raw_fields=raw, **values))
    return replace(previous, **fields, items=tuple(lines), status="partial", detail="", layout_uncertain=False,
                   identity_reliable=bool(number))
