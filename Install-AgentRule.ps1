param(
    [Parameter(Mandatory)][string]$CodexHome,
    [Parameter(Mandatory)][string]$ToolDirectory
)
$ErrorActionPreference = 'Stop'
$homeDirectory = (Resolve-Path -LiteralPath $CodexHome).Path
if (!(Test-Path -LiteralPath $homeDirectory -PathType Container)) { throw 'CodexHome must be a directory.' }
$review = Join-Path ([IO.Path]::GetFullPath($ToolDirectory)) 'Review-CodexBatch.ps1'
if (!(Test-Path -LiteralPath $review -PathType Leaf)) { throw 'Review-CodexBatch.ps1 not found.' }
if ($review.Contains("'") -or $review.Contains([char]10) -or $review.Contains([char]13)) {
    throw 'ToolDirectory contains unsupported characters.'
}
$file = Join-Path $homeDirectory 'AGENTS.md'
$encoding = [Text.UTF8Encoding]::new($false, $true)
$existing = ''
if (Test-Path -LiteralPath $file) { $existing = [IO.File]::ReadAllText($file, $encoding) }
$start = '<!-- codex-switch-to-idea:batch-recording:start -->'
$end = '<!-- codex-switch-to-idea:batch-recording:end -->'
$body = @'
<!-- codex-switch-to-idea:batch-recording:start -->
## Codex change batch recording

For every turn that changes project code, including tests and file additions, deletions or edits, automatically record a review batch. Execute these commands yourself with PowerShell 7.

1. Before the first edit, identify the actual Git repository root. Run Start using a unique batch name of at most 64 characters matching [A-Za-z0-9][A-Za-z0-9_-]*.
2. After the edits and required verification, run Finish with the same repository and batch name. Use one batch per repository per turn.
3. Use the installed script at the exact path below. Replace the repository example with the actual Git root.

```powershell
$review = '__REVIEW_PATH__'
$repo = 'C:\Projects\actual-repository'
$batch = 'change-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
& $review Start $repo $batch
# Make this turn's code edits and run the required verification.
& $review Finish $repo $batch
```

4. Preserve existing user edits as baseline. Report concurrent edits that may have entered the batch. Never roll back user changes to reconstruct a missing baseline.
5. Check command results. If recording fails, try to recover and explicitly report any remaining failure. Never claim a batch was created without successful Start and Finish.
6. Report the repository, batch name and recording result. Alt+Shift+R in the corresponding IDEA project opens its latest recorded batch. Keep source snapshots local.
<!-- codex-switch-to-idea:batch-recording:end -->
'@
$body = $body.Replace('__REVIEW_PATH__', $review)
$startIndex = $existing.IndexOf($start, [StringComparison]::Ordinal)
$endIndex = $existing.IndexOf($end, [StringComparison]::Ordinal)
if (($startIndex -lt 0) -ne ($endIndex -lt 0) -or
    ($startIndex -ge 0 -and ($endIndex -lt $startIndex -or
        $existing.IndexOf($start, $startIndex + $start.Length, [StringComparison]::Ordinal) -ge 0 -or
        $existing.IndexOf($end, $endIndex + $end.Length, [StringComparison]::Ordinal) -ge 0))) {
    throw 'AGENTS.md contains malformed managed-rule markers. No changes made.'
}
$newline = if ($existing.Contains("`r`n")) { "`r`n" } else { "`n" }
$body = $body.Replace("`r`n", "`n").Replace("`n", $newline)
if ($startIndex -ge 0) {
    # Update only this tool's managed block on subsequent installations.
    $updated = $existing.Substring(0, $startIndex) + $body + $existing.Substring($endIndex + $end.Length)
}
else {
    $separator = if ($existing.Length -eq 0) { '' } elseif ($existing.EndsWith($newline + $newline)) { '' } elseif ($existing.EndsWith($newline)) { $newline } else { $newline + $newline }
    $updated = $existing + $separator + $body + $newline
}
if ($updated -cne $existing) {
    # Back up the original bytes before changing an existing instruction file.
    if (Test-Path -LiteralPath $file) {
        $backup = $file + '.codex-review-' + [guid]::NewGuid().ToString('N') + '.bak'
        Copy-Item -LiteralPath $file -Destination $backup
        Write-Output "Backup: $backup"
    }
    [IO.File]::WriteAllText($file, $updated, [Text.UTF8Encoding]::new($false))
}
Write-Output "Batch recording rule configured: $file"
