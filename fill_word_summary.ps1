param(
    [Parameter(Mandatory = $true)][string]$TemplatePath,
    [Parameter(Mandatory = $true)][string]$OutputDocx,
    [Parameter(Mandatory = $true)][string]$ExpenseCategory,
    [string]$RecipientName = "",
    [string]$BankCardNumber = "",
    [string]$EmployeeStudentId = "",
    [int]$FillRecipientName = 0,
    [int]$FillBankCardNumber = 0,
    [int]$FillEmployeeStudentId = 0,
    [Parameter(Mandatory = $true)][string]$NameLabel,
    [Parameter(Mandatory = $true)][string]$BankLabel,
    [Parameter(Mandatory = $true)][string]$EmployeeStudentIdLabel,
    [Parameter(Mandatory = $true)][string]$AmountDisplay,
    [Parameter(Mandatory = $true)][string]$UpperAmount,
    [Parameter(Mandatory = $true)][string]$UpperLabel,
    [Parameter(Mandatory = $true)][string]$TransferLabel,
    [int]$FillTransferAmount = 1,
    [int]$ExportPdf = 1,
    [string]$OutputPdf = "",
    [Parameter(Mandatory = $true)][string]$ResultJson
)

$ErrorActionPreference = "Stop"
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8

. (Join-Path $PSScriptRoot 'word_summary_cells.ps1')

$word = $null
$document = $null
$tempCopy = $null

try {
    if (-not (Test-Path -LiteralPath $TemplatePath)) {
        throw "Summary template not found: $TemplatePath"
    }
    $outputDirectory = Split-Path -Parent $OutputDocx
    New-Item -ItemType Directory -Force -Path $outputDirectory | Out-Null

    $templateExtension = [System.IO.Path]::GetExtension($TemplatePath)
    $tempCopy = Join-Path $outputDirectory (".~summary_" + [guid]::NewGuid().ToString("N") + $templateExtension)
    Copy-Item -LiteralPath $TemplatePath -Destination $tempCopy -Force

    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $word.AutomationSecurity = 3
    $document = $word.Documents.Open($tempCopy, $false, $false, $false)
    # Save to OOXML before editing.  The source is a disposable copy, so the user's
    # legacy .doc template remains unchanged.
    $document.SaveAs2($OutputDocx, 16)

    $table = Find-ReimbursementTable $document $UpperLabel
    if ($null -eq $table) {
        throw "The reimbursement table was not found."
    }
    $document.Repaginate()
    $originalPageCount = $document.ComputeStatistics(2)

    $expenseLabelCell = Find-CellContaining $table $ExpenseCategory
    if ($null -eq $expenseLabelCell) {
        throw "Expense category not found: $ExpenseCategory"
    }
    $expenseAmountCell = Find-NextCellInSameRow $table $expenseLabelCell
    if ($null -eq $expenseAmountCell) {
        throw "The amount cell next to the expense category was not found."
    }
    $existingExpense = ([string](Get-CellText $expenseAmountCell)).Trim()
    Set-CellText $expenseAmountCell $AmountDisplay

    $upperLabelCell = Find-CellContaining $table $UpperLabel
    $upperAmountCell = Find-NextCellInSameRow $table $upperLabelCell
    if ($null -eq $upperAmountCell) {
        throw "The uppercase-total cell was not found."
    }
    $existingUpper = ([string](Get-CellText $upperAmountCell)).Trim()
    $summaryFontName = $upperAmountCell.Range.Characters.First.Font.Name
    $summaryFontNameFarEast = $upperAmountCell.Range.Characters.First.Font.NameFarEast
    $summaryFontSize = $upperAmountCell.Range.Characters.First.Font.Size
    $currencyPrefix = [string][char]0x00A5 + [string][char]0xFF1A
    $summaryText = $UpperAmount + "`t" + $currencyPrefix + $AmountDisplay
    Set-CellText $upperAmountCell $summaryText 0
    $upperAmountCell.Range.ParagraphFormat.TabStops.ClearAll()
    [void]$upperAmountCell.Range.ParagraphFormat.TabStops.Add(($upperAmountCell.Width - 6), 2, 0)
    $upperAmountCell.Range.Font.Name = $summaryFontName
    $upperAmountCell.Range.Font.NameFarEast = $summaryFontNameFarEast
    $upperAmountCell.Range.Font.Size = $summaryFontSize

    $transferHeaderCell = Find-CellContaining $table $TransferLabel
    if ($null -eq $transferHeaderCell) {
        throw "The transfer-amount header was not found."
    }
    $transferValueCell = Find-CellAtGridPosition $table ($transferHeaderCell.RowIndex + 1) $transferHeaderCell.ColumnIndex
    if ($null -eq $transferValueCell) {
        throw "The transfer-amount value cell was not found."
    }
    $existingTransfer = ([string](Get-CellText $transferValueCell)).Trim()
    if ($FillTransferAmount -eq 1) {
        Set-CellText $transferValueCell $AmountDisplay
    }

    $nameHeaderCell = Find-CellContaining $table $NameLabel
    if ($null -eq $nameHeaderCell) {
        throw "The recipient-name header was not found."
    }
    $nameValueCell = Find-CellAtGridPosition $table ($nameHeaderCell.RowIndex + 1) $nameHeaderCell.ColumnIndex
    if ($null -eq $nameValueCell) {
        throw "The recipient-name value cell was not found."
    }
    $existingRecipientName = ([string](Get-CellText $nameValueCell)).Trim()
    if ($FillRecipientName -eq 1) {
        Set-CellText $nameValueCell $RecipientName
    }

    $bankHeaderCell = Find-CellStartingWith $table $BankLabel
    if ($null -eq $bankHeaderCell) {
        throw "The bank-card header was not found."
    }
    $bankValueCell = Find-CellAtGridPosition $table ($bankHeaderCell.RowIndex + 1) $bankHeaderCell.ColumnIndex
    if ($null -eq $bankValueCell) {
        throw "The bank-card value cell was not found."
    }
    $existingBankCardNumber = ([string](Get-CellText $bankValueCell)).Trim()
    if ($FillBankCardNumber -eq 1) {
        Set-CellText $bankValueCell $BankCardNumber
    }

    $employeeStudentIdHeaderCell = Find-CellContaining $table $EmployeeStudentIdLabel
    if ($null -eq $employeeStudentIdHeaderCell) {
        throw "The employee/student ID header was not found."
    }
    $employeeStudentIdValueCell = Find-CellAtGridPosition $table ($employeeStudentIdHeaderCell.RowIndex + 1) $employeeStudentIdHeaderCell.ColumnIndex
    if ($null -eq $employeeStudentIdValueCell) {
        throw "The employee/student ID value cell was not found."
    }
    $existingEmployeeStudentId = ([string](Get-CellText $employeeStudentIdValueCell)).Trim()
    if ($FillEmployeeStudentId -eq 1) {
        Set-CellText $employeeStudentIdValueCell $EmployeeStudentId
    }

    $document.Save()
    $document.Repaginate()
    $finalPageCount = $document.ComputeStatistics(2)
    if ($finalPageCount -ne $originalPageCount) {
        throw "Page count changed from $originalPageCount to $finalPageCount."
    }
    $upperVisibleText = ([string](Get-CellText $upperAmountCell)).Trim()
    if ($upperVisibleText.Contains("`r") -or $upperVisibleText.Contains("`n")) {
        throw "The total cell wrapped to another line."
    }
    if ($FillRecipientName -eq 1 -and ([string](Get-CellText $nameValueCell)).Trim() -ne $RecipientName) {
        throw "The recipient name was not written correctly."
    }
    if ($FillBankCardNumber -eq 1 -and ([string](Get-CellText $bankValueCell)).Trim() -ne $BankCardNumber) {
        throw "The bank card number was not written correctly."
    }
    if ($FillEmployeeStudentId -eq 1 -and ([string](Get-CellText $employeeStudentIdValueCell)).Trim() -ne $EmployeeStudentId) {
        throw "The employee/student ID was not written correctly."
    }
    if ($ExportPdf -eq 1) {
        if ([string]::IsNullOrWhiteSpace($OutputPdf)) {
            throw "OutputPdf is required when ExportPdf is enabled."
        }
        $document.ExportAsFixedFormat($OutputPdf, 17)
    }

    $result = [ordered]@{
        expense_category = $ExpenseCategory
        expense_amount = ([string](Get-CellText $expenseAmountCell)).Trim()
        upper_and_numeric_total = ([string](Get-CellText $upperAmountCell)).Trim()
        transfer_amount = ([string](Get-CellText $transferValueCell)).Trim()
        recipient_name = ([string](Get-CellText $nameValueCell)).Trim()
        bank_card_number = ([string](Get-CellText $bankValueCell)).Trim()
        employee_student_id = ([string](Get-CellText $employeeStudentIdValueCell)).Trim()
        fill_transfer_amount = ($FillTransferAmount -eq 1)
        fill_recipient_name = ($FillRecipientName -eq 1)
        fill_bank_card_number = ($FillBankCardNumber -eq 1)
        fill_employee_student_id = ($FillEmployeeStudentId -eq 1)
        original_page_count = $originalPageCount
        final_page_count = $finalPageCount
        replaced_existing_values = [ordered]@{
            expense_amount = $existingExpense
            upper_and_numeric_total = $existingUpper
            transfer_amount = $existingTransfer
            recipient_name = $existingRecipientName
            bank_card_number = $existingBankCardNumber
            employee_student_id = $existingEmployeeStudentId
        }
    }
    $result | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $ResultJson -Encoding UTF8
}
finally {
    if ($null -ne $document) {
        try { $document.Close($false) } catch { }
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($document)
    }
    if ($null -ne $word) {
        try { $word.Quit() } catch { }
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($word)
    }
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
    if ($null -ne $tempCopy -and (Test-Path -LiteralPath $tempCopy)) {
        Remove-Item -LiteralPath $tempCopy -Force
    }
}
