"""Keep the prompt cache of idle Claude Code chats warm.

On a Claude subscription a chat's prompt cache lasts one hour, and every model call renews it. Coming back to a chat
after more than an hour makes Claude Code write the whole conversation to the cache again, at 20 to 80 times the price
of reading it (at 300k tokens: about $2.3 more in Opus, $4.7 in Fable). Task Scheduler runs this script every minute.
57 to 58.5 minutes after the start of a kept chat's last model call it sends that chat a one-line message through a
short headless `claude -p` (Haiku), and the chat's answer ("ok") renews its cache for another hour.

Which chats are kept: every open chat of the VS Code extension or the terminal starts "auto". You switch a chat in the
list of the tray icon (tray.ps1), with `chat on|off|auto`, or the chat runs `chat on` itself when you ask it to.
    auto   kept from 150k tokens of context, for as long as that is cheaper than letting its cache expire (its
           break-even, worked out from its size and model)
    on     kept whatever its size, for as long as it stays open
    off    never
A choice lasts until the chat closes: it is forgotten once the chat has been missing from the open chats for 30 hours
of the PC awake (an "off", for 30 days). "Pause all" (the switch file, off) stops every message and keeps the choices.

Usage:
    pythonw keep_warm.py                        # one run (Task Scheduler starts it every minute)
    python  keep_warm.py --dry-run              # print what a run would do; send nothing, write nothing
    python  keep_warm.py list [--json]          # the open chats and what is happening to each
    python  keep_warm.py chat on|off|auto [ID]  # one chat's choice; without ID, the chat that runs it
    python  keep_warm.py on|off|status          # resume, pause everything, or show which
    python  keep_warm.py doctor                 # check the setup; reads only, sends nothing

It reads files whose format Claude Code does not document (the session registry and the transcripts), so an update of
Claude Code can break it. When something it relies on is missing it sends nothing and says so: in the list, in the log
and in `doctor`. Windows only for now: what another system would need is in the "Windows-specific" section below.
"""

import argparse
import ctypes
import json
import os
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import msvcrt
    import winreg
except ImportError:  # not Windows: the module still loads (for reading or porting), but it does not run
    msvcrt = winreg = None

VERSION = "0.1.0"
SCRIPT_DIR = Path(__file__).resolve().parent


FULL_PATH_RE = re.compile(r"[A-Za-z]:[\\/]|\\\\")  # a drive and a root, or a network share: the same folder to everyone


def own_folder():
    """This tool's folder: CLAUDE_KEEP_WARM_HOME when it is a full path, else .claude-keep-warm in the user's folder.
    A value that is not a full path ("state", "\\state", "D:state") would name one folder to this script and another
    to tray.ps1 or to the installer, so it is not used (`doctor` says so, and the installer refuses it)."""
    value = os.environ.get("CLAUDE_KEEP_WARM_HOME") or ""
    return Path(value) if FULL_PATH_RE.match(value) else Path.home() / ".claude-keep-warm"


# Claude Code's own folder (CLAUDE_CONFIG_DIR moves it) and this tool's: its state, its log and the relay's folder.
CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
HOME = own_folder()
STATE_FILE = HOME / "state.json"
LOG_FILE = HOME / "keep-warm.log"
CHOICES_FILE = HOME / "chats.json"    # {"<session id>": {"keep": true|false, "at": epoch}}
SWITCH_FILE = HOME / "switch.json"    # {"on": true}; off is "Pause all"
CONFIG_FILE = HOME / "config.json"    # optional: see read_config
RELAY_DIR = HOME / "keep-alive"       # the relay runs here, so the chat shows the sender as "keep-alive-xx"
RELAY_HOOK = SCRIPT_DIR / "relay_hook.py"  # makes the relay's SendMessage carry the exact address and text
# How a chat names the relay: RELAY_DIR's folder name and a short hex suffix ("keep-alive-c4"). A chat that merely runs
# in a folder called keep-alive-something is not the relay.
SENDER_RE = re.compile(r"keep-alive-[0-9a-f]{2,8}")
# What a session id may hold (Claude Code's are UUIDs). An id goes into a file pattern (find_transcript) and into the
# command line the tray builds, so a session file whose id holds anything else, or starts like an option ("-h"), is
# not taken for a session's.
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
TEST_ENV = "CLAUDE_KEEP_WARM_TEST"    # "1": the options in TEST_OPTIONS are accepted (the tests)
# The options that name other files or change the timing (main): of use to the tests only.
TEST_OPTIONS = ("sessions_dir", "projects_dir", "settings_file", "state_file", "log_file", "choices_file", "switch_file",
                "config_file", "window", "min_gap_min")
CONFIG = {}                           # the settings read_config could use, set by main()

ENTRYPOINTS = {"claude-vscode", "cli"}  # the VS Code extension and the terminal; SDK sessions are left alone
WHERE = {"claude-vscode": "VS Code", "cli": "terminal"}
FAMILIES = ("fable", "mythos", "opus", "sonnet", "haiku")
MIN_CLAUDE = (2, 1, 295)        # from this version of Claude Code a hook can block the call when it fails (onFailure,
                                # relay_command); with an older one nothing is sent (relay_exact)
FORGET_AWAKE_S = 30 * 3600      # a chosen chat missing from the open chats this long, PC awake, was closed. Long,
                                # because after VS Code reloads a tab is not an open chat again until it is looked at
FORGET_OFF_AWAKE_S = 30 * 24 * 3600  # ...and an "off" is kept this long: forgotten sooner, a chat that comes back
                                # after a long weekend would get messages again, against its user's word
RUN_EVERY_S = 60                # Task Scheduler's interval
SLEEP_GAP_S = 150               # runs further apart than this: the PC slept (or was off) in between
STALE_RUN_S = 180               # no run for this long: the scheduled task is not running, and the list says so
# Minutes since the START of the chat's last model call. A run every minute (about 0.1 s of CPU, no tokens) checks
# each chat at least once in the window, and the message lands by ~58.7 min (the relay takes ~8 s), which leaves over a
# minute before the cache's hour.
SEND_WINDOW_MIN = (57, 58.5)
MIN_CONTEXT = 150_000           # "auto" chats below this are not kept: rewriting a small cache is cheap
MIN_GAP_S = 45 * 60             # never two messages to one chat closer than this
REPLY_WAIT_S = 10 * 60          # a chat that has not answered by then is left alone until its user acts in it
OWN_CALL_S = 5 * 60             # the first model call this long after a message is the chat's answer to it
MAX_FAILS = 2                   # relay attempts per idle spell of a chat
LIMIT_PAUSE_S = 30 * 60         # pause after the relay itself hits the usage limit
SENDS_PER_HOUR = 60 / 57.75     # one message about every 57.75 minutes (57.5 on average + the relay)
FULL_TAIL = 4_000_000           # bytes of lines (request bodies aside: BLOB_LINES) read from a transcript that may get
                                # a message (one keep-alive adds ~7 KB)
LIGHT_TAIL = 512_000            # the same from the others: enough to see a usage-limit stop
# Lines that never count towards those bytes (read_tail): the bodies of requests, which Claude Code may write in MB
# right after a message. The type comes first in them, and a quote inside a message's text is escaped, so no text can
# spell these.
BLOB_LINES = (b'"type":"api-request-blob"', b'"type":"api-request-shape"')
BLOB_SCAN = 32_000_000          # bytes of those lines read past before giving up (runs of over 11 MB happen)
TAIL_CHUNK = 1 << 20            # read_tail reads backwards this much at a time
LOG_MAX_BYTES = 200_000         # the log is cut to its newer half past this

# The message only reaches idle chats, so it must never read as leave to resume work the user stopped or left waiting
# for an answer. If it lands inside a turn already running (the user wrote during the ~8 s relay, or a task
# notification started one), that turn must go on unchanged.
KEEP_ALIVE_TAG = "[keep-alive]"
KEEP_ALIVE_TEXT = (KEEP_ALIVE_TAG + " Automatic message from claude-code-keep-warm, a script the user installed to keep "
                   "this chat's prompt cache warm. If it reaches you in the middle of a turn you were already working "
                   "on, ignore it and carry on with that turn as if it had not arrived. Otherwise do not resume any "
                   'task and do not use any tools: answer only "ok".')
# Such a message's text when `origin.body` is not there to read: the wrapper and the tag at the start, optionally after
# one line ending in ":" ("Another Claude session sent a message:").
KEEP_ALIVE_TEXT_RE = re.compile(r"\s*(?:[^\n<]*:[ \t]*\r?\n\s*)?<cross-session-message[^>]*>\s*" + re.escape(KEEP_ALIVE_TAG))
RELAY_PROMPT = (
    "Call the SendMessage tool once, with `to` set to exactly {address} and `message` set to "
    "the text between the <msg> tags, exactly as written and without the tags. "
    "Do nothing else and do not retry.\n<msg>{text}</msg>"
)
# The relay only copies a text into SendMessage (and relay_hook.py rewrites that call anyway); the chat that receives
# it answers with its own model. Haiku does it for about $0.002.
RELAY_MODEL = "haiku"
RELAY_TIMEOUT_S = 60            # a hung relay must not make other chats miss their window
COLD_WRITE = 20_000             # an answer writing this much found the cache expired
COLD_MIN = 8_000                # ...or this much, when that is 10 times what a keep-alive turn writes (see log_reply)
COLD_READ = 40_000              # ...while reading no more than the ~30k every chat shares (or less than it writes)
MAX_COLD = 2                    # cold answers in a row before a chat is left alone until its user acts
RACE_S = 60                     # a prompt of the user's this close before a send raced the relay

# $ per million tokens (API prices, used only to compare), by model: cache read, 1-hour cache write, output. From
# Anthropic's price list (platform.claude.com/docs/en/about-claude/pricing, December 2026). The first row whose name is
# part of the model's id counts (price_key), so each family's newest version comes before its older ones. What decides
# how long a chat is worth keeping is how many times dearer writing is than reading: 80 in Fable and Mythos 5.2 and
# 5.1, 40 in Opus 5.5 and Sonnet 5.5, 20 in the other versions, in Haiku, and in a model this table does not know (the
# cautious guess: such a chat is kept for less time).
PRICES = (
    ("fable-5-2", (0.20, 16.0, 40.0)), ("fable-5-1", (0.25, 20.0, 50.0)), ("fable", (1.00, 20.0, 50.0)),
    ("mythos-5-2", (0.20, 16.0, 40.0)), ("mythos-5-1", (0.25, 20.0, 50.0)), ("mythos", (1.00, 20.0, 50.0)),
    ("opus-5-5", (0.20, 8.0, 20.0)), ("opus", (0.50, 10.0, 25.0)),
    ("sonnet-5-5", (0.10, 4.0, 10.0)), ("sonnet-5", (0.20, 4.0, 10.0)), ("sonnet", (0.30, 6.0, 15.0)),
    ("haiku-5-5", (0.05, 1.0, 2.5)), ("haiku", (0.10, 2.0, 5.0)),
)
OTHER_MODEL = "other"
OTHER_PRICES = (0.50, 10.0, 25.0)
SMALL_PROMPT = 100_000          # Haiku 5.5 is cheaper for prompts of up to this many tokens
SMALL_PRICES = {"haiku-5-5": (0.01, 0.20, 0.50)}
# Most hours of messages a chat is kept, by the same names. An endless context breaks even at (write - read) / read
# hours of messages: 76 h where writing is 80 times dearer, 37.5 h at 40 times, 18 h at 20 times.
CAP_HOURS = {"fable-5-2": 76.0, "fable-5-1": 76.0, "mythos-5-2": 76.0, "mythos-5-1": 76.0, "opus-5-5": 36.0,
             "sonnet-5-5": 36.0}
OTHER_CAP_HOURS = 18.0
MIN_CAP_HOURS = 1.0
TURN_END = ("stop_hook_summary", "turn_duration")  # the `system` records Claude Code writes when a turn ends by itself
STALE_PROMPT_S = 120            # a prompt after a turn's end with no call this long after it was dropped: it opens nothing
# One keep-alive turn before any has been measured: tokens written (the new messages) and output. Replaced by the
# medians of the logged answers once there are 5 priced at the same row (an "ok" writes ~380 tokens and outputs 4).
DEFAULT_TURN = {"write": 1000, "out": 300}
DEFAULT_RELAY_USD = 0.002


# --- Windows-specific: what a port to another system has to replace

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DOTNET_TO_FILETIME = 504_911_232_000_000_000  # .NET ticks (year 1) minus FILETIME ticks (1601)
FILETIME_UNIX_EPOCH = 116_444_736_000_000_000  # FILETIME ticks (100 ns since 1601) at 1970-01-01
PID_REUSE_SLACK_S = 2           # a process created this long after a session file's last write is not that session's
                                # (file times are kept to 2 s on some file systems)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_K32 = []


def _kernel32():
    if not _K32:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _K32.append(k32)
    return _K32[0]


def process_creation_time(pid):
    """The creation FILETIME of the live process with this pid, or None. (Never os.kill(pid, 0) on Windows: it
    terminates the process.)"""
    from ctypes import wintypes
    k32 = _kernel32()
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        k32.CloseHandle(handle)


def session_liveness(reg, written=None):
    """Whether the process that wrote this session file still runs:
        'live'        yes: a process has its pid and started when the file says
        'dead'        no process has its pid; or the one that has it started after the file was last written, so the
                      session ended and another process got its pid later
        'unverified'  the file has no pid; or the process that has its pid was already running when the file was
                      last written, yet the start time in the file cannot be read or is not that process's: most
                      likely an open session whose file is not in the format this script knows
    `written`: when the file was last written, in epoch seconds (the caller's reading of the file's own time; by
    default the newest time the file carries). Only 'live' sessions get a message, and that part goes by the start
    time alone. Telling 'dead' from 'unverified' decides whether the list and `doctor` report the file, and whether
    the choice made for its chat is kept in the meantime (live_chats, forget_closed). It is a best guess: it takes
    the file's time and the process's from one steady clock (a clock set back, a file copied or synced, a pid taken
    again within PID_REUSE_SLACK_S, or a file from another machine can each tip it)."""
    pid = reg.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return "unverified"
    created = process_creation_time(pid)
    if created is None:
        return "dead"
    for field in ("procStartFt", "procStart"):  # Claude Code has written either name
        try:
            expected = int(reg[field])
        except (KeyError, TypeError, ValueError):
            continue
        if expected > 3 * 10**17:  # .NET CreationDate ticks
            expected -= DOTNET_TO_FILETIME
        if abs(created - expected) < 10_000_000:  # FILETIME ticks are 100 ns; allow 1 s
            return "live"
    if written is None:
        stamps = [reg[k] for k in ("updatedAt", "statusUpdatedAt", "startedAt")
                  if isinstance(reg.get(k), (int, float)) and not isinstance(reg.get(k), bool)]
        written = max(s / 1000 if s > 1e11 else s for s in stamps) if stamps else None  # they come in milliseconds
    if written is not None and (created - FILETIME_UNIX_EPOCH) / 1e7 > written + PID_REUSE_SLACK_S:
        return "dead"
    return "unverified"


def lock(handle):
    """Take the lock on an open file without waiting; OSError when another process holds it."""
    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)


def unlock(handle):
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _version_key(path):
    m = re.search(r"claude-code-(\d+)\.(\d+)\.(\d+)", str(path))
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def find_claude():
    """The Claude Code binary the relay runs: the one named in config.json ("claude"), else the newest VS Code
    extension's, else the npm or the native install. Only .exe files: a .cmd shim would cut the multi-line prompt at
    its first line break. A configured one that is missing or is not an .exe is not replaced by another: None."""
    configured = CONFIG.get("claude")
    if configured:
        return str(configured) if is_exe(configured) else None
    home = Path.home()
    ext = sorted((p for folder in (".vscode", ".vscode-insiders")
                  for p in home.glob(folder + "/extensions/anthropic.claude-code-*/resources/native-binary/claude.exe")),
                 key=_version_key, reverse=True)
    candidates = ext + [home / ".local/bin/claude.exe"]
    if os.environ.get("APPDATA"):
        candidates.insert(len(ext), Path(os.environ["APPDATA"]) / "npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe")
    return next((str(c) for c in candidates if is_exe(c)), None)


SESSION_ENV = ("CLAUDE", "AI_AGENT")  # how the variables start that a Claude Code session hands to what it starts
KEPT_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH")  # where Claude Code keeps its files, and its shell


def account_env():
    """The variables set for the user's account and for the machine, {NAME: value}: what a process started by Task
    Scheduler gets, whatever the process that started this script has added to its own."""
    out = {}
    if winreg is None:
        return out
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):  # the account's own win
        try:
            with winreg.OpenKey(hive, key) as handle:
                for i in range(winreg.QueryInfoKey(handle)[1]):
                    name, value, kind = winreg.EnumValue(handle, i)
                    if isinstance(value, str):
                        out[name.upper()] = winreg.ExpandEnvironmentStrings(value) if kind == winreg.REG_EXPAND_SZ else value
        except OSError:
            pass
    return out


def clean_env():
    """The environment for a `claude` this script starts: that of a process started by Task Scheduler, not that of a
    child of whatever Claude Code session started us (a process that inherits a session's variables may not be
    saved or listed as a session of its own). Every CLAUDE* variable and AI_AGENT of this process goes, a session's marks
    among them. In their place come the ones the account itself has, with the account's values (a login token, a
    provider, a proxy certificate: the user's set-up), and this process's own two in KEPT_ENV. Where Claude Code
    keeps its files is never the account's to say: the relay must look where this script has just read the chats
    from, which is this process's folder, or the default one when it has none (an account given another folder
    since this process started would send the relay to a folder the chats are not in)."""
    session = lambda name: name.upper().startswith(SESSION_ENV)
    env = {k: v for k, v in os.environ.items() if not session(k)}
    env.update({k: v for k, v in account_env().items() if session(k) and k != "CLAUDE_CONFIG_DIR"})
    env.update({k.upper(): v for k, v in os.environ.items() if k.upper() in KEPT_ENV})
    return env


def claude_version(path):
    """(major, minor, patch) that `claude --version` prints, or None. Starts no session and calls no model."""
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30, env=clean_env(),
                             stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
    return tuple(int(x) for x in m.groups()) if m else None


# --- Small helpers

def model_family(model):
    """The family a model belongs to ("fable", "opus", "sonnet", "haiku"), or None: it names the usage limit that
    stops it ("You've hit your Fable limit") and the model in the list. Its prices go by version: price_key."""
    m = (model or "").lower()
    return next((f for f in FAMILIES if f in m), None)


def price_key(model):
    """The row of PRICES a model is counted at, by its name there ("opus-5-5" for "claude-opus-5-5"); "other" for a
    model the table does not know. A name must not run on into another digit: "fable-5-2" is not the row of an id
    that goes on with a date, "claude-fable-5-20260101"."""
    m = (model or "").lower()
    return next((name for name, _ in PRICES if re.search(re.escape(name) + r"(?!\d)", m)), OTHER_MODEL)


def prices(key, prompt_tokens=None):
    """(cache read, 1-hour cache write, output) in $ per million tokens for a prompt of this size."""
    if key in SMALL_PRICES and prompt_tokens is not None and prompt_tokens <= SMALL_PROMPT:
        return SMALL_PRICES[key]
    return dict(PRICES).get(key, OTHER_PRICES)


def limit_scope(entry):
    """What a usage-limit stop stops: one model family ("fable" for "You've hit your Fable limit · resets …", while
    the other models keep working) or "all" (the 5-hour and weekly limits)."""
    m = re.search(r"hit your (\w+) limit", entry_text(entry), re.I)
    return m.group(1).lower() if m and m.group(1).lower() in FAMILIES else "all"


def clock(ts, now=None):
    """'15:58' today, '01-05 09:00' another day."""
    when, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(now or time.time())
    return when.strftime("%H:%M") if when.date() == today.date() else when.strftime("%m-%d %H:%M")


def epoch(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def usage_tokens(usage):
    get = lambda k: usage.get(k) if isinstance(usage.get(k), int) else 0
    return {"read": get("cache_read_input_tokens"), "write": get("cache_creation_input_tokens"),
            "input": get("input_tokens"), "out": get("output_tokens")}


def turn_cost(key, tok):
    """$ of one model call with these tokens, at the prices of the row `key` (uncached input counted at the write
    price: a few tokens)."""
    r, w, o = prices(key, tok["read"] + tok["write"] + tok["input"])
    return (tok["read"] * r + (tok["write"] + tok["input"]) * w + tok["out"] * o) / 1e6


def short(sid):
    return str(sid)[:8]


def printable(text):
    enc = sys.stdout.encoding or "utf-8"
    return text.encode(enc, "replace").decode(enc, "replace")


def read_config(path=None):
    """The optional config.json, as (settings, problems): {"min_context": tokens from which an "auto" chat is kept,
    "claude": path of the Claude Code binary the relay runs, "relay_model": model of the relay}. What cannot be used
    (a file that is not JSON, an unknown key, a value of the wrong type, a binary that is not there) is left out and
    named in `problems`. While there is any, nothing is sent (main), and the list, the log and `doctor` say why: a
    setting that failed in silence could be the one that kept the tool from spending more than its user meant."""
    for attempt in range(3):  # an editor may be saving it this very moment: a file locked or cut short gets two more tries
        try:
            raw = json.loads(Path(path or CONFIG_FILE).read_text(encoding="utf-8-sig"))
            break
        except FileNotFoundError:
            return {}, []
        except (OSError, ValueError, RecursionError) as e:  # not JSON, not UTF-8, or brackets nested by the thousand
            if attempt == 2:
                return {}, [f"it cannot be read ({type(e).__name__}): it must be JSON saved as UTF-8, with the "
                            "backslashes of a path doubled"]
            time.sleep(0.1)
    if not isinstance(raw, dict):
        return {}, ["it must hold a JSON object"]
    out, problems = {}, []
    for key, value in raw.items():
        if key == "min_context":
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                out[key] = value
            else:
                problems.append('"min_context" must be a whole number of tokens, 0 or more')
        elif key in ("claude", "relay_model"):
            if not isinstance(value, str) or not value.strip():
                problems.append(f'"{key}" must be a text that is not empty')
            elif key == "claude" and not is_exe(value.strip()):
                # A .cmd shim (what `where claude` shows for the npm install) would cut the multi-line prompt short.
                problems.append(f'"claude" ({value.strip()}) is not an .exe file that exists')
            else:
                out[key] = value.strip()
        else:
            problems.append(f'"{key}" is not a setting of this version')
    return out, problems


def is_exe(path):
    """Whether this path is an .exe file that is there. A path that cannot even be looked at (no access, a drive
    that is gone) is not one: before Python 3.14, Path.is_file raises for those."""
    try:
        return str(path).lower().endswith(".exe") and Path(path).is_file()
    except (OSError, ValueError):
        return False


def load_config(path=None):
    """The settings of config.json that can be used (read_config)."""
    return read_config(path)[0]


# --- Reading Claude Code's transcripts (an internal format: every assumption about it is in this section)

def parse_lines(raw_lines):
    """Transcript entries of the main chat (agents' entries, isSidechain, are dropped)."""
    for raw in raw_lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict) and not entry.get("isSidechain"):
            yield entry


def read_tail(path, nbytes):
    """The entries in about the last `nbytes` of a transcript (agents' dropped, as parse_lines). Claude Code may write
    megabytes of api-request-blob lines (a request's body, which this script never reads) right after a message; a
    plain read of the last 4 MB then misses the keep-alive, and its "ok" cannot be recognised. Those lines are skipped
    and do not count towards `nbytes`; reading stops once more than BLOB_SCAN bytes of them have been read past (checked
    a chunk at a time)."""
    size = path.stat().st_size
    kept, used, skipped, pos, rest = [], 0, 0, size, b""
    with path.open("rb") as f:
        while pos > 0 and used < nbytes and skipped <= BLOB_SCAN:
            step = min(TAIL_CHUNK, pos)
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + rest).split(b"\n")
            rest = lines.pop(0) if pos > 0 else b""  # may be cut: the next chunk back completes it
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                if any(mark in raw[:200] for mark in BLOB_LINES):
                    skipped += len(raw) + 1
                    continue
                kept.append(raw)
                used += len(raw) + 1
                if used >= nbytes:
                    break
    return list(parse_lines(reversed(kept)))


def find_transcript(projects_dir, session_id):
    matches = list(Path(projects_dir).glob(f"*/{session_id}.jsonl"))
    return max(matches, key=lambda p: p.stat().st_mtime) if matches else None


def entry_text(entry):
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""


def origin_kind(entry):
    origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
    return origin.get("kind")


def is_prompt(entry):
    """A message that starts a turn: the user's, another session's or a task notification; not a tool result and not a
    meta entry Claude Code adds by itself. Messages from other sessions come marked isMeta too, but with an `origin`,
    which Claude Code's own meta entries lack."""
    if entry.get("type") != "user":
        return False
    if entry.get("isMeta") and not origin_kind(entry):
        return False
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return isinstance(content, str)


def is_keep_alive(entry):
    """A message this script sent: from another session, its text starting with KEEP_ALIVE_TAG. A message of the
    user's or of another chat that only quotes the tag is not one."""
    origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
    if origin.get("kind") != "peer":
        return False
    body = origin.get("body")
    if isinstance(body, str):
        return body.lstrip().startswith(KEEP_ALIVE_TAG)
    # No body (a format change?): the message itself must start with the wrapper and the tag.
    return KEEP_ALIVE_TEXT_RE.match(entry_text(entry)) is not None


def opens_turn(entry):
    """A prompt that starts a turn of its own. is_prompt also takes what Claude Code writes as `user` entries WITHOUT
    an origin in the middle of a turn: the compaction summary it puts after the user's prompt on coming back to an
    expired cache, a local command (/model) and its output, "[Request interrupted by user]". Those, and the terminal
    going on by itself after a usage limit, do not open a turn: the one before them goes on."""
    return (is_prompt(entry) and origin_kind(entry) not in (None, "auto-continuation")
            and not entry.get("isCompactSummary"))


def interrupted(entry):
    """The "[Request interrupted by user…]" Claude Code writes when the user stops a turn with Esc (no origin: a
    prompt that quotes it is not one)."""
    return (entry.get("type") == "user" and origin_kind(entry) is None
            and entry_text(entry).lstrip().startswith("[Request interrupted"))


def queued_prompt_kind(entry):
    """Who sent a message that arrived while a turn was running ("human", "peer"): Claude Code stores it as a
    queued_command attachment, not as a prompt. None for anything else (task notifications are queued too)."""
    att = entry.get("attachment") if entry.get("type") == "attachment" and isinstance(entry.get("attachment"), dict) else {}
    if att.get("type") != "queued_command" or att.get("commandMode") != "prompt":
        return None
    return origin_kind(att)


def limit_reset_time(entry):
    """Reset time (epoch seconds) when the entry is a usage-limit stop, else None."""
    if entry.get("apiError") != "usage_limit_reached":
        return None
    quota = entry.get("quotaLimits") if isinstance(entry.get("quotaLimits"), dict) else {}
    params = entry.get("apiErrorParams") if isinstance(entry.get("apiErrorParams"), dict) else {}
    info = params.get("rate_limit_info") if isinstance(params.get("rate_limit_info"), dict) else {}
    resets = quota.get("resetsAt") or info.get("resetsAt")
    if not isinstance(resets, (int, float)) or isinstance(resets, bool):
        return None
    return resets / 1000 if resets > 1e11 else resets  # tolerate milliseconds


def last_permission_mode(entries):
    for e in reversed(entries):
        mode = e.get("permissionMode")
        if isinstance(mode, str):
            return mode
    return None


def background_entries(path):
    """From the WHOLE transcript, only the lines that can start or end a background command: a command started hours
    ago may still run."""
    markers = (b"running in background with ID", b"<task-id>", b'"TaskStop"')
    with path.open("rb") as f:
        yield from parse_lines(raw for raw in f if any(m in raw for m in markers))


def pending_background(entries, started_at_ms):
    """Background commands (Bash/PowerShell run_in_background) started in this run of the chat and not reported back.
    Claude Code does not count them as delegated work, so the session's status stays 'idle' while they run."""
    since = started_at_ms / 1000 if isinstance(started_at_ms, (int, float)) else 0
    started, ended = set(), set()
    for e in entries:
        kind = e.get("type")
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        content = msg.get("content")
        texts = []
        if kind == "user":
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        c = b.get("content")
                        text = c if isinstance(c, str) else " ".join(
                            x.get("text", "") for x in c or [] if isinstance(x, dict))
                        m = re.match(r"Command running in background with ID: ([A-Za-z0-9_-]+)", text, re.I)
                        when = epoch(e.get("timestamp"))
                        if m and (when is None or when >= since):
                            started.add(m.group(1))
            elif isinstance(content, str):
                texts.append(content)
        elif kind == "queue-operation":
            texts.append(str(e.get("content") or ""))
        elif kind == "attachment" and isinstance(e.get("attachment"), dict):
            texts.append(str(e["attachment"].get("prompt") or ""))
        elif kind == "assistant" and isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "TaskStop":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    ended.update(str(inp.get(k)) for k in ("task_id", "shell_id") if inp.get(k))
        for text in texts:
            if "<task-notification>" in text:  # not a prompt of the user's that only quotes a task id
                ended.update(re.findall(r"<task-id>([A-Za-z0-9_-]+)</task-id>", text))
    return sorted(started - ended)


class Chat:
    """What this script needs from the end of one chat's transcript. `full` is False when only a short tail was read:
    enough for the list and to tell whether a chat is near its window; judging the answer to a message (reply_after)
    takes the full read.

    A model call counts as the chat's answer to a keep-alive (not as the user's activity) when the turn was started by
    a recognised keep-alive message OR when it is the first call within OWN_CALL_S after one of the times this script
    sent one (`sends`). The second rule does not depend on Claude Code's transcript format: if it changes, keep-alives
    still never look like the user coming back."""

    def __init__(self, path, entries, started_at_ms=None, full=True, sends=()):
        self.path = path
        self.entries = entries
        self.full = full
        self.started_at_ms = started_at_ms
        self.sends = sorted(s for s in sends if isinstance(s, (int, float)))
        self.context = 0              # tokens of the last model call (prompt + output)
        self.model = None
        self.cache_ttl = None         # "1h" or "5m": what the last answer that wrote to the cache wrote (None: unknown)
        self.limit_reset = None       # epoch, when the last answer is a usage-limit stop
        self.limit_scope = None       # what that stop stops: a family ("fable") or "all"
        self.last_call = None         # epoch when the last model call started (None: no request records)
        self.away_since = None        # epoch when the last call not caused by a keep-alive started
        self.last_human = None        # epoch when the last call of a turn the user started (origin "human") started
        self.title = None             # the chat's name: the user's (/rename, --name) or the one Claude Code gave it
        # Whether the turn of the last model call has ended (a TURN_END record after it, and no prompt since that is
        # about to open another): a chat waiting for its background agents, workflows or commands, not one in the
        # middle of a turn (a foreground agent), which a message would only join as a queued_command.
        self.turn_ended = False
        self.compactions = []         # epochs of the compactions Claude Code made (idle ones: seen ~55 min after a call)
        unclaimed = list(self.sends)
        last_assistant, keep_alive_turn, human_turn, ai_title = None, False, False, None
        ended, opened_after = False, False
        for i, e in enumerate(entries):
            kind = e.get("type")
            if (kind == "system" and e.get("subtype") in TURN_END) or interrupted(e):
                # Esc writes no TURN_END, only "[Request interrupted…]": it ends the turn all the same.
                ended, opened_after = True, False
            elif kind == "system" and e.get("subtype") == "compact_boundary":
                when = epoch(e.get("timestamp"))
                if when is not None:
                    self.compactions.append(when)
            elif kind == "api-request":
                ended, opened_after = False, False
            elif ended and opens_turn(e):
                when = epoch(e.get("timestamp"))
                opened_after = opened_after or when is None or time.time() - when < STALE_PROMPT_S
            if kind == "custom-title" and isinstance(e.get("customTitle"), str) and e["customTitle"].strip():
                self.title = e["customTitle"].strip()
            elif kind == "ai-title" and isinstance(e.get("aiTitle"), str) and e["aiTitle"].strip():
                ai_title = e["aiTitle"].strip()
            if is_prompt(e):
                if not opens_turn(e):
                    continue  # still the same turn: the terminal going on after a limit, a compaction summary, /model...
                keep_alive_turn = self.is_ours(e)
                # Only an explicit "human" origin: if a format change dropped origins, a keep-alive must still be
                # claimable by time (a user's call then wrongly claimed only ends the cap early).
                human_turn = not keep_alive_turn and origin_kind(e) == "human"
            elif queued_prompt_kind(e) == "human":
                keep_alive_turn, human_turn = False, True  # the user wrote inside a running turn: theirs from here on
            elif kind == "api-request":
                when = epoch(e.get("timestamp"))
                if when is None:
                    continue
                self.last_call = when
                if human_turn:
                    self.last_human = when
                # A turn the user started is their activity, whenever it falls; only other calls may be claimed.
                ours = None if human_turn else next((s for s in unclaimed if s <= when <= s + OWN_CALL_S), None)
                if ours is not None:
                    unclaimed.remove(ours)
                if not keep_alive_turn and ours is None:
                    self.away_since = when
            elif kind == "assistant":
                last_assistant = i
                msg = e.get("message") if isinstance(e.get("message"), dict) else {}
                if msg.get("model") != "<synthetic>":
                    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                    tok = usage_tokens(usage)
                    if sum(tok.values()):
                        self.context, self.model = sum(tok.values()), msg.get("model")
                    # Which cache this chat writes to: what the last answer that wrote anything wrote. Within one
                    # answer a 1-hour write settles it (a 1-hour chat may add a 5-minute entry after a server tool's
                    # result). A subscription that runs into extra usage switches to 5-minute writes, and back.
                    written = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                    hour, minutes = written.get("ephemeral_1h_input_tokens"), written.get("ephemeral_5m_input_tokens")
                    if isinstance(hour, int) and hour > 0:
                        self.cache_ttl = "1h"
                    elif isinstance(minutes, int) and minutes > 0:
                        self.cache_ttl = "5m"
        self.title = self.title or ai_title
        self.turn_ended = self.last_call is not None and ended and not opened_after
        if last_assistant is not None:
            self.limit_reset = limit_reset_time(entries[last_assistant])
            if self.limit_reset is not None:
                self.limit_scope = limit_scope(entries[last_assistant])

    def is_ours(self, entry):
        """A keep-alive this script sent: recognised by its text or, should the relay ever change it, by the sender's
        name and a send of ours just before it."""
        if is_keep_alive(entry):
            return True
        origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
        when = epoch(entry.get("timestamp"))
        return (origin.get("kind") == "peer" and SENDER_RE.fullmatch(str(origin.get("name") or "")) is not None
                and when is not None and any(s - 5 <= when <= s + RELAY_TIMEOUT_S + 30 for s in self.sends))

    def empty_answer(self, sent):
        """Whether the keep-alive sent at `sent` opened its own turn, which made a model call and ENDED BY ITSELF
        without any stored answer. Claude Code does not store an empty final answer (about 3 % of all turns), yet the
        call renewed the cache. A turn that was cut short (Esc, a crash) or whose end cannot be seen (a format change)
        is not one: such a turn may well have left the cache to be rewritten."""
        inside, calls, ended = False, 0, False
        for e in self.entries:
            when = epoch(e.get("timestamp"))
            if when is None or when < sent - 5:
                continue
            if ended:
                # Past its end, only an Esc that cut it still counts; anything else belongs to another turn, also one
                # a meta entry opened (an idle notice, a wake-up).
                if interrupted(e):
                    return False
                if e.get("type") == "system" and e.get("subtype") in TURN_END:
                    continue
                break
            if is_prompt(e):
                if inside and "[Request interrupted" in entry_text(e):
                    return False  # the user stopped it with Esc
                if not opens_turn(e):
                    continue
                if inside:
                    break
                inside = self.is_ours(e)
                continue
            if not inside:
                continue
            kind = e.get("type")
            if kind == "api-request":
                calls += 1
            elif kind == "system" and e.get("subtype") in TURN_END:
                ended = True
            elif kind == "assistant" or (kind == "user" and not e.get("isMeta")):
                return False  # an answer, a limit stop, an API error or a tool result: not an empty turn
        return inside and calls > 0 and ended

    def api_error_after(self, sent):
        """The API error (not a usage limit) that the turn opened by the keep-alive sent at `sent` ran into, or None:
        "connection_failed", "authentication_failed"... Claude Code stores it as a synthetic answer."""
        inside = False
        for e in self.entries:
            when = epoch(e.get("timestamp"))
            if when is None or when < sent - 5:
                continue
            if is_prompt(e):
                if not opens_turn(e):
                    continue
                if inside:
                    break
                inside = self.is_ours(e)
            elif inside and e.get("type") == "system" and e.get("subtype") in TURN_END:
                break  # its turn ended: an error later on belongs to another one
            elif inside and e.get("type") == "assistant" and e.get("isApiErrorMessage") \
                    and e.get("apiError") != "usage_limit_reached":
                return str(e.get("apiError") or e.get("error") or "unknown")
        return None

    def background(self):
        return pending_background(background_entries(self.path), self.started_at_ms)

    def reply_after(self, sent_at):
        """The chat's answer to the keep-alive message sent at `sent_at`: tokens summed over its model calls (`tok`;
        `each` has them call by call), the number of calls and of tool calls, and whether its turn has ended (`ended`:
        a chat waiting for its agents stays 'busy' after answering); None while it has not arrived. Tools used after a
        message that joined the turn (queued: an agent's result, a background command ending, the user writing) are
        that message's work, not the keep-alive's: the tools, tokens and calls returned are the keep-alive's own, the calls before anything joined
        (all of them if it joined before the first). The search stops at the turn's end: what a meta entry (an idle
        notice, a wake-up) opens afterwards is another turn."""
        calls, own, tools, inside, joined, ended = {}, {}, 0, False, False, False
        for e in self.entries:
            when = epoch(e.get("timestamp"))
            if when is None or when < sent_at:
                continue
            if is_prompt(e):
                if not opens_turn(e):
                    continue
                if inside:
                    ended = True
                    break  # the next turn: the user, a task notification or another message
                inside = self.is_ours(e)
                continue
            if not inside:
                continue
            kind = e.get("type")
            if kind == "system" and e.get("subtype") in TURN_END:
                ended = True
                break
            if kind == "attachment" and isinstance(e.get("attachment"), dict) \
                    and e["attachment"].get("type") == "queued_command":
                joined = True
            if kind != "assistant":
                continue
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            if msg.get("model") == "<synthetic>":
                continue
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            key = e.get("requestId") or id(e)
            calls[key] = (usage_tokens(usage), msg.get("model"))
            if not joined:
                own[key] = calls[key]
                tools += sum(1 for b in msg.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use")
        if not calls:
            return None
        mine = own or calls
        total = {k: sum(t[k] for t, _ in mine.values()) for k in ("read", "write", "input", "out")}
        return {"tok": total, "calls": len(mine), "tools": tools, "model": next(iter(calls.values()))[1],
                "ended": ended, "joined": joined, "first": next(iter(mine.values()))[0],
                "each": [t for t, _ in mine.values()]}

    def compacted_between(self, start, end):
        """Whether Claude Code compacted the conversation between these epochs. With idle compaction on (its default),
        Claude Code compacts a long chat by itself (seen ~55 min after its last call); the next call then writes the
        compacted conversation, which is not a cache that had expired."""
        return any(start <= t <= end for t in self.compactions)


# --- The run

class Run:
    """One run of the script: its arguments, the state it keeps between runs and the log."""

    def __init__(self, args):
        self.args = args
        self.dry = args.dry_run
        self.sessions_dir = Path(args.sessions_dir)
        self.projects_dir = Path(args.projects_dir)
        self.state_file = Path(args.state_file)
        self.log_file = Path(args.log_file)
        # notes: a chat's last skip reason; note_at: when it last held; errors: the chats check_chat failed on in the
        # last run; absent: seconds awake that a chosen chat has been missing from the open chats.
        self.state = {"chats": {}, "notes": {}, "note_at": {}, "errors": {}, "replies": [], "limit_until": 0.0,
                      "summary": {}, "last_run": 0.0, "gaps": [], "absent": {}, "titles": {}}
        self.choices = {}       # the user's choices, read at the start of the run (read_choices)
        self.choices_problem = ""  # why the choices file could not be read, when it could not
        self.limits = {}        # usage limits shown by live chats: {"all" or a family: epoch of the reset}
        self.switch = True      # False: "Pause all"
        self.listing = False    # `list` and `chat`: their answer goes to stdout, so notes go to stderr
        self.unread = set()     # sessions that look open but could not be read in this run (live_chats)
        self.unverified = 0     # session files of a running session that could not be told for sure (live_chats)
        # What config.json holds that cannot be used (read_config), as one text; "" when nothing. Nothing is sent
        # while there is any.
        self.config_problem = "; ".join(getattr(args, "config_problems", None) or [])

    def log(self, msg):
        """A line to stdout (if any) and to the log file; in a listing, to stderr only: the tray parses stdout as
        JSON, and a note there would break the whole list. Never raises."""
        if self.listing:
            try:
                if sys.stderr is not None:
                    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr)
            except Exception:
                pass
            return
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {'[dry] ' if self.dry else ''}{msg}"
        try:
            if sys.stdout is not None:
                print(printable(line))
        except Exception:
            pass
        if self.dry:
            return
        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            if self.log_file.exists() and self.log_file.stat().st_size > LOG_MAX_BYTES:
                kept = self.log_file.read_text(encoding="utf-8", errors="replace")[-LOG_MAX_BYTES // 2:]
                self.log_file.write_text(kept, encoding="utf-8")
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def note(self, sid, msg):
        """A waiting or skip reason: logged only when it changes, so the log keeps the real events, and stamped each
        time it holds: the list uses a note as the reason a cache expired only when it is from after the chat's last
        call."""
        self.state["note_at"][sid] = time.time()
        if self.state["notes"].get(sid) != msg:
            self.state["notes"][sid] = msg
            self.log(msg)

    def remember(self, sid, msg):
        """A note for the list that is already in the log."""
        self.state["notes"][sid], self.state["note_at"][sid] = msg, time.time()

    def mode(self, sid):
        """'on', 'off' or 'auto', and when the user chose it (0 for auto)."""
        c = self.choices.get(sid)
        if not c:
            return "auto", 0.0
        at = c.get("at") if isinstance(c.get("at"), (int, float)) else 0.0
        return ("on" if c["keep"] else "off"), float(at)

    def limit_for(self, model):
        """Epoch until which the usage limit stops a chat with this model (0: it does not)."""
        family = model_family(model)
        return max(self.limits.get("all", 0.0), self.limits.get(family, 0.0) if family else 0.0,
                   self.state["limit_until"])

    def load_state(self):
        raw = None
        for _ in range(20):  # the scheduled run swaps a new file in every minute: `list` may find it locked for a moment
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                break
            except PermissionError:
                time.sleep(0.05)
            except (OSError, ValueError):
                return
        if not isinstance(raw, dict):
            return
        for key, default in self.state.items():
            value = raw.get(key)
            if isinstance(default, float):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    self.state[key] = float(value)
            elif isinstance(value, type(default)):
                self.state[key] = value
        self.state["chats"] = {k: v for k, v in self.state["chats"].items() if isinstance(v, dict)}

    def save_state(self):
        """Persist state; True when it reached the disk. Never raises."""
        if self.dry:
            return True
        try:
            month_ago = time.time() - 30 * 24 * 3600
            # A block must outlive the message that set it: a held first message leaves last_sent at 0.
            self.state["chats"] = {k: v for k, v in self.state["chats"].items()
                                   if max(v.get("last_sent") or 0, v.get("blocked_at") or 0) >= month_ago
                                   or v.get("awaiting") or v.get("fails")}
            for rec in self.state["chats"].values():
                rec["sends"] = [s for s in rec.get("sends", []) if isinstance(s, (int, float))][-60:]
            self.state["replies"] = self.state["replies"][-60:]
            self.state["gaps"] = self.state["gaps"][-30:]
            self.state["note_at"] = {k: v for k, v in self.state["note_at"].items() if k in self.state["notes"]}
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            # ASCII only: a title cut in the middle of an emoji (half a surrogate pair) cannot be written as UTF-8,
            # and the state would never be saved again while that chat stays open.
            tmp.write_text(json.dumps(self.state, indent=1, ensure_ascii=True), encoding="utf-8")
            for _ in range(5):
                try:
                    os.replace(tmp, self.state_file)
                    return True
                except PermissionError:  # the tray icon may be reading it for a moment
                    time.sleep(0.5)
            self.log("could not save the state file")
        except Exception as e:
            self.log(f"could not save the state file: {type(e).__name__}: {e}")
        return False

    def measured_turn(self, key):
        """What one keep-alive turn writes and outputs: the medians of the logged clean answers of the models priced
        at the row `key`."""
        rows = [r for r in self.state["replies"] if r.get("priced_as") == key]
        if len(rows) < 5:
            return DEFAULT_TURN
        return {"write": statistics.median(r["write"] + r.get("input", 0) for r in rows),
                "out": statistics.median(r["out"] for r in rows)}

    def measured_relay(self):
        costs = [r["relay"] for r in self.state["replies"] if isinstance(r.get("relay"), (int, float))]
        return statistics.median(costs) if len(costs) >= 5 else DEFAULT_RELAY_USD

    def estimated_turn_usd(self, context, model):
        """What one keep-alive answer costs, from the measured turns: for an answer Claude Code did not store."""
        key = price_key(model)
        r, w, o = prices(key, context)
        turn = self.measured_turn(key)
        return (context * r + turn["write"] * w + turn["out"] * o) / 1e6

    def cap_hours(self, context, model):
        """Hours of keep-alive messages a chat is worth: the rewrite they save divided by what an hour of them costs.
        Past that, letting the cache expire is cheaper even if the user comes back."""
        key = price_key(model)
        r, w, o = prices(key, context)
        turn = self.measured_turn(key)
        per_message = (context * r + turn["write"] * w + turn["out"] * o) / 1e6 + self.measured_relay()
        hours = context * (w - r) / 1e6 / (per_message * SENDS_PER_HOUR)
        return max(MIN_CAP_HOURS, min(CAP_HOURS.get(key, OTHER_CAP_HOURS), hours))

    def count_today(self, sent=0, usd=0.0):
        """Today's totals for the tray icon's tooltip."""
        today = datetime.now().strftime("%Y-%m-%d")
        s = self.state["summary"]
        if s.get("day") != today:
            s.update({"day": today, "sent": 0, "usd": 0.0})
        s["sent"] += sent
        s["usd"] = round(s["usd"] + (usd or 0.0), 4)


# --- The switch ("Pause all") and the user's choices

def switch_on(path=None):
    """Only a JSON object with "on": true is on. Missing, damaged or unreadable: off, so nothing is spent by mistake.
    The tray icon reads it with the same rule. `path`: another switch file (tests)."""
    path = Path(path or SWITCH_FILE)
    for attempt in range(3):  # the tray swaps the file in with File.Replace: for a few ms it may be locked or absent
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return isinstance(data, dict) and data.get("on") is True
        except FileNotFoundError:
            if attempt == 2 or not path.with_name(path.name + ".tmp").exists():
                return False
        except PermissionError:
            if attempt == 2:
                return False
        except (OSError, ValueError):
            return False
        time.sleep(0.05)
    return False


def set_switch(on, path=None):
    path = Path(path or SWITCH_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"on": on, "changed": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # the tray icon may be reading it for a moment
            if attempt == 9:
                raise
            time.sleep(0.2)


class ChoicesUnreadable(Exception):
    """The choices file is there but cannot be used now: damaged, or `locked` for longer than a swap takes."""

    def __init__(self, problem, locked=False):
        super().__init__(problem)
        self.locked = locked


def read_choices(path, strict=False):
    """The user's choices, {session id: {"keep": bool, "at": epoch}}. Missing: none, so every chat is 'auto' (the
    default). Locked for a moment (another process is swapping a new file in, with os.replace): tried again, for 1 s
    at most. Damaged or still locked: none as well, never 'on' by mistake; with `strict`, ChoicesUnreadable instead, so
    that the caller can send nothing rather than message a chat that was switched off."""
    path, problem, locked = Path(path), "", False
    for _ in range(20):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        except PermissionError as e:
            problem, locked = f"locked: {e}", True
            time.sleep(0.05)
            continue
        except (OSError, ValueError) as e:
            problem, locked = f"{type(e).__name__}: {e}", False
            break
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("keep"), bool)}
        problem, locked = "not a JSON object", False
        break
    if strict:
        raise ChoicesUnreadable(problem, locked)
    return {}


def update_choices(path, change):
    """Read, change and write the choices under their own lock: the tray (through `chat`), a chat running `chat on`
    and the scheduled run (forgetting closed chats) all write the file. Returns the choices written."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+b") as handle:
        for attempt in range(100):  # 10 s at most; a write takes milliseconds
            try:
                lock(handle)
                break
            except OSError:
                if attempt == 99:
                    raise TimeoutError(f"{path.name} stayed locked")
                time.sleep(0.1)
        try:
            try:
                choices = read_choices(path, strict=True)
            except ChoicesUnreadable as e:
                if e.locked:
                    raise  # someone else's choices are in there: do not write over them
                # Damaged: the new file repairs it, and what was there ("off" choices among it) is kept aside for the
                # user to look at; command_chat says so in the log.
                try:
                    os.replace(path, path.with_suffix(".damaged"))
                except OSError:
                    pass
                choices = {}
            change(choices)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(choices, indent=1), encoding="utf-8")
            for attempt in range(10):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:  # a reader may hold it for a moment
                    if attempt == 9:
                        raise
                    time.sleep(0.2)
            return choices
        finally:
            unlock(handle)


# --- The open chats

def read_registry(path):
    try:
        reg = json.loads(Path(path).read_text(encoding="utf-8"))
        return reg if isinstance(reg, dict) else None
    except (OSError, ValueError):
        return None


def session_id(reg):
    """The session id a session file carries, or None when it has none this script can use (SESSION_ID_RE)."""
    sid = reg.get("sessionId")
    return sid if isinstance(sid, str) and SESSION_ID_RE.fullmatch(sid) else None


def socket_path(reg):
    """Where a session takes messages from other sessions, as its session file says it (Claude Code's own pipe for
    it), or None: without one, or with one that is not a text, it is not a chat this script can write to."""
    path = reg.get("messagingSocketPath")
    return path if isinstance(path, str) and path else None


def live_chats(run, on, full_reads=True):
    """(registry entry, Chat) for every live session with a transcript. Every transcript gets a short read first (its
    last 512 KB of lines, request bodies aside): enough to see a usage-limit stop and, almost always, the start of the
    last model call. It is read in full (its last 4 MB of them) only when the chat awaits an answer, or when it may get
    a message in this run: its last call is in the window, or is not in the short read. With the switch off, only the
    chats that await an answer are read in full. `full_reads` False (the list): short reads only."""
    lo, hi = run.args.window
    out = []
    run.unread = set()
    run.unverified = 0
    for reg_file in sorted(run.sessions_dir.glob("*.json")):
        sid = None
        try:
            reg = read_registry(reg_file)
            if reg is None:
                continue  # not a JSON object (a file being written?)
            try:
                written = reg_file.stat().st_mtime
            except OSError:
                continue  # gone since it was read: its chat has just closed
            alive = session_liveness(reg, written)
            if alive == "dead":
                continue
            sid = session_id(reg)
            if sid is None:
                run.unverified += 1  # of a running process, yet without a session id: not the format this script knows
                continue
            if alive != "live":
                run.unverified += 1
                run.unread.add(sid)  # open, for all we know: its choice must not be forgotten for this
                continue
            rec = run.state["chats"].get(sid, {})
            transcript = find_transcript(run.projects_dir, sid)
            if transcript is None:
                continue
            reg["_file"] = str(reg_file)
            sends = rec.get("sends", [])
            chat = Chat(transcript, read_tail(transcript, LIGHT_TAIL), reg.get("startedAt"), False, sends)
            # The last call cannot be later than the last write; a chat written to >= hi minutes ago is out.
            quiet_min = (time.time() - transcript.stat().st_mtime) / 60
            idle_min = None if chat.last_call is None else (time.time() - chat.last_call) / 60
            if full_reads and (run.dry or rec.get("awaiting")
                               or (on and quiet_min < hi and (idle_min is None or lo <= idle_min < hi))):
                chat = Chat(transcript, read_tail(transcript, FULL_TAIL), reg.get("startedAt"), True, sends)
            out.append((reg, chat))
        except Exception as e:  # one bad session must not stop the others
            if isinstance(sid, str):
                run.unread.add(sid)  # open, for all we know: its choice must not be forgotten for this
            run.note(reg_file.name, f"{reg_file.name}: error {type(e).__name__}: {e}")
    return out


def last_asker(path, entries):
    """Who sent the last message the chat got: "human" (the user), "peer" (another session), "task-notification"...,
    or None. It is the prompt that opened the current turn or, when a message arrived later inside that turn (queued),
    that one: the user writing into a turn a task notification opened is asking; another session writing into a turn
    of theirs is not them. `entries` (a short read) holds it unless the turn has been long: then the whole file is
    searched, parsing only the lines that can be one. Tool results are told by `"type":"tool_result"`, which no text
    inside a message can spell (its quotes are escaped there)."""
    def last(found):
        kind = None
        for e in found:
            if opens_turn(e):
                kind = origin_kind(e)
            elif queued_prompt_kind(e):
                kind = queued_prompt_kind(e)
        return kind
    kind = last(entries)
    if kind is None:
        with Path(path).open("rb") as f:
            kind = last(parse_lines(raw for raw in f if b"queued_command" in raw
                                    or (b'"user"' in raw and b'"type":"tool_result"' not in raw)))
    return kind


def user_wrote_since(chat, start, end=float("inf")):
    """Whether the user started a turn in the chat between `start` and `end`."""
    return any(is_prompt(e) and origin_kind(e) in ("human", None)
               and start <= (epoch(e.get("timestamp")) or 0) <= end for e in chat.entries)


def queued_keep_alive(chat, sent):
    """Whether the keep-alive sent at `sent` landed inside a turn already running: Claude Code then stores it as a
    queued_command attachment, not as a prompt."""
    for e in chat.entries:
        att = e.get("attachment") if e.get("type") == "attachment" and isinstance(e.get("attachment"), dict) else {}
        prompt = str(att.get("prompt", ""))
        if att.get("type") == "queued_command" and (epoch(e.get("timestamp")) or 0) >= sent - RACE_S \
                and (KEEP_ALIVE_TEXT_RE.match(prompt) or re.match(
                    r'\s*(?:[^\n<]*:[ \t]*\r?\n\s*)?<cross-session-message[^>]*from-name="' + SENDER_RE.pattern + '"',
                    prompt)):
            return True
    return False


# --- How a chat answered its message

def block(rec, sent, why):
    """Leave a chat alone until its user acts in it (or switches it off and on in the list): `why` is what the list
    says."""
    rec["blocked_at"], rec["blocked_why"] = sent, why


def log_replies(run, chats):
    """Log how each chat answered its last message: the proof that its cache was read, not written. An error with one
    chat's data is noted for that chat and does not stop the others."""
    by_sid = {reg["sessionId"]: (reg, chat) for reg, chat in chats}
    for sid, rec in run.state["chats"].items():
        if rec.get("awaiting"):
            try:
                log_reply(run, sid, rec, *by_sid.get(sid, (None, None)))
            except Exception as e:
                run.note(sid, f"chat={short(sid)}: error logging its answer: {type(e).__name__}: {e}")


def log_reply(run, sid, rec, reg, chat):
    sent = rec["awaiting"]
    if reg is None:
        # Not among the live chats: closed, or crashed leaving its registry file behind.
        if time.time() - sent > REPLY_WAIT_S or not any(
                (r := read_registry(f)) and r.get("sessionId") == sid and session_liveness(r) == "live"
                for f in run.sessions_dir.glob("*.json")):
            run.log(f"chat={short(sid)} closed before its answer was logged")
            rec.pop("awaiting", None)
        return
    # The absence the cold count belongs to (when the tail lost it, the value saved with the message). A block is
    # stamped with the send time (blocked_at): check_chat lifts it after any call of a turn the user started later,
    # also one that was already running when the message landed in it.
    away = chat.away_since if chat.away_since is not None else rec.get("away_since")
    reply = chat.reply_after(sent) if chat.full else None
    late = time.time() - sent > REPLY_WAIT_S
    # The chat is done with the message when it is idle again or, waiting for its agents or commands (still 'busy'),
    # when the turn the message opened has ended.
    idle = reg.get("status") == "idle"
    if reply and (idle or reply["ended"] or late):
        tok, key = reply["tok"], price_key(reply["model"])
        usd = sum(turn_cost(key, call) for call in reply["each"])  # call by call: a price may depend on the prompt's size
        run.log(f"reply chat={short(sid)} calls={reply['calls']} tools={reply['tools']} "
                f"read={tok['read'] / 1000:.0f}k write={(tok['write'] + tok['input']) / 1000:.1f}k "
                f"out={tok['out']} cost=${usd:.4f}" + ("" if idle else " (waiting for its agents or commands)"
                                                       if reply["ended"] else " (still busy)")
                + (" (another message joined its turn)" if reply["joined"] else ""))
        # An answer that found the cache expired still READS the ~30k every chat shares (the system prompt and the
        # tools), so a chat of 45-66k writes less than it reads and less than COLD_WRITE. What marks it is writing many
        # times what a keep-alive turn writes (0.3-1k) AND reading no more than that shared part (or less than it
        # writes): an answer from a live cache of a chat over ~48k reads nearly its whole context, even when it writes
        # 8-9k after a long last answer. Under ~48k a live and an expired cache read the same, and such an answer still
        # counts as cold: it takes two in a row to leave a chat alone. Judged on the FIRST call of the answer: later
        # ones read the cache that call wrote.
        first = reply["first"]
        cold = (first["write"] >= min(COLD_WRITE, max(COLD_MIN, 10 * run.measured_turn(key)["write"]))
                and (first["read"] <= COLD_READ or first["read"] < first["write"]))
        # The window starts just after the call the message followed (saved when sent): a compaction before it is about
        # an earlier absence.
        after = rec["after_call"] + 1 if isinstance(rec.get("after_call"), (int, float)) \
            else sent - (rec.get("idle_min") or 60) * 60 + 1
        if cold and chat.compacted_between(after, sent + 5):
            # Claude Code compacted it while idle, before the message: the answer wrote the compacted conversation.
            cold = False
            run.log(f"chat={short(sid)}: Claude Code compacted it while idle before the message; its answer wrote the "
                    "compacted conversation (not an expired cache)")
        elif reply["calls"] == 1 and reply["tools"] == 0 and not reply["joined"] and not cold:
            # Only a clean answer measures a keep-alive turn; a cache miss or extra work would skew it.
            run.state["replies"].append({"priced_as": key, "write": tok["write"], "input": tok["input"],
                                         "out": tok["out"], "relay": rec.get("relay")})
        if reply["tools"]:
            # It worked instead of answering "ok" (it may have resumed a task the user had stopped). These tools are
            # the keep-alive's own: one landing inside a running turn is queued and has no answer of its own.
            block(rec, sent, "it answered the message using tools")
            run.log(f"chat={short(sid)}: answered the message using tools; left alone until the user acts in it")
        if cold:
            # The answer rewrote the cache: it had expired. Once can be bad luck (the PC woke late); twice in a row
            # means the messages keep arriving cold and each costs a full rewrite. Stop for this chat. Counted per
            # absence: once the user acts, the count starts again.
            if rec.get("cold_away") != away:
                rec["cold"], rec["cold_away"] = 0, away
            rec["cold"] = rec.get("cold", 0) + 1
            run.log(f"chat={short(sid)}: its cache had expired before the message arrived "
                    f"(idle {rec.get('idle_min', 0):.1f} min when sent; {rec['cold']} in a row)")
            if rec["cold"] >= MAX_COLD:
                block(rec, sent, "two messages in a row found its cache already expired")
                run.log(f"chat={short(sid)}: messages keep arriving after the cache expired; "
                        "left alone until the user acts in it")
        else:
            rec.pop("cold", None)
            rec.pop("cold_away", None)
        run.count_today(usd=usd)
        rec.pop("awaiting", None)
    # A limit stop or an API error ends the turn without a TURN_END record, so a chat that stays 'busy' or 'shell'
    # (waiting for its agents or commands) is judged on them too: the limit here, the API error in the branch below,
    # which does not ask for an idle chat.
    elif not reply and chat.full and chat.last_call is not None and chat.last_call > sent \
            and (idle or chat.turn_ended or chat.limit_reset is not None):
        rec.pop("awaiting", None)
        if chat.limit_reset is not None:
            # Its answer was stopped by the usage limit: pause. The terminal goes on by itself after the reset, out of
            # sight of reply_after: leave this chat until the user acts. A limit of one model family pauses only that
            # family: the stop stays this chat's last answer, so every run sees it (run.limits).
            if chat.limit_scope == "all":
                run.state["limit_until"] = max(run.state["limit_until"], chat.limit_reset)
            block(rec, sent, "the usage limit cut its answer to the message short")
            run.log(f"chat={short(sid)}: the usage limit stopped its answer; paused until the reset, "
                    "and this chat left alone until the user acts in it")
        elif chat.empty_answer(sent):
            # It answered, but Claude Code stored nothing: an empty final answer. The call renewed the cache all the
            # same.
            run.count_today(usd=run.estimated_turn_usd(chat.context, chat.model))
            rec.pop("cold", None)
            rec.pop("cold_away", None)
            run.log(f"reply chat={short(sid)} calls=1 tools=0 empty answer (Claude Code stores none); cache renewed")
        elif chat.api_error_after(sent):
            # The call failed (no connection, a login that expired...): the cache may not have been renewed, and the
            # next message would then rewrite it all. Do not insist.
            run.log(f"chat={short(sid)}: its answer to the message failed with an API error "
                    f"({chat.api_error_after(sent)}); left alone until the user acts in it")
            block(rec, sent, "its answer to the message failed with an API error")
        elif user_wrote_since(chat, sent - RACE_S, sent + RELAY_TIMEOUT_S):
            # The user wrote while the message was on its way: it landed inside their turn. Their activity counts.
            run.log(f"chat={short(sid)}: the user wrote as the message arrived; no separate answer")
        elif queued_keep_alive(chat, sent):
            # A turn had just started (a task notification, another session): the message joined it, and that turn
            # renewed the cache. Nothing to hold against the chat.
            run.log(f"chat={short(sid)}: the message landed inside a running turn; no separate answer")
        else:
            # A call after the message, but no answer to a keep-alive can be found: the transcript format may have
            # changed. Do not insist.
            run.log(f"chat={short(sid)}: its answer to the message cannot be recognised (format change?); "
                    "left alone until the user acts in it")
            block(rec, sent, "its answer to the message was not recognised")
    elif not reply and chat.full and chat.api_error_after(sent):
        # The same with no call at all: a login that expired fails before any request goes out.
        rec.pop("awaiting", None)
        run.log(f"chat={short(sid)}: its answer to the message failed with an API error "
                f"({chat.api_error_after(sent)}); left alone until the user acts in it")
        block(rec, sent, "its answer to the message failed with an API error")
    elif late and chat.full and queued_keep_alive(chat, sent):
        # It landed inside a turn that was already running (an agent's report opened one during the relay) and that
        # turn has not ended in 10 min: it renews the cache with every call. Not a silence to hold against the chat.
        rec.pop("awaiting", None)
        run.log(f"chat={short(sid)}: the message landed inside a running turn; no separate answer")
    elif late:
        run.log(f"no reply chat={short(sid)} after {(time.time() - sent) / 60:.0f} min; "
                "left alone until the user acts in it")
        block(rec, sent, f"no answer to the message in {REPLY_WAIT_S // 60} min")
        rec.pop("awaiting", None)


# --- The relay: a short headless `claude -p` that delivers the message

def relay_exact(address, text, mode, timeout=RELAY_TIMEOUT_S, relay_dir=None):
    """Send `text` to a chat's messaging address through a short headless `claude -p` (Haiku). The SendMessage call
    always carries exactly `address` and `text`: the relay's own PreToolUse hook (relay_hook.py) rewrites it, whatever
    the model wrote. The user's own settings, and so their hooks, are not loaded there (--setting-sources project, in a
    folder without any). The chat names the sender after the folder the relay runs in ("keep-alive-c4"). Returns
    (outcome, detail, cost_usd): 'sent', 'held' (kept in the chat for its user's review), 'limit' (the relay itself hit
    the usage limit) or 'failed'; the cost is the relay's own, as Claude Code reports it, or None."""
    claude = find_claude()
    if not claude:
        return "failed", "the Claude Code binary (claude.exe) was not found", None
    # Before MIN_CLAUDE the hook cannot be told to block the call when it fails, and what such a version makes of
    # the hook this relay hands it is not known: nothing is sent with one, rather than a message nothing pins.
    version = claude_version(claude)
    if version is None or version < MIN_CLAUDE:
        found = "of a version it does not tell" if version is None else ".".join(map(str, version))
        return "failed", (f"Claude Code {found} ({claude}): the relay needs {'.'.join(map(str, MIN_CLAUDE))} or "
                          "later, so nothing is sent"), None
    relay_dir = Path(relay_dir or RELAY_DIR)
    text_file = relay_dir / "message.txt"
    try:
        relay_dir.mkdir(parents=True, exist_ok=True)
        if not text_file.exists() or text_file.read_text(encoding="utf-8") != text:
            text_file.write_text(text, encoding="utf-8")
    except OSError as e:
        return "failed", f"could not write the message file: {e}", None
    cmd, env = relay_command(claude, address, text, mode, text_file)
    try:
        proc = subprocess.Popen(cmd, cwd=relay_dir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                creationflags=NO_WINDOW)
    except OSError as e:
        return "failed", f"relay did not start: {e}", None
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:  # bounded: a grandchild holding the pipes must not hang this run (and the lock)
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        return "failed", "relay timed out", None
    return relay_outcome(stdout, stderr, proc.returncode)


def relay_command(claude, address, text, mode, text_file):
    """The relay's command line and environment (apart from relay_exact so that the tests can check them)."""
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe" and python.with_name("python.exe").exists():
        python = python.with_name("python.exe")  # the hook answers on stdout
    # The hook is started as a program with its one argument, not through a shell: no quoting to get wrong in a path,
    # and no Git Bash to find. And a hook that fails in any way (it does not start, it crashes, it times out) blocks
    # the call: nothing goes out rather than a message the hook did not pin. Claude Code lets the call through
    # otherwise, and the relay's allow rule would then send whatever the relay model wrote.
    hook = {"type": "command", "command": str(python), "args": [str(RELAY_HOOK)], "onFailure": "block"}
    settings = json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [hook]}]}})
    cmd = [
        claude, "-p",
        # A sender in another permission class ("bypass" vs "prompting") gets its message held for review, so the
        # relay takes the class of the chat's last recorded mode: bypassPermissions, or any other. Should Claude Code
        # count some other mode as bypassing, the message is held, and check_chat then leaves that chat alone.
        "--permission-mode", "bypassPermissions" if mode == "bypassPermissions" else "auto",
        "--model", CONFIG.get("relay_model") or RELAY_MODEL, "--effort", "low",
        "--setting-sources", "project", "--settings", settings,
        "--no-session-persistence",
        "--tools", "SendMessage,ListAgents,ToolSearch",
        "--allowedTools", "SendMessage", "ListAgents", "ToolSearch",
        # --tools leaves the user's MCP tools in, and their servers would be started for every relay: it has no use
        # for either.
        "--disallowedTools", "mcp__*", "--strict-mcp-config",
        "--output-format", "stream-json", "--verbose",
        "--", RELAY_PROMPT.format(address=address, text=text),
    ]
    env = clean_env()
    env.update(KEEP_ALIVE_RELAY_TO=address, KEEP_ALIVE_RELAY_TEXT_FILE=str(text_file))
    return cmd, env


UNKNOWN_RESULT = "result not recognised: "  # how the detail of such a 'sent' starts (relay_outcome); check_chat logs it


def relay_outcome(stdout, stderr, returncode):
    """(outcome, detail, cost) of a relay, judged by the SendMessage tool result, not by the relay's own words."""
    send_ids, results, refused, cost, final = set(), [], [], None, {}
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            final = event
            if isinstance(event.get("total_cost_usd"), (int, float)):
                cost = float(event["total_cost_usd"])
        msg = event.get("message") if isinstance(event.get("message"), dict) else {}
        for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") == "SendMessage":
                send_ids.add(b.get("id"))
            elif b.get("type") == "tool_result":
                content = b.get("content")
                if isinstance(content, list):
                    content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                if b.get("tool_use_id") in send_ids:
                    results.append((bool(b.get("is_error")), str(content)))
                elif b.get("is_error"):
                    # Another call of the relay that was refused: its hook failed, say, and blocked ToolSearch.
                    refused.append(" ".join(str(content).split()))
    if not results:
        tail = (stderr or stdout or "").strip()[-200:]
        if final.get("is_error") and re.search(r"hit your [\w'’ -]{0,30}(?:limit|budget)|limit reached|reached your|"
                                               r"out of (?:extra )?usage|seat type|allocation has been disabled|"
                                               r"requires usage credits|usage is paused|cap is reached|"
                                               r"usage limit|rate.?limit|weekly limit",
                                               str(final.get("result", "")) + tail, re.I):
            return "limit", f"relay hit the usage limit: {str(final.get('result', ''))[:150]}", cost
        # Why no message went out: the relay's own error when it ended with one; else the reason one of its calls
        # was refused (its hook failing and blocking ToolSearch, say); else the end of what it printed.
        said = " ".join(str(final.get("result") or "").split())
        why = said[:200] if final.get("is_error") and said else refused[-1][:200] if refused else tail
        return "failed", f"no SendMessage result (exit {returncode}): {why}", cost
    is_error, content = results[-1]
    detail = content.replace("\n", " ")[:200]
    try:  # raw_decode tolerates text after the JSON object
        success = json.JSONDecoder().raw_decode(content.strip())[0].get("success")
    except (ValueError, AttributeError):
        success = None
    if is_error or success is False:
        return "failed", detail, cost
    if re.search(r"\bheld\b|reviewed before delivery", content, re.I):
        return "held", detail, cost
    if success is not True:
        # Not an error, and not the result this script knows (a format change?): the message may well have gone
        # out. Counted as sent, so that it is not sent again a minute later and its answer is judged like any other
        # (no answer in REPLY_WAIT_S leaves the chat alone).
        return "sent", UNKNOWN_RESULT + detail, cost
    return "sent", detail, cost


# --- Whether a chat gets a message in this run

def blocked(run, sid, rec, chat):
    """Whether a block still holds. The user lifts it by acting in the chat (any call of a turn they started after the
    message that set it) or by switching the chat in the list after it; other turns (task notifications, agents, other
    sessions) do not. Once lifted it is gone for good, even when that call falls out of the tail read here."""
    if not rec.get("blocked_at"):
        return False
    _, chosen_at = run.mode(sid)
    if max(chat.last_human or 0, chosen_at) <= rec["blocked_at"]:
        return True
    if not run.dry:
        rec.pop("blocked_at", None)
        rec.pop("blocked_why", None)
    return False


def free(status, chat):
    """Whether a message would open a turn of its own: the chat is idle, or 'busy' only waiting for its background
    agents or workflows with its turn ended (the message then opens its own turn and the chat answers "ok" from its
    cache), or the terminal's 'shell' with its turn ended and a background command of its own running (the terminal
    shows 'shell' while one runs; the VS Code extension stays 'idle'). In the middle of a turn (a foreground agent) a
    message only joins as a queued_command, and no call would renew the cache; 'waiting' (a permission, a question)
    never, nor a 'shell' with no background command of the chat's (a command the user runs with "!")."""
    if status == "idle":
        return True
    if status not in ("busy", "shell") or not chat.turn_ended:
        return False
    return status == "busy" or bool(chat.background())


def mid_turn_note(sid, status):
    return (f"chat={short(sid)}: status 'busy' in the middle of a turn (working, or a foreground agent); skipped"
            if status == "busy" else f"chat={short(sid)}: status '{status}', not idle; skipped")


def check_chat(run, reg, chat):
    sid, args = reg["sessionId"], run.args
    if args.only and not any(sid.startswith(prefix) for prefix in args.only.split(",")):
        return
    if reg.get("entrypoint") not in ENTRYPOINTS or not socket_path(reg) or not chat.full:
        return
    mode, _ = run.mode(sid)
    if mode == "off":
        return  # switched off by the user
    rec = run.state["chats"].setdefault(sid, {})
    if rec.get("awaiting"):
        return
    if chat.last_call is None:
        if chat.context:  # it has answered, yet there are no request records: a format change?
            run.note(sid, f"chat={short(sid)}: no api-request records in its transcript (format change?); skipped")
        return
    lo, hi = args.window
    idle_min = (time.time() - chat.last_call) / 60
    if run.dry:
        run.log(f"chat={short(sid)} {reg.get('entrypoint')} {mode} status={reg.get('status')} idle={idle_min:.1f}m "
                f"ctx={chat.context / 1000:.0f}k model={chat.model} cache={chat.cache_ttl or '?'} "
                f"away={((time.time() - chat.away_since) / 3600 if chat.away_since else -1):.1f}h "
                f"cap={run.cap_hours(chat.context, chat.model):.1f}h")
    if not lo <= idle_min < hi:
        return  # the common case: quiet, nothing to log
    if run.limit_for(chat.model) > time.time():
        return run.note(sid, f"chat={short(sid)}: paused, the usage limit is used up")
    if chat.limit_reset is not None:
        return  # its last answer is a usage-limit stop: nothing to renew, and no message must wake it
    if not free(reg.get("status"), chat):
        return run.note(sid, mid_turn_note(sid, reg.get("status")))
    if chat.cache_ttl == "5m":
        # Claude Code asks for the 1-hour cache only on a subscription, within the plan's included usage. With an API
        # key (or on extra usage) the cache lasts 5 minutes: a message every hour would rewrite the whole context.
        return run.note(sid, f"chat={short(sid)}: its cache lasts 5 minutes, which a message every hour cannot keep "
                             "warm; skipped")
    if mode == "auto" and chat.context < args.min_context:
        return run.note(sid, f"chat={short(sid)}: context {chat.context / 1000:.0f}k below "
                             f"{args.min_context / 1000:.0f}k; skipped")
    # When the user (or real work) last used the chat. After many keep-alives that call can fall out of the tail read
    # here, so the value saved with the previous message carries it on.
    away_since = chat.away_since if chat.away_since is not None else rec.get("away_since")
    if away_since is None:
        return run.note(sid, f"chat={short(sid)}: cannot tell when it was last used; skipped")
    if blocked(run, sid, rec, chat):
        return  # held, answered with tools, cold twice, cut by the limit, no answer or not recognisable
    if rec.get("fails_call") == chat.last_call and rec.get("fails", 0) >= MAX_FAILS:
        return
    # The absence includes the first ~55 minutes, which cost nothing; the cap counts the hours of messages. A chat
    # switched on by hand is kept past it: the user's choice; the list shows when it is past.
    away_h = (time.time() - away_since) / 3600
    cap = run.cap_hours(chat.context, chat.model)
    if mode == "auto" and away_h >= cap + lo / 60:
        return run.note(sid, f"chat={short(sid)}: away {away_h:.1f} h, past its break-even of {cap:.1f} h "
                             "of messages; letting the cache expire")
    if time.time() - rec.get("last_sent", 0) < args.min_gap_min * 60:
        return
    # A background command (Bash/PowerShell run_in_background) leaves the chat 'idle': it gets the message once its turn
    # has ended, as a chat waiting for its agents does.
    background = chat.background()
    if background and not chat.turn_ended:
        return run.note(sid, f"chat={short(sid)}: {len(background)} background command(s) running and its turn has "
                             "not ended; skipped")
    # Right before sending (earlier relays in this run may have taken minutes): still free, still in time? The
    # transcript too may have moved while earlier relays ran (the user used the chat): read its end again.
    fresh = read_registry(reg["_file"]) or {}
    latest = Chat(chat.path, read_tail(chat.path, LIGHT_TAIL), full=False)
    if fresh.get("sessionId") != sid or not free(fresh.get("status"), latest):
        return run.note(sid, f"chat={short(sid)}: status now '{fresh.get('status')}'; skipped")
    if latest.last_call is not None and latest.last_call != chat.last_call:
        return run.note(sid, f"chat={short(sid)}: used again during this run; skipped")
    idle_min = (time.time() - chat.last_call) / 60
    if idle_min >= hi:
        return run.note(sid, f"chat={short(sid)}: idle {idle_min:.1f} min by the time it was its turn; too late")
    if not run.dry:
        # The user may have paused everything, or switched this chat, while earlier relays ran.
        if not switch_on(args.switch_file):
            return run.note(sid, f"chat={short(sid)}: paused during this run; skipped")
        try:
            run.choices = read_choices(args.choices_file, strict=True)
        except ChoicesUnreadable as e:
            return run.note(sid, f"chat={short(sid)}: the choices file cannot be read ({e}); skipped")
        new_mode = run.mode(sid)[0]
        if new_mode == "off" or (new_mode == "auto" and mode == "on"
                                 and (chat.context < args.min_context or away_h >= cap + lo / 60)):
            return run.note(sid, f"chat={short(sid)}: switched {new_mode} during this run; skipped")
        mode = new_mode  # switched on, or to an auto that keeps it all the same: it still gets its message
    line = (f"chat={short(sid)} {mode} ctx={chat.context / 1000:.0f}k idle={idle_min:.1f}m away={away_h:.1f}h "
            f"cap={cap:.1f}h" + (" waiting=agents" if fresh.get("status") == "busy" else "")
            + (f" background={len(background)}" if background else ""))
    if run.dry:
        return run.log(f"would send {line}")
    previous_sent = rec.get("last_sent", 0)
    now = time.time()

    def undo():
        """The message did not go out: forget it, so it is neither counted nor matched with a call."""
        rec.pop("awaiting", None)
        rec["last_sent"] = previous_sent
        if now in rec.get("sends", []):
            rec["sends"].remove(now)

    rec.update({"last_sent": now, "awaiting": now, "away_since": away_since, "idle_min": idle_min,
                "after_call": chat.last_call})
    rec.setdefault("sends", []).append(now)
    run.state["last_run"] = now  # a relay can take a minute: the list must not take the task for stopped meanwhile
    if not run.save_state():  # recorded before sending, so a crash can never cause a resend storm
        return undo()
    try:
        outcome, detail, cost = relay_exact("uds:" + socket_path(reg), KEEP_ALIVE_TEXT,
                                            last_permission_mode(chat.entries))
    except Exception as e:  # whatever it was, no message went out: it must not stay recorded as sent
        outcome, detail, cost = "failed", f"relay error {type(e).__name__}: {e}", None
    run.state["notes"].pop(sid, None)
    run.state["note_at"].pop(sid, None)
    run.count_today(usd=cost)
    relay = f"${cost:.4f}" if cost is not None else "?"
    if outcome == "sent":
        rec["relay"] = cost
        rec.pop("fails", None)
        rec.pop("fails_call", None)
        run.count_today(sent=1)
        run.log(f"sent {line} relay={relay}" + (f" ({detail})" if detail.startswith(UNKNOWN_RESULT) else ""))
    else:
        undo()
        if outcome == "held":
            block(rec, now, "the message was held for your review in the chat")  # copies would pile up
        else:  # the next run tries again, MAX_FAILS times per idle spell
            rec["fails"] = rec.get("fails", 0) + 1 if rec.get("fails_call") == chat.last_call else 1
            rec["fails_call"] = chat.last_call
            if outcome == "limit":
                run.state["limit_until"] = time.time() + LIMIT_PAUSE_S
        run.log(f"{outcome.upper()} {line} relay={relay}: {detail}")
        if outcome != "held":  # for the list, should the cache expire for this
            run.remember(sid, f"chat={short(sid)}: the relay failed ({outcome})")
    run.save_state()


# --- The list (the tray icon shows it; `list` prints it)

SKIP_WHY = (  # a chat's last skip note (in the log) -> why its cache expired, for the list
    ("usage limit", "the usage limit"), ("below", "it was under the size kept"), ("break-even", "past its break-even"),
    ("middle of a turn", "it was in the middle of a turn"), ("status 'busy'", "it was busy"),
    ("status 'waiting'", "it was waiting for you"),
    ("background command", "a background command was running"), ("too late", "the message could not go out in time"),
    ("cannot tell", "its last use could not be told"), ("no api-request", "unknown transcript format"),
    ("relay failed", "the relay failed"), ("paused during", "it was paused"),
    ("choices file", "your choices could not be read"), ("switched ", "you switched it just then"),
    ("status now", "it was busy"), ("used again", "it was in use"), ("error ", "an error while checking it"))


def title_of(run, reg, chat):
    sid = reg["sessionId"]
    if chat.title:
        return chat.title
    if run.state["titles"].get(sid):
        return run.state["titles"][sid]
    if reg.get("nameSource") == "user" and reg.get("name"):
        return str(reg["name"])
    return Path(str(reg.get("cwd") or "")).name or short(sid)


def whole_title(path):
    """The chat's name from the whole transcript (its short read may hold none): only the lines that can carry it."""
    custom = ai = None
    with path.open("rb") as f:
        for raw in f:
            if b'"custom-title"' in raw or b'"ai-title"' in raw:
                for e in parse_lines([raw]):
                    if e.get("type") == "custom-title" and str(e.get("customTitle") or "").strip():
                        custom = e["customTitle"].strip()
                    elif e.get("type") == "ai-title" and str(e.get("aiTitle") or "").strip():
                        ai = e["aiTitle"].strip()
    return custom or ai


def row(run, reg, chat, now=None):
    """One chat in the list: what it is, its size, whether it is kept and, if not, why. 'checked' is its switch: kept
    unless something stops it now; 'kept' is whether its cache is being kept warm."""
    now = now or time.time()
    sid = reg["sessionId"]
    rec = run.state["chats"].get(sid, {})
    mode, chosen_at = run.mode(sid)
    lo, hi = run.args.window
    family = model_family(chat.model)
    checked = mode == "on" or (mode == "auto" and chat.context >= run.args.min_context)
    expires = chat.last_call + 3600 if chat.last_call is not None else None
    alive = expires is not None and expires > now
    away_since = chat.away_since if chat.away_since is not None else rec.get("away_since")
    # The break-even is checked when the next message is due, not now: in its last hour a row must not promise one.
    next_send = max(now, chat.last_call + 57.75 * 60) if chat.last_call is not None else now
    away_h = (next_send - away_since) / 3600 if away_since else 0.0
    cap = run.cap_hours(chat.context, chat.model)
    status, kept, working, busy = "", False, False, False
    # Whether a row that is not kept adds "cache warm until": an hour from the last call. Not for a chat whose cache
    # lasts 5 minutes, whatever else its row says.
    cache_note = chat.cache_ttl != "5m"
    limit_until = run.limit_for(chat.model)
    if run.choices_problem:
        status = "your choices cannot be read: no message is sent"  # every chat looks "auto", also the ones switched off
    elif mode == "off":
        pass
    elif run.config_problem:
        status = f"{Path(run.args.config_file).name} cannot be used as it is: no message is sent"
    elif not run.switch:
        status = "paused (Pause all)"
    elif rec.get("awaiting"):
        status, kept = f"message sent at {clock(rec['awaiting'], now)}, waiting for its answer", True
    elif mode == "auto" and chat.context < run.args.min_context:
        status = f"not kept: under {run.args.min_context // 1000}k"
    elif chat.cache_ttl == "5m":
        status = ("not kept: its prompt cache lasts 5 minutes (an API key, or a subscription on extra usage), which a "
                  "message every hour cannot keep warm")
    elif rec.get("blocked_at") and max(chat.last_human or 0, chosen_at) <= rec["blocked_at"]:
        status = (f"left alone: {rec.get('blocked_why') or 'the last message went wrong'} "
                  f"({clock(rec['blocked_at'], now)}); kept again once you write in it, or switch it off and on")
    elif chat.limit_reset is not None:
        # Its last answer is a usage-limit stop: no message goes to it, even after the reset (the terminal goes on by
        # itself; a chat of the VS Code extension waits for the user).
        status = (f"stopped by the usage limit until {clock(chat.limit_reset, now)}" if chat.limit_reset > now
                  else f"stopped by a usage limit that reset at {clock(chat.limit_reset, now)}: "
                       "kept again once you use it")
    elif limit_until > now:
        which = (f"{family.capitalize()} limit" if family and run.limits.get(family, 0) >= limit_until
                 else "usage limit")
        status = f"paused: {which} until {clock(limit_until, now)}"
    elif not free(reg.get("status"), chat):
        busy = True  # in a turn, or waiting for the user: `chat on` run by the chat itself lands here
        if reg.get("status") == "busy":
            working = chat.last_call is not None and now - chat.last_call < 120
            status = "working now" if working else "in the middle of a turn: it cannot get a message"
        elif reg.get("status") == "waiting":
            status = "waiting for you (a permission or a question): it cannot get a message"
        else:
            status = f"busy ({reg.get('status')}): no message is sent"
    elif chat.last_call is None:
        status = ("no request records in its transcript (has Claude Code's format changed?): no message is sent"
                  if chat.context else "no model calls yet")
    elif not alive:
        window = chat.last_call + 57.75 * 60
        # A note from before its last call is about an earlier absence, not why this cache expired.
        note = run.state["notes"].get(sid, "") if run.state["note_at"].get(sid, 0) >= chat.last_call else ""
        why = next((text for mark, text in SKIP_WHY if mark in note), None)
        if any(a <= window <= b for a, b in run.state["gaps"]):
            why = "the PC was asleep or off"
        status = (f"cache expired at {clock(expires, now)}" + (f" ({why})" if why else "")
                  + "; kept again once you use it")
        cache_note = False
    elif run.state["errors"].get(sid):
        status = f"error while checking it, no message is sent: {run.state['errors'][sid]}"
    elif away_since is None:
        status = "its last use cannot be told: no message until you use it"
    elif mode == "auto" and away_h >= cap + lo / 60:
        status = f"past its break-even ({cap:.0f} h): its cache is left to expire"
    elif rec.get("fails_call") == chat.last_call and rec.get("fails", 0) >= MAX_FAILS:
        status = f"the relay failed {rec['fails']} times; tried again once it is used"
    # A background command is read from the whole transcript, also for the list's short reads.
    elif (background := chat.background()) and not chat.turn_ended:
        status = "a background command is running and its turn has not ended: no message is sent"
    elif now - chat.last_call >= hi * 60:
        # Past its window with nothing sent (a relay that failed at the end of it, a run that took too long).
        status = f"the message did not go out in time: its cache expires at {clock(expires, now)}"
        cache_note = False
    else:
        kept = True
        waiting_for = ("waiting for its agents · " if reg.get("status") == "busy"
                       else "background command · " if background else "")
        status = waiting_for + f"kept · next message around {clock(chat.last_call + 57.75 * 60, now)}"
        if mode == "on" and away_h >= cap:
            status += f" · past its break-even ({cap:.0f} h)"
        cache_note = False
    if cache_note and not kept and alive:
        status += ("" if not status else " · ") + f"cache warm until {clock(expires, now)}"
    parts = [WHERE.get(reg.get("entrypoint"), "?"), (family or "other model").capitalize(),
             f"{chat.context / 1000:.0f}k",
             "choice unread" if run.choices_problem
             else {"auto": "auto", "on": "switched on", "off": "switched off"}[mode]]
    # tone, for the row's colour: ok (kept, or in use right now), warn (switched on but not kept now), off
    tone = "off" if not checked else "ok" if kept or working else "warn"
    return {"sid": sid, "short": short(sid), "title": title_of(run, reg, chat), "where": parts[0],
            "detail": " · ".join(parts + ([status] if status else [])), "base": " · ".join(parts),
            "mode": mode, "checked": checked, "kept": kept, "tone": tone, "last_call": chat.last_call or 0, "busy": busy}


def rows(run, chats, now=None):
    """The list, switched-on chats first, the most recently used first within each group."""
    out = []
    for reg, chat in chats:
        if reg.get("entrypoint") not in ENTRYPOINTS or not socket_path(reg):
            continue
        try:
            out.append(row(run, reg, chat, now))
        except Exception as e:  # one bad chat must not empty the list
            sid = reg.get("sessionId")
            out.append({"sid": sid, "short": short(sid), "title": short(sid), "where": WHERE.get(reg.get("entrypoint"), "?"),
                        "detail": f"error: {type(e).__name__}: {e}", "base": "", "mode": run.mode(sid)[0],
                        "checked": False, "kept": False, "tone": "warn", "last_call": 0, "busy": False})
    return sorted(out, key=lambda r: (not r["checked"], -r["last_call"]))


def usage_limits(chats, now=None):
    """{"all" or a family: epoch of the reset} for the usage-limit stops live chats show."""
    now = now or time.time()
    limits = {}
    for _, chat in chats:
        if chat.limit_reset is not None and chat.limit_reset > now:
            scope = chat.limit_scope or "all"
            limits[scope] = max(limits.get(scope, 0.0), chat.limit_reset)
    return limits


def forget_closed(run, live_sids, awake_s=RUN_EVERY_S):
    """Drop the choice of a chat missing from the open chats for FORGET_AWAKE_S of the PC awake: it was closed (an
    "off" only after FORGET_OFF_AWAKE_S: should the chat come back, it must not get messages again by itself).
    `awake_s`: the time awake since the previous run; runs stop while the PC sleeps, so a night asleep does not count.
    A chat that looks open but could not be read in this run (run.unread) is not missing."""
    absent = run.state["absent"]
    gone = []
    for sid in list(absent):
        if sid in live_sids or sid not in run.choices:
            absent.pop(sid)
    for sid in run.choices:
        if sid not in live_sids and sid not in run.unread:
            absent[sid] = absent.get(sid, 0) + awake_s
            if absent[sid] >= (FORGET_AWAKE_S if run.choices[sid]["keep"] else FORGET_OFF_AWAKE_S):
                gone.append(sid)
    if gone and not run.dry:
        update_choices(run.args.choices_file, lambda c: [c.pop(s, None) for s in gone])
        for s in gone:
            absent.pop(s, None)
            run.log(f"chat={short(s)}: closed; its choice ({run.mode(s)[0]}) forgotten")
            run.choices.pop(s, None)


def append_log(path, msg):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def listing_run(args):
    """What `list` and `chat` work on: the state as the last scheduled run left it and fresh short reads. It sends
    nothing and leaves the state file alone (`chat` then writes the one choice and a line in the log)."""
    args.dry_run = True
    run = Run(args)
    run.listing = True
    run.load_state()
    try:
        run.choices = read_choices(args.choices_file, strict=True)
    except ChoicesUnreadable as e:
        run.choices_problem = str(e) or "unreadable"
    run.switch = switch_on(args.switch_file)
    chats = live_chats(run, True, full_reads=False)
    run.limits = usage_limits(chats)
    return run, chats


def list_warning(run, now=None):
    """What is stopping every message, or hiding chats from the list; "" when nothing is."""
    now = now or time.time()
    if run.choices_problem:
        return f"your choices cannot be read ({Path(run.args.choices_file).name}): no message is sent"
    if run.config_problem:
        return f"{Path(run.args.config_file).name}: {run.config_problem}: no message is sent until that is put right"
    last = run.state["last_run"]
    if not last:
        return "the scheduled task has not run yet: no message is sent"
    if now - last > STALE_RUN_S:
        return f"the scheduled task has not run since {clock(last, now)}: no message is sent"
    if run.unverified:
        return (f"{run.unverified} open session(s) cannot be matched to their process and are not listed (a session "
                "format of Claude Code that this version does not know, or a file left by another machine): run "
                "`keep_warm.py doctor`")
    return ""


def command_list(args):
    run, chats = listing_run(args)
    listed = rows(run, chats)
    warning = list_warning(run)
    if args.json:  # ASCII only: the tray reads it through a pipe
        s = run.state["summary"] if run.state["summary"].get("day") == datetime.now().strftime("%Y-%m-%d") else {}
        print(json.dumps({"paused": not run.switch, "sent_today": s.get("sent", 0), "usd_today": s.get("usd", 0.0),
                          "warning": warning, "rows": listed}, ensure_ascii=True))
    else:
        print("Paused (Pause all)" if not run.switch else "Open chats")
        if warning:
            print(printable("Warning: " + warning))
        if not listed:
            print("No chat of VS Code or the terminal is open.")
        for r in listed:
            print(printable(f"{'(on) ' if r['checked'] else '(off)'} {r['title']}  [{r['short']}]\n      {r['detail']}"))
    return 0


def command_chat(args):
    """`chat on|off|auto [ID]`: the user's choice for one open chat. Without ID, the chat that runs it
    (CLAUDE_CODE_SESSION_ID): a chat asked to keep its cache warm switches itself on."""
    action = args.rest[0] if args.rest else None
    ident = args.rest[1] if len(args.rest) > 1 else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if action not in ("on", "off", "auto") or not ident:
        print("usage: keep_warm.py chat on|off|auto [session id]  (without id: the chat running it)")
        return 2
    # An allow rule in Claude Code's settings may let a chat run `chat on` and `chat off` without review: no other
    # files can be named (main refuses them outside the tests: they would be overwritten), and from inside a chat
    # "on" (which spends) only in a turn the user opened. The tray is not a chat: it drops the session id from the
    # environment it passes on.
    caller = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    run, chats = listing_run(args)
    if caller and action != "off":  # "auto" too: it can undo an "off" of the user's, and the chat is kept again
        own = next((chat for reg, chat in chats if reg.get("sessionId") == caller), None)
        if own is None:
            # Not among the open chats: its session file or its transcript is not there. A chat started from inside
            # another chat inherits that chat's CLAUDE_CODE_* variables and may write neither.
            print(f"chat {action}: this chat is not among the open chats (no session file or no transcript for "
                  f"{short(caller)}); nothing changed")
            return 3
        if last_asker(own.path, own.entries) != "human":
            print(f"chat {action}: only when the user asks for it in this chat (the last message it got was not theirs)")
            return 3
    found = [(reg, chat) for reg, chat in chats if str(reg.get("sessionId", "")).startswith(ident)]
    if len(found) != 1:
        # The first characters only, as everywhere else: the tray keeps this line in the log.
        print(f"no open chat has the id {short(ident)}" if not found
              else f"{len(found)} open chats start with {short(ident)}")
        return 1
    reg, chat = found[0]
    sid = reg["sessionId"]
    if reg.get("entrypoint") not in ENTRYPOINTS or not socket_path(reg):
        print(f"chat {short(sid)} is not a chat of VS Code or the terminal: it cannot get messages")
        return 1
    itself = len(args.rest) < 2
    entry = {"keep": action == "on", "at": time.time()}
    run.choices = update_choices(args.choices_file, lambda c: c.pop(sid, None) if action == "auto"
                                 else c.update({sid: entry}))
    if run.choices_problem:
        append_log(args.log_file, f"the choices file was damaged ({run.choices_problem}): kept as "
                                  f"{Path(args.choices_file).with_suffix('.damaged').name} and started again; "
                                  "every other chat is back to auto")
        run.choices_problem = ""
    append_log(args.log_file, f"chat={short(sid)}: switched {action} {'from the chat itself' if itself else 'from the list'}")
    r = row(run, reg, chat)
    text = r["detail"]
    if itself and action == "on" and r["busy"]:
        # The chat is running this in its own turn, so its row says it is busy: say what happens afterwards, and
        # promise it only when nothing else will stop it (a pause, a limit and a block have their own rows). Its
        # background commands or agents no longer stop it once the turn ends.
        text = r["base"] + " · it will be kept: the first message comes about 58 min after this turn ends"
    warning = list_warning(run) if action != "off" else ""  # the task stopped: nothing will be sent, whatever the row says
    print(printable(f"{r['title']} · {text}" + (f" · warning: {warning}" if warning else "")))
    return 0


# --- doctor

TASK_NAME = "Claude Code keep warm"


def doctor_checks(args):
    """What `doctor` reports, as (level, text) pairs; level "ok", "problem" or "info". It reads the same files a run
    reads and Claude Code's user settings, runs `claude --version`, and changes nothing."""
    out = []
    add = lambda level, text: out.append((level, text))
    if msvcrt is None:
        add("problem", "this version runs on Windows only")
    recent = sys.version_info >= (3, 9)
    add("ok" if recent else "problem", f"Python {sys.version.split()[0]}" + ("" if recent else ": 3.9 or later is needed"))
    if not RELAY_HOOK.is_file():
        add("problem", f"{RELAY_HOOK.name} is missing next to {Path(__file__).name}: the relay cannot run without it")
    moved = os.environ.get("CLAUDE_KEEP_WARM_HOME")
    if moved and not FULL_PATH_RE.match(moved):
        add("problem", f"CLAUDE_KEEP_WARM_HOME ({moved}) is not a full path and is not used: the state is in {HOME}")
    # Claude Code itself
    claude = find_claude()
    version = claude_version(claude) if claude else None
    if not claude:
        add("problem", 'the Claude Code binary (claude.exe) was not found: give the path of the .exe as "claude" in '
                       f"{Path(args.config_file)}")
    elif version is None:
        add("problem", f"`{claude} --version` printed no version")
    elif version < MIN_CLAUDE:
        add("problem", f"Claude Code {'.'.join(map(str, version))} ({claude}): this tool needs "
                       f"{'.'.join(map(str, MIN_CLAUDE))} or later, and sends nothing with an older one (the relay's "
                       "hook could not block the message when the hook itself fails)")
    else:
        add("ok", f"Claude Code {'.'.join(map(str, version))} ({claude})")
    # The session registry
    sessions = Path(args.sessions_dir)
    counts = {"live": 0, "dead": 0, "unverified": 0, "unreadable": 0}
    live = []
    if not sessions.is_dir():
        add("problem", f"no session folder at {sessions}: has Claude Code run on this account? (CLAUDE_CONFIG_DIR "
                       "moves it)")
    for reg_file in sorted(sessions.glob("*.json")) if sessions.is_dir() else []:
        reg = read_registry(reg_file)
        if not reg:
            counts["unreadable"] += 1
            continue
        try:
            state = session_liveness(reg, reg_file.stat().st_mtime)
        except OSError:
            continue  # gone meanwhile: its chat closed
        if state == "live" and session_id(reg) is None:
            state = "unverified"  # of a running session, yet without its id
        counts[state] += 1
        if state == "live":
            live.append(reg)
    chats = [r for r in live if r.get("entrypoint") in ENTRYPOINTS and socket_path(r)]
    if sessions.is_dir():
        add("ok", f"{sum(counts.values())} session file(s): {counts['live']} open now, of them {len(chats)} chat(s) of "
                  f"VS Code or the terminal; {counts['dead']} left by closed sessions")
    if counts["unverified"] or counts["unreadable"]:
        add("problem", f"{counts['unverified'] + counts['unreadable']} session file(s) cannot be read or matched to "
                       "their process: Claude Code's session format may have changed, and those chats get no message")
    mute = [r for r in live if r.get("entrypoint") in ENTRYPOINTS and not socket_path(r)]
    if mute:
        add("problem", f"{len(mute)} open chat(s) have no messaging address in their session file: messages between "
                       "sessions are off there, or the format changed")
    if sessions.is_dir() and not chats:
        add("info", "no chat is open right now: open one, use it and run doctor again to check its transcript")
    # Their transcripts
    found = with_calls = no_calls = 0
    ttl = {"1h": 0, "5m": 0}
    for reg in chats:
        try:
            transcript = find_transcript(args.projects_dir, reg["sessionId"])
            if transcript is None:
                continue  # a chat that has not been used yet
            found += 1
            chat = Chat(transcript, read_tail(transcript, LIGHT_TAIL), full=False)
        except Exception as e:
            add("problem", f"chat {short(reg['sessionId'])}: its transcript cannot be read ({type(e).__name__}: {e})")
            continue
        with_calls += chat.last_call is not None
        no_calls += chat.last_call is None and bool(chat.context)
        if chat.cache_ttl:
            ttl[chat.cache_ttl] += 1
    if chats:
        add("ok" if found else "info", f"transcripts: {found} of {len(chats)} found, {with_calls} with request records")
    if no_calls:
        add("problem", f"{no_calls} transcript(s) hold answers but no `api-request` records: the transcript format has "
                       "changed, and nothing is sent to those chats")
    if ttl["5m"]:
        add("problem", f"{ttl['5m']} chat(s) write a 5-minute prompt cache (an API key, or a subscription on extra "
                       'usage): they cannot be kept warm. See "Requirements" in the README')
    elif ttl["1h"]:
        add("ok", f"prompt cache: 1 hour in {ttl['1h']} chat(s)")
    # Claude Code's user settings
    settings_file = Path(args.settings_file)
    try:
        settings = json.loads(settings_file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError) as e:
        settings = None
        add("info", f'could not read {settings_file} ({type(e).__name__}): check "idleCompaction" there yourself')
    if isinstance(settings, dict):
        if settings.get("idleCompaction") is False:
            add("ok", '"idleCompaction": false in Claude Code\'s settings')
        else:
            add("problem", f'add "idleCompaction": false to {settings_file}: otherwise Claude Code compacts a long chat '
                           "left alone by itself before the keep-alive message is due (it was seen some 55 minutes "
                           "after the last call), and only the summary is kept warm")
        if settings.get("crossSessionInbound") in ("hold", "refuse"):
            add("problem", f'"crossSessionInbound": "{settings["crossSessionInbound"]}" in {settings_file}: messages '
                           "from other sessions are held or refused, the keep-alive among them")
        if settings.get("promptCacheTtl") == "5m":
            add("problem", f'"promptCacheTtl": "5m" in {settings_file}: with a 5-minute cache there is nothing to keep '
                           "warm for an hour")
    # This tool's own files
    args.dry_run = True
    run = Run(args)
    run.load_state()
    last = run.state["last_run"]
    if not last:
        add("problem", f'the scheduled task "{TASK_NAME}" has not run yet: run install.ps1, or wait a minute if you '
                       "just did")
    elif time.time() - last > STALE_RUN_S:
        add("problem", f'the scheduled task "{TASK_NAME}" has not run since {clock(last)}: look at it in Task Scheduler')
    else:
        add("ok", f"the scheduled task ran {time.time() - last:.0f} s ago")
    if switch_on(args.switch_file):
        add("ok", "switched on")
    else:
        add("info", "paused: nothing is sent until you resume (`keep_warm.py on`, or Resume in the tray's list)")
    try:
        chosen = read_choices(args.choices_file, strict=True)
        add("ok", f"{len(chosen)} chat(s) switched by hand, the rest on auto (kept from {args.min_context // 1000}k)")
    except ChoicesUnreadable as e:
        add("problem", f"the choices file {args.choices_file} cannot be read ({e}): nothing is sent until it can")
    config_file = Path(args.config_file)
    if config_file.exists():
        known, wrong = read_config(config_file)
        if wrong:
            add("problem", f"{config_file.name}: " + "; ".join(wrong) + ". Nothing is sent until that is put right")
        if known:
            add("ok", f"{config_file.name}: " + ", ".join(f"{k}={v}" for k, v in known.items()))
    return out


def command_doctor(args):
    marks = {"ok": "[ok]", "problem": "[!!]", "info": "[..]"}
    checks = doctor_checks(args)
    for level, text in checks:
        print(printable(f"{marks[level]} {text}"))
    problems = sum(1 for level, _ in checks if level == "problem")
    print("No problems found." if not problems else f"{problems} problem(s) found: see the lines marked [!!].")
    return 1 if problems else 0


# --- main

def last_log_line(path):
    """The log's last line, or "": an error that repeats every minute is logged once."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            lines = f.read().decode("utf-8", "replace").splitlines()
        return lines[-1] if lines else ""
    except OSError:
        return ""


def log_line_time(line):
    """The epoch of a log line's timestamp, or 0."""
    try:
        return datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except (ValueError, OSError, OverflowError):  # Windows refuses .timestamp() for some dates
        return 0.0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", choices=["on", "off", "status", "chat", "list", "doctor"],
                   help="on/off/status: resume, pause all or show which; chat: one chat's choice; list: the open "
                        "chats; doctor: check the setup")
    p.add_argument("rest", nargs="*", help="for chat: on|off|auto, then the session id (default: the calling chat)")
    p.add_argument("--version", action="version", version=VERSION)
    p.add_argument("--json", action="store_true", help="list: as JSON (ASCII only), for the tray icon")
    p.add_argument("--dry-run", action="store_true", help="print decisions, send nothing, write nothing")
    p.add_argument("--only", default="", help="only the sessions whose ids start with these, comma-separated")
    p.add_argument("--window", default=f"{SEND_WINDOW_MIN[0]},{SEND_WINDOW_MIN[1]}",
                   help="minutes since the last call in which to send, 'from,until' (tests)")
    p.add_argument("--min-context", type=int, default=None,
                   help=f"smallest context kept warm when auto (default: config.json, else {MIN_CONTEXT})")
    p.add_argument("--min-gap-min", type=float, default=MIN_GAP_S / 60,
                   help="fewest minutes between two messages to one chat (tests)")
    p.add_argument("--sessions-dir", default=str(CLAUDE_HOME / "sessions"))
    p.add_argument("--projects-dir", default=str(CLAUDE_HOME / "projects"))
    p.add_argument("--settings-file", default=str(CLAUDE_HOME / "settings.json"),
                   help="Claude Code's user settings, which doctor reads")
    p.add_argument("--state-file", default=str(STATE_FILE))
    p.add_argument("--log-file", default=str(LOG_FILE))
    p.add_argument("--choices-file", default=str(CHOICES_FILE))
    p.add_argument("--switch-file", default=str(SWITCH_FILE), help='the "Pause all" switch')
    p.add_argument("--config-file", default=str(CONFIG_FILE))
    args = p.parse_args()
    # Whoever reads this through a pipe (a chat running `chat on`, the tray) reads UTF-8, but Python on Windows writes
    # the ANSI code page there, which breaks every character outside it.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass
    if msvcrt is None:
        print("keep_warm.py runs on Windows only for now (see the README).")
        return 1
    # The options that name other files or change the timing are for the tests. Outside them they would let whoever
    # can run this script with arguments of their choice (a chat, under a broad permission rule) overwrite a file,
    # run the program another config.json names, or message every chat at once.
    foreign = ["--" + name.replace("_", "-") for name in TEST_OPTIONS if getattr(args, name) != p.get_default(name)]
    if foreign and os.environ.get(TEST_ENV) != "1":
        print(f"{', '.join(foreign)}: only in the tests ({TEST_ENV}=1)")
        return 2
    if args.command in ("on", "off"):
        set_switch(args.command == "on", args.switch_file)
    if args.command in ("on", "off", "status"):
        print("on" if switch_on(args.switch_file) else "off")
        return 0
    config, args.config_problems = read_config(args.config_file)
    CONFIG.clear()
    CONFIG.update(config)
    if args.min_context is None:
        args.min_context = CONFIG.get("min_context", MIN_CONTEXT)
    args.window = tuple(float(x) for x in args.window.split(","))
    if args.command == "chat":
        return command_chat(args)
    if args.command == "list":
        return command_list(args)
    if args.command == "doctor":
        return command_doctor(args)
    run = Run(args)

    handle = None
    if not run.dry:
        lock_path = run.state_file.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        try:
            lock(handle)
        except OSError:  # another run is at it (a slow relay): one at a time
            handle.close()
            return 0
    try:
        run.load_state()
        if run.config_problem:  # logged once, while it lasts
            run.note("config", f"{Path(args.config_file).name}: {run.config_problem}: nothing is sent until that is "
                               "put right")
        else:
            run.state["notes"].pop("config", None)
        try:
            run.choices = read_choices(args.choices_file, strict=True)
            run.state["notes"].pop("choices", None)
        except ChoicesUnreadable as e:
            # Damaged, or locked for over a second: a chat that was switched off would look "auto". Send nothing.
            run.choices_problem = str(e) or "unreadable"
            run.note("choices", f"the choices file cannot be read ({run.choices_problem}): nothing is sent until it can")
        run.switch = switch_on(args.switch_file)
        # What stops every message, in the words of the list. A dry run goes on all the same, to show what a run
        # would send with nothing in its way, and says so first.
        stopped = [why for why in (not run.switch and "it is paused (Pause all)",
                                   run.choices_problem and "the choices file cannot be read",
                                   run.config_problem and f"{Path(args.config_file).name}: {run.config_problem}") if why]
        on = not stopped or run.dry
        if run.dry and stopped:
            run.log("a real run would send nothing now (" + "; ".join(stopped) + "); what follows is what it would do "
                    "with that out of the way")
        now = time.time()
        # Runs further apart than a few minutes: the PC slept or was off. The list says so when a cache expired in
        # such a gap.
        last = run.state["last_run"]
        slept = bool(last) and now - last > SLEEP_GAP_S
        awake_s = RUN_EVERY_S if slept or not last else max(0.0, now - last)
        if not run.dry:
            if slept:
                run.state["gaps"].append([last, now])
            run.state["last_run"] = now
        chats = live_chats(run, on)
        run.limits = usage_limits(chats)
        log_replies(run, chats)
        errors = {}
        if on:
            # The chats closest to the end of their window first: relays run one after another.
            chats.sort(key=lambda rc: rc[1].last_call if rc[1].last_call is not None else float("inf"))
            for reg, chat in chats:
                try:
                    check_chat(run, reg, chat)
                except Exception as e:
                    sid = reg.get("sessionId", "?")
                    errors[sid] = " ".join(f"{type(e).__name__}: {e}".split())[:160]  # the list shows it
                    run.note(sid, f"chat={short(sid)}: error {type(e).__name__}: {e}")
        run.state["errors"] = errors
        live = {reg["sessionId"] for reg, _ in chats}
        # Notes of chats that closed go; the run's own ("choices", "config", "forget") stay, and those of a session
        # file while that file is there, so that a problem that repeats every minute is logged once.
        run.state["notes"] = {k: v for k, v in run.state["notes"].items()
                              if k in live or k in ("choices", "config", "forget") or (run.sessions_dir / k).is_file()}
        # What the answers and the sends left is on disk before the housekeeping below, which must not lose it.
        run.save_state()
        if not run.choices_problem:
            try:
                forget_closed(run, live, awake_s)
                run.state["notes"].pop("forget", None)
            except Exception as e:
                run.note("forget", f"error forgetting the choices of closed chats: {type(e).__name__}: {e}")
        titles = run.state["titles"]
        for reg, chat in chats:
            sid = reg["sessionId"]
            if chat.title:
                titles[sid] = chat.title
            elif sid not in titles:
                try:
                    titles[sid] = whole_title(chat.path) or ""
                except Exception:
                    pass  # the next run tries again; a title must not cost the run its end
        run.state["titles"] = {k: v for k, v in titles.items() if k in live}
        listed = rows(run, chats)
        if run.dry:
            for r in listed:
                run.log(f"list: {r['title']} [{r['short']}] {'(on)' if r['checked'] else '(off)'} {r['detail']}")
        run.count_today()
        today = run.state["summary"]  # only what the tray reads; "stopped": a problem (not the pause) stops every message
        run.state["summary"] = {"day": today.get("day"), "sent": today.get("sent", 0), "usd": today.get("usd", 0.0),
                                "chosen": sum(1 for r in listed if r["checked"]), "open": len(listed),
                                "stopped": bool(run.choices_problem or run.config_problem)}
        if not run.dry:
            # Also at the end: after a run of several minutes (relays that time out) the next one must not take the
            # time between two starts for the PC asleep.
            run.state["last_run"] = time.time()
        run.save_state()
    except Exception as e:  # under pythonw a traceback is lost: leave it in the log, once an hour while it repeats
        msg = " ".join(f"run error {type(e).__name__}: {e}".split())[:300]  # one line, unlike a chat's note
        last = last_log_line(run.log_file)
        if run.dry or not last.endswith(msg) or time.time() - log_line_time(last) > 3600:
            run.log(msg)
    finally:
        if handle is not None:
            unlock(handle)
            handle.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
