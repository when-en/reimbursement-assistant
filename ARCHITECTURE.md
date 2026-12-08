# 报销助手技术架构

## 当前项目结构

```text
报销材料自动化工具_v1/
├── app/
│   ├── __main__.py                 desktop entry and local data directory
│   ├── __init__.py                 desktop version
│   ├── main_window.py              navigation and page actions
│   ├── pages.py                    workbench, drafts, profiles, settings
│   ├── invoice_dialog.py           invoice list, import and QThread
│   ├── invoice_review_dialog.py    preview and manual review workspace
│   ├── invoice_preview.py          Qt viewport and page controls
│   ├── invoice_issue_dialog.py     identity comparison
│   ├── invoice_expense_dialog.py   expense assignment
│   ├── invoice_amount_dialog.py    reconciliation and batch summary
│   ├── dialogs.py                  profile and draft forms
│   ├── widgets.py                  record table and widget constructors
│   └── style.py                    Qt Widgets style
├── core/
│   ├── __init__.py
│   ├── models.py                   records, validation, payment, masking
│   ├── invoices.py                 invoice identity and result models
│   ├── invoice_review.py           review submissions and evidence mapping
│   ├── batch_amounts.py            Decimal evidence and summaries
│   └── formal_invoice.py          structured preflight contract
├── config/
│   └── expense_template.py         verified Word amount positions
├── database/
│   ├── __init__.py
│   ├── connection.py               connection, transaction, initialization
│   ├── migrations.py               schema versions and expense seed
│   ├── repository.py               profile, preference and draft operations
│   ├── invoice_schema.py           v3 schema
│   ├── invoice_review_schema.py    v5 review schema
│   ├── invoice_review_repository.py manual revisions and comparisons
│   ├── invoice_workflow_schema.py  v6 workflow histories
│   ├── invoice_issue_repository.py identity exception decisions
│   ├── invoice_expenses.py         invoice expense assignments
│   ├── invoice_amounts.py          amount evidence and audit notes
│   ├── migration_backup.py          pre-upgrade backup
│   └── invoice_repository.py       invoice records and active claims
├── services/
│   ├── __init__.py
│   ├── invoice_import.py
│   ├── invoice_preview.py          read-only PDF or image rendering
│   └── recognition.py
├── storage/
│   ├── __init__.py
│   └── invoice_files.py
├── tests/
│   ├── test_repository.py
│   ├── test_desktop.py
│   ├── test_invoice_desktop.py
│   ├── test_invoice_import.py
│   ├── test_recognition.py
│   ├── test_invoice_review.py
│   └── test_invoice_workflow.py
├── 启动报销助手.bat
├── requirements-desktop.txt
├── reimbursement_automation.py    existing CLI
├── requirements.txt               existing CLI dependencies
├── fill_word_summary.ps1
├── setup_and_run.ps1
├── 一键安装并运行.bat
├── 报销配置.example.json
├── README.md
├── PRD.md
├── ARCHITECTURE.md
├── DATABASE.md
├── DEVELOPMENT_LOG.md
├── TEST_REPORT.md
├── TODO.md
└── .gitignore
```

个人配置、虚拟环境、数据库和真实材料属于本机运行数据。真实模板和报销归档位于代码仓库之外。桌面端默认使用 `%LOCALAPPDATA%\报销助手\reimbursements.sqlite3`。

## 调用边界

```mermaid
flowchart LR
    UI["PySide6 界面"] --> C["表单校验与业务数据"]
    UI --> R["SQLite 仓储"]
    R --> C
    R --> DB["连接与事务"]
    DB --> S["SQLite 文件"]
```

入口负责确定本机数据目录、初始化数据库并启动窗口。Qt 页面通过仓储读取档案和草稿，通过表单模型提交修改。普通列表查询只读取脱敏所需的卡号尾数。账户和档案更新在同一事务中提交，停用在同一事务中清除当前档案指针。编辑保存检查版本或更新时间，发现记录已变化时要求重新打开。

桌面入口使用 PySide6 Essentials，识别服务引入现有 PDF 及表格依赖。现有批处理入口继续使用原有 Python 脚本和依赖。独立桌面虚拟环境是为避开本机 Anaconda 中不同 Qt DLL 的加载冲突采用的部署方式。

## 阶段 2A 导入与识别链路

```mermaid
flowchart LR
    UI["草稿发票窗口"] --> W["QThread 后台任务"]
    W --> S["发票导入服务"]
    S --> F["本机暂存、哈希及原子发布"]
    S --> A["原 CLI 逐页解析与校验"]
    S --> R["票据仓储与 SQLite 占用"]
    W --> UI
```

`InvoiceImportService` 按文件执行，可在复制分块及识别页边界响应停止请求。`InvoiceStorage` 以 UUID 命名原件，先写相同目录下的临时文件再同步并原子重命名。正常事务失败会清理新发布的未引用文件。下一次导入把已经发布但未登记的原件移入 `invoices/orphaned`，保留可追踪的原始字节。重新识别前复查受管理原件的哈希。

`services/recognition.py` 调用旧 CLI 的 `parse_invoice_page` 和 `validate_invoice`。适配层逐页保存异常，提取代码及身份所需字段，补充页码处理、独立票面小计检查和更严格的逐票分差阈值。票面未税与税额位置无法独立定位时标记值来自商品行汇总。识别依赖沿用 `requirements.txt`，旧 CLI 入口继续独立运行。

`InvoiceRepository` 执行原件与可靠身份的事务查重，记录导入和重识别的不同尝试。QThread 完成后界面回读结果。进度用文件计量，因为原件可能包含多张票，且扫描件的票数暂不可知。后台认领和释放由 SQLite 负责，不依赖本窗口的选择状态。

## 阶段 2A.1 识别与业务校验

```text
app/pages.py                        购方标准及自购默认分类设置
app/invoice_dialog.py               识别和业务状态，明细与原词
core/invoice_validation.py          严格购方、金额与 Excel 字段规则
core/formal_invoice.py               Word 金额及对公字段预检模型
services/recognition.py             逐页票面字段与归组
services/invoice_lines.py           容错行定位，保留 Decimal 与原词
database/buyer_settings.py          当前设置、不可变版本和历史查询
database/invoice_quality_schema.py  v4 迁移
database/invoice_assessments.py     证据和明细持久化的读写转换
database/invoice_repository.py      查重、独立状态、正式预检与冻结
```

桌面引擎复用旧程序的表格几何、票面合计和购销方查找能力。各列独立解析，源字段异常可保留有证据的行，金额校验与提取分开。当前系统设置替代桌面任务中的购方覆盖。旧 CLI 保持原有的独立兼容运行方式。

`prepare_formal_generation` 在读事务校验当前购方、票据身份占用、金额及所选材料字段并返回上下文。未来正式写入器验证输出后调用 `freeze_after_verified_generation`，在同一个写事务中复验上下文，写入不可变快照。阶段 2A.1 的界面未接入材料写入器。

## 阶段 2B.1 原件预览与人工核对

发票列表按导入和票据记录定位核对窗口。打开与保存时检查受管理原件的 SHA-256。PDFium 从本机原件逐页渲染，图片经 Pillow 解码并处理 EXIF 方向。Qt 适应宽度、整页及手动缩放使用逻辑尺寸，位图使用显示设备的物理像素密度。渲染结果标记对应的 DPR，屏幕比例变化时重新渲染。预览及旋转保存在界面状态，原件按只读方式打开。

人工提交经 `core/invoice_review.py` 解析，并由 `InvoiceReviewRepository` 在一个 SQLite 写事务中保存新人工版本、旧版本和识别根记录的关联、商品行来源及校验结果。核对窗口从当前识别尝试的修订链读取最新版本。金额、购方、模板及身份仍由已有校验和占用逻辑执行。明确并成功占用新身份后才释放被替代的旧身份，其他票的占用不受影响。

对于已修订票据，后台重新识别另存比较分支。差异会触发待核验，保留人工版本需要显式确认。正式预检回读当前人工版本、证据及比较状态。

## 阶段 2B.2 至 2B.4 草稿核验工作流

`InvoiceIssueRepository` 使用已有匹配记录、原件哈希及全局占用提供对照。保留首次命中的历史数据，并在写事务中检查当前有效关联和可靠身份。确认非重复沿用匹配器、数据库唯一约束及两份受管理原件的哈希。确认重复、暂缓、重新识别操作保留处理事件。确认结果、人工修订或分类及金额留痕需要保留有效记录时，重新识别另存对照。

`InvoiceExpenses` 按发票修订链的根记录保存分类变更。每张发票只读取同一链上的最新分类选择。选择继承时动态读取批次默认，选择手动时采用记录中的项目。更新批次默认与继承变更日志在一个写事务内。批量更新会验证每张发票及其此前分类，失败时整体回滚。

`core/batch_amounts.py` 将当前票据和商品行转换为 Decimal 校验证据并计算批次分类总额。汇总从同一个读取事务读取有效版本及释放记录，按票面价税合计逐票计入一个状态口径。金额说明使用当时的证据快照。

`InvoiceRepository.preflight` 返回允许标记、逐票及逐批问题和可冻结上下文。旧的 `prepare_formal_generation` 和 `freeze_after_verified_generation` 共用该检查。通过后上下文包含生效发票、分类分配和分类合计。付款和模板的材料写入由阶段 3 使用。

## 阶段 3 · 预检、文件验证和发布

- `app/material_dialogs.py` 提供材料格式、统一模板、收款核对、逐票阻断项、后台生成和已生成材料入口。
- `services/formal_materials.py` 用一个读事务捕获票据、分类、购买方和付款请求，检查模板版本及发票原件。工作副本写入本机数据目录，生成后重新读取并校验。
- `services/material_writers.py` 适配现有 openpyxl 构建器，并调用 Word COM。Excel 文本按字面写入，关键字段逐列回读。Word 逐格、逐承诺及逐银行选项回读。PDF 页数及关键内容与 Word 核对。
- `config/material_templates.py` 保存经过核实的模板版本、字段锚点与银行名称。对公段落从用户确认的参考样单核对，生成时读取统一底版和当前批次资料。
- 写入事务再次核验上下文和个人档案，发布同磁盘目录并冻结。一旦写库失败，清理本次暂存和已移动目录。异常中断可能留下未经数据库认领的本机目录，历史只读取已冻结快照中的归档。后续将归档孤立目录纳入系统恢复。

## 后续接入

阶段 2C 独立改善 OCR 和复杂版式。后续完善历史高级筛选、备份恢复和日志。阶段 5 在洁净 Windows 机器验证 PyInstaller 打包与 Word 依赖。

## 2026-11-30 · 发票识别与材料预检专项优化

桌面识别从同一次 PDF 字形分词获得文字地图和字符坐标词表。页级票头和详单复用表格范围及列边界。明细解析保留经坐标分列的字形证据。连续页需满足同一可靠身份、页码、购方和金额证据才能合并。扫描件沿用待 OCR 或人工补录状态。重新识别继续校验受管理原件 SHA-256。

发票共用业务状态和 Excel 专属问题分别评估。数据访问层先独立计算全票批次金额，再叠加所选材料的预检问题。Excel 写入统一采用数量、单位和分类兜底，并在归档记录单位原值、写入值与来源。各格式可以单独选择，PDF 复用经校验的 Word 工作副本。继续复验原件、回读材料及事务内冻结归档。数据库结构沿用 v6。

## 对公收款信息读取

票据识别同时读取销方票头和明确标注的备注字段，按原页保存银行和账号候选。材料窗口在后台预填。已有草稿缺少新版证据时，服务按保存原件的 SHA-256、可靠发票标识及对应页码只读补查，结果在当前材料窗口复用。正式预检重新检查有效票据、收款字段、冲突和来源。自动读取或人工补录的依据随正式付款快照冻结，数据库结构沿用 v6。

## 自选输出位置

选择自定义输出位置时，材料生成在软件归档目录和用户选择的目录分别暂存。对用户目录的材料副本逐份回读文件哈希，再与归档目录一起发布。发布路径写入既有归档清单。在归档提交失败、输出写入失败或发布重名时保留草稿，清理本次已经发布的目录。历史记录仍通过软件归档校验正式材料。

## 0.5.0 · 报销管理与正式历史

报销管理顶部展示当前报销人和草稿数量。草稿与已生成页签分别管理编辑与历史。打开历史文件前校验本机归档哈希。补生成继续使用材料生成服务的暂存、回读和发布链路，追加包单独记录。重新导出读取原包和补生成包并验证复制结果。作废重开与占用移交在同一 SQLite 写事务内，旧批次保留正式快照，新稿复用原件并复制有效核对链。
