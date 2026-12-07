param([string]$CheckReference, [switch]$OpenReference, [switch]$CheckPreview)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms,UIAutomationClient,UIAutomationTypes

function Get-IdeaTarget([string]$Reference) {
    $reference = $Reference.Trim().Trim('"', [char]96)
    if ($reference -notmatch '^(?<path>[A-Za-z]:[\\/][^:\r\n]+?)(?::(?<line>[1-9]\d*)(?::(?<column>[1-9]\d*))?)?$') {
        throw 'Copy an absolute Windows file path, optionally ending in :line:column.'
    }
    $path = $Matches.path.Replace('/', '\')
    $line = $Matches.line
    $column = $Matches.column
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw 'The copied file was not found.'
    }

    # Pass the optional source position through to the IDEA launcher.
    $arguments = @()
    if ($line) { $arguments += '--line', $line }
    if ($column) { $arguments += '--column', $column }
    $arguments += '"' + $path + '"'
    return $arguments
}

function Open-InIdea([string]$Reference) {
    $arguments = Get-IdeaTarget $Reference
    $idea = Get-Process idea64 -ErrorAction SilentlyContinue |
        Where-Object Path | Select-Object -First 1 -ExpandProperty Path
    if (-not $idea) {
        throw 'Start IntelliJ IDEA before using the hotkey.'
    }
    Start-Process -FilePath $idea -ArgumentList $arguments
}

function Get-CodexPreviewPath([IntPtr]$WindowHandle) {
    $root = [Windows.Automation.AutomationElement]::FromHandle($WindowHandle)
    $paneCondition = [Windows.Automation.PropertyCondition]::new(
        [Windows.Automation.AutomationElement]::ControlTypeProperty, [Windows.Automation.ControlType]::Pane)
    $editCondition = [Windows.Automation.PropertyCondition]::new(
        [Windows.Automation.AutomationElement]::ControlTypeProperty, [Windows.Automation.ControlType]::Edit)
    # Only read editors in visible file-preview panels.
    $paths = foreach ($pane in $root.FindAll([Windows.Automation.TreeScope]::Descendants, $paneCondition)) {
        if ($pane.Current.IsOffscreen -or $pane.Current.AutomationId -notlike 'app-shell-tab-panel-app-shell-tab:*') { continue }
        foreach ($editor in $pane.FindAll([Windows.Automation.TreeScope]::Descendants, $editCondition)) {
            if (-not $editor.Current.IsOffscreen -and $editor.Current.Name -match '^/?(?<path>[A-Za-z]:[\\/][^\r\n]+)$') {
                $Matches.path
            }
        }
    }
    $paths = @($paths | Select-Object -Unique)
    if ($paths.Count -eq 1) { return $paths[0] }
    if ($paths.Count -gt 1) { throw 'More than one file preview is visible.' }
}

if ($CheckPreview) {
    $window = Get-Process ChatGPT,Codex -ErrorAction SilentlyContinue |
        Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
    $path = Get-CodexPreviewPath $window.MainWindowHandle
    if (-not $path) { throw 'No file preview found.' }
    Get-IdeaTarget $path
    return
}

if ($PSBoundParameters.ContainsKey('CheckReference')) {
    if ($OpenReference) { Open-InIdea $CheckReference }
    else { Get-IdeaTarget $CheckReference }
    return
}

Add-Type -ReferencedAssemblies System.Windows.Forms -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Windows.Forms;

public sealed class CodexIdeaHotkey : NativeWindow, IDisposable
{
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool RegisterHotKey(IntPtr hWnd, int id, uint modifiers, uint key);
    [DllImport("user32.dll")]
    private static extern bool UnregisterHotKey(IntPtr hWnd, int id);
    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);

    public event Action<IntPtr> Pressed;

    public CodexIdeaHotkey()
    {
        CreateHandle(new CreateParams());
        if (!RegisterHotKey(Handle, 1, 0x4005, 0x4F))
        {
            DestroyHandle();
            throw new InvalidOperationException("Alt+Shift+O is already in use.");
        }
    }

    protected override void WndProc(ref Message message)
    {
        if (message.Msg == 0x0312 && message.WParam.ToInt32() == 1)
        {
            uint id;
            IntPtr foreground = GetForegroundWindow();
            GetWindowThreadProcessId(foreground, out id);
            try
            {
                using (var process = System.Diagnostics.Process.GetProcessById((int)id))
                {
                    if (process.ProcessName.Equals("ChatGPT", StringComparison.OrdinalIgnoreCase)
                        || process.ProcessName.Equals("Codex", StringComparison.OrdinalIgnoreCase))
                        { var handler = Pressed; if (handler != null) handler(foreground); }
                }
            }
            catch (ArgumentException) { }
        }
        base.WndProc(ref message);
    }

    public void Dispose()
    {
        UnregisterHotKey(Handle, 1);
        DestroyHandle();
    }
}
"@

$hotkey = [CodexIdeaHotkey]::new()
$tray = [Windows.Forms.NotifyIcon]::new()
$tray.Icon = [Drawing.SystemIcons]::Application
$tray.Text = 'Codex to IDEA | Alt+Shift+O'
$menu = [Windows.Forms.ContextMenuStrip]::new()
$quit = $menu.Items.Add('Exit Codex to IDEA')
$quit.add_Click({ [Windows.Forms.Application]::ExitThread() })
$tray.ContextMenuStrip = $menu
$tray.Visible = $true
$hotkey.add_Pressed({
    param([IntPtr]$WindowHandle)
    try {
        $reference = Get-CodexPreviewPath $WindowHandle
        if (-not $reference) { $reference = [Windows.Forms.Clipboard]::GetText() }
        Open-InIdea $reference
    }
    catch { $tray.ShowBalloonTip(3000, 'Codex to IDEA', $_.Exception.Message, 'Warning') }
})
try { [Windows.Forms.Application]::Run() }
finally {
    $tray.Dispose()
    $menu.Dispose()
    $hotkey.Dispose()
}
