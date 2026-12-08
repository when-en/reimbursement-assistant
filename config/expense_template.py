"""Versioned expense amount mapping for the verified first Word table."""

WORD_TEMPLATE_SHA256 = "e4cc234f8b68696626660c97406445ceaa79130092b0057b1fa1362470c085d2"
EXCLUDED_SELF_PURCHASE_EXPENSES = frozenset({"local_transport", "private_vehicle", "materials_testing"})
NO_SELF_PURCHASE_ITEMS = "本批次的费用项目无需自购备案，没有可导出的 Excel 自购明细。"
# Positions are the one-based Word COM RowIndex and ColumnIndex of the amount cell.
WORD_EXPENSE_AMOUNT_CELLS = {
    "local_transport": (3, 2),
    "office_goods": (4, 2),
    "special_materials": (5, 2),
    "lab_materials": (6, 2),
    "sports_goods": (7, 2),
    "copying": (8, 2),
    "printing": (9, 2),
    "materials_testing": (10, 2),
    "internships": (3, 4),
    "student_activities": (4, 4),
    "communications": (5, 4),
    "postage": (6, 4),
    "private_vehicle": (7, 4),
    "vehicle_repairs": (8, 4),
    "office_equipment_repairs": (9, 4),
    "instrument_repairs": (10, 4),
    "training": (3, 6),
    "hospitality": (4, 6),
    "fixed_assets": (5, 6),
    "banners": (6, 6),
    "other": (7, 6),
}
