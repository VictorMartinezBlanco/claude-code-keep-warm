<#
.SYNOPSIS
    Removes claude-code-keep-warm for the current Windows user.

.DESCRIPTION
    Stops the tray icon, unregisters the two scheduled tasks and, with -RemoveState, deletes the tool's own files in
    the state folder (%USERPROFILE%\.claude-keep-warm: your choices, the log, the settings and the relay's folder),
    and the folder itself when nothing else is in it. Afterwards nothing runs and nothing is sent; this folder can be
    deleted. Claude Code's own files are not touched: the line "idleCompaction": false stays in your settings.json
    until you remove it, and so does anything you added to CLAUDE.md or to your permission rules for this tool.

.PARAMETER RemoveState
    Also delete the tool's files in the state folder.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File uninstall.ps1 -RemoveState
#>
param([switch]$RemoveState)

$ErrorActionPreference = 'Stop'

# What is wrong with a variable that moves a folder, or '' when nothing is. This console must have what the account
# has: the scheduled tasks got the account's variables, so the state is in the account's folder, not in this
# console's. And the tool's own folder must be a full path (a drive and a root, or a share): anything else names one
# folder to PowerShell and another to Python. -cnotmatch: the plain -notmatch folds case by the regional format, and
# under a Turkish one would not take "I:\" for a drive.
function Get-FolderVariableProblem([string]$name, [string]$here, [string]$saved) {
    if ($here -ne $saved) {
        if (-not $here) { return "$name is '$saved' for your account but is not set in this console" }
        return "$name is '$here' in this console but '$saved' for your account"
    }
    if ($here -and $name -eq 'CLAUDE_KEEP_WARM_HOME' -and $here -cnotmatch '^([A-Za-z]:[\\/]|\\\\)') { return "$name is '$here', which is not a full path such as D:\folder" }
    return ''
}

# The folder that holds the state, and what keeps that from being certain ('' when nothing does): the tasks kept the
# state in the account's folder, and this console may say another. A value that is the same in both and is not a
# full path was never used by the tool, so its state is in the default folder.
function Get-StateFolder([string]$here, [string]$saved) {
    $problem = Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME' $here $saved
    if ($problem -and $here -eq $saved) { $problem = ''; $here = '' }
    $folder = if ($here) { $here } else { Join-Path $env:USERPROFILE '.claude-keep-warm' }
    return [pscustomobject]@{ Folder = $folder; Problem = $problem }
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

# Whether a config.json is this tool's: a JSON object with none but its three settings. The tool reads that file and
# never writes it, so in a folder shared with something else it may be somebody else's.
function Test-OwnConfig([string]$path) {
    try {
        $data = [IO.File]::ReadAllText($path, [Text.Encoding]::UTF8).Trim([char]0xFEFF, ' ', "`r", "`n", "`t")
        if (-not $data.StartsWith('{')) { return $false }
        $names = @((ConvertFrom-Json $data).PSObject.Properties | ForEach-Object { $_.Name })
        return -not @($names | Where-Object { @('min_context', 'claude', 'relay_model') -cnotcontains $_ }).Count
    } catch { return $false }
}

# Deletes what the tool wrote in its state folder, by name, and the folder if that leaves it empty. Never the folder
# as a whole: CLAUDE_KEEP_WARM_HOME may point at one that holds other things. Returns what it left: a file it could
# not delete, or a config.json that does not look like this tool's.
function Remove-OwnState([string]$folder) {
    $left = @()
    $own = @('state.json', 'state.tmp', 'state.lock', 'chats.json', 'chats.tmp', 'chats.lock', 'chats.damaged',
             'switch.json', 'switch.tmp', 'switch.json.tmp', 'config.json', 'keep-warm.log', 'keep-alive\message.txt')
    foreach ($name in $own) {
        $path = Join-Path $folder $name
        if ($name -eq 'config.json' -and (Test-Path -LiteralPath $path) -and -not (Test-OwnConfig $path)) { $left += $path; continue }
        # A run that was still going holds its lock for a moment.
        for ($attempt = 1; (Test-Path -LiteralPath $path); $attempt++) {
            try { Remove-Item -LiteralPath $path -Force -ErrorAction Stop } catch { if ($attempt -ge 10) { $left += $path; break }; Start-Sleep -Milliseconds 500 }
        }
    }
    foreach ($dir in @((Join-Path $folder 'keep-alive'), $folder)) {
        if ((Test-Path -LiteralPath $dir) -and -not @(Get-ChildItem -LiteralPath $dir -Force).Count) {
            try { Remove-Item -LiteralPath $dir -Force -ErrorAction Stop } catch { $left += $dir }
        }
    }
    return $left
}

$names = @('Claude Code keep warm', 'Claude Code keep warm tray')

# The tray icon first: stopping its task does not end the PowerShell that shows the icon, so that process is ended
# too. Matched by the task name it was started for (in this Windows session), so that an icon left running from a
# folder that has since been moved goes as well. Never fatal: the tasks must go whatever happens here.
try {
    $session = (Get-Process -Id $PID).SessionId
    foreach ($proc in @(Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" -ErrorAction Stop | Where-Object { $_.SessionId -eq $session -and (Test-TrayCommandLine $_.CommandLine $names[0]) })) {
        try { Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop; "Tray icon stopped (process $($proc.ProcessId))" } catch { "Could not stop the tray icon's process $($proc.ProcessId): $($_.Exception.Message)" }
    }
} catch { "Could not look for the tray icon's process ($($_.Exception.Message)): if the icon is still there, choose Quit in its list" }

foreach ($name in $names) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) { "No task named: $name"; continue }
    try { Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue } catch { }
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    "Task removed: $name"
}

# The tasks are gone whatever follows. The state folder is touched only when it is certain which one it is: the
# account's, where the tasks kept the state, and this console may say another.
$state = Get-StateFolder ([string]$env:CLAUDE_KEEP_WARM_HOME) (Get-SavedVariable 'CLAUDE_KEEP_WARM_HOME')
$stateHome = $state.Folder
if ($state.Problem) {
    "The state folder was left alone: $($state.Problem), so it is not certain which folder holds the state. Open a new console, or clear the variable in this one, and run this again" + $(if ($RemoveState) { ' with -RemoveState.' } else { '.' })
} elseif (-not (Test-Path -LiteralPath $stateHome)) {
    "No state folder at $stateHome"
} elseif ($RemoveState) {
    $left = @(Remove-OwnState $stateHome)
    if (-not (Test-Path -LiteralPath $stateHome)) { "State folder deleted: $stateHome" }
    elseif ($left.Count) { "Not deleted (in use, or not this tool's): " + ($left -join ', ') }
    else { "The tool's files are deleted; the folder $stateHome stays, because it holds other things" }
} else {
    "State folder kept: $stateHome (run this again with -RemoveState to delete the tool's files in it)"
}
'Uninstalled: nothing runs and nothing is sent any more.'
