function Normalize-CellText {
    param([string]$Text)
    if ($null -eq $Text) { return "" }
    return (($Text -replace "[\r\a\s]", "").Trim())
}

function Get-CellText {
    param($Cell)
    $range = $Cell.Range.Duplicate
    if ($range.End -gt $range.Start) { $range.End = $range.End - 1 }
    return $range.Text
}

function Set-CellText {
    param($Cell, [string]$Text, [int]$Alignment = -1)
    $range = $Cell.Range.Duplicate
    if ($range.End -gt $range.Start) { $range.End = $range.End - 1 }
    $range.Text = $Text
    if ($Alignment -ge 0) {
        $Cell.Range.ParagraphFormat.Alignment = $Alignment
    }
}

function Find-CellContaining {
    param($Table, [string]$Needle)
    $normalizedNeedle = Normalize-CellText $Needle
    foreach ($cell in $Table.Range.Cells) {
        $normalizedText = Normalize-CellText (Get-CellText $cell)
        if ($normalizedText -eq $normalizedNeedle -or $normalizedText.Contains($normalizedNeedle)) {
            return $cell
        }
    }
    return $null
}

function Find-CellStartingWith {
    param($Table, [string]$Needle)
    $normalizedNeedle = Normalize-CellText $Needle
    foreach ($cell in $Table.Range.Cells) {
        $normalizedText = Normalize-CellText (Get-CellText $cell)
        if ($normalizedText.StartsWith($normalizedNeedle)) {
            return $cell
        }
    }
    return $null
}

function Find-NextCellInSameRow {
    param($Table, $Cell)
    $rowIndex = $Cell.RowIndex
    $columnIndex = $Cell.ColumnIndex
    $candidate = $null
    foreach ($other in $Table.Range.Cells) {
        if ($other.RowIndex -eq $rowIndex -and $other.ColumnIndex -gt $columnIndex) {
            if ($null -eq $candidate -or $other.ColumnIndex -lt $candidate.ColumnIndex) {
                $candidate = $other
            }
        }
    }
    return $candidate
}

function Find-CellAtGridPosition {
    param($Table, [int]$RowIndex, [int]$ColumnIndex)
    foreach ($cell in $Table.Range.Cells) {
        if ($cell.RowIndex -eq $RowIndex -and $cell.ColumnIndex -eq $ColumnIndex) {
            return $cell
        }
    }
    return $null
}

function Find-ReimbursementTable {
    param($Document, [string]$Label)
    foreach ($table in $Document.Tables) {
        if ($null -ne (Find-CellContaining $table $Label)) {
            return $table
        }
    }
    return $null
}
