$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'Switch-CodexToIdea.ps1'
if (!(Test-Path -LiteralPath $script)) { throw 'Switch-CodexToIdea.ps1 not found.' }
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
    Start-Process $exe -ArgumentList $arguments -WindowStyle Hidden -RedirectStandardError (Join-Path $PSScriptRoot 'startup-error.log')
}
Write-Output 'Installed login startup. Start IDEA before using O/D. Install the IDEA plugin ZIP and restart IDEA to use R.'