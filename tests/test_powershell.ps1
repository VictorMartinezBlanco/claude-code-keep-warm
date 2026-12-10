# Tests of tray.ps1 and of the functions of install.ps1 and uninstall.ps1. Run with Windows PowerShell 5.1:
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File tests\test_powershell.ps1 [-LiveChat <id>]
# The tray cases build the list window in -Snapshot mode (no tray icon, nothing sent) and check what it reports; a
# window flashes on the screen for each. The installer's functions are taken out of their files and run on their own:
# nothing is installed, and no scheduled task is read or changed.
# The window's title follows the real switch file (paused or not), and the Python it calls is found as the installed
# tray finds it; no case depends on either.
# -LiveChat: the id (or its first characters) of an open chat to switch off and on through the window's own code,
# against a temporary choices file.
param([string]$Root = (Split-Path $PSScriptRoot), [string]$LiveChat = '')

$ErrorActionPreference = 'Stop'
$Tray = Join-Path $Root 'tray.ps1'
$Install = Join-Path $Root 'install.ps1'
$Uninstall = Join-Path $Root 'uninstall.ps1'
$tmp = Join-Path $env:TEMP ('keep-warm-ps-test-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $tmp | Out-Null
$fails = 0
function Ok([string]$name, [bool]$cond) { if ($cond) { "PASS $name" } else { "FAIL $name"; $script:fails++ } }

# The text of one function of a script (they close with a brace at the start of a line).
function Get-Function([string]$file, [string]$name) {
    $m = [regex]::Match((Get-Content -LiteralPath $file -Raw), '(?s)function ' + [regex]::Escape($name) + '\b.*?\n\}')
    if (-not $m.Success) { throw "no function $name in $file" }
    return $m.Value
}

function Save-List($rows, [bool]$paused = $false, [string]$warning = '') {
    $f = Join-Path $tmp ([guid]::NewGuid().ToString('N') + '.json')
    $obj = @{ paused = $paused; sent_today = 3; usd_today = 0.21; warning = $warning; rows = @($rows) }
    [IO.File]::WriteAllText($f, ($obj | ConvertTo-Json -Depth 5), (New-Object Text.UTF8Encoding($false)))
    return $f
}
function Row([string]$title, [string]$detail, [bool]$checked = $true, [string]$tone = 'ok') {
    return @{ sid = [guid]::NewGuid().ToString(); short = 'abcd1234'; title = $title; where = 'VS Code'; detail = $detail
              base = $detail; mode = 'auto'; checked = $checked; kept = ($tone -eq 'ok'); tone = $tone; last_call = 0; busy = $false }
}
function Snap([string]$listJson, [string[]]$extra = @()) {
    $png = Join-Path $tmp ([guid]::NewGuid().ToString('N') + '.png')
    $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File $Tray -Snapshot $png -ListJson $listJson @extra 2>&1
    return @{ out = ($out -join "`n"); png = $png }
}
function Height([string]$out) { if ($out -match 'size=\d+x(\d+)') { return [int]$Matches[1] } else { return -1 } }

# --- The list window

$accent = 'Na' + [char]0x00EF + 've caf' + [char]0x00E9 + ' ' + [char]0x00B7 + ' notes'
$r = Snap (Save-List @((Row $accent 'VS Code - Opus - 320k - kept'), (Row 'Another' 'switched off' $false 'off')))
Ok 'two rows build' ($r.out -match 'rows=2 ' -and $r.out -match 'error=$')
Ok 'image saved' (Test-Path $r.png)
Ok 'each row has its switch' ($r.out -match ' switches=2 ')

$r = Snap (Save-List @())
Ok 'no chats: one message row' ($r.out -match 'rows=1 ' -and $r.out -match ' switches=0 ' -and $r.out -match 'error=$')

$r = Snap (Join-Path $tmp 'missing.json')
Ok 'unreadable list: error shown, no crash' ($r.out -match 'rows=1 ' -and $r.out -notmatch 'error=$')

$long = ('word ' * 60).Trim()
$r1 = Snap (Save-List @((Row 'Short' 'short')))
$r2 = Snap (Save-List @((Row ('T' * 300) $long)))
Ok 'a long detail wraps into a taller row' ((Height $r2.out) -gt (Height $r1.out))

$many = 1..40 | ForEach-Object { Row "Chat $_" 'VS Code - Opus - 200k - auto - kept' }
$r = Snap (Save-List $many)
$work = if ($r.out -match 'work=(\d+)') { [int]$Matches[1] } else { 0 }
Ok '40 rows: the window stays within 80 % of the screen' ((Height $r.out) -gt 0 -and (Height $r.out) -le [int]($work * 0.8) + 2)
Ok '40 rows all built' ($r.out -match 'rows=40 ')
$scroll = if ($r.out -match ' scroll=(\d+):(\d+) ') { @([int]$Matches[1], [int]$Matches[2]) } else { @(0, -1) }
Ok '40 rows: rebuilding the rows keeps the list where it was scrolled to' ($scroll[0] -gt 0 -and $scroll[0] -eq $scroll[1])

# An "&" in a title or a detail is text, and a refresh with nothing new keeps the rows.
$r = Snap (Save-List @((Row 'Tom & Jerry && co' 'VS Code - R&D - kept')))
Ok 'no label of a row takes "&" for a mnemonic' ($r.out -match 'rows=1 ' -and $r.out -match ' mnemonic=0 ')
Ok 'a refresh with nothing new keeps the rows it has' ($r.out -match ' kept=1 ')

# What stops every message shows under the title.
$plain = Snap (Save-List @((Row 'A' 'x')))
$warned = Snap (Save-List @((Row 'A' 'x')) $false 'the scheduled task has not run since 16:40: no message is sent')
Ok 'no warning: nothing shown' ($plain.out -match ' warn=0 ')
Ok 'a warning shows and makes the window taller' ($warned.out -match ' warn=1 ' -and (Height $warned.out) -gt (Height $plain.out))

# A switch that did not take (here, a chat that is not open) is said in the list, not only in the log.
$env:CLAUDE_KEEP_WARM_TEST = '1'
$none = Join-Path $tmp 'none'
$png = Join-Path $tmp 'fail.png'
$list = Save-List @((Row 'A' 'x'))
$files = "@('--choices-file','$none.json','--log-file','$none.log','--sessions-dir','$none','--projects-dir','$none','--state-file','$none.state','--switch-file','$none.switch','--config-file','$none.config')"
# An array cannot be handed over with -File: -Command, as the live test below does.
$out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -Command "& '$Tray' -Snapshot '$png' -ListJson '$list' -SwitchChat 'ffffffff-0000-0000-0000-00000000dead=on' -KwArgs $files" 2>&1
Ok 'a switch that fails shows in the warning line' (($out -join ' ') -match ' warn=1 ')
Ok 'and it left no choice behind' (-not (Test-Path "$none.json"))
$env:CLAUDE_KEEP_WARM_TEST = $null

if ($LiveChat) {
    $env:CLAUDE_KEEP_WARM_TEST = '1'   # `chat` takes other state files only in the tests
    $choices = Join-Path $tmp 'choices.json'
    $log = Join-Path $tmp 'log.txt'
    $files = "@('--choices-file','$choices','--log-file','$log','--state-file','$tmp\state.json','--switch-file','$tmp\switch.json','--config-file','$tmp\config.json')"
    $png = Join-Path $tmp 'live.png'
    $list = Save-List @((Row 'x' 'y'))
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -Command "& '$Tray' -Snapshot '$png' -ListJson '$list' -SwitchChat '$LiveChat=off' -KwArgs $files" | Out-Null
    $c = Get-Content -LiteralPath $choices -Raw | ConvertFrom-Json
    $entry = @($c.PSObject.Properties | Where-Object { $_.Name -like "$LiveChat*" })
    Ok 'switch off through the window writes the choice' ($entry.Count -eq 1 -and $entry[0].Value.keep -eq $false)
    # As if the tray had been started from a chat that is not there any more: its session id must not reach
    # keep_warm.py, which would refuse `chat on`.
    $before = $env:CLAUDE_CODE_SESSION_ID
    $env:CLAUDE_CODE_SESSION_ID = 'ffffffff-0000-0000-0000-00000000dead'
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -Command "& '$Tray' -Snapshot '$png' -ListJson '$list' -SwitchChat '$LiveChat=on' -KwArgs $files" | Out-Null
    $env:CLAUDE_CODE_SESSION_ID = $before
    $c = Get-Content -LiteralPath $choices -Raw | ConvertFrom-Json
    $entry = @($c.PSObject.Properties | Where-Object { $_.Name -like "$LiveChat*" })
    Ok 'switch on through the window writes the choice' ($entry.Count -eq 1 -and $entry[0].Value.keep -eq $true)
    Ok 'the switch is logged as from the list' ((Get-Content -LiteralPath $log -Raw) -match 'switched on from the list')
    $env:CLAUDE_KEEP_WARM_TEST = $null
}

# The switch file rules, shared with keep_warm.py (only a JSON object with "on": true is on).
$SwitchFile = Join-Path $tmp 'switch.json'
Invoke-Expression (Get-Function $Tray 'Get-SwitchOn')
function Put([string]$text) { [IO.File]::WriteAllText($SwitchFile, $text, (New-Object Text.UTF8Encoding($false))) }
Put '{"on": true}'; Ok 'switch on' (Get-SwitchOn)
Put '{"on": false}'; Ok 'switch off' (-not (Get-SwitchOn))
Put '{"On": true}'; Ok 'switch "On" is not "on"' (-not (Get-SwitchOn))
Put '{"on": "true"}'; Ok 'switch string is not true' (-not (Get-SwitchOn))
Put '[1]'; Ok 'switch array is off' (-not (Get-SwitchOn))
Remove-Item $SwitchFile; Ok 'switch missing is off' (-not (Get-SwitchOn))

# The icon's tooltip.
$Dot = ' ' + [char]0x00B7 + ' '
$Inv = [Globalization.CultureInfo]::InvariantCulture
Invoke-Expression (Get-Function $Tray 'Get-Tooltip')
$today = (Get-Date).ToString('yyyy-MM-dd')
$summary = [pscustomobject]@{ chosen = 3; open = 5; day = $today; sent = 12; usd = 0.84 }
Ok 'tooltip: chats, messages and cost of today' ((Get-Tooltip $summary $true) -ceq ("Keep warm: 3 of 5 on${Dot}today 12 messages, " + '$0.84'))
Ok 'tooltip: one message' ((Get-Tooltip ([pscustomobject]@{ chosen = 1; open = 1; day = $today; sent = 1; usd = 0.07 }) $true).EndsWith('today 1 message, $0.07'))
Ok 'tooltip: the totals of another day do not count' ((Get-Tooltip ([pscustomobject]@{ chosen = 1; open = 1; day = '2000-01-01'; sent = 9; usd = 9.5 }) $true).EndsWith('today 0 messages, $0.00'))
Ok 'tooltip: paused' ((Get-Tooltip $summary $false).StartsWith('Keep warm: paused'))
$stopped = [pscustomobject]@{ chosen = 3; open = 5; day = $today; sent = 12; usd = 0.84; stopped = $true }
Ok 'tooltip: stopped by a problem, which the list names' ((Get-Tooltip $stopped $true).StartsWith('Keep warm: stopped by a problem'))
Ok 'tooltip: paused comes first' ((Get-Tooltip $stopped $false).StartsWith('Keep warm: paused'))
$running = [pscustomobject]@{ chosen = 3; open = 5; day = $today; sent = 12; usd = 0.84; stopped = $false }
Ok 'tooltip: not stopped is the usual one' ((Get-Tooltip $running $true).StartsWith('Keep warm: 3 of 5 on'))
Ok 'tooltip: no summary yet' ((Get-Tooltip $null $true).StartsWith('Keep warm: 0 of 0 on'))
Ok 'tooltip: never over the 63 characters Windows takes' ((Get-Tooltip ([pscustomobject]@{ chosen = 123456; open = 1234567; day = $today; sent = 1234567; usd = 123456.78 }) $true).Length -le 63)

# The icon: orange only while messages can go out, by the summary of the last run.
Invoke-Expression (Get-Function $Tray 'Test-IconOn')
Ok 'icon: orange with a chat switched on' (Test-IconOn $running $true)
Ok 'icon: orange with a summary written before "stopped" existed' (Test-IconOn $summary $true)
Ok 'icon: orange before the first run (no summary yet)' (Test-IconOn $null $true)
Ok 'icon: grey when paused' (-not (Test-IconOn $running $false))
Ok 'icon: grey when a problem stops every message' (-not (Test-IconOn $stopped $true))
Ok 'icon: grey with no chat switched on' (-not (Test-IconOn ([pscustomobject]@{ chosen = 0; open = 5; stopped = $false }) $true))

# The tool's folder for the tray: the variable when it is a full path, else the default one. The same values as the
# test of own_folder() in test_keep_warm.py: the two must agree on every one.
Invoke-Expression (Get-Function $Tray 'Get-StateHome')
$default = [IO.Path]::Combine($env:USERPROFILE, '.claude-keep-warm')
foreach ($full in @('D:\state', 'd:/state', '\\server\share\state', 'I:\kw')) {
    Ok "tray folder: '$full' is used as it is" ((Get-StateHome $full) -ceq $full)
}
foreach ($other in @('state', 'kept\here', '\state', '/state', 'D:state', 'D:', '~\state', '~other\state', '')) {
    Ok "tray folder: '$other' is not a full path, so the default one" ((Get-StateHome $other) -ceq $default)
}

# --- install.ps1 and uninstall.ps1: their functions, run on their own

# Which process is the tray icon of a task name. Both scripts carry the function, and both must agree.
$ps = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File '
$name = 'Claude Code keep warm'
foreach ($file in @($Install, $Uninstall)) {
    $leaf = Split-Path $file -Leaf
    Invoke-Expression (Get-Function $file 'Test-TrayCommandLine')
    Ok "$leaf tray process: a path without spaces, as the command line shows it (no quotes)" (Test-TrayCommandLine ($ps + 'C:\tools\keep-warm\tray.ps1 -TaskName "Claude Code keep warm"') $name)
    Ok "$leaf tray process: a path with spaces (quoted)" (Test-TrayCommandLine ($ps + '"C:\my tools\keep warm\tray.ps1" -TaskName "Claude Code keep warm"') $name)
    Ok "$leaf tray process: forward slashes" (Test-TrayCommandLine ($ps + 'C:/tools/tray.ps1 -TaskName "Claude Code keep warm"') $name)
    Ok "$leaf tray process: another task name is not it" (-not (Test-TrayCommandLine ($ps + 'C:\x\tray.ps1 -TaskName "Some other task"') $name))
    Ok "$leaf tray process: a longer task name that ends the same is not it" (-not (Test-TrayCommandLine ($ps + 'C:\x\tray.ps1 -TaskName "My Claude Code keep warm"') $name))
    Ok "$leaf tray process: another script whose name ends in tray.ps1 is not it" (-not (Test-TrayCommandLine ($ps + 'C:\x\other-tray.ps1 -TaskName "Claude Code keep warm"') $name))
    Ok "$leaf tray process: one started by hand, with no task name, is not it" (-not (Test-TrayCommandLine ($ps + 'C:\x\tray.ps1') $name))
    Ok "$leaf tray process: wildcard characters in a task name are taken as they are" (-not (Test-TrayCommandLine ($ps + 'C:\x\tray.ps1 -TaskName "Xlaude Code keep warm"') '[CX]laude Code keep warm'))
    Ok "$leaf tray process: no command line at all" (-not (Test-TrayCommandLine $null $name))

    # A variable that moves a folder: usable only when the account has it too, and (the tool's own) as a full path.
    Invoke-Expression (Get-Function $file 'Get-FolderVariableProblem')
    Ok "$leaf folder variable: not set anywhere is fine" ((Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' '' '') -eq '')
    Ok "$leaf folder variable: the same full path in both is fine" ((Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' 'D:\state' 'D:\state') -eq '')
    Ok "$leaf folder variable: a share is a full path too" ((Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' '\\server\share\kw' '\\server\share\kw') -eq '')
    Ok "$leaf folder variable: only in this console is a problem" ((Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' 'D:\state' '') -like "*is 'D:\state' in this console but '' for your account*")
    Ok "$leaf folder variable: another value in this console is a problem" ((Get-FolderVariableProblem 'CLAUDE_CONFIG_DIR' 'D:\a' 'D:\b') -like "*is 'D:\a' in this console but 'D:\b' for your account*")
    Ok "$leaf folder variable: set for the account after this console opened is a problem" ((Get-FolderVariableProblem 'CLAUDE_CONFIG_DIR' '' 'D:\b') -like "*is 'D:\b' for your account but is not set in this console*")
    foreach ($partial in @('state\here', '\state', '/state', 'D:state', 'D:', '~\state')) {
        Ok "$leaf folder variable: the tool's folder as '$partial' is not a full path" ((Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' $partial $partial) -like '*is not a full path*')
    }
    Ok "$leaf folder variable: Claude Code's own is left to Claude Code" ((Get-FolderVariableProblem 'CLAUDE_CONFIG_DIR' 'rel' 'rel') -eq '')
}

# Finding Python, also in a folder with accented letters (a virtual environment made here stands in for one) and
# with a Python that writes warnings.
foreach ($fn in @('Get-PythonPath', 'Get-PythonVersion', 'Find-Python')) { Invoke-Expression (Get-Function $Install $fn) }
$python = ''
try { $python = (Find-Python '').Python } catch { }
if ($python) {
    Ok 'Find-Python: finds one by itself, with pythonw.exe next to it' (Test-Path -LiteralPath (Join-Path (Split-Path $python) 'pythonw.exe'))
    Ok 'Get-PythonPath: the path of the python that was run' ((Get-PythonPath $python @()) -ceq $python)
    Ok 'Get-PythonVersion: major.minor' ((Get-PythonVersion $python) -match '^\d+\.\d+$')
    $venv = Join-Path $tmp ('caf' + [char]0x00E9 + ' na' + [char]0x00EF + 've')
    & $python -m venv --without-pip $venv | Out-Null
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    # The hostile case: a console in an OEM code page, and a Python left to write in its own default.
    $console = [Console]::OutputEncoding; $io = $env:PYTHONIOENCODING; $utf8Mode = $env:PYTHONUTF8
    try {
        [Console]::OutputEncoding = [Text.Encoding]::GetEncoding(437); $env:PYTHONIOENCODING = $null; $env:PYTHONUTF8 = $null
        $seen = Get-PythonPath $venvPython @()
    } finally { [Console]::OutputEncoding = $console; $env:PYTHONIOENCODING = $io; $env:PYTHONUTF8 = $utf8Mode }
    Ok 'Get-PythonPath: a folder with accented letters comes back whole' ($seen -ceq $venvPython -and (Test-Path -LiteralPath $seen))
    # A Python told to show every warning writes on stderr while it runs: that is not a failure.
    # PYTHONPROFILEIMPORTTIME makes every Python write on stderr, whatever the code it runs.
    foreach ($setting in @(@('PYTHONPROFILEIMPORTTIME', '1'), @('PYTHONDEVMODE', '1'), @('PYTHONWARNINGS', 'default'))) {
        $before = [Environment]::GetEnvironmentVariable($setting[0], 'Process')
        try {
            [Environment]::SetEnvironmentVariable($setting[0], $setting[1], 'Process')
            $loud = Get-PythonPath $python @()
            $loudVersion = Get-PythonVersion $python
        } finally { [Environment]::SetEnvironmentVariable($setting[0], $before, 'Process') }
        Ok "Get-PythonPath: with $($setting[0])=$($setting[1]) the path still comes back" ($loud -ceq $python)
        Ok "Get-PythonVersion: with $($setting[0])=$($setting[1]) the version still comes back" ($loudVersion -match '^\d+\.\d+$')
    }
    $chosen = Find-Python $venvPython
    Ok 'Find-Python: takes the one given when it is usable' ($chosen.Python -ceq $venvPython -and $chosen.Version -match '^\d+\.\d+$')
    # The first launcher starts nothing, the second one a Python without pythonw.exe next to it, the third a good one.
    $bare = Join-Path $tmp 'bare'
    New-Item -ItemType Directory -Path $bare | Out-Null
    Copy-Item -LiteralPath (Join-Path $venv 'pyvenv.cfg') -Destination $bare
    Copy-Item -LiteralPath $venvPython -Destination $bare
    $later = Find-Python '' @(@((Join-Path $tmp 'nope.exe')), @((Join-Path $bare 'python.exe')), @($python))
    Ok 'Find-Python: goes on to the next launcher when one starts nothing or lacks pythonw.exe' ($later.Python -ceq $python)
    $message = ''
    try { Find-Python '' @(@((Join-Path $tmp 'nope.exe')), @((Join-Path $bare 'python.exe'))) | Out-Null } catch { $message = $_.Exception.Message }
    Ok 'Find-Python: with none usable it fails, saying what each one lacked' ($message -like '*started no Python*' -and $message -like '*has no pythonw.exe next to it*' -and $message -like '*-Python*')
} else { 'SKIP the Python cases: no usable Python found' }
# The arguments the tray hands to keep_warm.py: each one quoted so that the program reads back the very value,
# whatever quotes and backslashes it holds, and never a second argument out of one.
Invoke-Expression (Get-Function $Tray 'ConvertTo-Argument')
Ok 'argument: a plain value is only quoted' ((ConvertTo-Argument 'chat') -ceq '"chat"')
Ok 'argument: backslashes inside a path stay single' ((ConvertTo-Argument 'C:\my tools\keep_warm.py') -ceq '"C:\my tools\keep_warm.py"')
Ok 'argument: a backslash at the end is doubled, so the closing quote still closes' ((ConvertTo-Argument 'C:\dir\') -ceq '"C:\dir\\"')
Ok 'argument: a quote gets a backslash' ((ConvertTo-Argument 'a"b') -ceq '"a\"b"')
Ok 'argument: backslashes before a quote are doubled first' ((ConvertTo-Argument 'a\"b') -ceq '"a\\\"b"')
Ok 'argument: an empty value is still an argument' ((ConvertTo-Argument '') -ceq '""')
Ok 'argument: a backslash before a last line break is not at the end, and stays single' ((ConvertTo-Argument ('x\' + "`n")) -ceq ('"x\' + "`n" + '"'))
Ok 'the tray quotes every argument of keep_warm.py with it' ((Get-Function $Tray 'Invoke-KeepWarm') -like '*+ $arguments + $KwArgs | ForEach-Object { ConvertTo-Argument $_ }) -join*')
if ($python) {
    # Round trip through a real program: what Python finds in sys.argv is what went in.
    $values = @('plain', 'two words', 'C:\dir with space\', 'a"b', 'a\"b', 'ends\\', 'x\" --state-file "C:\y', '"', '\')
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $python
    $psi.Arguments = (@('-c', 'import sys, json; print(json.dumps(sys.argv[1:]))') + $values | ForEach-Object { ConvertTo-Argument $_ }) -join ' '
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $p = [Diagnostics.Process]::Start($psi)
    $text = $p.StandardOutput.ReadToEnd()
    $p.WaitForExit()
    $back = ConvertFrom-Json $text
    $same = ($back.Count -eq $values.Count) -and -not @(0..($values.Count - 1) | Where-Object { [string]$back[$_] -cne $values[$_] }).Count
    Ok 'arguments: every value comes back from a program as it went in, one argument each' $same
}
Ok 'Get-PythonPath: a launcher that does not exist gives nothing' ((Get-PythonPath (Join-Path $tmp 'nope.exe') @()) -eq '')
$message = ''
try { Find-Python (Join-Path $tmp 'nope\python.exe') | Out-Null } catch { $message = $_.Exception.Message }
Ok 'Find-Python: a given one that is not there fails, saying so and what to do' ($message -like '*is not a file*' -and $message -like '*-Python*')

# -RemoveState deletes the tool's files by name, never the folder as a whole, and no config.json but its own.
foreach ($fn in @('Test-OwnConfig', 'Remove-OwnState')) { Invoke-Expression (Get-Function $Uninstall $fn) }
$own = @('state.json', 'state.tmp', 'state.lock', 'chats.json', 'chats.tmp', 'chats.lock', 'chats.damaged', 'switch.json', 'switch.tmp', 'switch.json.tmp', 'keep-warm.log')
function New-StateFolder([string]$folder, [string]$config) {
    New-Item -ItemType Directory -Path (Join-Path $folder 'keep-alive') -Force | Out-Null
    foreach ($f in $own + @('keep-alive\message.txt')) { [IO.File]::WriteAllText((Join-Path $folder $f), 'x') }
    if ($config) { [IO.File]::WriteAllText((Join-Path $folder 'config.json'), $config) }
}
$mine = Join-Path $tmp 'state only'
New-StateFolder $mine '{"min_context": 200000, "relay_model": "haiku"}'
$left = @(Remove-OwnState $mine)
Ok 'Remove-OwnState: a folder with nothing else in it goes whole, its config.json too' ($left.Count -eq 0 -and -not (Test-Path -LiteralPath $mine))
$shared = Join-Path $tmp 'shared folder'
New-StateFolder $shared '{"name": "another program", "port": 8080}'
[IO.File]::WriteAllText((Join-Path $shared 'my notes.txt'), 'keep me')
[IO.File]::WriteAllText((Join-Path $shared 'keep-alive\something else.txt'), 'keep me')
New-Item -ItemType Directory -Path (Join-Path $shared 'my folder') | Out-Null
$left = @(Remove-OwnState $shared)
Ok 'Remove-OwnState: in a shared folder, the tool''s files go' (-not @($own | Where-Object { Test-Path -LiteralPath (Join-Path $shared $_) }).Count -and -not (Test-Path -LiteralPath (Join-Path $shared 'keep-alive\message.txt')))
Ok 'Remove-OwnState: and everything else stays' ((Test-Path -LiteralPath (Join-Path $shared 'my notes.txt')) -and (Test-Path -LiteralPath (Join-Path $shared 'keep-alive\something else.txt')) -and (Test-Path -LiteralPath (Join-Path $shared 'my folder')))
Ok 'Remove-OwnState: a config.json that is not this tool''s stays, and is reported' ((Test-Path -LiteralPath (Join-Path $shared 'config.json')) -and $left.Count -eq 1 -and $left[0] -like '*config.json')
$empty = Join-Path $tmp 'nothing here'
Ok 'Remove-OwnState: a folder that does not exist is no error' (@(Remove-OwnState $empty).Count -eq 0)
$config = Join-Path $tmp 'a config.json'
function Own([string]$content) { [IO.File]::WriteAllText($config, $content, (New-Object Text.UTF8Encoding($false))); return (Test-OwnConfig $config) }
Ok 'Test-OwnConfig: the three settings' (Own '{"min_context": 150000, "claude": "C:\\x\\claude.exe", "relay_model": "haiku"}')
Ok 'Test-OwnConfig: an empty object' (Own '{}')
Ok 'Test-OwnConfig: any other key makes it somebody else''s' (-not (Own '{"min_context": 150000, "theme": "dark"}'))
Ok 'Test-OwnConfig: a key in other capitals is another key' (-not (Own '{"Min_Context": 1}'))
Ok 'Test-OwnConfig: not an object' (-not (Own '[1, 2]'))
Ok 'Test-OwnConfig: not JSON' (-not (Own 'key = value'))
Ok 'Test-OwnConfig: no file' (-not (Test-OwnConfig (Join-Path $tmp 'nope.json')))

# Which folder the uninstaller takes for the state, and when it is not certain which one it is.
foreach ($fn in @('Get-FolderVariableProblem', 'Get-StateFolder')) { Invoke-Expression (Get-Function $Uninstall $fn) }
$default = Join-Path $env:USERPROFILE '.claude-keep-warm'
$s = Get-StateFolder '' ''
Ok 'state folder: no variable anywhere, the default one' ($s.Folder -eq $default -and $s.Problem -eq '')
$s = Get-StateFolder 'D:\kw' 'D:\kw'
Ok 'state folder: the same full path in this console and for the account' ($s.Folder -eq 'D:\kw' -and $s.Problem -eq '')
$s = Get-StateFolder 'D:\kw' ''
Ok 'state folder: only in this console, so not certain' ($s.Problem -like "*in this console but '' for your account*")
$s = Get-StateFolder '' 'D:\kw'
Ok 'state folder: only for the account, so not certain' ($s.Problem -like '*is not set in this console*')
$s = Get-StateFolder 'kept\here' 'kept\here'
Ok 'state folder: the same value in both that is not a full path was never used: the default one' ($s.Folder -eq $default -and $s.Problem -eq '')

# The rule for a full path must not go by the regional format: under a Turkish one, the operators that fold case do
# not take "I" for one of [A-Za-z]. In a process of its own that starts in that format (a pattern is kept as it was
# first built, so this process cannot change format halfway).
$probe = Join-Path $tmp 'turkish.ps1'
$code = @(
    "[Threading.Thread]::CurrentThread.CurrentCulture = [Globalization.CultureInfo]::GetCultureInfo('tr-TR')",
    "'format=' + [Threading.Thread]::CurrentThread.CurrentCulture.Name + ' folds=' + ('I:\' -match '^[a-z]:')",
    (Get-Function $Tray 'Get-StateHome'),
    "'tray=' + (Get-StateHome 'I:\kw') + '.'",
    (Get-Function $Install 'Get-FolderVariableProblem'),
    "'install=' + (Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' 'I:\kw' 'I:\kw') + '.'",
    (Get-Function $Uninstall 'Get-FolderVariableProblem'),
    "'uninstall=' + (Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' 'I:\kw' 'I:\kw') + '.'"
)
[IO.File]::WriteAllText($probe, ($code -join "`r`n"))
$out = @(& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $probe 2>&1 | ForEach-Object { [string]$_ })
Ok 'Turkish format: in force in the probe, where the operators that fold case do miss "I"' ($out -contains 'format=tr-TR folds=False')
Ok 'Turkish format: the tray takes I:\kw for a full path' ($out -contains 'tray=I:\kw.')
Ok 'Turkish format: so does the installer' ($out -contains 'install=.')
Ok 'Turkish format: and the uninstaller' ($out -contains 'uninstall=.')

# --- All four scripts

foreach ($file in @($Tray, $Install, $Uninstall, $PSCommandPath)) {
    $leaf = Split-Path $file -Leaf
    $bytes = [IO.File]::ReadAllBytes($file)
    Ok "$leaf is ASCII (PowerShell 5.1 reads a file without BOM as ANSI)" (-not ($bytes | Where-Object { $_ -gt 127 }))
    $tokens = $null; $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$tokens, [ref]$errors)
    Ok "$leaf has no syntax error" ($errors.Count -eq 0)
}

Remove-Item -Recurse -Force $tmp
Remove-Item -LiteralPath (Join-Path $env:TEMP 'keep-warm-tray-snapshot.log') -Force -ErrorAction SilentlyContinue   # the snapshots' own log
if ($fails) { "FAILED: $fails"; exit 1 } else { 'ALL PASS'; exit 0 }
