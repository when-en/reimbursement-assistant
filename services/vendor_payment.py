"""Read seller bank details from explicitly labelled invoice text."""
import re
import unicodedata

from reimbursement_automation import line_groups


BANK = r"开户银行(?:名称)?|开户行(?:名称)?"
ACCOUNT = r"银行(?:账号|帐号|账户)|开户(?:账号|帐号)|收款(?:账号|帐号)|账号|帐号"
LABELS = re.compile(
    rf"(?P<party>销售方|销方|卖方|收款方|购买方|购方|买方|付款方)?"
    rf"(?:(?P<bank>{BANK})|(?P<account>{ACCOUNT})|"
    r"银行行号|开户行行号|联行号|纳税人识别号|统一社会信用代码|税号|地址|电话|名称|备注|开票人|收款人|复核):"
)


def _fields(lines, *, seller_header=False):
    banks, accounts = set(), set()
    carry_seller_bank = False
    for raw in lines:
        line = "".join(unicodedata.normalize("NFKC", raw).split())
        labels = list(LABELS.finditer(line))
        seller = seller_header or (
            carry_seller_bank and bool(labels) and labels[0].start() == 0 and labels[0]["account"] is not None
        )
        carry_seller_bank = False
        for index, match in enumerate(labels):
            if match["party"]:
                seller = match["party"] in {"销售方", "销方", "卖方", "收款方"}
            stop = labels[index + 1].start() if index + 1 < len(labels) else len(line)
            value = re.split(r"[;。|]", line[match.end():stop], maxsplit=1)[0].strip(",:")
            if seller and match["bank"] and re.search(r"[\u3400-\u9fff]", value):
                banks.add(value)
                carry_seller_bank = bool(match["party"])
            elif match["account"]:
                if seller and re.fullmatch(r"[0-9]+", value):
                    accounts.add(value)
                carry_seller_bank = False
    return banks, accounts


def extract_seller_payment(text, header_words, width):
    right = [word for word in header_words if word["x0"] >= width / 2]
    lines = ["".join(word["text"] for word in group) for group in line_groups(right)]
    header_banks, header_accounts = _fields(lines, seller_header=True)
    labelled_banks, labelled_accounts = _fields(text.splitlines())
    return {"banks": sorted(header_banks | labelled_banks), "accounts": sorted(header_accounts | labelled_accounts)}


def stored_seller_payment(raw_fields):
    """Read evidence from all confirmed pages. Legacy stored hints remain readable."""
    banks, accounts = set(), set()
    for raw in raw_fields.get("pages") or (raw_fields,):
        evidence = raw.get("seller_payment")
        if evidence is not None:
            banks.update(evidence["banks"])
            accounts.update(evidence["accounts"])
        else:
            if raw.get("seller_bank_hint"):
                banks.add(raw["seller_bank_hint"])
            if raw.get("seller_account_hint"):
                accounts.add(raw["seller_account_hint"])
    return banks, accounts


def has_seller_payment_evidence(raw_fields):
    return all("seller_payment" in raw for raw in raw_fields.get("pages") or (raw_fields,))
