STYLE = """
QMainWindow, QWidget#workspace, QDialog { background: #f7f9fc; color: #202e40; }
QLabel { color: #202e40; }
QFrame#navigation { background: #eaf1f8; border: none; border-right: 1px solid #d8e3ef; }
QLabel#brand { color: #224d79; font-size: 20px; font-weight: 700; padding: 0 0 0 10px; }
QPushButton#navButton {
    background: transparent; color: #354d66; border: 1px solid transparent;
    border-left-width: 3px; border-radius: 6px;
    text-align: left; padding: 9px 10px; font-weight: 600;
}
QPushButton#navButton:hover { background: #e0ebf6; }
QPushButton#navButton:checked {
    background: #d9e9f9; color: #174d83; border-left-color: #4b83ba;
}
QPushButton#navButton:focus { border-color: #5584b0; }
QLabel#pageTitle { font-size: 26px; font-weight: 700; }
QLabel#sectionTitle, QLabel#dialogTitle { font-size: 16px; font-weight: 700; }
QLabel#metricLabel, QLabel#muted { color: #50637a; }
QLabel#metricValue { font-size: 21px; font-weight: 700; }
QFrame#metricCard { background: white; border: 1px solid #d7e2ed; border-radius: 8px; }
QPushButton {
    padding: 6px 12px; border: 1px solid #c8d5e3; border-radius: 6px;
    background: white; color: #29425e; min-height: 18px;
}
QPushButton:hover { background: #eef5fc; border-color: #a9c1d9; }
QPushButton:focus { border-color: #4a7fb5; }
QPushButton:disabled { background: #f0f3f6; color: #687a8e; border-color: #dce4ec; }
QPushButton[primary="true"] {
    background: #2d649c; border-color: #2d649c; color: white; font-weight: 700;
}
QPushButton[primary="true"]:hover:enabled { background: #245784; border-color: #245784; }
QPushButton[primary="true"]:disabled { background: #f0f3f6; color: #687a8e; border-color: #dce4ec; }
QPushButton[primary="true"]:focus { border-color: #163d66; }
QLineEdit, QComboBox {
    border: 1px solid #b0c0d1; border-radius: 5px; background: white;
    padding: 4px 7px; min-height: 21px;
}
QLineEdit:focus, QComboBox:focus { border-color: #4a7fb5; }
QLineEdit:disabled { background: #edf2f7; }
QLabel#formError { color: #a72f31; }
QTabWidget::pane {
    background: white; border: 1px solid #d7e2ed; border-radius: 7px;
}
QTabBar::tab {
    color: #50637a; border: 1px solid transparent; border-bottom-width: 2px;
    padding: 6px 14px; min-width: 46px; font-weight: 600;
}
QTabBar::tab:hover { background: #eef5fc; }
QTabBar::tab:selected { color: #174d83; border-bottom-color: #4b83ba; }
QTableWidget {
    background: white; alternate-background-color: #f6f9fc; color: #202e40;
    border: 1px solid #d7e2ed; border-radius: 6px;
    selection-background-color: #dfedfb; selection-color: #193f66;
}
QHeaderView::section {
    background: #eef4fa; color: #344b63; font-weight: 600;
    border: none; border-bottom: 1px solid #d7e2ed; padding: 7px;
}
QTableWidget::item { padding: 0 6px; }
QStatusBar { background: #f1f5f9; color: #50637a; }
"""
