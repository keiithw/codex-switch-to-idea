param([Parameter(Mandatory)][string[]]$ProjectPath)
$ErrorActionPreference = 'Stop'
# Verify the selected project roots before installing the login startup entry.
foreach ($project in $ProjectPath) {
    if (!(Test-Path -LiteralPath $project -PathType Container)) { throw "Project directory not found: $project" }
}
$script = Join-Path $PSScriptRoot 'Switch-CodexToIdea.ps1'
if (!(Test-Path -LiteralPath $script)) { throw 'Switch-CodexToIdea.ps1 not found.' }
# Keep the runtime at the same location used by the IDEA plugin.
$runtime = Join-Path $env:LOCALAPPDATA 'CodexSwitch2IDEA'
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
foreach ($name in @('Switch-CodexToIdea.ps1', 'Review-CodexBatch.ps1', 'Install-AgentRule.ps1')) {
    $source = Join-Path $PSScriptRoot $name
    if (!(Test-Path -LiteralPath $source -PathType Leaf)) { throw "Installation file missing: $name" }
    $target = Join-Path $runtime $name
    if ([IO.Path]::GetFullPath($source) -ine [IO.Path]::GetFullPath($target)) {
        Copy-Item -LiteralPath $source -Destination $target -Force
    }
}
foreach ($project in $ProjectPath) {
    & (Join-Path $runtime 'Install-AgentRule.ps1') -ProjectPath $project -ToolDirectory $runtime
}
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
