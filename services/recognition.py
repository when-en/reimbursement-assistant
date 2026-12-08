"""Independent desktop extraction, reusing the legacy geometry and field readers."""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
import re
from threading import Event
import unicodedata

import pdfplumber
from PIL import Image
from pdfplumber.page import Page
from pdfplumber.utils.text import WordExtractor

from core.invoices import Candidate, FISCAL_TOLL_TYPE, Recognition, compact
from core.invoice_validation import check_amount, name_key, tax_key
from reimbursement_automation import ReimbursementError, find_invoice_total, find_party_value, line_groups
from services.invoice_lines import center, extract_lines, item_columns, item_region, numeric
from services.passenger_tickets import passenger_kind, read_passenger_ticket
from services.vendor_payment import extract_seller_payment, stored_seller_payment
from storage.invoice_files import ImportStopped


NUMBER = re.compile(r"发票号码\s*[:：]?\s*([0-9]{8,20})(?![0-9])")
CODE = re.compile(r"发票代码\s*[:：]?\s*([0-9]{12}|[0-9]{10})(?![0-9])")
ISSUED = re.compile(r"开票日期\s*[:：]?\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
ISSUED_ISO = re.compile(r"开票日期\s*[:：]?\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
PAGE_MARK = re.compile(r"(?:第\s*)?(\d+)\s*页\s*[/／]?\s*共\s*(\d+)\s*页|第\s*(\d+)\s*/\s*(\d+)\s*页")
CONTINUATION = re.compile(r"续页|销货清单|发票清单|应税劳务.{0,8}清单")
TAX_LABELS = ("统一社会信用代码/纳税人识别号", "纳税人识别号", "统一社会信用代码")


def _numbers(words):
    numbers = set()
    for label in words:
        if label["text"].strip().rstrip(":：").strip() != "发票号码":
            continue
        matches = {word["text"] for word in words
                   if float(word["x0"]) >= float(label["x1"]) - 1
                   and abs(float(word["top"]) - float(label["top"])) <= 4
                   and re.fullmatch(r"[0-9]{8,20}", word["text"])}
        if len(matches) == 1:
            numbers.update(matches)
    return numbers


def _party_words(words, width, top):
    header = [word for word in words if float(word["top"]) < top - 5]
    additions = []
    for side in (False, True):
        for line in line_groups([word for word in header if (float(word["x0"]) >= width / 2) == side],
                                tolerance=2.5):
            for left, right in zip(line, line[1:]):
                if (left["text"].strip(), right["text"].strip()) != ("名", "称"):
                    continue
                if float(right["x0"]) - float(left["x1"]) <= .025 * width:
                    additions.append(dict(left, text="名称", x1=right["x1"]))
    return [*header, *additions]


def _party_tax(words, width, right):
    for label in TAX_LABELS:
        result = find_party_value(words, width, label, right_side=right)
        if result:
            return result
    return ""


def _printed_amounts(words, width, region, columns):
    if region is None or region[2]:
        return None, None
    footer = region[1]
    line = [word for word in words
            if abs(float(word["top"]) - footer) <= (4 if word["text"].startswith(("¥", "￥")) else 2.5)]
    if any("价税合计" in word["text"] for word in line):
        return None, None
    values = []
    for minimum, maximum in (columns["amount"], columns.get("tax", (0, 0))):
        tokens = [word["text"] for word in line if minimum <= center(word, width) < maximum
                  and re.fullmatch(r"[¥￥]?\s*[-+]?\d[\d,]*(?:\.\d+)?", word["text"])]
        values.append(numeric(tokens[0]) if len(tokens) == 1 else None)
    return values[0], values[1]


@dataclass(frozen=True)
class _Page:
    candidate: Candidate
    marker: tuple[int, int] | None = None


def _sum_known(items, field):
    values = [getattr(item, field) for item in items]
    return sum(values, Decimal(0)) if values and all(value is not None for value in values) else None


def _classify(candidate: Candidate) -> Candidate:
    if candidate.items:
        candidate = replace(candidate, amount_excl=candidate.printed_excl if candidate.printed_excl is not None
                            else _sum_known(candidate.items, "amount_excl"),
                            tax_amount=candidate.printed_tax if candidate.printed_tax is not None
                            else _sum_known(candidate.items, "tax_amount"))
    if candidate.status in {"ocr", "failed", "review"}:
        return candidate
    incomplete = (
        candidate.identity_key is None
        or candidate.total_amount is None
        or not all((candidate.issued_date, candidate.seller_name, candidate.buyer_name))
        or any(not item.product_name or item.amount_excl is None or item.tax_amount is None
               for item in candidate.items)
    )
    return replace(candidate, status="partial" if incomplete else "recognized")


def _page_text(page):
    options = dict(x_tolerance=1.5, y_tolerance=2)
    if isinstance(page, Page):
        # The text map and ordered words use the exact same extraction settings.
        wordmap = WordExtractor(**options).extract_wordmap(page.chars)
        text = wordmap.to_textmap(presorted=True, layout_bbox=page.bbox,
                                  layout_width=page.width, layout_height=page.height,
                                  y_tolerance=options['y_tolerance'])
        return text.as_string, wordmap.tuples
    return page.extract_text(**options) or "", None


def _label_value(words, caption, *, raw=False):
    for row in line_groups(words, tolerance=3.3):
        line = "".join(word["raw_text"] if raw else word["text"] for word in row)
        match = re.match(rf"\s*{re.escape(caption)}\s*(?:\([^)]*\)|（[^）]*）)?\s*[:：]\s*(.+?)"
                         r"(?=\s*(?:复核人|收款人|开票人)\s*[:：]|$)", line)
        if match:
            return match[1].strip()
    return ""


def _read_fiscal_toll(words, width, height, text, number, issued_date):
    region = item_region(words, width, height)
    columns = item_columns(words, width, region[0], fiscal_toll=True) if region else None
    items, uncertain = extract_lines(words, width, height, number, geometry=(region, columns), fiscal_toll=True)
    header = [word for word in words if region and float(word["top"]) < region[0] - 5]
    payers = [word for word in header if word["x0"] < width / 2]
    identifiers = [word for word in header if word["x0"] >= width / 2]
    code = _label_value(identifiers, "票据代码") or _label_value(payers, "票据代码")
    serial = _label_value(identifiers, "票据号码") or _label_value(payers, "票据号码")
    payment_rows = [word for word in words if region and float(word["top"]) > region[1]]
    buyer = _label_value(payers, "交款人", raw=True)
    buyer_tax = _label_value(payers, "交款人统一社会信用代码")
    seller = _label_value(payment_rows, "收款单位", raw=True)
    total = None
    if region:
        try:
            total = find_invoice_total([word for word in words if float(word["top"]) >= region[1] - 4], text, width)
        except ReimbursementError:
            pass
    verified_layout = bool(columns and "tax" not in columns and items and not uncertain
                           and all(item.product_name for item in items))
    candidate = Candidate(
        number, number, "recognized" if verified_layout else "review",
        "" if verified_layout else "通行费财政票据的项目表边界或栏位待核对。",
        invoice_type=FISCAL_TOLL_TYPE, number=compact(serial), code=compact(code), issued_date=issued_date,
        seller_name=seller, buyer_name=buyer, buyer_tax_id=buyer_tax, total_amount=total,
        identity_reliable=bool(code and serial), items=items, layout_uncertain=not verified_layout,
    )
    return _Page(_classify(candidate)), False


def _read_page(page, path: Path, number: int) -> tuple[_Page | None, bool]:
    raw_text, word_tuples = _page_text(page)
    text = unicodedata.normalize("NFKC", raw_text)
    if not text.strip():
        return _Page(Candidate(number, number, "ocr", "没有可提取的文字层，需要 OCR 或人工补录。")), False

    joined = compact(text)
    passenger = passenger_kind(joined)
    fiscal_toll = FISCAL_TOLL_TYPE in joined[:140] and "票据号码" in joined and "交款人" in joined
    continuation = bool(CONTINUATION.search(joined))
    has_number = "发票号码" in joined or "发票代码" in joined
    has_total = "价税合计" in joined
    has_item_heading = "项目名称" in joined or "商品名称" in joined
    titled = "电子发票" in joined or "增值税" in joined and "发票" in joined
    recognizable_layout = (has_number and (has_total or has_item_heading or titled)
                           or titled and (has_total or has_item_heading) or has_total and has_item_heading)
    if not (recognizable_layout or has_number or continuation or fiscal_toll or passenger):
        if len(joined) < 60 and not has_number and not continuation:
            full_page_image = any(
                image["width"] * image["height"] >= float(page.width) * float(page.height) * .65
                for image in page.images
            )
            if full_page_image:
                return _Page(Candidate(number, number, "ocr", "页面以图片为主且文字层不足。")), False
        return None, False

    codes = sorted(set(CODE.findall(text)))
    invoice_code = codes[0] if len(codes) == 1 else ""
    issued = ISSUED.search(text) or ISSUED_ISO.search(text)
    issued_date = ""
    if issued:
        try:
            issued_date = date(*map(int, issued.groups())).isoformat()
        except ValueError:
            pass
    match = PAGE_MARK.search(text)
    marker = tuple(int(value) for value in match.groups() if value) if match else None
    if word_tuples is None:
        raw_words = page.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False, use_text_flow=False)
    else:
        raw_words = [dict(word, chars=characters) for word, characters in word_tuples]
    words = [dict(word, text=unicodedata.normalize("NFKC", word["text"]),
                  raw_text=word["text"]) for word in raw_words]
    width, height = float(page.width), float(page.height)
    if fiscal_toll:
        return _read_fiscal_toll(words, width, height, text, number, issued_date)
    region = item_region(words, width, height)
    if passenger and not (region and has_total):
        return _Page(read_passenger_ticket(words, width, number, passenger)), False
    header_top = region[0] if region else height
    numbers = sorted(set(NUMBER.findall(text)) | _numbers(
        [word for word in words if float(word["top"]) < header_top - 5]))
    invoice_number = numbers[0] if len(numbers) == 1 else ""
    # Keep the original characters in buyer values so strict matching remains intact.
    buyer_words = _party_words([dict(word, text=word["raw_text"].replace("／", "/"))
                                for word in words if float(word["top"]) < header_top - 5], width, header_top)
    seller_words = _party_words(words, width, header_top)
    titles = [word["text"] for word in words if float(word["top"]) < 80 and "发票" in word["text"]
              and "发票号码" not in word["text"] and "发票代码" not in word["text"]]
    buyer_name = find_party_value(buyer_words, width, "名称", right_side=False).lstrip(":： ")
    raw_buyer_tax = _party_tax(buyer_words, width, False)
    buyer_tax = raw_buyer_tax if re.fullmatch(r"[A-Za-z0-9]+", tax_key(raw_buyer_tax)) else ""
    total = None
    try:
        total = find_invoice_total(words, text, width) if has_total else None
    except ReimbursementError:
        pass
    columns = item_columns(words, width, region[0]) if region else None
    items, uncertain = extract_lines(words, width, height, number, geometry=(region, columns))
    base, tax = _printed_amounts(words, width, region, columns)
    if columns and {"plate", "from_date", "to_date"} <= columns.keys() and not find_party_value(
            seller_words, width, "名称", right_side=True):
        # The legacy toll VAT layout prints the seller below the total, on the left.
        footer = [word for word in words if float(word["top"]) > region[1] and word["x0"] < width * .5]
        shifted = [dict(word, x0=word["x0"] + width / 2, x1=word["x1"] + width / 2) for word in footer]
        seller_words = _party_words(shifted, width, height)
    multiple = len(numbers) > 1 or len(codes) > 1
    status = "review" if multiple or not items or not recognizable_layout else "recognized"
    detail = ("同页有多个号码或代码，明细归属需核对。" if multiple else
              "已保留票头，未能可靠定位商品明细。" if not items else
              "已保留商品行，明细边界需核对。" if uncertain else "")
    candidate = Candidate(
        number, number, status, detail, titles[0] if titles else "", invoice_number, invoice_code,
        issued_date, find_party_value(seller_words, width, "名称", right_side=True).lstrip(":： "),
        _party_tax(seller_words, width, True),
        buyer_name, buyer_tax, base, tax, total, bool(invoice_number and not multiple and
                                                       ("发票代码" not in joined or invoice_code)), items,
        base, tax, uncertain or multiple,
        {"invoice_numbers": numbers, "invoice_codes": codes, "issued_date": issued.group(0) if issued else "",
         "buyer_name": buyer_name, "buyer_tax_id": raw_buyer_tax,
         "seller_payment": extract_seller_payment(text, seller_words, width)},
    )
    return _Page(_classify(candidate), marker), continuation


def _same_invoice(first: Candidate, other: Candidate) -> bool:
    return (
        first.identity_key is not None and first.identity_key == other.identity_key
        and (first.issued_date, first.total_amount, compact(first.seller_tax_id), compact(first.seller_name))
        == (other.issued_date, other.total_amount, compact(other.seller_tax_id), compact(other.seller_name))
        and not any(left and right and left != right for left, right in (
            (name_key(first.buyer_name), name_key(other.buyer_name)),
            (tax_key(first.buyer_tax_id), tax_key(other.buyer_tax_id)),
        ))
    )


def _group_pages(pages: list[_Page]) -> list[Candidate]:
    records = []
    index = 0
    while index < len(pages):
        current = pages[index]
        first, marker = current.candidate, current.marker
        if marker and marker[0] == 1 and 1 < marker[1] <= len(pages) - index and first.items:
            group = pages[index:index + marker[1]]
            names = [entry.candidate.buyer_name for entry in group if entry.candidate.buyer_name]
            taxes = [entry.candidate.buyer_tax_id for entry in group if entry.candidate.buyer_tax_id]
            consistent_buyer = len({name_key(name) for name in names}) <= 1 and len({tax_key(tax) for tax in taxes}) <= 1
            if consistent_buyer and all(entry.candidate.items and entry.marker == (offset + 1, marker[1])
                   and entry.candidate.page_start == first.page_start + offset
                   and _same_invoice(first, entry.candidate) for offset, entry in enumerate(group)):
                last = group[-1].candidate
                raw_fields = dict(first.raw_fields, pages=[entry.candidate.raw_fields for entry in group])
                combined = replace(first, page_end=last.page_end, raw_fields=raw_fields,
                                   buyer_name=next(iter(names), ""), buyer_tax_id=next(iter(taxes), ""),
                                   items=tuple(item for entry in group for item in entry.candidate.items),
                                   printed_excl=last.printed_excl, printed_tax=last.printed_tax,
                                   layout_uncertain=any(entry.candidate.layout_uncertain for entry in group))
                if (not combined.layout_uncertain
                        and check_amount(combined).state in {"verified_split", "verified_total"}):
                    records.append(_classify(combined))
                    index += len(group)
                    continue
        if marker and marker[1] > 1:
            first = replace(first, status="review", layout_uncertain=True,
                            detail="票面标注多页，但无法确认完整连续的明细页。")
        records.append(first)
        index += 1
    return records


def recognize(path: Path, stop: Event) -> Recognition:
    if stop.is_set():
        raise ImportStopped()
    if not path.is_file():
        return Recognition("failed", "找不到本机保存的发票原件。")
    if path.suffix.lower() != ".pdf":
        try:
            with Image.open(path) as image:
                image.verify()
        except Exception:
            return Recognition("failed", "图片无法打开，文件可能已损坏。")
        return Recognition("ocr", "图片原件已保存，需要 OCR 或人工补录。", 1)
    pages: list[_Page] = []
    try:
        with pdfplumber.open(path) as pdf:
            count = len(pdf.pages)
            for number, page in enumerate(pdf.pages, 1):
                if stop.is_set():
                    raise ImportStopped()
                try:
                    entry, continuation = _read_page(page, path, number)
                except Exception:
                    entry, continuation = _Page(Candidate(number, number, "failed", "无法读取此页文字层。")), False
                if entry:
                    candidate = entry.candidate
                    if continuation and not candidate.identity_key:
                        candidate = replace(candidate, status="review", layout_uncertain=True,
                                            detail="疑似发票续页或销货清单，未确认主票，已独立保留。")
                    pages.append(replace(entry, candidate=candidate))
    except ImportStopped:
        raise
    except Exception:
        return Recognition("failed", "PDF 无法读取，可能已损坏、加密或被移除。")
    if not count:
        return Recognition("failed", "PDF 中没有可读页面。")
    if not pages:
        return Recognition("non_invoice", "PDF 有文字，但未找到发票标记。", count)
    if len(pages) == count and all(entry.candidate.status == "ocr" for entry in pages):
        return Recognition("ocr", "PDF 无可用的发票文字层，需要 OCR 或人工补录。", count)
    records = tuple(_group_pages(pages))
    statuses = {record.status for record in records}
    status = next(iter(statuses)) if len(statuses) == 1 else "review"
    return Recognition(status, page_count=count, records=records)



def read_seller_payment(path: Path, first: int, last: int, identity_key: str):
    """Read only the pages belonging to a saved invoice, without updating recognition."""
    banks, accounts = set(), set()
    try:
        with pdfplumber.open(path) as pdf:
            for number in range(first, last + 1):
                entry, _ = _read_page(pdf.pages[number - 1], path, number)
                if entry and identity_key and entry.candidate.identity_key == identity_key:
                    found_banks, found_accounts = stored_seller_payment(entry.candidate.raw_fields)
                    banks.update(found_banks)
                    accounts.update(found_accounts)
    except Exception:
        return set(), set()
    return banks, accounts
