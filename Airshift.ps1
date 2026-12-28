$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase
Add-Type @"
using System.Runtime.InteropServices;
public static class AirshiftWindows {
    [DllImport("user32.dll")] public static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(System.IntPtr window);
    [DllImport("user32.dll")] public static extern bool IsIconic(System.IntPtr window);
    [DllImport("user32.dll")] public static extern bool ShowWindowAsync(System.IntPtr window, int command);
    [DllImport("dwmapi.dll")] public static extern int DwmSetWindowAttribute(System.IntPtr window, int attribute, ref int value, int size);
}
"@

$reader = [System.Xml.XmlNodeReader]::new([xml](Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'Airshift.xaml')))
$window = [Windows.Markup.XamlReader]::Load($reader)
$ui = @{}
foreach ($name in @('OpenOutput','OpenNotepad','Refresh','Target','TargetHint','CommandBox','Run','Stop',
    'Screenshot','Activity','Offline','Gemini','ModeHint','MaskedKey','VisibleKey','Reveal','KeyState','Model','Status')) {
    $ui[$name] = $window.FindName($name)
}
$script:job = $null
$script:readTask = $null
$script:stopping = $false
$script:finished = $false
$script:revealed = $false
$script:draft = 'Write a short checklist for a weekend bike ride and save it as ride.txt.'
$offlineCommand = 'Write a three-item packing list and save it as packing.txt.'
$demoFolder = Join-Path $PSScriptRoot 'demo'
$encoding = [Text.UTF8Encoding]::new($false)

function Add-Activity([string]$message) {
    $ui.Activity.AppendText(('{0:HH:mm:ss}  {1}' -f [DateTime]::Now, $message) + [Environment]::NewLine)
    $ui.Activity.ScrollToEnd()
}
function Set-Status([string]$message, [bool]$isError = $false) {
    $ui.Status.Text = $message
    $color = if ($isError) { '#FFAAAF' } else { '#AAB6C8' }
    $ui.Status.Foreground = [Windows.Media.BrushConverter]::new().ConvertFromString($color)
}
function Get-Key {
    if ($script:revealed) { return $ui.VisibleKey.Text }
    return $ui.MaskedKey.Password
}
function Set-KeyStatus {
    $length = (Get-Key).Trim().Length
    $ui.KeyState.Text = if ($length) { "$length characters entered" } else { 'No key entered' }
}
function Set-KeyVisibility([bool]$show) {
    if ($show -eq $script:revealed) { return }
    $value = Get-Key
    $script:revealed = $show
    if ($show) {
        $ui.VisibleKey.Text = $value
        $ui.VisibleKey.Visibility = 'Visible'
        $ui.MaskedKey.Visibility = 'Collapsed'
        $ui.Reveal.Content = 'Hide'
        [void]$ui.VisibleKey.Focus()
        $ui.VisibleKey.SelectionStart = $ui.VisibleKey.Text.Length
    } else {
        $ui.MaskedKey.Password = $value
        $ui.MaskedKey.Visibility = 'Visible'
        $ui.VisibleKey.Visibility = 'Collapsed'
        $ui.VisibleKey.Clear()
        $ui.Reveal.Content = 'Show'
        [void]$ui.MaskedKey.Focus()
    }
    Set-KeyStatus
}
function Set-Mode {
    if ($ui.Offline.IsChecked) {
        if (-not $ui.CommandBox.IsReadOnly) { $script:draft = $ui.CommandBox.Text }
        $ui.CommandBox.Text = $offlineCommand
        $ui.CommandBox.IsReadOnly = $true
        $ui.ModeHint.Text = 'Try a sample task without an API key.'
        $ui.Run.Content = 'Run demo'
    } else {
        $ui.CommandBox.IsReadOnly = $false
        $ui.CommandBox.Text = $script:draft
        $ui.ModeHint.Text = 'Use your Gemini key to run a custom command.'
        $ui.Run.Content = 'Run command'
    }
}
function Refresh-Targets {
    $previous = $ui.Target.SelectedItem
    $previousHandle = if ($previous) { $previous.Tag }
    $ui.Target.Items.Clear()
    foreach ($process in (Get-Process -Name Notepad -ErrorAction SilentlyContinue)) {
        if (-not $process.MainWindowHandle -or -not $process.MainWindowTitle) { continue }
        $item = [Windows.Controls.ListBoxItem]::new()
        $item.Content = $process.MainWindowTitle
        $item.Tag = $process.MainWindowHandle.ToInt64()
        [void]$ui.Target.Items.Add($item)
        if ($item.Tag -eq $previousHandle) { $ui.Target.SelectedItem = $item }
    }
    if ($ui.Target.Items.Count) {
        if (-not $ui.Target.SelectedItem) { $ui.Target.SelectedIndex = 0 }
        $ui.TargetHint.Text = 'Choose a window with a blank tab.'
    } else {
        $ui.TargetHint.Text = 'Open Notepad to start.'
    }
}
function Send-WorkerBytes([string]$text) {
    $bytes = $encoding.GetBytes($text + "`n")
    $script:job.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
    $script:job.StandardInput.BaseStream.Flush()
}
function Set-Busy([bool]$busy) {
    foreach ($name in @('Refresh','OpenNotepad','OpenOutput','Target','Run','Screenshot')) {
        $ui[$name].IsEnabled = -not $busy
    }
    $ui.Stop.IsEnabled = $busy
}
function Start-Task([bool]$preview) {
    if ($script:job) { return }
    if (-not $ui.Target.SelectedItem) { Set-Status 'Select a Notepad window.' $true; return }
    $demoMode = [bool]$ui.Offline.IsChecked
    $commandText = $ui.CommandBox.Text.Trim()
    $key = (Get-Key).Trim()
    $model = $ui.Model.Text.Trim()
    if (-not $preview -and -not $demoMode) {
        if (-not $key) {
            Set-Status 'Enter your Gemini API key.' $true
            if ($script:revealed) { [void]$ui.VisibleKey.Focus() } else { [void]$ui.MaskedKey.Focus() }
            return
        }
        if (-not $commandText -or $commandText.Length -gt 1500) {
            Set-Status 'Enter a command of up to 1,500 characters.' $true
            [void]$ui.CommandBox.Focus()
            return
        }
    }
    $request = @{
        handle = $ui.Target.SelectedItem.Tag
        preview = $preview
        demo = $demoMode
        command = $commandText
        key = if (-not $preview -and -not $demoMode) { $key } else { '' }
        model = $model
    }
    try {
        $targetHandle = [IntPtr][long]$request.handle
        if ([AirshiftWindows]::IsIconic($targetHandle)) {
            [void][AirshiftWindows]::ShowWindowAsync($targetHandle, 9)
        }
        if (-not [AirshiftWindows]::SetForegroundWindow($targetHandle)) {
            Set-Status 'Could not focus Notepad. Refresh the window list and try again.' $true
            return
        }
        $info = [Diagnostics.ProcessStartInfo]::new()
        $info.FileName = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
        $info.Arguments = '-X utf8 "' + (Join-Path $PSScriptRoot 'airshift.py') + '"'
        $info.WorkingDirectory = $PSScriptRoot
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardInput = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $info.StandardOutputEncoding = $encoding
        $info.StandardErrorEncoding = $encoding
        [void]$info.EnvironmentVariables.Remove('GEMINI_API_KEY')
        $script:job = [Diagnostics.Process]::Start($info)
        $script:errorTask = $script:job.StandardError.ReadToEndAsync()
        $script:readTask = $script:job.StandardOutput.ReadLineAsync()
        $script:stopping = $false
        $script:finished = $false
        Send-WorkerBytes ($request | ConvertTo-Json -Compress)
        Set-Busy $true
        $action = if ($preview) { 'Capturing Notepad…' } else { 'Running in Notepad…' }
        Set-Status $action
        Add-Activity $action
    } catch {
        if ($script:job) { $script:job.StandardInput.Close(); $script:job.Dispose() }
        $script:job = $null
        Set-Busy $false
        Set-Status 'Airshift could not start its Python worker. Relaunch from the project folder.' $true
    }
}
function Stop-Task {
    if (-not $script:job -or $script:finished -or $script:stopping) { return }
    $script:stopping = $true
    try { Send-WorkerBytes 'stop' } catch { return }
    Set-Status 'Stopping…'
}
function Show-Screenshot([string]$data) {
    $stream = [IO.MemoryStream]::new([Convert]::FromBase64String($data))
    try {
        $bitmap = [Windows.Media.Imaging.BitmapImage]::new()
        $bitmap.BeginInit()
        $bitmap.CacheOption = 'OnLoad'
        $bitmap.StreamSource = $stream
        $bitmap.EndInit()
    } finally { $stream.Dispose() }
    $image = [Windows.Controls.Image]::new()
    $image.Source = $bitmap
    $preview = [Windows.Window]::new()
    $preview.Title = 'Airshift — local screenshot'
    $preview.Width = 900
    $preview.Height = 620
    $preview.Background = $window.Background
    $preview.Owner = $window
    $preview.WindowStartupLocation = 'CenterOwner'
    $preview.Content = $image
    $preview.Show()
}
$timer = [Windows.Threading.DispatcherTimer]::new()
$timer.Interval = [TimeSpan]::FromMilliseconds(35)
$timer.Add_Tick({
    if (-not $script:job) { return }
    if ([AirshiftWindows]::GetAsyncKeyState(0x77) -lt 0) { Stop-Task }
    while ($script:readTask.IsCompleted) {
        $line = $script:readTask.Result
        if ($null -eq $line) {
            if (-not $script:finished) {
                Set-Status 'The Python worker ended before reporting a result.' $true
                Add-Activity $ui.Status.Text
            }
            $script:job.StandardInput.Close()
            $script:job.Dispose()
            $script:job = $null
            Set-Busy $false
            break
        }
        try {
            $event = ConvertFrom-Json -InputObject $line
            switch ($event.kind) {
                'log' { Add-Activity $event.message }
                'image' { if (-not $script:stopping) { Show-Screenshot $event.message } }
                'done' {
                    $script:finished = $true
                    Set-Status $event.message
                    Add-Activity $event.message
                }
                'error' {
                    $script:finished = $true
                    Set-Status $event.message $true
                    Add-Activity $event.message
                }
            }
        } catch { Set-Status 'Airshift could not show a worker update.' $true }
        $script:readTask = $script:job.StandardOutput.ReadLineAsync()
    }
})

$ui.Refresh.Add_Click({ Refresh-Targets })
$ui.OpenNotepad.Add_Click({
    Start-Process notepad.exe
    $refreshTimer = [Windows.Threading.DispatcherTimer]::new()
    $refreshTimer.Interval = [TimeSpan]::FromSeconds(1)
    $refreshTimer.Add_Tick({ param($source, $args) $source.Stop(); Refresh-Targets })
    $refreshTimer.Start()
})
$ui.OpenOutput.Add_Click({
    [void][IO.Directory]::CreateDirectory($demoFolder)
    Start-Process explorer.exe -ArgumentList ('"' + $demoFolder + '"')
})
$ui.Offline.Add_Checked({ Set-Mode })
$ui.Gemini.Add_Checked({ Set-Mode })
$ui.MaskedKey.Add_PasswordChanged({ Set-KeyStatus })
$ui.VisibleKey.Add_TextChanged({ Set-KeyStatus })
$ui.Reveal.Add_Click({ Set-KeyVisibility (-not $script:revealed) })
$window.Add_Deactivated({ if ($script:revealed) { Set-KeyVisibility $false } })
$ui.Run.Add_Click({ Start-Task $false })
$ui.Screenshot.Add_Click({ Start-Task $true })
$ui.Stop.Add_Click({ Stop-Task })
$window.Add_SourceInitialized({
    $darkTitle = 1
    $handle = [Windows.Interop.WindowInteropHelper]::new($window).Handle
    [void][AirshiftWindows]::DwmSetWindowAttribute($handle, 20, [ref]$darkTitle, 4)
})
$window.Add_Closing({
    $timer.Stop()
    if ($script:job) { Stop-Task; $script:job.StandardInput.Close() }
})
$ui.CommandBox.Text = $script:draft
$ui.MaskedKey.Password = [string]$env:GEMINI_API_KEY
if ($env:AIRSHIFT_MODEL) { $ui.Model.Text = $env:AIRSHIFT_MODEL }
if ($ui.MaskedKey.Password) { $ui.Gemini.IsChecked = $true }
Set-Mode
Set-KeyStatus
Refresh-Targets
$timer.Start()
[void]$window.ShowDialog()
