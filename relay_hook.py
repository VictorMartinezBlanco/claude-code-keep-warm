"""PreToolUse hook of the keep-alive relay only (keep_warm.py passes it to `claude -p` with --settings; the user's own
settings are not loaded in that process).

Whatever the relay model wrote, the SendMessage call goes out with the exact address and text the script chose: the
environment variable KEEP_ALIVE_RELAY_TO and the contents of the file KEEP_ALIVE_RELAY_TEXT_FILE. A small model asked
to copy a text sometimes sends something else, and this message must never be anything else. ToolSearch (SendMessage
is a deferred tool) and ListAgents pass unchanged; any other tool is denied. Without the address or the text,
SendMessage is denied too: nothing goes out rather than something wrong.
"""
import json
import os
import sys


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    to = os.environ.get("KEEP_ALIVE_RELAY_TO")
    text_file = os.environ.get("KEEP_ALIVE_RELAY_TEXT_FILE")
    try:
        with open(text_file, encoding="utf-8") as f:
            text = f.read()
    except (OSError, TypeError):
        text = None
    out = {"hookEventName": "PreToolUse"}
    name = payload.get("tool_name") if isinstance(payload, dict) else None
    if name in ("ToolSearch", "ListAgents"):
        return  # no output: the call goes on as it is
    if name != "SendMessage" or not to or not text:
        out.update(permissionDecision="deny",
                   permissionDecisionReason="keep-warm relay: only SendMessage, with the text the script set")
    else:
        out.update(permissionDecision="allow", updatedInput={"to": to, "message": text, "summary": "keep-alive"})
    print(json.dumps({"hookSpecificOutput": out}))


if __name__ == "__main__":
    main()
