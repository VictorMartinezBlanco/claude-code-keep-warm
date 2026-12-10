# Tray icon (next to the clock) for keep_warm.py: the list of open Claude Code chats, each with its switch.
#   any click      opens or closes the list, a small window above the clock: one row per open chat of the VS Code
#                  extension or the terminal (its title, where it runs, model, size, whether its cache is being kept
#                  warm and, if not, why), a switch per chat, "Pause all", "Open log" and "Quit"
#   a row's switch keep_warm.py chat on|off <id>: the chat is kept (or never) until switched again or closed
#   Pause all      the switch file off: no message at all, the choices kept; again to resume
#   under the title, in amber: what is stopping every message, when something is (the scheduled task is not running,
#                  the choices cannot be read): the "warning" of the list
#   tooltip        how many chats are switched on, messages sent today and what they cost
# Orange when something is switched on, a grey ring otherwise: nothing on, paused, or the last run found that the
# choices or config.json cannot be used (the list says which). Every 20 s it re-reads the summary that keep_warm.py
# leaves in its state file, so the icon is as fresh as the last run: a scheduled task that has stopped shows in the
# list, not in the icon. The list itself is asked to keep_warm.py (list --json) when it opens and every 20 s while it
# stays open. All the rules and texts of the rows live in keep_warm.py.
# Started hidden at sign-in by the Task Scheduler task "Claude Code keep warm tray" (install.ps1); one instance at a
# time. Must run under Windows PowerShell 5.1 (powershell.exe) with -STA.
#   -Snapshot <png> [-ListJson <file>] [-SwitchChat <id>=on|off] [-KwArgs <args>]
#        tests: build the list (from that file, or live), optionally switch one chat first, save the list as an image
#        and exit. -KwArgs is added to every keep_warm.py call (other state files).

param([string]$Snapshot = '', [string]$ListJson = '', [string]$SwitchChat = '', [string[]]$KwArgs = @(),
      [string]$TaskName = 'Claude Code keep warm')

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type 'using System; using System.Runtime.InteropServices; public static class KeepWarmDpi { [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v); }'
[void][KeepWarmDpi]::SetProcessDpiAwarenessContext([IntPtr](-2))   # DPI_AWARENESS_CONTEXT_SYSTEM_AWARE: sharp text
[Windows.Forms.Application]::EnableVisualStyles()

if (-not $Snapshot) {
    # One icon per task name.
    $mutex = New-Object Threading.Mutex($false, ('Local\ClaudeCodeKeepWarmTray-' + ($TaskName -replace '[^A-Za-z0-9]', '_')))
    try { $owned = $mutex.WaitOne(0) } catch {
        # A previous instance that was killed leaves the mutex abandoned: the wait then throws, but this process owns it.
        $owned = ($_.Exception -is [Threading.AbandonedMutexException]) -or ($_.Exception.InnerException -is [Threading.AbandonedMutexException])
    }
    if (-not $owned) { exit 0 }
}

# The tool's folder, by the same rule as keep_warm.py: the variable counts only when it is a full path (a drive and a
# root, or a share). -cmatch, not -match, which folds case by the regional format: under a Turkish one "I:\" would
# not be a drive here and would be one for Python.
function Get-StateHome([string]$value) {
    if ($value -cmatch '^([A-Za-z]:[\\/]|\\\\)') { return $value }
    return [IO.Path]::Combine($env:USERPROFILE, '.claude-keep-warm')
}

# Combine, not Join-Path, which fails for a drive that is not there (one not connected yet at sign-in).
$KwHome     = Get-StateHome ([string]$env:CLAUDE_KEEP_WARM_HOME)
$SwitchFile = [IO.Path]::Combine($KwHome, 'switch.json')
$StateFile  = [IO.Path]::Combine($KwHome, 'state.json')
$LogFile    = [IO.Path]::Combine($KwHome, 'keep-warm.log')
if ($Snapshot) { $LogFile = Join-Path $env:TEMP 'keep-warm-tray-snapshot.log' }   # the tests stay out of the real log
$Script     = Join-Path $PSScriptRoot 'keep_warm.py'
$Inv        = [Globalization.CultureInfo]::InvariantCulture
$Dot        = ' ' + [char]0x00B7 + ' '   # this file stays ASCII: Windows PowerShell 5.1 reads a file without BOM as ANSI

function Write-TrayLog([string]$line) {
    try { Add-Content -LiteralPath $LogFile -Encoding UTF8 -Value ("{0:yyyy-MM-dd HH:mm:ss} tray {1}" -f (Get-Date), $line) } catch { }
}

# python.exe next to the pythonw.exe the scheduled task runs; else the one on the PATH.
function Find-Python {
    try {
        $exe = [string](Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop).Actions[0].Execute
        $py = Join-Path (Split-Path $exe) 'python.exe'
        if (Test-Path -LiteralPath $py) { return $py }
    } catch { }
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return 'python.exe'
}
$Python = Find-Python

# One argument of a command line, quoted by the rule Windows programs read it back with: a backslash stands for
# itself except in front of a double quote, so the backslashes right before a quote (the closing one too) are
# doubled, and a quote inside the value gets one of its own. A value that ended in a backslash would otherwise take
# the closing quote for its own and run on into the next argument.
function ConvertTo-Argument([string]$value) {
    # \z, not $: the very end of the value, which $ would also find in front of a last line break.
    return '"' + (($value -replace '(\\*)"', '$1$1\"') -replace '(\\+)\z', '$1$1') + '"'
}

# Runs keep_warm.py with these arguments, hidden; returns its standard output (UTF-8), or throws.
function Invoke-KeepWarm([string[]]$arguments) {
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $Python
    $psi.Arguments = (@($Script) + $arguments + $KwArgs | ForEach-Object { ConvertTo-Argument $_ }) -join ' '
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
    # The tray is not a chat. Started from one (a test, a restart by hand) it would pass that chat's session id on, and
    # keep_warm.py would take `chat on <id>` for that chat switching another one on by itself, and refuse it.
    foreach ($name in @($psi.EnvironmentVariables.Keys)) {
        if ($name -like 'CLAUDE_CODE_*' -or $name -eq 'CLAUDECODE') { $psi.EnvironmentVariables.Remove($name) }
    }
    $p = [Diagnostics.Process]::Start($psi)
    $out = $p.StandardOutput.ReadToEndAsync()
    $err = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit(20000)) { try { $p.Kill() } catch { }; throw 'keep_warm.py did not answer in 20 s' }
    if ($p.ExitCode -ne 0) { throw ("keep_warm.py exit {0}: {1}{2}" -f $p.ExitCode, $out.Result, $err.Result).Trim() }
    return $out.Result
}

# Same rule as keep_warm.py: only a JSON object with "on": true is on. Missing, damaged or unreadable: off (paused),
# so nothing is spent by mistake.
function Get-SwitchOn {
    try {
        $text = [IO.File]::ReadAllText($SwitchFile, [Text.Encoding]::UTF8).Trim([char]0xFEFF, ' ', "`r", "`n", "`t")
        if (-not $text.StartsWith('{')) { return $false }   # an array or anything else is not a switch
        $data = ConvertFrom-Json $text
        $prop = @($data.PSObject.Properties | Where-Object { $_.Name -ceq 'on' })   # "On" is not "on" for Python
        return ($prop.Count -eq 1) -and ($prop[0].Value -is [bool]) -and $prop[0].Value
    } catch { return $false }
}

# Written whole to a temporary file, then swapped in with File.Replace (one step: a reader never finds the file
# missing). Retried while keep_warm.py has it open for a moment.
function Set-SwitchOn([bool]$on) {
    New-Item -ItemType Directory -Force -Path $KwHome | Out-Null
    $tmp = "$SwitchFile.tmp"
    $json = '{"on": ' + $on.ToString().ToLowerInvariant() + ', "changed": "' + (Get-Date).ToString('s') + '"}'
    [IO.File]::WriteAllText($tmp, $json, (New-Object Text.UTF8Encoding($false)))
    for ($attempt = 1; ; $attempt++) {
        try {
            # [NullString]::Value: a plain $null would reach .NET as "" ("The path is empty"); no backup file is wanted.
            if ([IO.File]::Exists($SwitchFile)) { [IO.File]::Replace($tmp, $SwitchFile, [NullString]::Value) } else { [IO.File]::Move($tmp, $SwitchFile) }
            return
        } catch {
            # .NET errors reach PowerShell wrapped (MethodInvocationException), so a typed catch would miss them.
            if ($attempt -ge 10) { throw }
            Start-Sleep -Milliseconds 200
        }
    }
}

function New-StateIcon([bool]$on) {
    $bmp = New-Object Drawing.Bitmap 32, 32
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.Clear([Drawing.Color]::Transparent)
    if ($on) {
        $orange = New-Object Drawing.SolidBrush ([Drawing.Color]::FromArgb(255, 217, 119, 87))
        $g.FillEllipse($orange, 1, 1, 30, 30)
        $g.FillEllipse([Drawing.Brushes]::White, 11, 11, 10, 10)
        $orange.Dispose()
    } else {
        $pen = New-Object Drawing.Pen ([Drawing.Color]::FromArgb(255, 150, 150, 150)), 4
        $g.DrawEllipse($pen, 3, 3, 26, 26)
        $pen.Dispose()
    }
    $g.Dispose()
    return [Drawing.Icon]::FromHandle($bmp.GetHicon())
}

function Get-Summary {
    try { return (Get-Content -LiteralPath $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json).summary } catch { return $null }
}

function Get-Tooltip($s, [bool]$on) {
    if (-not $on) { return "Keep warm: paused${Dot}click for the list" }
    if ($s -and $s.stopped) { return "Keep warm: stopped by a problem${Dot}click for the list" }   # the list says which
    $chosen = 0; $open = 0; $sent = 0; $usd = 0.0
    if ($s) {
        $chosen = [int]$s.chosen; $open = [int]$s.open
        if ([string]$s.day -eq (Get-Date).ToString('yyyy-MM-dd')) { $sent = [int]$s.sent; $usd = [double]$s.usd }
    }
    $text = ('Keep warm: {0} of {1} on{2}today {3} message{4}, ${5}' -f $chosen, $open, $Dot, $sent,
        $(if ($sent -eq 1) { '' } else { 's' }), $usd.ToString('0.00', $Inv))
    if ($text.Length -gt 63) { $text = $text.Substring(0, 63) }   # NotifyIcon.Text takes at most 63 characters
    return $text
}

# --- The list window

$probe = New-Object Windows.Forms.Form
$g0 = $probe.CreateGraphics(); $Scale = $g0.DpiX / 96.0; $g0.Dispose(); $probe.Dispose()
function S([double]$px) { return [int][Math]::Round($px * $Scale) }

$FontTitle  = New-Object Drawing.Font('Segoe UI', 9.75, [Drawing.FontStyle]::Bold)
$FontRow    = New-Object Drawing.Font('Segoe UI', 9.75)
$FontDetail = New-Object Drawing.Font('Segoe UI', 8.75)
$Grey   = [Drawing.Color]::FromArgb(255, 96, 96, 96)
$Green  = [Drawing.Color]::FromArgb(255, 24, 110, 52)
$Amber  = [Drawing.Color]::FromArgb(255, 160, 82, 0)
$Line   = [Drawing.Color]::FromArgb(255, 226, 226, 226)
$Width  = S 560

$form = New-Object Windows.Forms.Form
$form.FormBorderStyle = 'None'
$form.ShowInTaskbar = $false
$form.TopMost = $true
$form.StartPosition = 'Manual'
$form.BackColor = [Drawing.Color]::White
$form.KeyPreview = $true
$form.Width = $Width
$form.Padding = New-Object Windows.Forms.Padding(1)   # a 1-px frame, painted below

$frame = New-Object Windows.Forms.Panel
$frame.Dock = 'Fill'
$frame.BackColor = [Drawing.Color]::White
$form.Controls.Add($frame)

$header = New-Object Windows.Forms.Panel
$header.Dock = 'Top'
$header.Height = S 64
$lblHead = New-Object Windows.Forms.Label
$lblHead.Font = New-Object Drawing.Font('Segoe UI', 11, [Drawing.FontStyle]::Bold)
$lblHead.AutoSize = $true
$lblHead.Location = New-Object Drawing.Point((S 12), (S 8))
$lblToday = New-Object Windows.Forms.Label
$lblToday.Font = $FontDetail
$lblToday.ForeColor = $Grey
$lblToday.AutoSize = $true
$btnPause = New-Object Windows.Forms.Button
$btnPause.Font = $FontRow
$btnPause.AutoSize = $true
$btnPause.Location = New-Object Drawing.Point((S 12), (S 32))
$lblWarn = New-Object Windows.Forms.Label
$lblWarn.Font = $FontDetail
$lblWarn.ForeColor = $Amber
$lblWarn.AutoSize = $true
$lblWarn.UseMnemonic = $false
$lblWarn.MaximumSize = New-Object Drawing.Size(($Width - (S 26)), 0)
$lblWarn.Location = New-Object Drawing.Point((S 12), (S 64))
$lblWarn.Visible = $false
$header.Controls.AddRange(@($lblHead, $lblToday, $btnPause, $lblWarn))

$list = New-Object Windows.Forms.FlowLayoutPanel
$list.Dock = 'Fill'
$list.FlowDirection = 'TopDown'
$list.WrapContents = $false
$list.AutoScroll = $true

$footer = New-Object Windows.Forms.Panel
$footer.Dock = 'Bottom'
$footer.Height = S 30
$lnkRefresh = New-Object Windows.Forms.LinkLabel; $lnkRefresh.Text = 'Refresh'
$lnkLog = New-Object Windows.Forms.LinkLabel; $lnkLog.Text = 'Open log'
$lnkQuit = New-Object Windows.Forms.LinkLabel; $lnkQuit.Text = 'Quit'
$x = S 12
foreach ($l in @($lnkRefresh, $lnkLog)) {
    $l.Font = $FontDetail; $l.AutoSize = $true; $l.Location = New-Object Drawing.Point($x, (S 7)); $footer.Controls.Add($l)
    $x += [Windows.Forms.TextRenderer]::MeasureText($l.Text, $FontDetail).Width + (S 18)
}
$lnkQuit.Font = $FontDetail; $lnkQuit.AutoSize = $true
$lnkQuit.Location = New-Object Drawing.Point(($Width - (S 52)), (S 7))
$footer.Controls.Add($lnkQuit)

$frame.Controls.Add($list)
$frame.Controls.Add($footer)
$frame.Controls.Add($header)

$form.add_Paint({ param($src, $e)
    $pen = New-Object Drawing.Pen ([Drawing.Color]::FromArgb(255, 180, 180, 180))
    $e.Graphics.DrawRectangle($pen, 0, 0, $form.Width - 1, $form.Height - 1)
    $pen.Dispose()
})

$script:data = $null
$script:listError = $null
$script:notice = ''   # a switch that did not take: said in the warning line until the next one works

function Get-ListData {
    if ($ListJson) { return (Get-Content -LiteralPath $ListJson -Raw -Encoding UTF8 | ConvertFrom-Json) }
    return (Invoke-KeepWarm @('list', '--json') | ConvertFrom-Json)
}

function New-ChatRow($r, [int]$width) {
    $row = New-Object Windows.Forms.Panel
    $row.Width = $width
    $row.Margin = New-Object Windows.Forms.Padding(0)
    $row.BackColor = [Drawing.Color]::White
    $check = New-Object Windows.Forms.CheckBox
    $check.Checked = [bool]$r.checked
    $check.AutoSize = $true
    $check.Location = New-Object Drawing.Point((S 12), (S 9))
    $check.Tag = [string]$r.sid
    $check.Cursor = [Windows.Forms.Cursors]::Hand
    $check.add_Click({ param($src, $e) Switch-Chat ([string]$src.Tag) $src.Checked })
    $left = S 38
    $textWidth = $width - $left - (S 14)
    $title = New-Object Windows.Forms.Label
    $title.UseMnemonic = $false   # a title is plain text: with mnemonics on, its "&" would vanish
    $title.Text = [string]$r.title
    $title.Font = $FontTitle
    $title.ForeColor = [Drawing.Color]::FromArgb(255, 32, 32, 32)
    $title.AutoEllipsis = $true
    $title.Location = New-Object Drawing.Point($left, (S 7))
    $title.Size = New-Object Drawing.Size($textWidth, ($FontTitle.Height + (S 2)))
    $detail = New-Object Windows.Forms.Label
    $detail.UseMnemonic = $false
    $detail.Text = [string]$r.detail
    $detail.Font = $FontDetail
    $detail.ForeColor = switch ([string]$r.tone) { 'ok' { $Green } 'warn' { $Amber } default { $Grey } }
    $flags = [Windows.Forms.TextFormatFlags]::WordBreak -bor [Windows.Forms.TextFormatFlags]::NoPrefix
    $h = [Windows.Forms.TextRenderer]::MeasureText($detail.Text, $FontDetail, (New-Object Drawing.Size($textWidth, 0)), $flags).Height
    $detail.Location = New-Object Drawing.Point($left, ($title.Bottom + (S 1)))
    $detail.Size = New-Object Drawing.Size($textWidth, ($h + (S 2)))
    $row.Controls.AddRange(@($check, $title, $detail))
    $row.Height = $detail.Bottom + (S 9)
    $row.add_Paint({ param($src, $e)
        $pen = New-Object Drawing.Pen $Line
        $e.Graphics.DrawLine($pen, (S 12), $src.Height - 1, $src.Width - (S 12), $src.Height - 1)
        $pen.Dispose()
    })
    return $row
}

function Show-Rows {
    $scrolled = -$list.AutoScrollPosition.Y   # rebuilding the rows would send the list back to its top
    $list.SuspendLayout()
    foreach ($c in @($list.Controls)) { $list.Controls.Remove($c); $c.Dispose() }
    $warn = ''
    $paused = -not (Get-SwitchOn)
    $lblHead.Text = if ($paused) { 'Claude Code keep warm: paused' } else { 'Claude Code keep warm' }
    $btnPause.Text = if ($paused) { 'Resume' } else { 'Pause all' }
    $rowWidth = $Width - (S 2) - [Windows.Forms.SystemInformation]::VerticalScrollBarWidth
    $total = 0
    if ($script:listError) {
        $msg = New-Object Windows.Forms.Label
        $msg.Text = "Could not read the list: $($script:listError)"
        $msg.Font = $FontDetail; $msg.ForeColor = $Amber
        $msg.MaximumSize = New-Object Drawing.Size(($rowWidth - (S 24)), 0); $msg.AutoSize = $true
        $msg.Margin = New-Object Windows.Forms.Padding((S 12), (S 8), 0, (S 8))
        $list.Controls.Add($msg)
        $total = $msg.PreferredSize.Height + (S 16)
        $lblToday.Text = ''
    } else {
        $d = $script:data
        $warn = [string]$d.warning
        $lblToday.Text = ('today {0} message{1}{2}${3}' -f [int]$d.sent_today, $(if ([int]$d.sent_today -eq 1) { '' } else { 's' }), $Dot, ([double]$d.usd_today).ToString('0.00', $Inv))
        $rows = @($d.rows)
        if ($rows.Count -eq 0) {
            $msg = New-Object Windows.Forms.Label
            $msg.Text = 'No chat of VS Code or the terminal is open.'
            $msg.Font = $FontDetail; $msg.ForeColor = $Grey; $msg.AutoSize = $true
            $msg.Margin = New-Object Windows.Forms.Padding((S 12), (S 10), 0, (S 10))
            $list.Controls.Add($msg)
            $total = $msg.PreferredSize.Height + (S 20)
        }
        foreach ($r in $rows) {
            $row = New-ChatRow $r $rowWidth
            $list.Controls.Add($row)
            $total += $row.Height
        }
    }
    $lblToday.Location = New-Object Drawing.Point(($Width - (S 14) - $lblToday.PreferredWidth), (S 12))
    if ($script:notice) { $warn = $(if ($warn) { $warn + ' / ' } else { '' }) + $script:notice }
    $lblWarn.Text = $(if ($warn) { 'Warning: ' + $warn } else { '' })
    $lblWarn.Visible = [bool]$warn
    $header.Height = $(if ($warn) { (S 66) + $lblWarn.PreferredSize.Height + (S 4) } else { S 64 })
    $list.ResumeLayout()
    $work = [Windows.Forms.Screen]::FromPoint([Windows.Forms.Cursor]::Position).WorkingArea
    $height = [Math]::Min($header.Height + $footer.Height + $total + (S 4), [int]($work.Height * 0.8))
    $form.Height = $height
    $form.Location = New-Object Drawing.Point(($work.Right - $form.Width - (S 12)), ($work.Bottom - $form.Height - (S 12)))
    $list.AutoScrollPosition = New-Object Drawing.Point(0, $scrolled)
}

# Reads the list and shows it. With $force off (the refresh every 20 s) the rows are rebuilt only when something
# changed, so that the list does not jump back to its top while it is being read.
$script:shown = $null
function Update-List([bool]$force = $true) {
    try { $script:data = Get-ListData; $script:listError = $null } catch { $script:listError = $_.Exception.Message }
    $now = [string]$script:listError + '|' + (Get-SwitchOn) + '|' + $(if ($script:data) { $script:data | ConvertTo-Json -Depth 6 -Compress } else { '' })
    if (-not $force -and $now -ceq $script:shown) { return }
    $script:shown = $now
    Show-Rows
}

function Switch-Chat([string]$sid, [bool]$on) {
    $form.Cursor = [Windows.Forms.Cursors]::WaitCursor
    try {
        [void](Invoke-KeepWarm @('chat', $(if ($on) { 'on' } else { 'off' }), $sid))
        $script:notice = ''
    } catch {
        $script:notice = 'that chat could not be switched (the reason is in "Open log")'
        Write-TrayLog ("could not switch chat " + $sid.Substring(0, [Math]::Min(8, $sid.Length)) + ": " + $_.Exception.Message)
    }
    $form.Cursor = [Windows.Forms.Cursors]::Default
    Update-List
    if ($tray) { Update-Tray }
}

$tray = $null
if ($Snapshot) {
    if ($SwitchChat -match '^([0-9a-fA-F-]+)=(on|off)$') { Switch-Chat $Matches[1] ($Matches[2] -eq 'on') }
    Update-List
    $form.Show()
    [Windows.Forms.Application]::DoEvents()
    $bmp = New-Object Drawing.Bitmap $form.Width, $form.Height
    $form.DrawToBitmap($bmp, (New-Object Drawing.Rectangle(0, 0, $form.Width, $form.Height)))
    $bmp.Save($Snapshot, [Drawing.Imaging.ImageFormat]::Png)
    $work = [Windows.Forms.Screen]::FromPoint([Windows.Forms.Cursor]::Position).WorkingArea
    # For the tests: labels that would still eat an "&", how many rows have their switch, and whether a refresh with
    # nothing new keeps the rows it has.
    $mnemonic = @($list.Controls | ForEach-Object { $_.Controls } | Where-Object { $_ -is [Windows.Forms.Label] -and $_.UseMnemonic }).Count
    $switches = @($list.Controls | ForEach-Object { $_.Controls } | Where-Object { $_ -is [Windows.Forms.CheckBox] }).Count
    $first = $(if ($list.Controls.Count) { $list.Controls[0] } else { $null })
    Update-List $false
    $kept = [int]($list.Controls.Count -gt 0 -and [object]::ReferenceEquals($first, $list.Controls[0]))
    # ...and where the list is after its rows are rebuilt, having been scrolled down first.
    $list.AutoScrollPosition = New-Object Drawing.Point(0, (S 120))
    $scrollBefore = -$list.AutoScrollPosition.Y
    Update-List
    $scrollAfter = -$list.AutoScrollPosition.Y
    "rows=$($list.Controls.Count) size=$($form.Width)x$($form.Height) work=$($work.Height) scale=$Scale warn=$([int]$lblWarn.Visible) mnemonic=$mnemonic switches=$switches head=[$($lblHead.Text)] kept=$kept scroll=${scrollBefore}:$scrollAfter error=$($script:listError)"
    $form.Close()
    exit 0
}

# --- The tray icon

$IconOn  = New-StateIcon $true
$IconOff = New-StateIcon $false
$tray = New-Object Windows.Forms.NotifyIcon

# Orange only while messages can go out, by the last run's summary: not paused, not stopped by a problem, and some
# chat switched on. Before the first run there is no summary, and the switch alone decides.
function Test-IconOn($s, [bool]$on) {
    return [bool]($on -and (-not $s -or ((-not $s.stopped) -and [int]$s.chosen -gt 0)))
}

function Update-Tray {
    $on = Get-SwitchOn
    $s = Get-Summary
    $tray.Icon = if (Test-IconOn $s $on) { $IconOn } else { $IconOff }
    $tray.Text = Get-Tooltip $s $on
}

# A click on the icon while the list is open first deactivates the list (which hides it): that click must not open it
# again.
$script:hiddenAt = [DateTime]::MinValue
function Toggle-List {
    if ($form.Visible) { $form.Hide(); return }
    if (([DateTime]::Now - $script:hiddenAt).TotalMilliseconds -lt 400) { return }
    $script:notice = ''
    Update-List
    $list.AutoScrollPosition = New-Object Drawing.Point(0, 0)   # a list just opened starts at its top
    $form.Show()
    $form.Activate()
}

$tray.add_MouseUp({ param($src, $e)
    if ($e.Button -eq [Windows.Forms.MouseButtons]::Left -or $e.Button -eq [Windows.Forms.MouseButtons]::Right) { Toggle-List }
})
$form.add_Deactivate({ $script:hiddenAt = [DateTime]::Now; $form.Hide() })
$form.add_KeyDown({ param($src, $e) if ($e.KeyCode -eq [Windows.Forms.Keys]::Escape) { $form.Hide() } })
$btnPause.add_Click({
    $on = -not (Get-SwitchOn)
    try {
        Set-SwitchOn $on
        Write-TrayLog ("switch " + $(if ($on) { 'on' } else { 'off' }))
    } catch {
        Write-TrayLog ("could not save the switch: " + $_.Exception.Message)
    }
    Update-List
    Update-Tray
})
$lnkRefresh.add_LinkClicked({ Update-List })
$lnkLog.add_LinkClicked({
    if (-not (Test-Path -LiteralPath $LogFile)) { New-Item -ItemType File -Force -Path $LogFile | Out-Null }
    Start-Process notepad.exe -ArgumentList "`"$LogFile`""
    $form.Hide()
})
$lnkQuit.add_LinkClicked({
    $tray.Visible = $false
    [Windows.Forms.Application]::Exit()
})

$timer = New-Object Windows.Forms.Timer
$timer.Interval = 20000
$timer.add_Tick({ try { Update-Tray; if ($form.Visible) { Update-List $false } } catch { } })

try {
    Update-Tray
    $tray.Visible = $true
    $timer.Start()
    Write-TrayLog 'started'
    [Windows.Forms.Application]::Run()
} catch {
    Write-TrayLog ("error: " + $_.Exception.Message)
} finally {
    $timer.Stop()
    $tray.Visible = $false
    $tray.Dispose()
    $mutex.ReleaseMutex()
}
