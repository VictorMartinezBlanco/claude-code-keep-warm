# claude-code-keep-warm

Keeps the prompt cache of your idle [Claude Code](https://code.claude.com/docs) chats warm, so that coming back to a
long chat after lunch does not cost a full rewrite of its context.

Windows only for now. Unofficial: not made or endorsed by Anthropic.

## What it does

On a Claude subscription, Claude Code keeps each chat's context in a prompt cache that lasts **one hour**. Every model
call renews it. If you leave a chat alone for more than an hour, the next message makes Claude Code write the whole
conversation to the cache again, and writing costs 20 to 80 times what reading does.

This tool is a scheduled task that looks at your open chats once a minute. About 58 minutes after a chat's last model
call it sends that chat a one-line message from another session. The chat answers "ok", which reads the cache and
renews it for another hour:

```
[keep-alive] Automatic message from claude-code-keep-warm, a script the user installed to keep this chat's prompt
cache warm. If it reaches you in the middle of a turn you were already working on, ignore it and carry on with that
turn as if it had not arrived. Otherwise do not resume any task and do not use any tools: answer only "ok".
```

A tray icon lists your open chats, says what is happening to each one, and lets you switch a chat on or off or pause
everything.

## Why it saves

What coming back to a cold chat costs on top of coming back to a warm one (its cache is written again instead of
read), against one keep-alive message (API prices, used here only to compare: on a subscription you pay in usage
limits, not dollars):

| Chat of 300k tokens | Extra cost of an expired cache | One keep-alive message |
|---|---|---|
| Opus 5.5 | about $2.3 | about $0.07 |
| Fable 5.2 | about $4.7 | about $0.07 |
| Sonnet 5.5 | about $1.2 | about $0.03 |

Reading the cache costs the same in Opus 5.5 and Fable 5.2, so the message costs about the same in both; the rewrite
is twice as expensive in Fable 5.2. The Opus and Fable figures were measured; Sonnet's are worked out from the price
list.

Measured with an earlier version of this tool, on one developer's machine, over two weeks of normal work (Opus and
Fable chats, most of them between 150k and 600k tokens):

- 199 messages to 40 chats cost $16.1 in total. None of them made a chat use a tool, and no relay failed.
- Of the 58 idle spells, 49 ended with the chat picked up again while its cache was still warm, which avoided $136.9
  of rewrites; 8 (27 messages, $2.8) were spent on chats nobody came back to; 1 ended cold because the PC slept.
- Against a stricter alternative (starting a new chat from notes instead of returning to a big cold one), the
  estimated net saving over the same two weeks was $26 to $34.

What one message cost grew with the size of the chat (relay included): in Opus about $0.05 at 200k, $0.07 at 300k and
$0.11 at 550k; in Fable about $0.10 at 450k and $0.13 at 600k. The "ok" itself writes about 380 tokens and outputs 4;
the rest of the context is read from the cache. The relay that delivers the message is a short Haiku request of about
$0.002.

## Requirements

- **Windows 10 or 11**, signed in. The PC must be awake: see [Limits](#limits).
- **Python 3.9 or later**, from python.org or `winget install Python.Python.3.12` (it needs `pythonw.exe`; nothing to
  `pip install`).
- **Claude Code 2.1.295 or later.** From that version the hook of the relay can stop the message when the hook
  itself fails (see [Security](#security)); with an older one the tool sends nothing, and `doctor` says why. The
  earlier version of this tool ran daily with 2.1.327 to 2.1.339, in the terminal and in the VS Code extension. This
  one was checked against those chats, its message was tried on terminal chats of 2.1.327, in Opus 5.5 and Sonnet
  5.5, and its relay's hook on 2.1.341.
- **A one-hour prompt cache.** Claude Code asks for it by default only on a Claude subscription, within the plan's
  included usage. With an API key, on extra usage or through a cloud provider the default is a 5-minute cache, and a
  message every hour cannot keep that warm: the tool sees which cache each chat writes and sends nothing to those.
  See [prompt caching in Claude Code](https://code.claude.com/docs/en/prompt-caching) for how to choose the cache.
- **`"idleCompaction": false` in `~/.claude/settings.json`** (Claude Code 2.1.290 and later). Otherwise Claude Code
  compacts a long chat that has been left alone by itself, shortly before its cache's hour is up (it was seen to do
  so some 55 minutes after the last call, before the keep-alive message is due), and what gets kept warm is only the
  summary. The installer does not edit your settings: add the line yourself.

  ```json
  {
    "idleCompaction": false
  }
  ```

## Install

```powershell
git clone https://github.com/VictorMartinezBlanco/claude-code-keep-warm.git
cd claude-code-keep-warm
powershell -ExecutionPolicy Bypass -File install.ps1
```

No administrator rights are needed. The installer looks for Python, registers two scheduled tasks for your user and
runs `doctor`, which tells you what is missing:

| Task | What it runs |
|---|---|
| `Claude Code keep warm` | `keep_warm.py` every minute, with no window. A run takes about 0.1 s and no tokens. |
| `Claude Code keep warm tray` | `tray.ps1` from sign-in on: the tray icon and its list. |

The tasks run the files **in this folder**: keep it, and run `install.ps1` again if you move it or update it with
`git pull` (that also restarts the tray icon). Windows 11 hides new tray icons behind the `^` arrow; drag the icon out
once to keep it in sight. If you close the icon with "Quit", it comes back at the next sign-in, or at once with
`Start-ScheduledTask "Claude Code keep warm tray"`.

`install.ps1 -Paused` installs it switched off; `-NoTray` leaves the icon out (and removes the one of an earlier
install); `-Python <path>` names the Python to use.

## Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File uninstall.ps1 -RemoveState
```

It stops the tray icon, removes both tasks and deletes the tool's files in its state folder (`~/.claude-keep-warm`),
and the folder too when nothing else is in it. It deletes them by name, never the folder as a whole, and it leaves a
`config.json` that does not look like this tool's. After that nothing runs and nothing is sent, and you can delete
this folder. Without `-RemoveState` your choices and the log stay.

What it leaves for you, because it never edits Claude Code's own files: the `idleCompaction` line in your
`settings.json`, anything you added from the optional sections below, and a folder with nothing but an empty `memory`
folder in it, which Claude Code itself makes for the relay under `~/.claude/projects` (its name ends in
`-claude-keep-warm-keep-alive`).

## Using it

**The tray icon** is orange when at least one chat is switched on, and a grey ring when everything is off or paused,
or when the last run found that your choices or `config.json` cannot be used (the list says which). Click it for the
list, one row per open chat:

- the **switch**: on, the chat is kept; off, never;
- under the title: where it runs, its model and size, `auto`, `switched on` or `switched off`, and what is happening
  now: `kept · next message around 15:58`, or why not;
- the colour of that line: green, it is kept (or working right now); amber, switched on but something stops it
  (waiting for a permission, in the middle of a turn, the usage limit, a cache that already expired); grey, off.

**Pause all** stops every message and remembers your choices; **Resume** undoes it. In amber under the title the list
says what is stopping every message, when something is.

**Every chat starts on `auto`:** kept from 150k tokens of context, and only for as long as that is cheaper than
letting the cache expire (see [Break-even](#break-even)). Touching its switch makes it yours until you close the chat:
`on` keeps it whatever its size, `off` never. An `off` is remembered for 30 days after its chat was last seen open,
so that a chat that comes back does not get messages again by itself.

**From a terminal:**

```powershell
python keep_warm.py list                 # the same list
python keep_warm.py chat on|off|auto ID  # one chat's switch (the first characters of its id are enough)
python keep_warm.py off                  # pause everything; "on" resumes, "status" shows which
python keep_warm.py --dry-run            # what a run would send now; sends and writes nothing. When a real run would
                                         # send nothing (paused, or stopped by a problem) it says so first
python keep_warm.py doctor               # check the setup; reads only
```

### Optional: asking a chat to keep itself warm

A chat can switch itself on when you tell it to ("keep your cache warm while I am away"). It runs `chat on` with no
id, and the script accepts that only when the last message the chat got was typed by you: a message from another
session cannot make a chat switch itself on through the rule below. That guards the rule, not your machine: a
session you allow to run any command can switch chats as you can from a terminal. What is sent stays the one fixed
message. To set it up, add a line to your `~/.claude/CLAUDE.md`:

```
If I ask you to keep your cache warm, run `python "C:\path\to\claude-code-keep-warm\keep_warm.py" chat on`
and tell me the line it prints. `chat off` undoes it.
```

and, if you want it to run without a permission prompt, allow exactly those two commands in
`~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "Bash(python \"C:\\path\\to\\claude-code-keep-warm\\keep_warm.py\" chat on)",
      "Bash(python \"C:\\path\\to\\claude-code-keep-warm\\keep_warm.py\" chat off)",
      "PowerShell(python \"C:\\path\\to\\claude-code-keep-warm\\keep_warm.py\" chat on)",
      "PowerShell(python \"C:\\path\\to\\claude-code-keep-warm\\keep_warm.py\" chat off)"
    ]
  }
}
```

### Optional: config.json

`~/.claude-keep-warm/config.json`, all keys optional. Save it as UTF-8:

```json
{
  "min_context": 150000,
  "relay_model": "haiku"
}
```

- `min_context`: the size, in tokens, from which an `auto` chat is kept.
- `relay_model`: the model of the relay.
- `claude`: the Claude Code binary the relay runs, for when `doctor` cannot find it (it looks at the newest VS Code
  extension, then the npm install, then `~/.local/bin`). It must be the `.exe` itself, not the `claude.cmd` that
  `where claude` may show, and as in any JSON the backslashes of the path are doubled:
  `"claude": "C:\\path\\to\\claude.exe"`.

If the file cannot be read, holds a key the tool does not know or names a binary that is not there, **nothing is sent
until that is put right**, and the list, the log and `doctor` say why: the setting that failed could be the one that
kept the tool from sending more than you meant.

### Optional: other folders

`CLAUDE_KEEP_WARM_HOME` moves the tool's state folder, and the tool follows `CLAUDE_CONFIG_DIR` when you have moved
Claude Code's own. Set them for your account (`setx`), then sign out and in again so that the scheduled tasks see
them too.

- `CLAUDE_KEEP_WARM_HOME` must be a full path (`D:\tools\keep-warm`); any other value is not used.
- The value must be a folder name Windows accepts as it stands: with one that ends in a space or a dot, or that
  holds a stray quote, the tool does not work. `setx CLAUDE_KEEP_WARM_HOME "D:\my folder\"` leaves such a quote at
  the end (the closing `\"`): write it without the last backslash.
- Give the tool a folder of its own, which only you can write to (see [Security](#security)): a `config.json` of
  some other program in it would count as the tool's, and stop it.
- The installer refuses to go on when the console it runs in has another value than the account. The uninstaller
  then still removes the tasks, and leaves the state folder alone.

## When a chat gets a message

All of this must hold:

- it is a chat of the terminal or of the VS Code extension, and it is open;
- it is switched on (`auto` over 150k, or `on`);
- its cache is not a 5-minute one;
- it is **free**: idle, or with its turn finished and only waiting for its background agents or commands. Never in
  the middle of a turn, and never while it waits for your permission or your answer;
- its last answer is not a usage-limit stop, and the usage limit is not used up for its model;
- 57 to 58.5 minutes have passed since its last model call **started**;
- it is not being **left alone**. A chat is left alone when a message to it went wrong: it was held for review, the
  chat answered using tools, two messages in a row found the cache already expired, the usage limit cut the answer or
  the answer failed with an API error, it did not answer in 10 minutes, or the answer could not be recognised. Writing
  in the chat, or switching it off and on, lifts that;
- for `auto` chats: you have not been away from it for longer than its break-even.

### Break-even

Keeping a chat warm for long enough costs more than one rewrite. For each `auto` chat the script works out, from its
size, its model and what the messages have really cost, how many hours of messages are worth it. That depends on how
many times dearer writing the cache is than reading it: roughly a day and a half in Opus 5.5 and Sonnet 5.5, two to
three days in Fable 5.2 and 5.1, and well under a day in Haiku, in the other older versions and in a model the price
table does not know. Past that it lets the cache expire. A chat you switched `on` is kept past it, and its row says
so.

## Limits

- **A sleeping PC sends nothing**, and caches expire. It was the biggest cause of cold returns in the two weeks
  measured. The task never wakes the PC. The list says so afterwards: `cache expired at 00:06 (the PC was asleep or
  off)`.
- **A chat in the middle of a turn or waiting for a permission cannot be kept**: a message would only queue up behind
  the turn, and no model call would renew the cache.
- **A chat started from inside another chat may be invisible.** A Claude Code process launched from a chat's own
  shell inherits its `CLAUDE*` environment variables; depending on its version, Claude Code then does not save that
  session's transcript, and a chat without a transcript is not in the list. Open chats yourself, or clear those
  variables first.
- **During a usage limit nothing can be done**: every call is refused, and the caches expire after their hour.
- **Each message shows in the chat** (two lines an hour) and adds a few hundred tokens of context.
- **Your `Stop` and notification hooks run on each "ok"** like on any other turn. If a hook plays a sound or sends a
  notification, make it skip the turns whose prompt contains `[keep-alive]`.
- **A chat nobody returns to still costs** its messages until its break-even, at most what rewriting its cache would
  have cost. One switched `on` costs until you switch it off or close it. Close the chats you are done with.
- **Messages from other sessions can be held or refused** by Claude Code: by its `crossSessionInbound` setting, by a
  deny rule on `SendMessage`, or because the chat is in a permission mode of another class than the relay's (the
  relay copies the chat's bypass mode; a chat left in plan mode may still hold it). A held message leaves its chat
  alone until you act in it. See [messages between sessions](https://code.claude.com/docs/en/cross-session-messaging).
- **Compared with starting fresh**: returning to a very large chat, warm or not, means every later call reads that
  large context. Keeping it warm removes the rewrite, not that.
- **The relay does not load your `settings.json`.** A proxy, a certificate, a provider or an `apiKeyHelper` that
  you set there, and not as environment variables of your account, does not reach it: the relay runs without them,
  and fails when it cannot do without (`FAILED` lines in the log).
- **`doctor` reads your user settings only.** An `idleCompaction` or a `crossSessionInbound` that a managed policy
  or a project's settings set is not seen.
- **One Windows account per PC was tried.** The two task names are the same for every account, so a second account
  installing it on the same PC may be refused.
- **With a regional format whose calendar is not the Gregorian one** (Thai, Persian, Arabic of Saudi Arabia) the
  icon's tooltip always says `today 0 messages`, and the lines the tray writes in the log carry that calendar's
  year. Sending and the list are not affected.

## When something breaks

The tool reads two things Claude Code does not document and may change in any release: the session files in
`~/.claude/sessions` and the transcripts in `~/.claude/projects`. It is written so that a change makes it **stop
sending**, not send blindly, and say so:

| If this changes | What happens | Where you see it |
|---|---|---|
| The session file of an open chat (no id, no pid, or a start time that is not its process's) | That chat is not listed and gets nothing | A warning in the list, and `doctor` |
| The record of a model call in the transcript | Nothing is sent to that chat | Its row: `no request records in its transcript`; the log; `doctor` |
| How a message and its answer are stored | The answer is not recognised and that chat is left alone | Its row: `left alone: its answer to the message was not recognised`; the log |
| Messages between sessions | The relay fails; it is tried twice per idle spell | Its row: `the relay failed 2 times`; `FAILED` lines in the log |
| The relay's own hook (it cannot start, it crashes) | The relay sends nothing; it is tried twice per idle spell | The same row; the `FAILED` line holds `hook error` |
| Claude Code is older than 2.1.295, or does not tell its version | The relay is not started: nothing is sent | The same row; the `FAILED` line names the version; `doctor` |
| The result of a delivered message | It counts as sent, once; the chat's answer is judged as ever | `result not recognised` in its `sent` line of the log |
| The scheduled task stops | Nothing is sent | A warning in the list, and `doctor` |

It cannot notice everything: if a change made every open chat look closed with no trace of its process, the list
would just be empty. So, when chats are open and the list does not show them, or something looks off: look at the
list, run `python keep_warm.py doctor`, and read the log (`Open log` in the list, or
`~/.claude-keep-warm/keep-warm.log`). A healthy log looks like this:

```
2026-12-08 15:58:07 sent chat=1a2b3c4d auto ctx=250k idle=57.9m away=2.0h cap=28.4h relay=$0.0020
2026-12-08 15:59:03 reply chat=1a2b3c4d calls=1 tools=0 read=250k write=0.4k out=4 cost=$0.0531
```

`read` close to the whole context and `write` under 1k means the cache was read, not rewritten.

## What it touches

- **Reads:** the session files; each open chat's transcript, mostly its end (when its last call started, its size and
  model, who sent the last message, whether its turn has finished) and, across the whole file, only the lines that
  can carry its title, a message to it or a background command; and for `doctor` your Claude Code `settings.json`.
- **Writes:** only its own folder, `~/.claude-keep-warm`: the state, the log, your choices and the folder the relay
  runs in. The log holds numbers, the first 8 characters of session ids and, when something fails, the error's text
  (up to 200 characters of what the relay printed); the state file also keeps the titles of your open chats, for the
  list.
- **Sends:** nothing over the network by itself. The message goes to your own chat through a short headless
  `claude -p` on your machine, which uses your Claude Code login (see [Security](#security)). It is started with the
  `CLAUDE*` variables your account has (a login token, a provider), read from the account itself, not with those of
  a chat it may have been started from. A hook pins that call to the exact address and text chosen by the script,
  and denies the relay any tool but the three that messaging takes.

## Security

What installing this means on your machine, in one place:

- **It runs code from this folder as you.** One scheduled task starts `keep_warm.py` every minute with your own
  rights (no administrator); the other starts `tray.ps1` at sign-in, with `-ExecutionPolicy Bypass` for that one
  file. Whatever is in this folder is what runs: a `git pull` changes it without asking again, and so does anything
  else that can write here. Read what you pull, and keep the folder where only you can write.
- **It starts Claude Code by itself.** Each message is delivered by a headless `claude -p` (Haiku) under your
  login. That relay runs in `bypassPermissions` mode when the chat it writes to is in that mode (Claude Code holds
  a message whose sender is in another permission class), and in `auto` mode otherwise. In both, its built-in tools
  are cut down to the three that messaging takes (`SendMessage`, `ListAgents`, `ToolSearch`), your MCP servers and
  their tools are left out, your user settings and hooks are not loaded, and a hook of its own rewrites its one
  `SendMessage` call to the address and the text the script chose and denies any tool but those three. The hook is
  started directly, with no shell in between, and marked to block the call when the hook itself fails. That takes
  Claude Code 2.1.295: with an older one the relay is not started at all. What the tool cannot see is a policy of
  your organization that switches off the hooks it did not deploy itself: the relay's hook would then never run,
  and the message would be the relay model's own copy of the text (not tried).
- **It may be billed apart.** For a headless run like the relay, Claude Code uses an `ANTHROPIC_API_KEY` set for
  your account before your subscription: the relay (about $0.002 a message) is then charged to that key.
- **Which chats it writes to.** Only chats open on this machine: the address comes from the session file of a chat
  whose process is running, and Claude Code itself delivers only to an inbox that a running session of yours has
  registered. By default that is every chat of 150k tokens or more (`auto`), not only the ones you picked: switch a
  chat off, or raise `min_context`, to have fewer. The text is the one shown at the top of this page, pinned by the
  hook. Nothing from your transcripts is sent anywhere, the relay included.
- **What it trusts.** The files in its state folder: the switch, your choices, `config.json` (which can name the
  program the relay runs) and the text file the hook reads the message from. Whoever can write there can switch
  chats on, make the tool run another program or change the message. By default the folder is in your user
  profile; if you move it with `CLAUDE_KEEP_WARM_HOME`, move it to a folder only you can write to, never a shared
  one. The relay model also reads, as instructions it may follow but that cannot change what the hook lets
  through, any `CLAUDE.md` or rules file of Claude Code in the folders above the state folder (your user folder,
  by default).
- **Which commands to allow.** If you let chats run this script without asking, allow the two exact commands of
  [the section above](#optional-asking-a-chat-to-keep-itself-warm) and nothing wider. The options that name other
  files or change the timing are refused outside the tests for that reason.
- **What it cannot decide.** A chat answers a message from another session as it sees fit. The tool reads every
  answer and leaves a chat alone as soon as one used a tool or went wrong (see
  [When a chat gets a message](#when-a-chat-gets-a-message)), but it sees that after the fact.

To look before anything is sent: `install.ps1 -Paused`, then `python keep_warm.py --dry-run` and
`python keep_warm.py doctor`.

## Tests

```powershell
python -m unittest discover -s tests                                         # the script; sends nothing
powershell -NoProfile -ExecutionPolicy Bypass -File tests\test_powershell.ps1  # the list window (it flashes on
                                                                             # screen) and the installer's functions
```

Both work on files of their own in a temporary folder, and the relay is replaced: no chat gets a message. What they
do touch of yours, reading only: the `doctor` cases run your installed `claude --version` (no session, no model
call); several cases read your account's environment variables and look for Claude Code among your VS Code
extensions; and the PowerShell tests look at the tool's own switch file and scheduled task when it is installed.
With `-LiveChat <id>` the PowerShell tests also read your open sessions, to switch that chat off and on in a
temporary choices file.

## Other systems

Claude Code's messages between sessions also exist on macOS and Linux, but this version runs on Windows only. What a
port has to replace is gathered in one section of `keep_warm.py` ("Windows-specific": file locks, telling whether a
session's process is still alive, finding the `claude` binary), plus the scheduler and the tray icon.

## License

MIT. See [LICENSE](LICENSE).
