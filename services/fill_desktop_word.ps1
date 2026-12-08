$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot '..\word_summary_cells.ps1')

function Get-ExactCell($table, $r, $c) {
    $value = Find-CellAtGridPosition $table $r $c
    if ($null -eq $value) { throw "Cell missing" }
    return $value
}

function Set-SingleMark($scope, [int]$offset, [string]$old, [string]$new) {
    $piece = $scope.Duplicate
    $piece.SetRange($scope.Start + $offset, $scope.Start + $offset + 1)
    if ($piece.Text -ne $old) { throw "Mark anchor moved" }
    $piece.Text = $new
}

function Get-VendorParagraphs($doc, [string]$lastCommitment, [int]$offset) {
    $anchor = Get-Commitment $doc $lastCommitment
    $tail = $doc.Range($anchor.Range.End, $doc.Content.End)
    if ($tail.Paragraphs.Count -lt ($offset + 2)) { throw "Vendor anchor missing" }
    return @($tail.Paragraphs.Item($offset), $tail.Paragraphs.Item($offset + 1), $tail.Paragraphs.Item($offset + 2))
}

function Get-Commitment($doc, [string]$expected) {
    $results = @()
    foreach ($para in $doc.Paragraphs) {
        $text = $para.Range.Text.TrimEnd([char[]]@(7,13))
        if ($text.Length -gt 1 -and $text.Substring(1) -ceq $expected) { $results += $para }
    }
    if ($results.Count -ne 1) { throw "Commitment is not unique" }
    return $results[0]
}

$word = $null
$document = $null
$step = "input"
try {
    $req = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd())) | ConvertFrom-Json
    $step = "word"
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $word.AutomationSecurity = 3
    $document = $word.Documents.Open($req.template, $false, $true, $false)
    $document.Repaginate()
    $pages = $document.ComputeStatistics(2)
    $step = "template"
    if ($pages -lt 1 -or $document.Tables.Count -ne 1 -or $document.FormFields.Count -ne 0 -or
        $document.ContentControls.Count -ne 0) { throw "Incompatible template" }
    $document.SaveAs2($req.docx, 16)
    $table = $document.Tables.Item(1)
    foreach ($cell in $req.categories) {
        $anchor = Get-ExactCell $table $cell.row ($cell.column - 1)
        if ((Normalize-CellText (Get-CellText $anchor)) -cne $cell.label) { throw "Expense anchor drift" }
        Set-CellText (Get-ExactCell $table $cell.row $cell.column) $cell.value
    }
    foreach ($cell in $req.payment) {
        $anchor = Get-ExactCell $table ($cell.row - 1) $cell.column
        if (-not (Normalize-CellText (Get-CellText $anchor)).StartsWith($cell.label)) { throw "Payment anchor drift" }
        Set-CellText (Get-ExactCell $table $cell.row $cell.column) $cell.value
    }
    $anchor = Get-ExactCell $table $req.total.row 1
    if ((Normalize-CellText (Get-CellText $anchor)) -cne $req.total.label) { throw "Total anchor drift" }
    $sum = Get-ExactCell $table $req.total.row $req.total.column
    $font = $sum.Range.Characters.First.Font
    $name = $font.Name
    $nameEast = $font.NameFarEast
    $size = $font.Size
    $totalText = $req.total.upper + "`t" + $req.total.prefix + $req.total.value
    Set-CellText $sum $totalText 0
    $sum.Range.ParagraphFormat.TabStops.ClearAll()
    [void]$sum.Range.ParagraphFormat.TabStops.Add(($sum.Width - 6), 2, 0)
    $sum.Range.Font.Name = $name
    $sum.Range.Font.NameFarEast = $nameEast
    $sum.Range.Font.Size = $size

    $step = "marks"
    foreach ($commitment in $req.commitments) {
        $para = Get-Commitment $document $commitment
        Set-SingleMark $para.Range 0 $req.box $req.tick
    }
    $bank = Get-ExactCell $table $req.bank.row $req.bank.column
    $start = Get-CellText $bank
    $token = $req.bank.selected + $req.box
    $where = $start.IndexOf($token, [StringComparison]::Ordinal)
    if ((Normalize-CellText $start) -cne $req.bank.before -or $where -lt 0) { throw "Bank anchor drift" }
    if ($req.bank.selected) {
        Set-SingleMark $bank.Range ($where + $req.bank.selected.Length) $req.box $req.tick
    }
    if ($req.vendor.Count -gt 0) {
        $step = "vendor"
        $anchor = Get-Commitment $document $req.commitments[1]
        $tail = $document.Range($anchor.Range.End, $document.Content.End)
        $slot = $tail.Paragraphs.Item($req.vendor_offset)
        if (([string]$slot.Range.Text).Trim()) { throw "Vendor position is occupied" }
        $startRange = $slot.Range.Duplicate
        $startRange.Collapse(1)
        $startRange.InsertBefore(($req.vendor -join "`r") + "`r")
    }
    $document.Save()
    $document.Close(0)
    $document = $null

    $step = "readback_pages"
    $document = $word.Documents.Open($req.docx, $false, $true, $false)
    $document.Repaginate()
    if ($document.ComputeStatistics(2) -ne $pages) { throw "Page count changed" }
    $table = $document.Tables.Item(1)
    $step = "readback_cells"
    foreach ($cell in ($req.categories + $req.payment)) {
        if (([string](Get-CellText (Get-ExactCell $table $cell.row $cell.column))).Trim() -cne [string]$cell.value) {
            throw "Cell readback differs"
        }
    }
    $sum = Get-ExactCell $table $req.total.row $req.total.column
    $step = "readback_total"
    if ((Get-CellText $sum).Trim() -cne $totalText) {
        throw "Amount readback or wrapping differs"
    }
    $step = "readback_marks"
    foreach ($commitment in $req.commitments) {
        $para = Get-Commitment $document $commitment
        if (-not $para.Range.Text.StartsWith($req.tick)) { throw "Commitment unchecked" }
    }
    if ((Normalize-CellText (Get-CellText (Get-ExactCell $table $req.bank.row $req.bank.column))) -cne $req.bank.after) {
        throw "Bank option readback differs"
    }
    if ($req.vendor.Count -gt 0) {
        $step = "readback_vendor"
        $slots = Get-VendorParagraphs $document $req.commitments[1] $req.vendor_offset
        for ($i=0; $i -lt $req.vendor.Count; $i++) {
            if (([string]$slots[$i].Range.Text).Trim() -cne $req.vendor[$i]) { throw "Vendor readback differs" }
        }
    }
    if ($req.pdf) {
        $step = "pdf"
        $document.ExportAsFixedFormat($req.pdf, 17)
    }
    Write-Output "OK:$pages"
} catch {
    Write-Output "FAILED:$step"
    exit 1
} finally {
    if ($null -ne $document) { $document.Close(0) }
    if ($null -ne $word) { $word.Quit() }
}
