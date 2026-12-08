from dataclasses import dataclass, field
from enum import Enum
import re


class AppError(Exception):
    """An error with a message safe to show in the desktop UI."""


class ValidationError(AppError):
    pass


class StorageError(AppError):
    pass


class PaymentMethod(str, Enum):
    PERSONAL_ADVANCE = "personal_advance"
    DIRECT_TO_VENDOR = "direct_to_vendor"

    @property
    def label(self) -> str:
        return {
            PaymentMethod.PERSONAL_ADVANCE: "个人垫付",
            PaymentMethod.DIRECT_TO_VENDOR: "直接汇款给商家",
        }[self]


def mask_card_suffix(suffix: str | None) -> str:
    if suffix is None:
        return ""
    return f"•••• {suffix}" if suffix else "••••"


@dataclass(frozen=True)
class ProfileForm:
    name: str
    employee_student_id: str = ""
    organization: str = ""
    department: str = ""
    phone: str = ""
    bank_name: str = ""
    new_card_number: str = field(default="", repr=False)
    remove_card: bool = False

    def identity_values(self) -> tuple[str, str, str, str, str]:
        name = self.name.strip()
        if not name:
            raise ValidationError("请填写姓名。")
        return (
            name,
            self.employee_student_id.strip(),
            self.organization.strip(),
            self.department.strip(),
            self.phone.strip(),
        )

    def default_account(self, existing_number: str) -> tuple[str, str] | None:
        if self.remove_card:
            return None
        bank_name = self.bank_name.strip()
        entered_number = re.sub(r"[ \t-]", "", self.new_card_number.strip())
        if self.new_card_number.strip() and not re.fullmatch(r"[0-9]+", entered_number):
            raise ValidationError("银行卡号应为数字，可带空格或短横线。")
        number = entered_number or existing_number
        if not bank_name and not number:
            return None
        if not bank_name or not number:
            raise ValidationError("设置默认银行卡时，请同时填写开户银行和银行卡号。")
        return bank_name, number


@dataclass(frozen=True)
class Profile:
    id: int
    name: str
    employee_student_id: str
    organization: str
    department: str
    phone: str
    active: bool
    revision: int
    bank_name: str
    masked_card_number: str


@dataclass(frozen=True)
class ExpenseCategory:
    code: str
    label: str


@dataclass(frozen=True)
class DraftForm:
    title: str
    profile_id: int | None
    payment_method: PaymentMethod | None
    default_expense_code: str | None = None

    def validated_values(self) -> tuple[str, int, str, str | None]:
        title = self.title.strip()
        if not title:
            raise ValidationError("请填写批次名称。")
        if type(self.profile_id) is not int or self.profile_id <= 0:
            raise ValidationError("请选择报销人。")
        if not isinstance(self.payment_method, PaymentMethod):
            raise ValidationError("请选择一种付款方式。")
        return title, self.profile_id, self.payment_method.value, self.default_expense_code


@dataclass(frozen=True)
class Draft:
    id: int
    title: str
    profile_id: int
    profile_name: str
    profile_active: bool
    payment_method: PaymentMethod
    default_expense_code: str | None
    default_expense_label: str
    updated_at: str
