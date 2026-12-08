"""Tolerant desktop line extraction using the existing coordinate helpers."""
from bisect import bisect_right
from decimal import Decimal, InvalidOperation
import re
import unicodedata

from core.invoice_validation import recognized_package_unit
from core.invoices import InvoiceLine, NO_TAX_LABELS, compact
from reimbursement_automation import (
    ReimbursementError, decimal_from_text, find_item_region, join_word_lines, line_groups,
    strip_invoice_tax_prefix,
)


def numeric(value: str) -> Decimal | None:
    if not value.strip():
        return None
    try:
        parsed = decimal_from_text(value, field_name="票面数值")
    except (ReimbursementError, InvalidOperation):
        return None
    return parsed if parsed.is_finite() else None


def center(word, width):
    return (float(word["x0"]) + float(word["x1"])) / (2 * width)


def column(words, width, low, high, *, raw=False):
    lane = [word for word in words if low <= center(word, width) < high]
    return "".join(word.get("raw_text", word["text"]) if raw else word["text"]
                   for word in sorted(lane, key=lambda word: float(word["x0"]))).strip()


def item_region(words, width, height):
    try:
        top, bottom = find_item_region(words, width)
        return top, bottom, False
    except ReimbursementError:
        headers = [float(line[0]["top"]) for line in line_groups(words)
                   if any(label in "".join(word["text"] for word in line) for label in ITEM_HEADINGS["name"])]
        if not headers:
            return None
        top = min(headers) + 4
        totals = [float(line[0]["top"]) for line in line_groups(words)
                  if float(line[0]["top"]) > top + 4
                  and any(label in "".join(word["text"] for word in line) for label in ("金额合计", "价税合计"))]
        if totals:
            return top, min(totals), False
        footers = [float(word["top"]) for word in words if float(word["top"]) > top + 4
                   and any(fragment in word["text"] for fragment in ("备注", "开票人"))]
        return top, min(footers, default=height), True


ITEM_HEADINGS = {
    "name": ("项目名称", "商品名称", "货物或应税劳务、服务名称"),
    "spec": ("规格型号", "规格"),
    "unit": ("单位",),
    "quantity": ("数量",),
    "price": ("单价",),
    "amount": ("不含税金额", "未税金额", "金额"),
    "rate": ("税率/征收率", "税率", "征收率"),
    "tax": ("税额",),
    "item_code": ("项目编码",),
    "plate": ("车牌号",),
    "vehicle": ("车型", "类型"),
    "from_date": ("通行日期起",),
    "to_date": ("通行日期止",),
    "standard": ("标准",),
    "remark": ("备注",),
}
GOODS_LAYOUT = ("name", "spec", "unit", "quantity", "price", "amount", "rate", "tax")
FALLBACK_BOUNDARIES = (.185, .315, .415, .50, .64, .75, .875)
ROW_TOLERANCE = 3.3
EMPTY_TAX_MARKERS = re.compile(r"[*＊—–－-]+\Z")


def column_ranges(layout, boundaries):
    return dict(zip(layout, zip((0, *boundaries), (*boundaries, 1.01))))


def item_columns(words, width, top, *, fiscal_toll=False):
    """Locate columns by the printed labels in their actual horizontal order."""
    header = sorted(
        (word for word in words if abs(float(word["top"]) - (top - 4)) <= 3),
        key=lambda word: float(word["x0"]),
    )
    chars = []
    for word in header:
        positions = word.get("chars") or (word,)
        chars.extend((char, glyph) for glyph in positions
                     for char in unicodedata.normalize("NFKC", glyph["text"]) if not char.isspace())
    text = "".join(char for char, _ in chars)
    found = []
    occupied = set()
    for field, labels in ITEM_HEADINGS.items():
        for label in labels:
            start = text.find(label)
            indices = range(start, start + len(label))
            if start >= 0 and occupied.isdisjoint(indices):
                occupied.update(indices)
                found.append((start, field, float(chars[start][1]["x0"]), float(chars[indices[-1]][1]["x1"])))
                break
    found.sort()
    layout = tuple(field for _, field, _, _ in found)
    # Some passenger invoices omit columns. Read the visible lanes and leave
    # missing tax blank unless the receipt provides affirmative no-tax evidence.
    if {"name", "amount"} <= set(layout) and (fiscal_toll or len(layout) >= 3):
        centers = [(left + right) / (2 * width) for _, _, left, right in found]
        if any(right - left < .025 for left, right in zip(centers, centers[1:])):
            return column_ranges(GOODS_LAYOUT, FALLBACK_BOUNDARIES)
        boundaries = [(left + right) / 2 for left, right in zip(centers, centers[1:])]
        if layout[:2] == ("name", "spec"):
            boundaries[0] = max(boundaries[0], found[1][2] / width - .01)
        return column_ranges(layout, boundaries)
    return column_ranges(GOODS_LAYOUT, FALLBACK_BOUNDARIES)


def numeric_column(words, width, low, high, *, raw=False):
    lane = sorted((word for word in words if low <= center(word, width) < high),
                  key=lambda word: float(word["x0"]))
    tokens = [word.get("raw_text", word["text"]) if raw else word["text"] for word in lane]
    return " ".join(token.strip() for token in tokens if token.strip())


def single_numeric(value):
    value = re.sub(r"^[¥￥]\s*", "", value)
    model = r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
    if not re.fullmatch(rf"(?:[-+]?{model}|\({model}\))", value):
        return None
    return numeric(value)


NUMERIC_GLYPHS = re.compile(r"[¥￥0-9,.%+\-]+\Z")
NUMERIC_FRAGMENT = re.compile(r"[¥￥]?[-+]?\d[\d,]*(?:\.\d+)?%?\Z")


def split_numeric_word(word, width, boundaries):
    if not word.get("chars") or not NUMERIC_GLYPHS.fullmatch(word["text"]):
        return (word,)
    x0, x1 = word["x0"] / width, word["x1"] / width
    if not any(x0 < boundary < x1 for boundary in boundaries):
        return (word,)
    glyphs = sorted(word["chars"], key=lambda glyph: glyph["x0"])
    groups = [[glyphs[0]]]
    for left, right in zip(glyphs, glyphs[1:]):
        if (right["x0"] - left["x1"] >= max(.65, .15 * (left["x1"] - left["x0"]))
                and bisect_right(boundaries, center(left, width)) != bisect_right(boundaries, center(right, width))):
            groups.append([])
        groups[-1].append(right)
    if len(groups) == 1:
        return (word,)
    fragments = []
    for group in groups:
        raw = "".join(glyph["text"] for glyph in group)
        value = unicodedata.normalize("NFKC", raw)
        if (not NUMERIC_FRAGMENT.fullmatch(value) or
                bisect_right(boundaries, center(group[0], width)) != bisect_right(boundaries, center(group[-1], width))):
            return (word,)
        fragments.append(dict(word, raw_text=raw, text=value, x0=group[0]["x0"], x1=group[-1]["x1"],
                              joined_numeric=word["raw_text"]))
    return fragments


def extract_lines(words, width, height, page_number, *, geometry=None, fiscal_toll=False):
    if geometry is None:
        region = item_region(words, width, height)
        columns = item_columns(words, width, region[0], fiscal_toll=fiscal_toll) if region else None
    else:
        region, columns = geometry
    if region is None:
        return (), True
    top, bottom, uncertain = region
    name_start, name_end = columns["name"]
    specification = columns.get("spec", (0, 0))
    unit_range = columns.get("unit", (0, 0))
    amount_range = columns["amount"]
    quantity_range = columns.get("quantity", (0, 0))
    price_range = columns.get("price", (0, 0))
    rate_range = columns.get("rate", (0, 0))
    tax_range = columns.get("tax", (0, 0))
    numeric_boundaries = tuple(sorted({boundary for key, bounds in columns.items()
                                       if key in {"quantity", "price", "amount", "rate", "tax"}
                                       for boundary in bounds if 0 < boundary < 1}))
    body = [fragment for word in words if top <= float(word["top"]) < bottom
            for fragment in split_numeric_word(word, width, numeric_boundaries)]

    def name_word(word):
        # Fiscal receipts reserve a project-code column before the item name.
        # A left-aligned name near the divider is best located by its center.
        position = center(word, width) if "item_code" in columns else float(word["x0"]) / width
        return name_start <= position < name_end

    anchors = []
    for line in line_groups(body, tolerance=ROW_TOLERANCE):
        amount = numeric_column(line, width, *amount_range)
        tax = numeric_column(line, width, *tax_range)
        quantity = numeric_column(line, width, *quantity_range)
        left = "".join(word["text"] for word in line if name_word(word))
        product = bool(left.strip() and not re.fullmatch(r"[\d\s.,\-+]+", left))
        explicit_item = bool(re.match(r"^\s*[*＊][^*＊]+[*＊]", left))
        amount_words = [word for word in line if amount_range[0] <= center(word, width) < amount_range[1]
                        and single_numeric(word["text"]) is not None
                        and (not {"¥", "￥"} & set(word["text"])
                             or fiscal_toll and float(word["top"]) < bottom - 4)]
        if amount_words or explicit_item or (product and any(single_numeric(value) is not None for value in (tax, quantity))):
            anchor = amount_words[-1] if amount_words else line[0]
            anchors.append((float(anchor["top"]), amount, numeric_column(line, width, *amount_range, raw=True)))

    results = []
    for index, (row_top, amount, raw_amount) in enumerate(anchors):
        # A wrapped specification belongs to its preceding item until the next row anchor.
        next_top = anchors[index + 1][0] if index + 1 < len(anchors) else bottom + 2.5
        segment = [word for word in body if row_top - 3.5 <= float(word["top"]) < next_top - 2.5]
        same_line = [word for word in segment if abs(float(word["top"]) - row_top) <= ROW_TOLERANCE]
        names = join_word_lines([word for word in segment if name_word(word)])
        specs = join_word_lines([word for word in segment
                                 if specification[0] * width <= float(word["x0"]) < specification[1] * width])
        amount_excl = single_numeric(amount)
        # Strings such as FT2 can be the end of a wrapped product name.
        # Only text printed in the specification lane goes into the model.
        raw_name = " ".join(names).strip()
        package = recognized_package_unit(column(same_line, width, *unit_range))
        quantity = single_numeric(numeric_column(same_line, width, *quantity_range))
        unit_price = numeric_column(same_line, width, *price_range)
        rate = numeric_column(same_line, width, *rate_range)
        tax = numeric_column(same_line, width, *tax_range)
        not_applicable = fiscal_toll and "tax" not in columns
        rate_mark = compact(rate)
        tax_mark = compact(tax)
        marked_no_tax = rate_mark in NO_TAX_LABELS or (not rate_mark and tax_mark in NO_TAX_LABELS)
        tax_amount = single_numeric(tax)
        if not_applicable or marked_no_tax and (not tax_mark or tax_mark in NO_TAX_LABELS or EMPTY_TAX_MARKERS.fullmatch(tax_mark)):
            tax_amount = Decimal(0)
        raw = {"name": raw_name, "specification": " ".join(specs).strip(),
               "unit": column(same_line, width, *unit_range, raw=True),
               "quantity": numeric_column(same_line, width, *quantity_range, raw=True),
               "unit_price": numeric_column(same_line, width, *price_range, raw=True),
               "amount_excl": raw_amount, "tax_rate": numeric_column(same_line, width, *rate_range, raw=True),
               "tax_amount": numeric_column(same_line, width, *tax_range, raw=True),
               "quantity_source": "pdf_text" if quantity is not None else "system_default",
               "unit_source": "pdf_text" if package else "system_default"}
        if not_applicable:
            raw["tax_amount_source"] = "fiscal_toll_without_tax_column"
        elif marked_no_tax and tax_amount == 0:
            raw["tax_amount_source"] = "printed_no_tax"
        joined = list(dict.fromkeys(word["joined_numeric"] for word in same_line if "joined_numeric" in word))
        if joined:
            raw["joined_numeric_words"] = " | ".join(joined)
        results.append(InvoiceLine(page_number, raw_name, strip_invoice_tax_prefix(raw_name), raw["specification"],
                                   package, quantity, single_numeric(unit_price), amount_excl, rate,
                                   tax_amount, raw))
    return tuple(results), uncertain or not results
