param(
    [string]$CodexHome = $(if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }),
    [switch]$EnableDing
)
$ErrorActionPreference = 'Stop'
# Resolve runtime dependencies before changing the installed files.
$python = (Get-Command python.exe -ErrorAction Stop).Source
$pythonPath = & $python -c 'import sys; print(sys.executable)'
if ($LASTEXITCODE -ne 0) { throw 'Python 3.10 or newer is required.' }
$python = ($pythonPath | Select-Object -Last 1).Trim()
& $python -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)'
if ($LASTEXITCODE -ne 0) { throw 'Python 3.10 or newer is required.' }
$pwsh = (Get-Command pwsh.exe -ErrorAction Stop).Source
$dws = if ($EnableDing) { (Get-Command dws.exe -ErrorAction Stop).Source } else { $null }
New-Item -ItemType Directory -Path $CodexHome -Force | Out-Null
$script = Join-Path $PSScriptRoot 'Switch-CodexToIdea.ps1'
if (!(Test-Path -LiteralPath $script)) { throw 'Switch-CodexToIdea.ps1 not found.' }
# Keep the runtime at the same location used by the IDEA plugin.
$runtime = Join-Path $env:LOCALAPPDATA 'CodexSwitch2IDEA'
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
foreach ($name in @('Switch-CodexToIdea.ps1', 'Review-CodexBatch.ps1', 'codex-batch-hooks.py', 'codex-ding-notify.py', 'setup-hooks.py', 'check-install.py', 'INSTALL-CHECK.md')) {
    $source = Join-Path $PSScriptRoot $name
    if (!(Test-Path -LiteralPath $source -PathType Leaf)) { throw "Installation file missing: $name" }
    $target = Join-Path $runtime $name
    if ([IO.Path]::GetFullPath($source) -ine [IO.Path]::GetFullPath($target)) {
        Copy-Item -LiteralPath $source -Destination $target -Force
    }
}
$setup = @('-X', 'utf8', (Join-Path $runtime 'setup-hooks.py'), '--codex-home', $CodexHome,
    '--runtime', $runtime, '--powershell', $pwsh)
if ($EnableDing) { $setup += @('--enable-ding', '--dws', $dws) }
& $python @setup
if ($LASTEXITCODE -ne 0) { throw 'Hooks configuration failed.' }
$script = Join-Path $runtime 'Switch-CodexToIdea.ps1'
$exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$arguments = '-NoProfile -STA -WindowStyle Hidden -File "' + $script + '"'
$local = Join-Path $PSScriptRoot 'Start Codex to IDEA.lnk'
$startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'Start Codex to IDEA.lnk'
foreach ($destination in @($local, $startup)) {
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($destination)
    $shortcut.TargetPath = $exe
    $shortcut.Arguments = $arguments
    $shortcut.WindowStyle = 7
    $shortcut.Save()
}
$running = Get-CimInstance Win32_Process -Filter "name='powershell.exe'" |
    Where-Object { $_.CommandLine -like '*-File*Switch-CodexToIdea.ps1*' }
if (!$running) {
    Start-Process $exe -ArgumentList $arguments -WindowStyle Hidden -RedirectStandardError (Join-Path $runtime 'startup-error.log')
}
Write-Output 'Installed login startup. Start IDEA before using O/D. Install the IDEA plugin ZIP and restart IDEA to use R.'
Write-Output 'Open Codex Settings > Hooks (CLI: /hooks), review and trust the new commands before use.'
# Diagnose the installed state without trusting hooks, pressing keys, or sending a DING.
Start-Sleep -Seconds 2
& $python -X utf8 (Join-Path $runtime 'check-install.py') --runtime $runtime --codex-home $CodexHome
if ($LASTEXITCODE -ne 0) { Write-Warning 'Installation diagnostics found failures. See installation-check.json and INSTALL-CHECK.md.' }
