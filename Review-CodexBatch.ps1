# Run with PowerShell 7. A batch is explicit and bound to one Git repository.
param(
    [Parameter(Mandatory)][ValidateSet('Start','Pin','Export','Finish','Open')][string]$Action,
    [Parameter(Mandatory)][string]$Repository,
    [Parameter(Mandatory)][ValidatePattern('^[\p{L}\p{N}_][\p{L}\p{N}_-]{0,63}$')][string]$Batch
)
$ErrorActionPreference = 'Stop'

function Invoke-ReviewGit([string[]]$Arguments) {
    $result = & git -C $script:root @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Git failed: $($Arguments[0])" }
    return $result
}

function New-ReviewTree {
    # Start from HEAD and stage the worktree into a disposable index/object store.
    Invoke-ReviewGit @('read-tree', 'HEAD')
    Invoke-ReviewGit @('add', '-A', '--', '.')
    Invoke-ReviewGit @('write-tree')
}

function Get-ReviewRevision {
    return @{Head=(Invoke-ReviewGit @('rev-parse', '--verify', 'HEAD'));
             Branch=(Invoke-ReviewGit @('rev-parse', '--abbrev-ref', 'HEAD'))}
}

function Assert-ReviewRevision($Expected, $Observed, [switch]$Exact) {
    # A batch can span ordinary commits on one branch, but cannot silently span a checkout or history rewrite.
    $reason = $null
    if (!$Expected.Head -or !$Expected.Branch) { $reason = 'Legacy batch has no recorded branch identity.' }
    elseif ($Expected.Branch -ne $Observed.Branch) { $reason = 'Repository branch changed during this batch.' }
    elseif ($Expected.Head -ne $Observed.Head) {
        if ($Exact -or $Expected.Branch -eq 'HEAD') { $reason = 'HEAD changed while capturing the snapshot or while detached.' }
        else {
            & git -C $script:root merge-base --is-ancestor $Expected.Head $Observed.Head
            if ($LASTEXITCODE -ne 0) { $reason = 'HEAD moved outside the recorded branch history.' }
        }
    }
    if ($reason) {
        @{Reason=$reason; Expected=$Expected; Observed=$Observed} | ConvertTo-Json -Depth 5 |
            Set-Content -LiteralPath (Join-Path $state 'branch-conflict.json') -Encoding utf8NoBOM
        throw $reason
    }
}

function Invoke-ReviewGitProcess([string[]]$Arguments, [string]$InputData) {
    # Stream path lists as UTF-8/NUL data instead of expanding them into Windows command arguments.
    $start = [Diagnostics.ProcessStartInfo]::new((Get-Command git -CommandType Application | Select-Object -First 1).Source)
    $start.WorkingDirectory = $script:root
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $start.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
    foreach ($argument in $Arguments) { $start.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($start)
    try {
        $outputTask = $process.StandardOutput.ReadToEndAsync()
        $errorTask = $process.StandardError.ReadToEndAsync()
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes($InputData)
        $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        $process.StandardInput.Close()
        $process.WaitForExit()
        $output = $outputTask.GetAwaiter().GetResult()
        $failure = $errorTask.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0) { throw "Git $($Arguments[0]) failed: $failure" }
        return $output
    }
    finally {
        if (!$process.HasExited) { $process.Kill(); $process.WaitForExit() }
        $process.Dispose()
    }
}

function Export-ReviewTree([string]$Tree, [string]$Directory) {
    New-Item -ItemType Directory -Path $Directory -Force | Out-Null
    Invoke-ReviewGit @('read-tree', $Tree)
    # checkout-index writes through Git directly and preserves binary bytes.
    $prefix = $Directory.Replace('\', '/') + '/'
    if ($script:changed.Count -gt 0) {
        $inputData = ($script:changed -join [char]0) + [char]0
        Invoke-ReviewGitProcess @('checkout-index', '--force', "--prefix=$prefix", '-z', '--stdin') $inputData | Out-Null
    }
}

$script:root = (Resolve-Path -LiteralPath $Repository).Path
$script:root = Invoke-ReviewGit @('rev-parse', '--show-toplevel')
$state = Join-Path $PSScriptRoot "review-batches\$Batch"
$meta = Join-Path $state 'baseline.json'
$manifest = Join-Path $state 'review.json'

if ($Action -eq 'Start') {
    if (Test-Path -LiteralPath $state) { throw 'Batch already exists. Choose a new name.' }
    $gitObjects = Invoke-ReviewGit @('rev-parse', '--path-format=absolute', '--git-path', 'objects')
    New-Item -ItemType Directory -Path (Join-Path $state 'objects') -Force | Out-Null
}
else {
    if (-not (Test-Path -LiteralPath $meta)) { throw 'Batch has no baseline.' }
    $baseline = Get-Content -LiteralPath $meta -Raw | ConvertFrom-Json
    if ($baseline.Repository -ne $script:root) { throw 'Batch belongs to a different repository.' }
    $gitObjects = $baseline.Objects
}

$before = Join-Path $state 'before'
$after = Join-Path $state 'after'
if ($Action -eq 'Open') {
    if (Test-Path -LiteralPath (Join-Path $state 'branch-conflict.json')) { throw 'Batch scope changed; this snapshot is not available for code review.' }
    if (-not (Test-Path -LiteralPath $manifest)) { throw 'Finish the batch before opening it.' }
    $review = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
    if ($review.Files.Count -eq 0) { throw 'The batch contains no changes.' }
    $idea = Get-Process idea64 -ErrorAction SilentlyContinue |
        Where-Object Path | Select-Object -First 1 -ExpandProperty Path
    if (-not $idea) { throw 'Start IntelliJ IDEA before opening the batch.' }
    Start-Process -FilePath $idea -ArgumentList "diff `"$before`" `"$after`""
    return
}

$oldIndex = $env:GIT_INDEX_FILE
$oldObjects = $env:GIT_OBJECT_DIRECTORY
$oldAlternates = $env:GIT_ALTERNATE_OBJECT_DIRECTORIES
try {
    $env:GIT_INDEX_FILE = Join-Path $state 'index'
    $env:GIT_OBJECT_DIRECTORY = Join-Path $state 'objects'
    $env:GIT_ALTERNATE_OBJECT_DIRECTORIES = $gitObjects
    if ($Action -eq 'Start') {
        $revision = Get-ReviewRevision
        $tree = New-ReviewTree
        Assert-ReviewRevision $revision (Get-ReviewRevision) -Exact
        @{Repository=$script:root; Objects=$gitObjects; Tree=$tree; Head=$revision.Head; Branch=$revision.Branch} |
            ConvertTo-Json | Set-Content -LiteralPath $meta -Encoding utf8NoBOM
        Write-Output $meta
    }
    else {
        if (Test-Path -LiteralPath $manifest) { throw 'Batch is already finished.' }
        # Pin the end tree before exporting. A retry must not include later worktree edits.
        $pending = Join-Path $state 'pending-finish.json'
        if (Test-Path -LiteralPath $pending) {
            $savedEnd = Get-Content -LiteralPath $pending -Raw | ConvertFrom-Json
            if ($savedEnd.Repository -ne $script:root -or $savedEnd.Baseline -ne $baseline.Tree) {
                throw 'Pending snapshot belongs to a different repository or baseline.'
            }
            # A pinned end tree remains valid after later branch changes only if its own identity was recorded.
            Assert-ReviewRevision $baseline $savedEnd
            $tree = $savedEnd.Tree
            $endRevision = $savedEnd
        }
        else {
            if ($Action -eq 'Export') { throw 'Pin the end snapshot before exporting the batch.' }
            $revision = Get-ReviewRevision
            Assert-ReviewRevision $baseline $revision
            $tree = New-ReviewTree
            Assert-ReviewRevision $revision (Get-ReviewRevision) -Exact
            @{Repository=$script:root; Baseline=$baseline.Tree; Tree=$tree; Head=$revision.Head; Branch=$revision.Branch} |
                ConvertTo-Json | Set-Content -LiteralPath ($pending + '.tmp') -Encoding utf8NoBOM
            Move-Item -LiteralPath ($pending + '.tmp') -Destination $pending -Force
            $endRevision = $revision
        }
        # Pinning fixes the batch boundary before the next writer uses the worktree.
        if ($Action -eq 'Pin') {
            Write-Output $pending
            return
        }
        # Decode the NUL-delimited path list without Git quoting Unicode names.
        $rawList = Join-Path $state 'changed.bin'
        $rawPaths = Invoke-ReviewGitProcess @('diff', '--name-only', '--no-renames', '-z', $baseline.Tree, $tree) ''
        [IO.File]::WriteAllText($rawList, $rawPaths, [Text.UTF8Encoding]::new($false))
        $script:changed = @($rawPaths.Split([char]0, [StringSplitOptions]::RemoveEmptyEntries))
        foreach ($side in @(@{Tree=$baseline.Tree; Directory=$before}, @{Tree=$tree; Directory=$after})) {
            # Deleted and newly created files exist on only one side.
            $list = @($script:changed)
            $treePaths = Invoke-ReviewGitProcess @('ls-tree', '-r', '--name-only', '-z', $side.Tree) ''
            $present = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
            foreach ($path in $treePaths.Split([char]0, [StringSplitOptions]::RemoveEmptyEntries)) {
                $null = $present.Add($path)
            }
            $script:changed = @($list | Where-Object { $present.Contains($_) })
            Export-ReviewTree $side.Tree $side.Directory
            $script:changed = $list
        }
        @{Files=$script:changed; Baseline=$baseline.Tree; End=$tree; Branch=$baseline.Branch; Head=$baseline.Head;
          EndHead=$endRevision.Head; EndBranch=$endRevision.Branch} |
            ConvertTo-Json | Set-Content -LiteralPath ($manifest + '.tmp') -Encoding utf8NoBOM
        Move-Item -LiteralPath ($manifest + '.tmp') -Destination $manifest -Force
        Write-Output $manifest
    }
}
finally {
    $env:GIT_INDEX_FILE = $oldIndex
    $env:GIT_OBJECT_DIRECTORY = $oldObjects
    $env:GIT_ALTERNATE_OBJECT_DIRECTORIES = $oldAlternates
}
