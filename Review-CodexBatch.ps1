# Run with PowerShell 7. A batch is explicit and bound to one Git repository.
param(
    [Parameter(Mandatory)][ValidateSet('Start','Finish','Open')][string]$Action,
    [Parameter(Mandatory)][string]$Repository,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')][string]$Batch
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

function Export-ReviewTree([string]$Tree, [string]$Directory) {
    New-Item -ItemType Directory -Path $Directory -Force | Out-Null
    Invoke-ReviewGit @('read-tree', $Tree)
    # checkout-index writes through Git directly and preserves binary bytes.
    $prefix = $Directory.Replace('\', '/') + '/'
    if ($script:changed.Count -gt 0) {
        Invoke-ReviewGit (@('checkout-index', '--force', "--prefix=$prefix", '--') + $script:changed)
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
        $tree = New-ReviewTree
        @{Repository=$script:root; Objects=$gitObjects; Tree=$tree} |
            ConvertTo-Json | Set-Content -LiteralPath $meta -Encoding utf8NoBOM
        Write-Output $meta
    }
    else {
        if (Test-Path -LiteralPath $manifest) { throw 'Batch is already finished.' }
        $tree = New-ReviewTree
        # Decode the NUL-delimited path list without Git quoting Unicode names.
        $rawList = Join-Path $state 'changed.bin'
        $git = (Get-Command git -CommandType Application | Select-Object -First 1).Source
        $proc = Start-Process $git -WorkingDirectory $script:root -ArgumentList "diff --name-only --no-renames -z $($baseline.Tree) $tree" -RedirectStandardOutput $rawList -NoNewWindow -Wait -PassThru
        if ($proc.ExitCode -ne 0) { throw 'Git could not list the batch changes.' }
        $script:changed = @([IO.File]::ReadAllText($rawList).Split([char]0, [StringSplitOptions]::RemoveEmptyEntries))
        foreach ($side in @(@{Tree=$baseline.Tree; Directory=$before}, @{Tree=$tree; Directory=$after})) {
            # Deleted and newly created files exist on only one side.
            $list = @($script:changed)
            $script:changed = @($list | Where-Object {
                & git -C $script:root cat-file -e "$($side.Tree):$_" 2>$null
                $LASTEXITCODE -eq 0
            })
            Export-ReviewTree $side.Tree $side.Directory
            $script:changed = $list
        }
        @{Files=$script:changed; Baseline=$baseline.Tree; End=$tree} |
            ConvertTo-Json | Set-Content -LiteralPath $manifest -Encoding utf8NoBOM
        Write-Output $manifest
    }
}
finally {
    $env:GIT_INDEX_FILE = $oldIndex
    $env:GIT_OBJECT_DIRECTORY = $oldObjects
    $env:GIT_ALTERNATE_OBJECT_DIRECTORIES = $oldAlternates
}