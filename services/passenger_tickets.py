"""Extract the labelled fields on railway and airline e-invoices."""

from datetime import date
import re

from core.invoices import Candidate, InvoiceLine
from reimbursement_automation import line_groups
from services.invoice_lines import numeric


RAIL = "铁路电子客票"
AIR = "航空运输电子客票行程单"
_TITLE = re.compile(r"电子发票\((铁路电子客票|航空运输电子客票行程单)\)")
_MONEY = r"(?:[-+]?\s*[¥￥]?|[¥￥]\s*[-+]?)\s*(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?"
_DATE = r"([0-9]{4})\s*(?:年|[-/.])\s*([0-9]{1,2})\s*(?:月|[-/.])\s*([0-9]{1,2})\s*日?"
_RAIL_PRICE = ("票价", "退票费", "改签费")
_AIR_FIELDS = {
    "票价": "fare", "燃油附加费": "fuel_surcharge", "增值税税率": "tax_rate",
    "增值税税额": "vat", "民航发展基金": "civil_aviation_fund", "其他税费": "other_fees", "合计": "total",
}
_BUYER_TAX_LABELS = (
    "购买方统一社会信用代码/纳税人识别号", "统一社会信用代码/纳税人识别号",
    "购买方统一社会信用代码", "统一社会信用代码",
)
_PARTY_LABELS = (
    *_BUYER_TAX_LABELS, "购买方名称", "填开单位", "填开日期", "开票日期", "销售单位代号",
)


def passenger_kind(header: str) -> str:
    match = _TITLE.search(header[:180])
    return match[1] if match else ""


def _unique(values):
    values = set(values) - {""}
    return next(iter(values)) if len(values) == 1 else ""


def _after(labels, pattern, rows):
    expression = rf"(?<!\w){_label_pattern(labels)}\s*({pattern})"
    return _unique(match[1].strip() for row in rows for match in re.finditer(expression, row))


def _label_pattern(labels):
    captions = "|".join(re.escape(label).replace("/", "[/／]") for label in labels)
    return rf"(?:{captions})\s*[:：]"


def _money(value):
    return numeric(value) if re.fullmatch(_MONEY, value) else None


def _air_amounts(rows, width):
    for heading, values in zip(rows, rows[1:]):
        cells = [word for word in heading if word["text"] in _AIR_FIELDS]
        if {word["text"] for word in cells} >= {"票价", "增值税税额", "合计"} and (
                0 < values[0]["top"] - heading[0]["top"] <= 28):
            amounts = {}
            for index, word in enumerate(cells):
                caption = word["text"]
                right = cells[index + 1]["x0"] - 2 if index + 1 < len(cells) else width
                in_cell = [value["text"] for value in values if word["x0"] - 2 <= value["x0"] < right]
                value = " ".join(in_cell)
                if (caption == "增值税税率" and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?%", value)
                        or caption != "增值税税率" and _money(value) is not None):
                    amounts[_AIR_FIELDS[caption]] = value
            return amounts
    return {}


def read_passenger_ticket(words, width, page, kind) -> Candidate:
    groups = line_groups(words, tolerance=3.3)
    rows = [" ".join(word["text"] for word in row) for row in groups]
    raw_rows = [" ".join(word["raw_text"] for word in row) for row in groups]
    # The current number is in the header. A replacement ticket can also print the original number below.
    header = [line for group, line in zip(groups, rows) if group[0]["top"] <= groups[0][0]["top"] + 105]
    number = _after(("发票号码",), r"[0-9]{20}(?![0-9A-Za-z])", header)
    date_text = _after(("填开日期", "开票日期"), _DATE + r"(?![0-9])", rows if kind == AIR else header)
    issued = re.fullmatch(_DATE, date_text)
    issued_date = ""
    if issued:
        try:
            issued_date = date(*map(int, issued.groups())).isoformat()
        except ValueError:
            pass
    party_label = r"\s*" + _label_pattern(_PARTY_LABELS)
    party_value = rf"(?!{party_label})\S.*?(?={party_label}|$)"
    buyer = _after(("购买方名称",), party_value, raw_rows)
    buyer_tax = _after(_BUYER_TAX_LABELS, r"[A-Za-z0-9]{15,20}(?![A-Za-z0-9])", raw_rows)
    seller = _after(("填开单位",), party_value, raw_rows) if kind == AIR else ""
    items = ()
    printed_excl = None
    if kind == AIR:
        evidence = _air_amounts(groups, width)
        for label, key in _AIR_FIELDS.items():
            if key not in evidence and key != "tax_rate":
                value = _after((label,), _MONEY + r"(?![0-9.,])", rows)
                if _money(value) is not None:
                    evidence[key] = value
        total, printed_tax = (_money(evidence.get(key, "")) for key in ("total", "vat"))
        detail = ("已读取航空电子行程单的票面合计，未税金额待核对。" if total is not None
                  else "识别为航空电子行程单，合计栏待核对。")
    else:
        fare = _after(_RAIL_PRICE, _MONEY + r"(?:\s*元)?(?![0-9.,])", rows)
        base = _after(("金额", "不含税金额"), _MONEY + r"(?![0-9.,])", rows)
        tax = _after(("税额",), _MONEY + r"(?![0-9.,])", rows)
        rate = _after(("税率",), r"[0-9]+(?:\.[0-9]+)?%", rows)
        evidence = {"fare": fare, "printed_excl": base, "vat": tax, "tax_rate": rate}
        total = _money(fare.removesuffix("元").strip())
        printed_excl, printed_tax = _money(base), _money(tax)
        detail = ("已读取铁路电子客票的票面金额，未税金额或税额待核对。" if total is not None
                  else "识别为铁路电子客票，票价栏待核对。")
        if total is not None and printed_excl is not None and printed_tax is not None:
            items = (InvoiceLine(page, "铁路电子客票", "铁路旅客运输", "", "", None, None,
                                 printed_excl, rate, printed_tax, dict(evidence, name_source="ticket_type")),)
            detail = ""
    return Candidate(
        page, page, "recognized" if number and total is not None and items else "partial", detail,
        invoice_type=kind, number=number, issued_date=issued_date, seller_name=seller, buyer_name=buyer,
        buyer_tax_id=buyer_tax, amount_excl=printed_excl, tax_amount=printed_tax, total_amount=total,
        identity_reliable=bool(number), items=items, printed_excl=printed_excl, printed_tax=printed_tax,
        raw_fields={"passenger_amounts": evidence, "buyer_name": buyer, "buyer_tax_id": buyer_tax},
    )
