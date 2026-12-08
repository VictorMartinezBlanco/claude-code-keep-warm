<#
.SYNOPSIS
    Installs claude-code-keep-warm for the current Windows user.

.DESCRIPTION
    Registers two scheduled tasks that run from THIS folder (so keep the folder, and run this again if you move it
    or update it):
      "Claude Code keep warm"       runs keep_warm.py every minute, hidden. A run takes about 0.1 s and no tokens.
      "Claude Code keep warm tray"  shows the tray icon with the list of open chats, from sign-in on.
    It also creates the state folder (%USERPROFILE%\.claude-keep-warm) and switches the tool on. Nothing else is
    touched: Claude Code's own settings are yours to edit (the check at the end says which one to set).
    No administrator rights are needed. Running it again updates the tasks in place and restarts the tray icon.

.PARAMETER Python
    The python.exe to use (3.9 or later, with pythonw.exe next to it). Default: the one `py -3` or `python` starts.

.PARAMETER Paused
    Install switched off ("Pause all"): everything runs, nothing is sent until you resume.

.PARAMETER NoTray
    No tray icon: its task is not registered, and one left by an earlier install is removed.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install.ps1
#>
param([string]$Python = '', [switch]$Paused, [switch]$NoTray)

$ErrorActionPreference = 'Stop'

# What a Python prints reaches PowerShell through the console's code page, which mangles a path that has an accented
# letter in it (a user folder, say). The path travels in a UTF-8 file instead.
function Get-PythonPath([string]$launcher, [string[]]$launcherArgs) {
    # Whatever the Python writes on the way (a warning on stderr, with warnings switched on) must not count as a
    # failure: under Windows PowerShell 5.1 it would, with 'Stop'. Only the exit code and the file are judged.
    $ErrorActionPreference = 'Continue'
    $file = [IO.Path]::GetTempFileName()
    try {
        # No double quotes inside the Python code: Windows PowerShell 5.1 drops them on the way to a program.
        & $launcher @launcherArgs -c "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(sys.executable, encoding='utf-8')" $file 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return [IO.File]::ReadAllText($file, [Text.Encoding]::UTF8).Trim() }
    } catch { } finally { Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue }
    return ''
}

function Get-PythonVersion([string]$python) {
    $ErrorActionPreference = 'Continue'
    try { return ([string](& $python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null)).Trim() } catch { return '' }
}

# The first Python that is 3.9 or later and has pythonw.exe next to it: the one given or, in turn, what each launcher
# starts (`py -3`, then `python`). Fails saying what it tried.
function Find-Python([string]$given, [object[]]$launchers = @(@('py', '-3'), @('python'))) {
    $tried = @()
    $candidates = @()
    if ($given) { $candidates += @{ From = '-Python'; Path = $given } }
    else { foreach ($l in $launchers) { $candidates += @{ From = "'$($l -join ' ')'"; Path = (Get-PythonPath $l[0] @($l | Select-Object -Skip 1)) } } }
    foreach ($c in $candidates) {
        $path = [string]$c.Path
        if (-not $path) { $tried += "$($c.From) started no Python"; continue }
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { $tried += "$path is not a file"; continue }
        $version = Get-PythonVersion $path
        if ($version -notmatch '^\d+\.\d+$') { $tried += "$path did not say its version"; continue }
        if ([version]$version -lt [version]'3.9') { $tried += "$path is Python $version, and 3.9 or later is needed"; continue }
        if (-not (Test-Path -LiteralPath (Join-Path (Split-Path $path) 'pythonw.exe'))) { $tried += "$path has no pythonw.exe next to it"; continue }
        return @{ Python = $path; Version = $version }
    }
    throw ('No usable Python was found: ' + ($tried -join '; ') + '. Install Python 3.9 or later (python.org, or "winget install Python.Python.3.12") and run this again, or pass -Python <path to python.exe>.')
}

# What is wrong with a variable that moves a folder, or '' when nothing is. This console must have what the account
# has: the scheduled tasks get the account's variables, and would use another folder than the one this console sees.
# And the tool's own folder must be a full path (a drive and a root, or a share): anything else names one folder to
# PowerShell and another to Python. -cnotmatch: the plain -notmatch folds case by the regional format, and under a
# Turkish one would not take "I:\" for a drive.
function Get-FolderVariableProblem([string]$name, [string]$here, [string]$saved) {
    if ($here -ne $saved) {
        if (-not $here) { return "$name is '$saved' for your account but is not set in this console" }
        return "$name is '$here' in this console but '$saved' for your account"
    }
    if ($here -and $name -eq 'CLAUDE_KEEP_WARM_HOME' -and $here -cnotmatch '^([A-Za-z]:[\\/]|\\\\)') { return "$name is '$here', which is not a full path such as D:\folder" }
    return ''
}

function Get-SavedVariable([string]$name) {
    $saved = [string][Environment]::GetEnvironmentVariable($name, 'User')
    if (-not $saved) { $saved = [string][Environment]::GetEnvironmentVariable($name, 'Machine') }
    return $saved
}

# Whether a command line is the tray icon of this task name, whatever folder its tray.ps1 is in.
function Test-TrayCommandLine([string]$commandLine, [string]$taskName) {
    return ($commandLine -like '*[\/]tray.ps1*') -and ($commandLine -like ('*-TaskName "' + [WildcardPattern]::Escape($taskName) + '"*'))
}

# Ends the tray icon of this task name in this Windows session. A folder that was moved or updated leaves the old
# tray.ps1 running, and its single-instance lock would keep the new one from starting. Never fatal: a tray that
# cannot be found or stopped is only an old icon that stays until sign-out.
function Stop-Tray([string]$taskName) {
    try {
        $session = (Get-Process -Id $PID).SessionId
        foreach ($proc in @(Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" -ErrorAction Stop | Where-Object { $_.SessionId -eq $session -and (Test-TrayCommandLine $_.CommandLine $taskName) })) {
            try { Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop } catch { "Could not stop the running tray icon (process $($proc.ProcessId)): $($_.Exception.Message)" }
        }
    } catch { "Could not look for a running tray icon: $($_.Exception.Message)" }
}

$root = $PSScriptRoot
$script = Join-Path $root 'keep_warm.py'
$trayScript = Join-Path $root 'tray.ps1'
$taskName = 'Claude Code keep warm'
$trayName = 'Claude Code keep warm tray'
foreach ($file in @($script, (Join-Path $root 'relay_hook.py'), $trayScript)) {
    if (-not (Test-Path -LiteralPath $file)) { throw "Missing ${file}: run install.ps1 from the repository's folder." }
}
foreach ($name in @('CLAUDE_KEEP_WARM_HOME', 'CLAUDE_CONFIG_DIR')) {
    $problem = Get-FolderVariableProblem $name ([string][Environment]::GetEnvironmentVariable($name, 'Process')) (Get-SavedVariable $name)
    if ($problem) { throw "$problem. The scheduled tasks get the account's value, so nothing is installed until this console has the same: set it for your account (setx $name <full path>), sign out and in again so that every program sees it, and run this again; or, to do without it, clear it both for the account and here." }
}

# --- Python: python.exe for the commands, pythonw.exe (no console window) for the task
$found = Find-Python $Python
$Python = $found.Python
$pythonw = Join-Path (Split-Path $Python) 'pythonw.exe'
"Python $($found.Version) at $Python"

# --- The state folder and the switch (an install switches it on; a reinstall leaves it as you had it)
$stateHome = if ($env:CLAUDE_KEEP_WARM_HOME) { $env:CLAUDE_KEEP_WARM_HOME } else { Join-Path $env:USERPROFILE '.claude-keep-warm' }
New-Item -ItemType Directory -Force -Path $stateHome | Out-Null
$switchFile = Join-Path $stateHome 'switch.json'
if ($Paused) { & $Python $script off | Out-Null } elseif (-not (Test-Path -LiteralPath $switchFile)) { & $Python $script on | Out-Null }
"State and log in $stateHome (" + $(if ((& $Python $script status) -eq 'on') { 'switched on' } else { 'paused' }) + ')'

# --- The tasks: this user, only while signed in, no administrator rights
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"{0}"' -f $script) -WorkingDirectory $env:USERPROFILE
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
# One run at a time (a slow relay must not pile runs up), also on battery, never waking the PC.
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description 'Keeps the prompt cache of idle Claude Code chats warm (claude-code-keep-warm).' -Force | Out-Null
"Task registered: $taskName (every minute)"

Stop-Tray $taskName
if ($NoTray) {
    # No icon means no icon at the next sign-in either: the task of an earlier install goes.
    if (Get-ScheduledTask -TaskName $trayName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $trayName -Confirm:$false
        "Task removed: $trayName (-NoTray)"
    }
} else {
    # conhost --headless: Windows PowerShell with no console window at all. The task name goes in the command line:
    # it is how this script and uninstall.ps1 know the icon's process.
    $trayArgs = '--headless "{0}" -NoProfile -ExecutionPolicy Bypass -STA -File "{1}" -TaskName "{2}"' -f `
        (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'), $trayScript, $taskName
    $trayAction = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32\conhost.exe') -Argument $trayArgs -WorkingDirectory $env:USERPROFILE
    $trayTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $traySettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName $trayName -Action $trayAction -Trigger $trayTrigger -Settings $traySettings -Principal $principal `
        -Description 'Tray icon of claude-code-keep-warm: the list of open Claude Code chats.' -Force | Out-Null
    Start-ScheduledTask -TaskName $trayName
    "Task registered and started: $trayName (Windows 11 hides new tray icons behind the ^ arrow: drag it out once)"
}

# --- A first run, then the check
Start-ScheduledTask -TaskName $taskName
$stateFile = Join-Path $stateHome 'state.json'
for ($i = 0; $i -lt 30 -and -not (Test-Path -LiteralPath $stateFile); $i++) { Start-Sleep -Milliseconds 500 }
''
'--- keep_warm.py doctor'
& $Python $script doctor
''
'Installed. To check again: python keep_warm.py doctor   To pause: "Pause all" in the tray list, or python keep_warm.py off'
'To remove it: powershell -ExecutionPolicy Bypass -File uninstall.ps1'
