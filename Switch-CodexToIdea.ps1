param([string]$CheckReference, [switch]$OpenReference, [switch]$CheckPreview, [int]$HoverX = -1, [int]$HoverY = -1)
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

function Get-HoveredSourceLine($Editor, [string]$Path, [Drawing.Point]$Point) {
    $text = $Editor.GetCurrentPattern([Windows.Automation.TextPattern]::Pattern)
    $document = $text.DocumentRange
    $preview = $document.GetText(-1) -replace '\s'
    if (-not $preview) { return }

    # Chromium may omit blank rows or expose only a portion of the document.
    $lines = [IO.File]::ReadAllLines($Path)
    $source = ($lines -join '') -replace '\s'
    $start = $source.IndexOf($preview, [StringComparison]::Ordinal)
    $previewIsUnique = $start -ge 0 -and $start -eq $source.LastIndexOf($preview, [StringComparison]::Ordinal)

    foreach ($range in $text.GetVisibleRanges()) {
        foreach ($bounds in $range.GetBoundingRectangles()) {
            if ($Point.Y -lt $bounds.Top -or $Point.Y -ge $bounds.Bottom) { continue }
            $fragment = $range.GetText(-1) -replace '\s'
            if (-not $fragment) { return }

            # Map the displayed segment back to the original source offset.
            $prefix = $document.Clone()
            $prefix.MoveEndpointByRange(
                [Windows.Automation.Text.TextPatternRangeEndpoint]::End,
                $range,
                [Windows.Automation.Text.TextPatternRangeEndpoint]::Start)
            $before = $prefix.GetText(-1) -replace '\s'
            $offset = $before.Length
            if ($previewIsUnique -and $preview.StartsWith($before + $fragment, [StringComparison]::Ordinal)) {
                $offset += $start
            }
            else {
                # A unique segment can still identify a line when the accessible document is incomplete.
                $offset = $source.IndexOf($fragment, [StringComparison]::Ordinal)
                if ($offset -lt 0 -or $offset -ne $source.LastIndexOf($fragment, [StringComparison]::Ordinal)) { return }
            }

            for ($line = 0; $line -lt $lines.Count; $line++) {
                $length = ($lines[$line] -replace '\s').Length
                if ($offset -lt $length) { return $line + 1 }
                $offset -= $length
            }
            return
        }
    }
}

function Get-CodexPreviewPath([IntPtr]$WindowHandle, [Drawing.Point]$Point) {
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
                $path = $Matches.path
                if ($pane.Current.BoundingRectangle.Contains($Point.X, $Point.Y)) {
                    try {
                        $line = Get-HoveredSourceLine $editor $path $Point
                        if ($line) { $path = "${path}:$line" }
                    }
                    catch {
                        # The file can still open if the preview changed during inspection.
                    }
                }
                $path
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
    $path = Get-CodexPreviewPath $window.MainWindowHandle ([Drawing.Point]::new($HoverX, $HoverY))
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

    public event Action<IntPtr, int> Pressed;

    public CodexIdeaHotkey()
    {
        CreateHandle(new CreateParams());
        if (!RegisterHotKey(Handle, 1, 0x4005, 0x4F) || !RegisterHotKey(Handle, 2, 0x4005, 0x44))
        {
            DestroyHandle();
            throw new InvalidOperationException("Alt+Shift+O or Alt+Shift+D is already in use.");
        }
    }

    protected override void WndProc(ref Message message)
    {
        if (message.Msg == 0x0312 && (message.WParam.ToInt32() == 1 || message.WParam.ToInt32() == 2))
        {
            uint id;
            IntPtr foreground = GetForegroundWindow();
            GetWindowThreadProcessId(foreground, out id);
            try
            {
                using (var process = System.Diagnostics.Process.GetProcessById((int)id))
                {
                    if (process.ProcessName.Equals("ChatGPT", StringComparison.OrdinalIgnoreCase)
                        || process.ProcessName.Equals("Codex", StringComparison.OrdinalIgnoreCase)
                        || (message.WParam.ToInt32() == 2 && process.ProcessName.Equals("idea64", StringComparison.OrdinalIgnoreCase)))
                        { var handler = Pressed; if (handler != null) handler(foreground, message.WParam.ToInt32()); }
                }
            }
            catch (ArgumentException) { }
        }
        base.WndProc(ref message);
    }

    public void Dispose()
    {
        UnregisterHotKey(Handle, 1); UnregisterHotKey(Handle, 2);
        DestroyHandle();
    }
}
"@

function Open-LatestReviewBatch {
    $directory = Join-Path $PSScriptRoot 'review-batches'
    $batch = Get-ChildItem -LiteralPath $directory -Directory -ErrorAction SilentlyContinue |
        ForEach-Object {
            $manifest = Join-Path $_.FullName 'review.json'
            if (Test-Path -LiteralPath $manifest) {
                $review = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
                if (@($review.Files).Count -gt 0) {
                    [pscustomobject]@{ Directory = $_; Finished = (Get-Item -LiteralPath $manifest).LastWriteTimeUtc }
                }
            }
        } | Sort-Object Finished -Descending | Select-Object -First 1
    if (-not $batch) { throw 'No completed review batch is available.' }

    # Open the snapshots together in IDEA's folder comparison.
    $idea = Get-Process idea64 -ErrorAction SilentlyContinue |
        Where-Object Path | Select-Object -First 1 -ExpandProperty Path
    if (-not $idea) { throw 'Start IntelliJ IDEA before opening a review batch.' }
    $before = Join-Path $batch.Directory.FullName 'before'
    $after = Join-Path $batch.Directory.FullName 'after'
    Start-Process -FilePath $idea -ArgumentList "diff `"$before`" `"$after`""
}

$hotkey = [CodexIdeaHotkey]::new()
$tray = [Windows.Forms.NotifyIcon]::new()
$tray.Icon = [Drawing.SystemIcons]::Application
$tray.Text = 'Codex to IDEA | Alt+Shift+O / Alt+Shift+D'
$menu = [Windows.Forms.ContextMenuStrip]::new()
$quit = $menu.Items.Add('Exit Codex to IDEA')
$quit.add_Click({ [Windows.Forms.Application]::ExitThread() })
$tray.ContextMenuStrip = $menu
$tray.Visible = $true
$hotkey.add_Pressed({
    param([IntPtr]$WindowHandle, [int]$HotkeyId)
    try {
        if ($HotkeyId -eq 2) { Open-LatestReviewBatch; return }
        $reference = Get-CodexPreviewPath $WindowHandle ([Windows.Forms.Cursor]::Position)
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