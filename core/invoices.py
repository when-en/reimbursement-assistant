from dataclasses import dataclass, field
from decimal import Decimal
import re
import unicodedata


FISCAL_TOLL_TYPE = "收费公路通行费财政票据"
NO_TAX_LABELS = frozenset({"免税", "不征税"})


def compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).upper()


def decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def amount_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if value.is_finite() and abs(value) < Decimal("1e22") and value == value.quantize(Decimal("0.01")):
        return format(value, ".2f")
    return decimal_text(value)


@dataclass(frozen=True)
class InvoiceLine:
    source_page: int
    raw_name: str
    product_name: str
    specification: str
    unit: str
    quantity: Decimal | None
    unit_price: Decimal | None
    amount_excl: Decimal | None
    tax_rate: str
    tax_amount: Decimal | None
    raw_fields: dict[str, str] = field(default_factory=dict)
    product_category: str = ""
    cas_number: str = ""
    capacity: Decimal | None = None
    capacity_unit: str = ""
    note: str = ""


@dataclass(frozen=True)
class Candidate:
    page_start: int
    page_end: int
    status: str
    detail: str = ""
    invoice_type: str = ""
    number: str = ""
    code: str = ""
    issued_date: str = ""
    seller_name: str = ""
    seller_tax_id: str = ""
    buyer_name: str = ""
    buyer_tax_id: str = ""
    amount_excl: Decimal | None = None
    tax_amount: Decimal | None = None
    total_amount: Decimal | None = None
    identity_reliable: bool = False
    items: tuple[InvoiceLine, ...] = ()
    printed_excl: Decimal | None = None
    printed_tax: Decimal | None = None
    layout_uncertain: bool = False
    raw_fields: dict = field(default_factory=dict)

    @property
    def digital_number(self) -> str:
        number = compact(self.number)
        return number if re.fullmatch(r"[0-9]{20}", number) and not self.code else ""

    @property
    def identity_key(self) -> str | None:
        if not self.identity_reliable:
            return None
        code, number = compact(self.code), compact(self.number)
        if self.invoice_type == FISCAL_TOLL_TYPE:
            if re.fullmatch(r"[0-9]{8}", code) and re.fullmatch(r"[0-9]{10}", number):
                return f"fiscal-toll:{code}:{number}"
            return None
        if self.digital_number:
            return f"digital:{self.digital_number}"
        if re.fullmatch(r"[0-9]{10}|[0-9]{12}", code) and re.fullmatch(r"[0-9]{8}", number):
            return f"legacy:{code}:{number}"
        return None


@dataclass(frozen=True)
class Recognition:
    status: str
    detail: str = ""
    page_count: int | None = None
    records: tuple[Candidate, ...] = ()


@dataclass(frozen=True)
class Attempt:
    id: int
    import_id: int
    input_name: str
    status: str
    storage_name: str | None
    expected_digest: str | None = None


@dataclass
class Progress:
    total_files: int
    processed_files: int = 0
    invoices: int = 0
    recognized: int = 0
    partial: int = 0
    failed: int = 0
    suspected: int = 0
    confirmed: int = 0
    review: int = 0
    current_name: str = ""
    errors: list[str] = field(default_factory=list)
