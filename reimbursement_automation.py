#!/usr/bin/env python3
"""Generate Zhejiang University reimbursement materials from electronic invoice PDFs.

The tool is intentionally conservative:

* source PDFs and templates are never modified;
* invoice amounts are handled with ``Decimal``;
* every invoice is reconciled before files are written;
* ambiguous or unsupported layouts stop the run instead of inventing values;
* the self-purchase workbook keeps the original sheet/column structure;
* the Word summary is filled through Microsoft Word on Windows so a legacy
  ``.doc`` template can be preserved and saved as ``.docx``/PDF.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import uuid
from copy import copy
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Sequence

try:
    import pdfplumber
    from openpyxl import load_workbook
except ImportError as exc:  # pragma: no cover - exercised by clean user installs
    missing = getattr(exc, "name", "required package")
    raise SystemExit(
        f"缺少 Python 依赖 {missing}。请先运行“一键安装并运行.bat”，"
        "或执行：python -m pip install -r requirements.txt"
    ) from exc


MONEY_QUANT = Decimal("0.01")
MAX_TEMPLATE_ITEMS = 989
EXPECTED_HEADERS = [
    "产品分类*",
    "商品名称*",
    "CAS号",
    "规格",
    "数量*",
    "包装单位*",
    "未税金额(元)*",
    "税额(元)*",
    "未税单价(元)",
    "特殊购买情况说明",
    "容量",
    "容量单位",
]
ALLOWED_PRODUCT_CATEGORIES = {"化学试剂", "生物试剂", "实验材料", "办公耗材"}
ALLOWED_PACKAGE_UNITS = {
    "箱",
    "片",
    "对",
    "个",
    "支",
    "包",
    "张",
    "盒",
    "袋",
    "瓶",
    "桶",
    "台",
    "套",
    "卷",
    "块",
    "bp",
    "BL",
    "EA",
    "EG",
    "na",
    "吨",
    "双",
    "只",
    "KG",
    "g",
    "批",
    "件",
    "万张",
    "毫克",
    "毫升",
}
ALLOWED_CAPACITY_UNITS = {"g", "kg", "ml", "L", "mg", "ug", "ul", "μL", "μg"}
DEFAULT_UNIT_MAP = {
    "个": "个",
    "件": "件",
    "只": "只",
    "支": "支",
    "套": "套",
    "台": "台",
    "盒": "盒",
    "包": "包",
    "袋": "袋",
    "瓶": "瓶",
    "桶": "桶",
    "卷": "卷",
    "块": "块",
    "片": "片",
    "张": "张",
    "双": "双",
    "对": "对",
    "批": "批",
    "箱": "箱",
    "吨": "吨",
    "千克": "KG",
    "公斤": "KG",
    "kg": "KG",
    "KG": "KG",
    "克": "g",
    "g": "g",
    "毫克": "毫克",
    "mg": "毫克",
    "毫升": "毫升",
    "ml": "毫升",
    "ML": "毫升",
    "ea": "EA",
    "EA": "EA",
}


class ReimbursementError(RuntimeError):
    """An actionable validation or generation error."""


@dataclass
class InvoiceItem:
    raw_name: str
    product_name: str
    specification: str
    unit: str
    quantity: Decimal
    unit_price_excl: Decimal | None
    amount_excl: Decimal
    tax_rate: str
    tax_amount: Decimal
    source_page: int
    product_category: str = ""
    cas_number: str = ""
    special_note: str = ""
    capacity: Decimal | None = None
    capacity_unit: str = ""
    template_row: int | None = None

    @property
    def amount_incl(self) -> Decimal:
        return money(self.amount_excl + self.tax_amount)


@dataclass
class Invoice:
    source_file: str
    source_page: int
    invoice_type: str
    invoice_number: str
    invoice_date: str
    buyer_name: str
    buyer_tax_id: str
    seller_name: str
    seller_tax_id: str
    total_amount: Decimal
    total_upper_raw: str
    items: list[InvoiceItem]
    warnings: list[str] = field(default_factory=list)

    @property
    def amount_excl(self) -> Decimal:
        return money(sum((item.amount_excl for item in self.items), Decimal("0")))

    @property
    def tax_amount(self) -> Decimal:
        return money(sum((item.tax_amount for item in self.items), Decimal("0")))


def money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def decimal_from_text(value: str, *, field_name: str) -> Decimal:
    cleaned = (
        value.replace("¥", "")
        .replace("￥", "")
        .replace(",", "")
        .replace("，", "")
        .replace(" ", "")
        .strip()
    )
    cleaned = cleaned.replace("（", "(").replace("）", ")")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise ReimbursementError(f"无法解析{field_name}：{value!r}") from exc


def decimal_json(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def display_amount(value: Decimal) -> str:
    quantized = money(value)
    text = format(quantized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def normalize_spaces(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or ""))


def safe_filename_component(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*]+', "_", value)
    return value.strip(" .") or "result"


def line_groups(words: Sequence[dict[str, Any]], tolerance: float = 2.2) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    for word in sorted(words, key=lambda w: (float(w["top"]), float(w["x0"]))):
        if not groups:
            groups.append([word])
            continue
        current_top = sum(float(item["top"]) for item in groups[-1]) / len(groups[-1])
        if abs(float(word["top"]) - current_top) <= tolerance:
            groups[-1].append(word)
        else:
            groups.append([word])
    for group in groups:
        group.sort(key=lambda w: float(w["x0"]))
    return groups


def join_word_lines(words: Sequence[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    for group in line_groups(words):
        text = "".join(str(item["text"]) for item in group).strip()
        if text:
            result.append(text)
    return result


def looks_like_specification(value: str) -> bool:
    compact = normalize_spaces(value)
    if not compact or compact.startswith("*"):
        return False
    latin_or_digit = sum(ch.isascii() and ch.isalnum() for ch in compact)
    return (
        bool(re.search(r"[A-Za-z]", compact))
        and bool(re.search(r"\d", compact))
        and latin_or_digit >= max(3, len(compact) // 2)
    )


def strip_invoice_tax_prefix(value: str) -> str:
    """Keep the visible tax-category wording but remove the leading delimiter.

    Example: ``*金属制品*隔套`` becomes ``金属制品*隔套``.  This matches the
    established self-purchase form while preserving the invoice wording.
    """

    return value.strip().lstrip("*").strip()


def find_prefixed_value(words: Sequence[dict[str, Any]], prefix: str) -> str:
    for word in words:
        text = str(word["text"]).strip()
        if prefix in text:
            value = re.split(re.escape(prefix) + r"\s*[:：]?\s*", text, maxsplit=1)[-1]
            if value and value != text:
                return value.strip()
            same_line = [
                other
                for other in words
                if abs(float(other["top"]) - float(word["top"])) <= 2.5
                and float(other["x0"]) >= float(word["x1"]) - 6
                and other is not word
            ]
            if same_line:
                return "".join(
                    str(other["text"]) for other in sorted(same_line, key=lambda item: float(item["x0"]))
                ).strip()
    return ""


def find_party_value(
    words: Sequence[dict[str, Any]],
    page_width: float,
    prefix: str,
    *,
    right_side: bool,
) -> str:
    candidates: list[str] = []
    for word in words:
        x0 = float(word["x0"])
        if right_side != (x0 >= page_width * 0.5):
            continue
        text = str(word["text"]).strip()
        if prefix in text:
            value = re.split(re.escape(prefix) + r"\s*[:：]?\s*", text, maxsplit=1)[-1]
            if value and value != text:
                candidates.append(value.strip())
            else:
                right_boundary = page_width if right_side else page_width * 0.5
                same_line = [
                    other
                    for other in words
                    if abs(float(other["top"]) - float(word["top"])) <= 2.5
                    and float(other["x0"]) >= float(word["x1"]) - 6
                    and float(other["x0"]) < right_boundary
                    and other is not word
                ]
                if same_line:
                    candidates.append(
                        "".join(
                            str(other["text"])
                            for other in sorted(same_line, key=lambda item: float(item["x0"]))
                        ).strip()
                    )
    return candidates[0] if candidates else ""


def find_invoice_total(words: Sequence[dict[str, Any]], text: str, width: float) -> Decimal | None:
    small_label_top: float | None = None
    for word in words:
        token = str(word["text"])
        if "小写" in token:
            match = re.search(r"[¥￥]\s*([-+]?\d[\d,]*(?:\.\d+)?)", token)
            if match:
                return decimal_from_text(match.group(1), field_name="价税合计小写金额")
            small_label_top = float(word["top"])
            break
    if small_label_top is not None:
        nearby: list[tuple[float, Decimal]] = []
        for word in words:
            if abs(float(word["top"]) - small_label_top) > 8:
                continue
            if float(word["x0"]) < width * 0.60:
                continue
            match = re.search(r"[¥￥]?\s*([-+]?\d[\d,]*(?:\.\d+)?)", str(word["text"]))
            if match:
                nearby.append((float(word["x0"]), decimal_from_text(match.group(1), field_name="价税合计")))
        if nearby:
            return sorted(nearby, key=lambda pair: pair[0])[-1][1]
    patterns = [
        r"价税合计[\s\S]{0,80}?小写[）)]?\s*[¥￥]\s*([-+]?\d[\d,]*(?:\.\d+)?)",
        r"小写[）)]?\s*[¥￥]\s*([-+]?\d[\d,]*(?:\.\d+)?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return decimal_from_text(match.group(1), field_name="价税合计")
    return None


def find_upper_total(words: Sequence[dict[str, Any]], text: str) -> str:
    upper_re = re.compile(r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整]+")
    for word in words:
        token = str(word["text"]).strip()
        if upper_re.fullmatch(token) and ("元" in token or "圆" in token):
            return token
    match = re.search(r"价税合计（?大写）?[\s\S]{0,100}?([零壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整]{3,})", text)
    return match.group(1) if match else ""


def find_item_region(words: Sequence[dict[str, Any]], width: float) -> tuple[float, float]:
    header_candidates = [float(w["top"]) for w in words if "项目名称" in str(w["text"])]
    if not header_candidates:
        # Some extractors split the heading into two words.  Use the top of 项目 near the left.
        header_candidates = [
            float(w["top"])
            for w in words
            if str(w["text"]) in {"项目", "项目名称"} and float(w["x0"]) < width * 0.25
        ]
    if not header_candidates:
        raise ReimbursementError("未识别到发票明细表头“项目名称”")
    header_top = min(header_candidates)

    footer_candidates: list[float] = []
    for word in words:
        top = float(word["top"])
        if top <= header_top + 8:
            continue
        token = normalize_spaces(str(word["text"]))
        if token == "合计" and float(word["x0"]) < width * 0.35:
            footer_candidates.append(top)
        if token == "合" and float(word["x0"]) < width * 0.20:
            same_line_has_ji = any(
                normalize_spaces(str(other["text"])) == "计"
                and abs(float(other["top"]) - top) <= 2.5
                for other in words
            )
            if same_line_has_ji:
                footer_candidates.append(top)
    if not footer_candidates:
        footer_candidates = [
            float(w["top"])
            for w in words
            if "价税合计" in normalize_spaces(str(w["text"])) and float(w["top"]) > header_top
        ]
    if not footer_candidates:
        raise ReimbursementError("未识别到发票明细表结束位置")
    return header_top + 4, min(footer_candidates)


def parse_invoice_items(words: Sequence[dict[str, Any]], width: float) -> list[InvoiceItem]:
    region_top, region_bottom = find_item_region(words, width)
    body = [w for w in words if region_top <= float(w["top"]) < region_bottom]

    def is_number_token(token: str) -> bool:
        token = token.replace("¥", "").replace("￥", "").replace(",", "").strip()
        return bool(re.fullmatch(r"[-+]?\d+(?:\.\d+)?", token))

    amount_candidates = [
        w
        for w in body
        if width * 0.64
        <= (float(w["x0"]) + float(w["x1"])) / 2
        < width * 0.75
        and "¥" not in str(w["text"])
        and "￥" not in str(w["text"])
        and is_number_token(str(w["text"]))
    ]
    # Deduplicate words on the same baseline, keeping the right-most amount token.
    candidate_groups = line_groups(amount_candidates, tolerance=1.8)
    amount_rows = [sorted(group, key=lambda w: float(w["x0"]))[-1] for group in candidate_groups]
    amount_rows.sort(key=lambda w: float(w["top"]))
    if not amount_rows:
        raise ReimbursementError("未识别到任何发票商品行金额")

    items: list[InvoiceItem] = []
    for index, amount_word in enumerate(amount_rows):
        row_top = float(amount_word["top"])
        segment_start = row_top - 3.5
        segment_end = (
            float(amount_rows[index + 1]["top"]) - 3.5
            if index + 1 < len(amount_rows)
            else region_bottom - 1
        )
        segment = [w for w in body if segment_start <= float(w["top"]) < segment_end]
        same_line = [w for w in body if abs(float(w["top"]) - row_top) <= 2.2]

        left_lane = [w for w in segment if float(w["x0"]) < width * 0.185]
        spec_lane = [w for w in segment if width * 0.185 <= float(w["x0"]) < width * 0.315]
        name_lines = join_word_lines(left_lane)
        spec_lines = join_word_lines(spec_lane)

        if not name_lines and spec_lines:
            name_lines, spec_lines = spec_lines, []
        if not name_lines:
            raise ReimbursementError(f"第 {index + 1} 个商品行缺少商品名称")

        if not spec_lines and len(name_lines) >= 2 and looks_like_specification(name_lines[-1]):
            spec_lines = [name_lines.pop()]

        raw_name = " ".join(name_lines).strip()
        product_name = strip_invoice_tax_prefix(raw_name)
        specification = " ".join(spec_lines).strip()

        def lane_text(x_min: float, x_max: float) -> str:
            tokens = [
                w
                for w in same_line
                if width * x_min
                <= (float(w["x0"]) + float(w["x1"])) / 2
                < width * x_max
            ]
            return "".join(str(w["text"]) for w in sorted(tokens, key=lambda w: float(w["x0"]))).strip()

        unit = lane_text(0.315, 0.415)
        quantity_text = lane_text(0.415, 0.50)
        unit_price_text = lane_text(0.50, 0.64)
        amount_text = str(amount_word["text"])
        tax_rate = lane_text(0.75, 0.875)
        tax_text = lane_text(0.875, 1.01)

        if not quantity_text:
            raise ReimbursementError(f"商品“{product_name}”缺少数量")
        if not unit:
            raise ReimbursementError(f"商品“{product_name}”缺少包装单位")
        if not tax_text:
            raise ReimbursementError(f"商品“{product_name}”缺少行级税额")

        tax_zero_tokens = {"免税", "不征税", "***", "--", "—"}
        tax_amount = (
            Decimal("0")
            if normalize_spaces(tax_text) in tax_zero_tokens
            else decimal_from_text(tax_text, field_name=f"商品“{product_name}”税额")
        )
        unit_price = (
            decimal_from_text(unit_price_text, field_name=f"商品“{product_name}”未税单价")
            if unit_price_text
            else None
        )
        items.append(
            InvoiceItem(
                raw_name=raw_name,
                product_name=product_name,
                specification=specification,
                unit=unit,
                quantity=decimal_from_text(quantity_text, field_name=f"商品“{product_name}”数量"),
                unit_price_excl=unit_price,
                amount_excl=money(decimal_from_text(amount_text, field_name=f"商品“{product_name}”未税金额")),
                tax_rate=tax_rate,
                tax_amount=money(tax_amount),
                source_page=1,
            )
        )
    return items


def parse_invoice_page(page: Any, source_file: Path, page_number: int) -> Invoice | None:
    text = unicodedata.normalize(
        "NFKC", page.extract_text(x_tolerance=1.5, y_tolerance=2) or ""
    )
    words = page.extract_words(
        x_tolerance=1.5,
        y_tolerance=2,
        keep_blank_chars=False,
        use_text_flow=False,
    )
    words = [dict(word, text=unicodedata.normalize("NFKC", str(word["text"]))) for word in words]
    joined = normalize_spaces(text)
    if "发票号码" not in joined or "价税合计" not in joined:
        return None
    if len(words) < 20:
        raise ReimbursementError(
            f"{source_file.name} 第 {page_number} 页没有足够的可提取文本，可能是扫描件；"
            "当前版本不会对金额做不可靠的自动 OCR，请先生成带文字层的 PDF 或人工补录。"
        )

    width = float(page.width)
    invoice_number = find_prefixed_value(words, "发票号码")
    number_match = re.search(r"(?<!\d)(\d{8,20})(?!\d)", invoice_number)
    if not number_match:
        text_match = re.search(r"发票号码\s*[:：]?\s*(\d{8,20})", text)
        if text_match:
            invoice_number = text_match.group(1)
        else:
            raise ReimbursementError(f"{source_file.name} 第 {page_number} 页未识别到发票号码")
    else:
        invoice_number = number_match.group(1)

    invoice_date_raw = find_prefixed_value(words, "开票日期")
    date_match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", invoice_date_raw or text)
    if not date_match:
        raise ReimbursementError(f"{source_file.name} 第 {page_number} 页未识别到开票日期")
    invoice_date = date(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))).isoformat()

    title_tokens = [str(w["text"]) for w in words if float(w["top"]) < 80 and "发票" in str(w["text"])]
    invoice_type = title_tokens[0] if title_tokens else "电子发票"
    buyer_name = find_party_value(words, width, "名称", right_side=False)
    seller_name = find_party_value(words, width, "名称", right_side=True)
    buyer_tax_id = find_party_value(words, width, "统一社会信用代码/纳税人识别号", right_side=False)
    seller_tax_id = find_party_value(words, width, "统一社会信用代码/纳税人识别号", right_side=True)

    total = find_invoice_total(words, text, width)
    if total is None:
        raise ReimbursementError(f"{source_file.name} 第 {page_number} 页未识别到价税合计小写金额")
    items = parse_invoice_items(words, width)
    for item in items:
        item.source_page = page_number

    invoice = Invoice(
        source_file=str(source_file.resolve()),
        source_page=page_number,
        invoice_type=invoice_type,
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        buyer_name=buyer_name,
        buyer_tax_id=buyer_tax_id,
        seller_name=seller_name,
        seller_tax_id=seller_tax_id,
        total_amount=money(total),
        total_upper_raw=find_upper_total(words, text),
        items=items,
    )
    return invoice


def filename_expected_amount(path: Path) -> Decimal | None:
    match = re.search(r"(\d+(?:\.\d{1,2})?)$", path.stem)
    if not match:
        return None
    try:
        return money(Decimal(match.group(1)))
    except InvalidOperation:
        return None


def validate_invoice(invoice: Invoice, *, required_buyer: str = "") -> None:
    if not invoice.items:
        raise ReimbursementError(f"发票 {invoice.invoice_number} 没有商品明细")
    calculated = money(invoice.amount_excl + invoice.tax_amount)
    if abs(calculated - invoice.total_amount) > MONEY_QUANT:
        raise ReimbursementError(
            f"发票 {invoice.invoice_number} 金额不平：明细未税金额 {invoice.amount_excl} + "
            f"税额 {invoice.tax_amount} = {calculated}，票面价税合计为 {invoice.total_amount}"
        )
    if required_buyer and required_buyer not in invoice.buyer_name:
        raise ReimbursementError(
            f"发票 {invoice.invoice_number} 的购买方为“{invoice.buyer_name}”，"
            f"不符合配置要求“{required_buyer}”"
        )
    expected = filename_expected_amount(Path(invoice.source_file))
    if expected is not None and expected != invoice.total_amount:
        invoice.warnings.append(
            f"文件名中的金额 {expected} 与票面价税合计 {invoice.total_amount} 不一致"
        )
    if not invoice.seller_name:
        invoice.warnings.append("未提取到销售方名称")
    for item_index, item in enumerate(invoice.items, 1):
        if item.quantity <= 0:
            raise ReimbursementError(
                f"发票 {invoice.invoice_number} 第 {item_index} 行数量不是正数；"
                "模板不支持红字/负数明细，请人工处理"
            )
        if item.amount_excl < 0 or item.tax_amount < 0:
            raise ReimbursementError(
                f"发票 {invoice.invoice_number} 第 {item_index} 行包含负数；"
                "模板验证不允许负数，请人工处理"
            )


def parse_pdf(path: Path, *, required_buyer: str = "") -> list[Invoice]:
    invoices: list[Invoice] = []
    try:
        with pdfplumber.open(path) as pdf:
            for page_number, page in enumerate(pdf.pages, 1):
                invoice = parse_invoice_page(page, path, page_number)
                if invoice is not None:
                    validate_invoice(invoice, required_buyer=required_buyer)
                    invoices.append(invoice)
    except ReimbursementError:
        raise
    except Exception as exc:
        raise ReimbursementError(f"读取 PDF 失败：{path}；{exc}") from exc
    return invoices


def discover_pdf_inputs(inputs: Sequence[str], recursive: bool) -> tuple[list[Path], set[Path]]:
    pdfs: list[Path] = []
    explicit_files: set[Path] = set()
    for raw in inputs:
        path = Path(raw).expanduser()
        if not path.exists():
            raise ReimbursementError(f"发票输入不存在：{path}")
        if path.is_file():
            if path.suffix.lower() != ".pdf":
                raise ReimbursementError(f"当前仅支持 PDF 发票：{path}")
            resolved = path.resolve()
            pdfs.append(resolved)
            explicit_files.add(resolved)
        else:
            iterator = path.rglob("*.pdf") if recursive else path.glob("*.pdf")
            pdfs.extend(item.resolve() for item in iterator if item.is_file())
    deduped = sorted(dict.fromkeys(pdfs), key=lambda item: str(item).lower())
    if not deduped:
        raise ReimbursementError("没有找到 PDF 文件")
    return deduped, explicit_files


def normalize_unit(value: str, unit_map: dict[str, str]) -> str:
    compact = normalize_spaces(value)
    if compact in unit_map:
        return unit_map[compact]
    if value in unit_map:
        return unit_map[value]
    return value.strip()


def apply_config_to_items(invoices: Sequence[Invoice], config: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    default_category = str(config.get("product_category", "实验材料")).strip()
    if default_category not in ALLOWED_PRODUCT_CATEGORIES:
        raise ReimbursementError(
            f"产品分类 {default_category!r} 不在模板下拉列表中："
            + "、".join(sorted(ALLOWED_PRODUCT_CATEGORIES))
        )
    unit_map = dict(DEFAULT_UNIT_MAP)
    unit_map.update({str(k): str(v) for k, v in (config.get("unit_map") or {}).items()})
    overrides = config.get("item_overrides") or {}
    global_note = str(config.get("special_purchase_note", "")).strip()

    for invoice in invoices:
        for item_index, item in enumerate(invoice.items, 1):
            key = f"{invoice.invoice_number}#{item_index}"
            override = overrides.get(key, {})
            item.product_category = str(override.get("product_category", default_category)).strip()
            item.product_name = str(override.get("product_name", item.product_name)).strip()
            item.specification = str(override.get("specification", item.specification)).strip()
            item.unit = normalize_unit(str(override.get("unit", item.unit)), unit_map)
            item.cas_number = str(override.get("cas_number", "")).strip()
            item.special_note = str(override.get("special_note", global_note)).strip()
            capacity_raw = override.get("capacity")
            if capacity_raw not in (None, ""):
                item.capacity = decimal_from_text(str(capacity_raw), field_name=f"{key} 容量")
            item.capacity_unit = str(override.get("capacity_unit", "")).strip()

            if item.product_category not in ALLOWED_PRODUCT_CATEGORIES:
                raise ReimbursementError(f"{key} 的产品分类不在模板下拉列表中：{item.product_category}")
            if item.unit not in ALLOWED_PACKAGE_UNITS:
                original_unit = item.unit
                item.unit = "件"
                warnings.append(
                    f"{key} 的原包装单位“{original_unit}”不在模板下拉列表中，已自动改为“件”"
                )
            if not item.product_name:
                raise ReimbursementError(f"{key} 缺少商品名称")
            if item.product_category == "化学试剂":
                missing = []
                if not item.cas_number:
                    missing.append("CAS号")
                if item.capacity is None:
                    missing.append("容量")
                if not item.capacity_unit:
                    missing.append("容量单位")
                if missing:
                    raise ReimbursementError(
                        f"{key} 是化学试剂，但缺少{','.join(missing)}；请在 item_overrides 中补充"
                    )
            if item.capacity_unit and item.capacity_unit not in ALLOWED_CAPACITY_UNITS:
                raise ReimbursementError(
                    f"{key} 的容量单位“{item.capacity_unit}”不在模板下拉列表中"
                )
        warnings.extend(f"发票 {invoice.invoice_number}：{warning}" for warning in invoice.warnings)
    return warnings


def chinese_currency_upper(amount: Decimal) -> str:
    amount = money(amount)
    if amount < 0:
        raise ReimbursementError("人民币大写转换不支持负数")
    if amount >= Decimal("1000000000000000"):
        raise ReimbursementError("人民币金额过大，无法转换为大写")

    digits = "零壹贰叁肆伍陆柒捌玖"
    small_units = ["", "拾", "佰", "仟"]
    group_units = ["", "万", "亿", "万亿"]
    integer = int(amount)
    cents = int((amount - Decimal(integer)) * 100)

    def four_digits(group: int) -> str:
        if group == 0:
            return ""
        chars: list[str] = []
        zero_pending = False
        for pos in range(3, -1, -1):
            divisor = 10**pos
            digit = group // divisor
            group %= divisor
            if digit == 0:
                if chars and group > 0:
                    zero_pending = True
                continue
            if zero_pending:
                chars.append("零")
                zero_pending = False
            chars.append(digits[digit] + small_units[pos])
        return "".join(chars)

    if integer == 0:
        integer_text = "零"
    else:
        groups: list[int] = []
        remaining = integer
        while remaining:
            groups.append(remaining % 10000)
            remaining //= 10000
        parts: list[str] = []
        need_zero = False
        for group_index in range(len(groups) - 1, -1, -1):
            group = groups[group_index]
            if group == 0:
                if parts:
                    need_zero = True
                continue
            if parts and (need_zero or group < 1000):
                if parts[-1] != "零":
                    parts.append("零")
            parts.append(four_digits(group) + group_units[group_index])
            need_zero = False
        integer_text = "".join(parts)

    jiao, fen = divmod(cents, 10)
    result = integer_text + "元"
    if jiao == 0 and fen == 0:
        return result + "整"
    if jiao:
        result += digits[jiao] + "角"
    elif integer > 0 and fen:
        result += "零"
    if fen:
        result += digits[fen] + "分"
    return result


def copy_row_style(sheet: Any, source_row: int, target_row: int) -> None:
    for column in range(1, 13):
        source = sheet.cell(source_row, column)
        target = sheet.cell(target_row, column)
        if source.has_style:
            target._style = copy(source._style)
        if source.number_format:
            target.number_format = source.number_format
        target.alignment = copy(source.alignment)
        target.protection = copy(source.protection)
    source_dimension = sheet.row_dimensions[source_row]
    target_dimension = sheet.row_dimensions[target_row]
    target_dimension.height = source_dimension.height
    target_dimension.hidden = source_dimension.hidden


def build_self_purchase_workbook(
    template_path: Path,
    output_path: Path,
    invoices: Sequence[Invoice],
    *,
    verified_desktop: bool = False,
) -> None:
    workbook = load_workbook(template_path)
    if "导入" not in workbook.sheetnames:
        raise ReimbursementError("自购模板缺少“导入”工作表")
    sheet = workbook["导入"]
    headers = [sheet.cell(1, column).value for column in range(1, 13)]
    if headers != EXPECTED_HEADERS:
        raise ReimbursementError(
            "自购模板表头与已核对版本不一致。为防止错列写入，程序已停止。\n"
            f"实际表头：{headers}"
        )

    items = [item for invoice in invoices for item in invoice.items]
    template_last_styled_row = max(sheet.max_row, 2)
    if len(items) > MAX_TEMPLATE_ITEMS:
        raise ReimbursementError(
            f"共有 {len(items)} 条商品明细，超过模板数据验证支持的 {MAX_TEMPLATE_ITEMS} 条；"
            "请拆分报销批次"
        )

    for row in range(2, 991):
        for column in range(1, 13):
            sheet.cell(row, column).value = None

    number = (lambda value: value) if verified_desktop else float
    for item_index, item in enumerate(items, 2):
        if item_index > template_last_styled_row:
            copy_row_style(sheet, 2, item_index)
        values: list[Any] = [
            item.product_category,
            item.product_name,
            item.cas_number or None,
            item.specification or None,
            number(item.quantity),
            item.unit,
            number(money(item.amount_excl)),
            number(money(item.tax_amount)),
            number(item.unit_price_excl) if item.unit_price_excl is not None else None,
            item.special_note or None,
            number(item.capacity) if item.capacity is not None else None,
            item.capacity_unit or None,
        ]
        for column, value in enumerate(values, 1):
            cell = sheet.cell(item_index, column)
            cell.value = value
            if verified_desktop and isinstance(value, str):
                if cell.value != value:
                    raise ReimbursementError(f"自购文件第 {item_index} 行文字长度超出模板支持范围")
                cell.data_type = "s"
        sheet.cell(item_index, 5).number_format = "General"
        sheet.cell(item_index, 7).number_format = "0.00"
        sheet.cell(item_index, 8).number_format = "0.00"
        sheet.cell(item_index, 9).number_format = "0.###############"
        item.template_row = item_index

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()

    # Reopen and check the saved artifact, including the template controls relied on by the workflow.
    check = load_workbook(output_path, data_only=False)
    try:
        if check.sheetnames[:2] != workbook_sheet_prefix(template_path):
            raise ReimbursementError("保存后的自购文件工作表结构发生意外变化")
        check_sheet = check["导入"]
        saved_headers = [check_sheet.cell(1, column).value for column in range(1, 13)]
        if saved_headers != EXPECTED_HEADERS:
            raise ReimbursementError("保存后的自购文件表头发生意外变化")
        if str(check_sheet.freeze_panes) != "A2":
            raise ReimbursementError("保存后的自购文件未保留冻结表头 A2")
        validations = list(check_sheet.data_validations.dataValidation)
        validation_ranges = {str(validation.sqref) for validation in validations}
        required_ranges = {"A2:A990", "E2:E990", "F2:F990", "G2:I990", "L2:L990"}
        if not required_ranges.issubset(validation_ranges):
            raise ReimbursementError(
                "保存后的自购文件未完整保留模板数据验证："
                + ", ".join(sorted(required_ranges - validation_ranges))
            )
        for row, item in enumerate(items, 2):
            if check_sheet.cell(row, 1).value != item.product_category:
                raise ReimbursementError(f"自购文件第 {row} 行产品分类写入校验失败")
            saved_total = Decimal(str(check_sheet.cell(row, 7).value)) + Decimal(
                str(check_sheet.cell(row, 8).value)
            )
            if money(saved_total) != item.amount_incl:
                raise ReimbursementError(f"自购文件第 {row} 行金额写入校验失败")
    finally:
        check.close()


def workbook_sheet_prefix(template_path: Path) -> list[str]:
    workbook = load_workbook(template_path, read_only=True)
    try:
        return list(workbook.sheetnames[:2])
    finally:
        workbook.close()


def fill_word_summary(
    helper_path: Path,
    template_path: Path,
    output_docx: Path,
    output_pdf: Path | None,
    expense_category: str,
    recipient_name: str,
    bank_card_number: str,
    employee_student_id: str,
    total: Decimal,
    upper_total: str,
    fill_transfer_amount: bool,
) -> dict[str, Any]:
    if os.name != "nt":
        raise ReimbursementError("报销汇总单自动填写需要 Windows 和 Microsoft Word")
    result_json = output_docx.parent / ".word_fill_result.json"
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(helper_path),
        "-TemplatePath",
        str(template_path),
        "-OutputDocx",
        str(output_docx),
        "-ExpenseCategory",
        expense_category,
        "-NameLabel",
        "姓名",
        "-BankLabel",
        "银行",
        "-EmployeeStudentIdLabel",
        "工（学）号",
        "-AmountDisplay",
        display_amount(total),
        "-UpperAmount",
        upper_total,
        "-UpperLabel",
        "合计人民币（大写）",
        "-TransferLabel",
        "转卡金额",
        "-FillTransferAmount",
        "1" if fill_transfer_amount else "0",
        "-ExportPdf",
        "1" if output_pdf else "0",
        "-OutputPdf",
        str(output_pdf or ""),
        "-ResultJson",
        str(result_json),
    ]
    if recipient_name:
        command.extend(["-RecipientName", recipient_name, "-FillRecipientName", "1"])
    if bank_card_number:
        command.extend(["-BankCardNumber", bank_card_number, "-FillBankCardNumber", "1"])
    if employee_student_id:
        command.extend(
            [
                "-EmployeeStudentId",
                employee_student_id,
                "-FillEmployeeStudentId",
                "1",
            ]
        )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creation_flags,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise ReimbursementError(
            "Microsoft Word 填写报销汇总单失败。请确认已安装桌面版 Word，且模板没有被独占打开。"
            + (f"\n{detail}" if detail else "")
        )
    if not result_json.exists():
        raise ReimbursementError("Word 填写完成但没有返回校验结果")
    try:
        result = json.loads(result_json.read_text(encoding="utf-8-sig"))
    finally:
        result_json.unlink(missing_ok=True)
    if not output_docx.exists() or output_docx.stat().st_size == 0:
        raise ReimbursementError("Word 没有生成有效的 DOCX 文件")
    if output_pdf is not None and (not output_pdf.exists() or output_pdf.stat().st_size == 0):
        raise ReimbursementError("Word 没有生成有效的 PDF 文件")
    return result


def write_csv(path: Path, invoices: Sequence[Invoice]) -> None:
    fields = [
        "Excel行",
        "发票号码",
        "开票日期",
        "销售方",
        "源文件",
        "PDF页码",
        "产品分类",
        "商品名称",
        "规格",
        "数量",
        "包装单位",
        "未税单价",
        "未税金额",
        "税率",
        "税额",
        "含税金额",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for invoice in invoices:
            for item in invoice.items:
                writer.writerow(
                    {
                        "Excel行": item.template_row,
                        "发票号码": invoice.invoice_number,
                        "开票日期": invoice.invoice_date,
                        "销售方": invoice.seller_name,
                        "源文件": invoice.source_file,
                        "PDF页码": item.source_page,
                        "产品分类": item.product_category,
                        "商品名称": item.product_name,
                        "规格": item.specification,
                        "数量": decimal_json(item.quantity),
                        "包装单位": item.unit,
                        "未税单价": decimal_json(item.unit_price_excl),
                        "未税金额": decimal_json(item.amount_excl),
                        "税率": item.tax_rate,
                        "税额": decimal_json(item.tax_amount),
                        "含税金额": decimal_json(item.amount_incl),
                    }
                )


def invoice_to_json(invoice: Invoice) -> dict[str, Any]:
    result = asdict(invoice)
    result["total_amount"] = decimal_json(invoice.total_amount)
    result["amount_excl"] = decimal_json(invoice.amount_excl)
    result["tax_amount"] = decimal_json(invoice.tax_amount)
    serialized_items: list[dict[str, Any]] = []
    for item in invoice.items:
        row = asdict(item)
        for key in (
            "quantity",
            "unit_price_excl",
            "amount_excl",
            "tax_amount",
            "capacity",
        ):
            row[key] = decimal_json(getattr(item, key))
        row["amount_incl"] = decimal_json(item.amount_incl)
        serialized_items.append(row)
    result["items"] = serialized_items
    return result


def load_config(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ReimbursementError(f"配置文件不存在：{path}") from exc
    except json.JSONDecodeError as exc:
        raise ReimbursementError(f"配置文件 JSON 格式错误：{exc}") from exc
    if not isinstance(data, dict):
        raise ReimbursementError("配置文件根节点必须是 JSON 对象")
    return data


def path_from_config(config: dict[str, Any], key: str) -> Path:
    value = config.get(key)
    if not value:
        raise ReimbursementError(f"配置缺少 {key}")
    path = Path(str(value)).expanduser()
    if not path.exists():
        raise ReimbursementError(f"配置路径不存在：{key} = {path}")
    return path.resolve()


def run(config: dict[str, Any], *, script_dir: Path, dry_run: bool = False) -> Path | None:
    raw_inputs = config.get("invoice_inputs")
    if isinstance(raw_inputs, str):
        raw_inputs = [raw_inputs]
    if not isinstance(raw_inputs, list) or not raw_inputs:
        raise ReimbursementError("配置 invoice_inputs 必须是一个或多个 PDF/文件夹路径")

    pdf_paths, explicit_files = discover_pdf_inputs(
        [str(item) for item in raw_inputs],
        recursive=bool(config.get("recursive", False)),
    )
    required_buyer = str(config.get("required_buyer_name", "浙江大学")).strip()
    skip_non_invoice = bool(config.get("skip_non_invoice_pdfs", True))
    export_summary_pdf = config.get("export_summary_pdf", False)
    if not isinstance(export_summary_pdf, bool):
        raise ReimbursementError("配置 export_summary_pdf 必须是 true 或 false")
    invoices: list[Invoice] = []
    skipped: list[str] = []
    for pdf_path in pdf_paths:
        parsed = parse_pdf(pdf_path, required_buyer=required_buyer)
        if not parsed:
            if pdf_path in explicit_files or not skip_non_invoice:
                raise ReimbursementError(f"文件不是可识别的电子发票：{pdf_path}")
            skipped.append(str(pdf_path))
            continue
        invoices.extend(parsed)
    if not invoices:
        raise ReimbursementError("输入中没有识别到电子发票")

    seen: dict[str, str] = {}
    for invoice in invoices:
        if invoice.invoice_number in seen:
            raise ReimbursementError(
                f"发现重复发票号 {invoice.invoice_number}：\n"
                f"- {seen[invoice.invoice_number]}\n- {invoice.source_file}"
            )
        seen[invoice.invoice_number] = invoice.source_file

    warnings = apply_config_to_items(invoices, config)
    total_from_invoices = money(sum((invoice.total_amount for invoice in invoices), Decimal("0")))
    total_from_items = money(
        sum((item.amount_incl for invoice in invoices for item in invoice.items), Decimal("0"))
    )
    if total_from_invoices != total_from_items:
        raise ReimbursementError(
            f"整批金额不平：发票价税合计 {total_from_invoices}，商品明细合计 {total_from_items}"
        )

    upper_total = chinese_currency_upper(total_from_invoices)

    summary_lines = [
        f"识别发票：{len(invoices)} 张",
        f"商品明细：{sum(len(invoice.items) for invoice in invoices)} 行",
        f"价税合计：{total_from_invoices:.2f} 元",
        f"人民币大写：{upper_total}",
    ]
    for line in summary_lines:
        print(line)
    for warning in warnings:
        print(f"警告：{warning}")
    if skipped:
        print(f"忽略非发票 PDF：{len(skipped)} 个")
    if dry_run:
        return None

    self_purchase_template = path_from_config(config, "self_purchase_template")
    summary_template = path_from_config(config, "summary_template")
    output_root = Path(str(config.get("output_dir") or "生成结果")).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    amount_component = safe_filename_component(display_amount(total_from_invoices))
    final_name = safe_filename_component(
        str(config.get("output_name") or f"报销材料_{amount_component}_{timestamp}")
    )
    final_dir = output_root / final_name
    if final_dir.exists():
        final_dir = output_root / f"{final_name}_{uuid.uuid4().hex[:6]}"
    staging = output_root / f".tmp_{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=False)

    try:
        workbook_path = staging / f"自购导入_{amount_component}.xlsx"
        summary_docx = staging / f"报销汇总单_{amount_component}.docx"
        summary_pdf = (
            staging / f"报销汇总单_{amount_component}.pdf"
            if export_summary_pdf
            else None
        )

        build_self_purchase_workbook(
            self_purchase_template,
            workbook_path,
            invoices,
        )

        fill_word_summary(
            script_dir / "fill_word_summary.ps1",
            summary_template,
            summary_docx,
            summary_pdf,
            str(config.get("expense_category", "实验材料购置费")),
            str(config.get("recipient_name") or "").strip(),
            str(config.get("bank_card_number") or "").strip(),
            str(config.get("employee_student_id") or "").strip(),
            total_from_invoices,
            upper_total,
            bool(config.get("fill_transfer_amount", True)),
        )

        staging.rename(final_dir)

    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    print(f"生成目录：{final_dir}")
    return final_dir


def self_test() -> None:
    cases = {
        "0": "零元整",
        "0.05": "零元伍分",
        "1": "壹元整",
        "10": "壹拾元整",
        "101": "壹佰零壹元整",
        "1001": "壹仟零壹元整",
        "1818.2": "壹仟捌佰壹拾捌元贰角",
        "249.31": "贰佰肆拾玖元叁角壹分",
        "1312.53": "壹仟叁佰壹拾贰元伍角叁分",
        "2945": "贰仟玖佰肆拾伍元整",
        "10001.01": "壹万零壹元零壹分",
        "100000001": "壹亿零壹元整",
    }
    for raw, expected in cases.items():
        actual = chinese_currency_upper(Decimal(raw))
        if actual != expected:
            raise AssertionError(f"{raw}: expected {expected}, got {actual}")
    print(f"自检通过：人民币大写 {len(cases)} 个测试用例")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从电子发票生成自购导入表和报销汇总单")
    parser.add_argument("--config", type=Path, default=Path("报销配置.json"), help="JSON 配置文件")
    parser.add_argument("--invoices", nargs="+", help="覆盖配置中的发票 PDF/目录")
    parser.add_argument("--self-purchase-template", type=Path, help="覆盖自购模板路径")
    parser.add_argument("--summary-template", type=Path, help="覆盖报销汇总单模板路径")
    parser.add_argument("--output-dir", type=Path, help="覆盖输出根目录")
    parser.add_argument("--dry-run", action="store_true", help="只提取和核算，不生成文件")
    parser.add_argument("--self-test", action="store_true", help="运行内置自检")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    try:
        config = load_config(args.config)
        if args.invoices:
            config["invoice_inputs"] = args.invoices
        if args.self_purchase_template:
            config["self_purchase_template"] = str(args.self_purchase_template)
        if args.summary_template:
            config["summary_template"] = str(args.summary_template)
        if args.output_dir:
            config["output_dir"] = str(args.output_dir)
        run(config, script_dir=Path(__file__).resolve().parent, dry_run=args.dry_run)
        return 0
    except ReimbursementError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
