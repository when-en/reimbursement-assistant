"""Confirmed anchors and versions for the shared personal advance materials."""
from config.expense_template import WORD_TEMPLATE_SHA256


EXCEL_TEMPLATE_SHA256 = "1f4a9b2f138d71d9862091a2fdadff53d5f0fcde1f277da8797112c28d10840c"
VERIFY_TEMPLATES = {
    "word": (WORD_TEMPLATE_SHA256, "报销汇总单.doc"),
    "excel": (EXCEL_TEMPLATE_SHA256, "自购模板.xlsx"),
}
BUNDLED_TEMPLATES = {
    "word": ("17f91536331aa41817fa7deb99f54a450b19634b0f484d8e593e87355c51eaba", "报销汇总单.docx"),
    "excel": ("267317c5c548fef5c3fc42c9b11eb8c86c52394652a2311c59ff6826bc82a1a6", "自购模板.xlsx"),
}
BANK_OPTIONS = {
    "建行": ("建行", "建设银行", "中国建设银行", "中国建设银行股份有限公司"),
    "农行": ("农行", "农业银行", "中国农业银行", "中国农业银行股份有限公司"),
    "中信": ("中信", "中信银行", "中信银行股份有限公司"),
    "工行": ("工行", "工商银行", "中国工商银行", "中国工商银行股份有限公司"),
    "中行": ("中行", "中国银行", "中国银行股份有限公司"),
}
COMMITMENTS = ("*本人承诺：不重复报销发票，并承担相应责任；",
               "*本人承诺：以上业务真实且与项目相关，并承担相应责任。")
PAYMENT_CELLS = {
    "name": (13, 3, "姓名"),
    "employee_id": (13, 2, "工（学）号"),
    "account": (13, 4, "银行"),
    "transfer": (13, 5, "转卡金额"),
}
TOTAL_ANCHOR = (11, 1, "合计人民币（大写）")
TOTAL_CELL = (11, 2)
VENDOR_LABELS = ("名称：", "销方开户银行:", "银行账号: ")
VENDOR_FIRST_PARAGRAPH = 3
