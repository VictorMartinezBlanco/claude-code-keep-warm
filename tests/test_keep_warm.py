"""Tests of keep_warm.py and relay_hook.py.

Synthetic: they build their own session files and transcripts in a temporary folder and send nothing to any chat.
Run from the repository's folder:  python -m unittest discover -s tests
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import keep_warm as k  # noqa: E402

iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
NOW = float(int(time.time()))


def human(t, text="hello"):
    return {"type": "user", "timestamp": iso(t), "origin": {"kind": "human"}, "message": {"content": [{"type": "text", "text": text}]}}


def ka(t, body=None, name="keep-alive-ab"):
    body = k.KEEP_ALIVE_TEXT if body is None else body
    return {"type": "user", "isMeta": True, "timestamp": iso(t), "origin": {"kind": "peer", "name": name, "body": body},
            "message": {"content": f'Another Claude session sent a message:\n<cross-session-message from="x" from-name="{name}">\n{body}\n</cross-session-message>'}}


def req(t):
    return {"type": "api-request", "timestamp": iso(t)}


def ans(t, tools=0, read=200000, write=340, model="claude-opus-5-5"):
    content = [{"type": "tool_use", "id": f"t{t}{i}", "name": "Bash", "input": {}} for i in range(tools)] or [{"type": "text", "text": "ok"}]
    return {"type": "assistant", "timestamp": iso(t), "requestId": f"r{t}", "message": {"model": model, "content": content,
            "usage": {"input_tokens": 4, "cache_read_input_tokens": read, "cache_creation_input_tokens": write, "output_tokens": 4}}}


def stop(t):
    return {"type": "system", "subtype": "stop_hook_summary", "timestamp": iso(t)}


def limit_stop(t, text, reset):
    return {"type": "assistant", "timestamp": iso(t), "apiError": "usage_limit_reached", "quotaLimits": {"resetsAt": reset},
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}}


def away_entries(ctx, away_h, last, model):
    """The user's last turn away_h hours ago; the last call at `last`: their own when away_h is short, else the answer to
    a keep-alive sent just before it."""
    first = NOW - away_h * 3600
    out = [human(first), req(first + 1), ans(first + 2, read=ctx, model=model)]
    if away_h * 3600 > NOW - last + 60:
        out += [ka(last - 1)]
    return out + [req(last), ans(last + 2, read=ctx - 344, model=model)]


class Base(unittest.TestCase):
    def setUp(self):
        # The time base is taken when each test starts, not when this file was loaded: check_chat reads the real
        # clock, and a chat placed in the send window must still be in it on a slow machine or under a debugger.
        global NOW
        NOW = float(int(time.time()))
        self.tmp = Path(tempfile.mkdtemp(prefix="keep-warm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "sessions").mkdir()
        (self.tmp / "projects").mkdir()
        self.args = types.SimpleNamespace(
            dry_run=False, sessions_dir=str(self.tmp / "sessions"), projects_dir=str(self.tmp / "projects"),
            state_file=str(self.tmp / "state.json"), log_file=str(self.tmp / "log.txt"),
            choices_file=str(self.tmp / "choices.json"), switch_file=str(self.tmp / "switch.json"),
            settings_file=str(self.tmp / "settings.json"), config_file=str(self.tmp / "config.json"), only="",
            window=(57, 58.5), min_context=150_000, min_gap_min=45)
        k.set_switch(True, self.args.switch_file)
        self.run_ = k.Run(self.args)
        self.run_.switch = True

    def log(self):
        p = self.tmp / "log.txt"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def chat(self, entries, sends=()):
        return k.Chat(self.tmp / "none.jsonl", entries, full=True, sends=sends)


class Choices(Base):
    def test_missing_or_damaged_file_means_auto(self):
        self.assertEqual(k.read_choices(self.tmp / "nope.json"), {})
        (self.tmp / "bad.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(k.read_choices(self.tmp / "bad.json"), {})
        (self.tmp / "list.json").write_text("[1,2]", encoding="utf-8")
        self.assertEqual(k.read_choices(self.tmp / "list.json"), {})

    def test_entries_without_a_boolean_keep_are_ignored(self):
        p = self.tmp / "c.json"
        p.write_text(json.dumps({"a": {"keep": True, "at": 1}, "b": {"keep": "yes"}, "c": 5}), encoding="utf-8")
        self.assertEqual(list(k.read_choices(p)), ["a"])

    def test_update_writes_and_reads_back(self):
        p = self.tmp / "c.json"
        k.update_choices(p, lambda c: c.update({"s1": {"keep": True, "at": 10.0}}))
        k.update_choices(p, lambda c: c.update({"s2": {"keep": False, "at": 11.0}}))
        k.update_choices(p, lambda c: c.pop("s1", None))
        self.assertEqual(k.read_choices(p), {"s2": {"keep": False, "at": 11.0}})

    def test_mode(self):
        self.run_.choices = {"on1": {"keep": True, "at": 5.0}, "off1": {"keep": False, "at": 6.0}}
        self.assertEqual(self.run_.mode("on1"), ("on", 5.0))
        self.assertEqual(self.run_.mode("off1"), ("off", 6.0))
        self.assertEqual(self.run_.mode("other"), ("auto", 0.0))


class Limits(Base):
    def test_scope_of_the_stop_texts(self):
        e = lambda text: {"message": {"content": [{"type": "text", "text": text}]}}
        self.assertEqual(k.limit_scope(e("You've hit your Fable limit · resets Jan 5, 9am (America/New_York)")), "fable")
        self.assertEqual(k.limit_scope(e("You've hit your weekly limit · resets Jan 5, 9am")), "all")
        self.assertEqual(k.limit_scope(e("You've hit your 5-hour limit · resets 3:10pm")), "all")
        self.assertEqual(k.limit_scope(e("something else")), "all")
        self.assertEqual(k.limit_scope(e("You've hit your Mythos limit")), "mythos")
        self.assertEqual(k.limit_scope(e("You've hit your Banana limit")), "all")  # not a family it knows

    def test_a_fable_limit_does_not_pause_opus(self):
        self.run_.limits = {"fable": NOW + 3600}
        self.assertGreater(self.run_.limit_for("claude-fable-5-2"), NOW)
        self.assertEqual(self.run_.limit_for("claude-opus-5-5"), 0.0)

    def test_an_all_limit_and_the_relay_limit_pause_everyone(self):
        self.run_.limits = {"all": NOW + 60}
        self.assertGreater(self.run_.limit_for("claude-opus-5-5"), NOW)
        self.run_.limits = {}
        self.run_.state["limit_until"] = NOW + 60
        self.assertGreater(self.run_.limit_for("claude-opus-5-5"), NOW)

    def test_usage_limits_from_live_chats(self):
        c1 = self.chat([req(NOW - 100), limit_stop(NOW - 99, "You've hit your Fable limit · resets", NOW + 7200)])
        c2 = self.chat([req(NOW - 100), limit_stop(NOW - 99, "You've hit your 5-hour limit", NOW - 5)])  # already reset
        lim = k.usage_limits([({}, c1), ({}, c2)], NOW)
        self.assertEqual(lim, {"fable": NOW + 7200})

    def test_a_fable_limit_stop_on_the_answer_does_not_pause_everyone(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, model="claude-fable-5-2"), ka(sent + 10), req(sent + 11),
                       limit_stop(sent + 12, "You've hit your Fable limit · resets", NOW + 9000)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertEqual(self.run_.state["limit_until"], 0.0)
        self.assertEqual(rec.get("blocked_at"), sent)

    def test_an_all_limit_stop_on_the_answer_pauses_everyone(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11),
                       limit_stop(sent + 12, "You've hit your weekly limit", NOW + 9000)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertEqual(self.run_.state["limit_until"], NOW + 9000)


class Recognition(Base):
    def test_exact_text_is_ours(self):
        self.assertTrue(self.chat([]).is_ours(ka(NOW)))

    def test_changed_text_from_the_relay_is_ours_only_near_a_send(self):
        e = ka(NOW + 9, body="ok", name="keep-alive-c4")
        self.assertTrue(self.chat([], sends=[NOW]).is_ours(e))
        self.assertFalse(self.chat([], sends=[NOW - 3600]).is_ours(e))
        self.assertFalse(self.chat([], sends=[]).is_ours(e))

    def test_other_senders_and_the_user_are_not_ours(self):
        self.assertFalse(self.chat([], sends=[NOW]).is_ours(ka(NOW + 5, body="ok", name="other-de")))
        self.assertFalse(self.chat([], sends=[NOW]).is_ours(human(NOW + 5, k.KEEP_ALIVE_TEXT)))

    def test_changed_text_answer_is_logged_as_a_reply(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 9, body="ok", name="keep-alive-c4"),
                       req(sent + 10), ans(sent + 11)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("blocked_at", rec)
        self.assertNotIn("awaiting", rec)
        self.assertIn("reply chat=s calls=1 tools=0", self.log())

    def test_queued_keep_alive_by_text_or_by_sender(self):
        sent = NOW - 100
        att = lambda prompt: {"type": "attachment", "timestamp": iso(sent + 5), "attachment": {"type": "queued_command", "prompt": prompt}}
        text = f'<cross-session-message from="x" from-name="keep-alive-1">\n{k.KEEP_ALIVE_TEXT}\n</cross-session-message>'
        garbled = '<cross-session-message from="x" from-name="keep-alive-d0">\nok\n</cross-session-message>'
        other = '<cross-session-message from="x" from-name="other-1">\nok\n</cross-session-message>'
        self.assertTrue(k.queued_keep_alive(types.SimpleNamespace(entries=[att(text)]), sent))  # by its text
        self.assertTrue(k.queued_keep_alive(types.SimpleNamespace(entries=[att(garbled)]), sent))  # by its sender
        self.assertFalse(k.queued_keep_alive(types.SimpleNamespace(entries=[att(other)]), sent))
        self.assertFalse(k.queued_keep_alive(types.SimpleNamespace(entries=[att("Look at this: " + garbled)]), sent))
        for name in ("keep-alive-test-8a", "keep-alive-trial-b6", "keep-alive-1", "keep-alive-d0x", "keep-alive-D0",
                     "keep-alive-123456789"):  # chats in folders named keep-alive-..., not the relay
            folder = f'<cross-session-message from="x" from-name="{name}">\nok\n</cross-session-message>'
            self.assertFalse(k.queued_keep_alive(types.SimpleNamespace(entries=[att(folder)]), sent), name)

    def test_a_chat_in_a_keep_alive_folder_is_not_the_relay(self):
        for name in ("keep-alive-test-8a", "keep-alive-trial-b6", "keep-alive-", "keep-alive-c", "keep-alive-C4"):
            self.assertFalse(self.chat([], sends=[NOW]).is_ours(ka(NOW + 5, body="ok", name=name)), name)
        for name in ("keep-alive-c4", "keep-alive-0a1b2c3d"):
            self.assertTrue(self.chat([], sends=[NOW]).is_ours(ka(NOW + 5, body="ok", name=name)), name)

    def test_keep_alive_text_re_forms(self):
        w = '<cross-session-message from="x" from-name="keep-alive-1">\n[keep-alive] Automatic'
        R = k.KEEP_ALIVE_TEXT_RE
        self.assertTrue(R.match(w))
        self.assertTrue(R.match("Another Claude session sent a message:\n" + w))
        self.assertTrue(R.match("Another Claude session sent a message:\r\n" + w))
        self.assertFalse(R.match("Look at this: " + w))


class EmptyAnswer(Base):
    def test_a_turn_with_a_call_and_nothing_stored(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11), stop(sent + 13)], sends=[sent])
        self.assertTrue(c.empty_answer(sent))
        rec = {"awaiting": sent, "cold": 1, "cold_away": 5.0}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("blocked_at", rec)
        self.assertNotIn("awaiting", rec)
        self.assertNotIn("cold", rec)
        self.assertIn("empty answer", self.log())

    def test_not_empty_with_an_answer_or_a_tool_result(self):
        sent = NOW - 120
        base = [human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11)]
        self.assertFalse(self.chat(base + [ans(sent + 12)], sends=[sent]).empty_answer(sent))
        tool_result = {"type": "user", "timestamp": iso(sent + 12), "message": {"content": [{"type": "tool_result", "content": "x"}]}}
        self.assertFalse(self.chat(base + [tool_result], sends=[sent]).empty_answer(sent))

    def test_not_empty_without_our_prompt_or_without_a_call(self):
        sent = NOW - 120
        self.assertFalse(self.chat([human(sent + 10), req(sent + 11), stop(sent + 12)], sends=[sent]).empty_answer(sent))
        self.assertFalse(self.chat([ka(sent + 10), stop(sent + 12)], sends=[sent]).empty_answer(sent))

    def test_not_empty_when_the_turn_did_not_end_by_itself(self):
        sent = NOW - 120
        base = [human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11)]
        self.assertFalse(self.chat(base, sends=[sent]).empty_answer(sent))  # no end record: cut short, or a new format
        interrupted = {"type": "user", "timestamp": iso(sent + 12),
                       "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        self.assertFalse(self.chat(base + [interrupted], sends=[sent]).empty_answer(sent))
        self.assertFalse(self.chat(base + [stop(sent + 12), interrupted], sends=[sent]).empty_answer(sent))
        duration = {"type": "system", "subtype": "turn_duration", "timestamp": iso(sent + 13)}
        self.assertTrue(self.chat(base + [duration], sends=[sent]).empty_answer(sent))
        self.assertTrue(self.chat(base + [stop(sent + 12), human(sent + 60)], sends=[sent]).empty_answer(sent))

    def test_a_cut_turn_is_not_recognised_and_blocks(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertEqual(rec.get("blocked_at"), sent)
        self.assertIn("not recognised", rec["blocked_why"])

    def test_an_api_error_answer_blocks_with_its_own_reason(self):
        sent = NOW - 120
        error = {"type": "assistant", "timestamp": iso(sent + 12), "isApiErrorMessage": True, "apiError": "connection_failed",
                 "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "API Error: Can't reach the API server"}]}}
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11), error,
                       stop(sent + 13)], sends=[sent])
        self.assertEqual(c.api_error_after(sent), "connection_failed")
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertEqual(rec.get("blocked_at"), sent)
        self.assertIn("API error", rec["blocked_why"])
        self.assertIn("API error (connection_failed)", self.log())
        self.assertIsNone(self.chat([human(sent + 10), req(sent + 11), error], sends=[sent]).api_error_after(sent))  # not our turn

    def test_an_api_error_with_no_call_at_all_blocks_too(self):
        # A login that expired fails before any request goes out: no api-request record.
        sent = NOW - 120
        error = {"type": "assistant", "timestamp": iso(sent + 12), "isApiErrorMessage": True, "error": "authentication_failed",
                 "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Login expired · Please run /login"}]}}
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), error, stop(sent + 13)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("awaiting", rec)
        self.assertIn("API error", rec["blocked_why"])
        self.assertIn("API error (authentication_failed)", self.log())

class Blocks(Base):
    def test_switching_on_after_the_block_lifts_it(self):
        c = self.chat([human(NOW - 4000), req(NOW - 3999)])
        rec = {"blocked_at": NOW - 600, "blocked_why": "x"}
        self.run_.choices = {"s": {"keep": True, "at": NOW - 700}}
        self.assertTrue(k.blocked(self.run_, "s", rec, c))
        self.run_.choices = {"s": {"keep": True, "at": NOW - 10}}
        self.assertFalse(k.blocked(self.run_, "s", rec, c))
        self.assertNotIn("blocked_at", rec)
        self.assertNotIn("blocked_why", rec)

    def test_the_user_acting_after_the_block_lifts_it(self):
        rec = {"blocked_at": NOW - 600}
        c = self.chat([human(NOW - 300), req(NOW - 299)])
        self.assertFalse(k.blocked(self.run_, "s", rec, c))

    def test_the_users_turn_stays_theirs_after_a_compaction_summary_or_a_local_command(self):
        summary = {"type": "user", "timestamp": iso(NOW - 299), "isCompactSummary": True, "message": {"content": "This session is being continued"}}
        model = {"type": "user", "timestamp": iso(NOW - 299), "message": {"content": "<command-name>/model</command-name>"}}
        for inside in (summary, model):
            c = self.chat([human(NOW - 300), inside, req(NOW - 298)])
            self.assertEqual(c.last_human, NOW - 298)
            self.assertFalse(k.blocked(self.run_, "s", {"blocked_at": NOW - 600}, c))

    def test_a_message_of_the_users_inside_a_running_turn_makes_it_theirs(self):
        task = {"type": "user", "timestamp": iso(NOW - 300), "origin": {"kind": "task-notification"},
                "message": {"content": "<task-notification>x</task-notification>"}}
        queued = {"type": "attachment", "timestamp": iso(NOW - 250), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"}, "prompt": "go on"}}
        c = self.chat([task, req(NOW - 299), queued, req(NOW - 240)])
        self.assertEqual(c.last_human, NOW - 240)
        self.assertIsNone(self.chat([task, req(NOW - 299), req(NOW - 240)]).last_human)  # without it, not theirs
        other = dict(queued, attachment=dict(queued["attachment"], origin={"kind": "peer"}))
        self.assertIsNone(self.chat([task, req(NOW - 299), other, req(NOW - 240)]).last_human)

    def test_tools_answer_blocks_with_its_reason(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11), ans(sent + 12, tools=2)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertEqual(rec.get("blocked_at"), sent)
        self.assertIn("using tools", rec.get("blocked_why", ""))

    def test_no_reply_blocks(self):
        sent = NOW - k.REPLY_WAIT_S - 10
        c = self.chat([human(sent - 4000), req(sent - 3999), ans(sent - 3998)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertEqual(rec.get("blocked_at"), sent)
        self.assertIn("no answer", rec.get("blocked_why", ""))


class CheckChat(Base):
    """check_chat in a dry run: 'would send' or the note it leaves."""

    def setUp(self):
        super().setUp()
        self.args.dry_run = True
        self.run_ = k.Run(self.args)
        self.run_.switch = True
        self.out = []
        self.run_.log = lambda msg: self.out.append(msg)

    def go(self, ctx=200_000, mode=None, away_h=1.0, status="idle", model="claude-opus-5-5", ended=False, background=()):
        last = NOW - 57.5 * 60
        c = self.chat(away_entries(ctx, away_h, last, model) + ([stop(last + 3)] if ended else []), sends=[last - 5])
        c.background = lambda: list(background)
        sid = "s1-0000"
        if mode:
            self.run_.choices = {sid: {"keep": mode == "on", "at": NOW - 10}}
        reg = {"sessionId": sid, "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": status,
               "_file": str(self.tmp / "sessions" / "1.json")}
        (self.tmp / "sessions" / "1.json").write_text(json.dumps(reg), encoding="utf-8")
        orig, orig_tail = k.Chat, k.read_tail
        k.Chat = lambda *a, **kw: types.SimpleNamespace(last_call=c.last_call, turn_ended=c.turn_ended,
                                                     background=c.background)  # the re-read
        k.read_tail = lambda *a, **kw: []
        try:
            k.check_chat(self.run_, reg, c)
        finally:
            k.Chat, k.read_tail = orig, orig_tail
        return " | ".join(self.out)

    def test_auto_in_range_sends(self):
        self.assertIn("would send", self.go())

    def test_auto_below_150k_does_not(self):
        out = self.go(ctx=100_000)
        self.assertNotIn("would send", out)
        self.assertIn("below 150k", out)

    def test_auto_has_no_upper_bound(self):
        self.assertIn("would send", self.go(ctx=850_000))

    def test_on_below_150k_sends(self):
        self.assertIn("would send", self.go(ctx=60_000, mode="on"))

    def test_off_never(self):
        self.assertEqual(self.go(mode="off"), "")

    def test_auto_past_its_break_even_lets_it_expire(self):
        out = self.go(away_h=40)
        self.assertIn("break-even", out)
        self.assertNotIn("would send", out)

    def test_on_past_its_break_even_still_sends(self):
        self.assertIn("would send", self.go(away_h=40, mode="on"))

    def test_fable_limit_pauses_fable_not_opus(self):
        self.run_.limits = {"fable": NOW + 3600}
        self.assertIn("paused", self.go(model="claude-fable-5-2"))
        self.out.clear()
        self.assertIn("would send", self.go(model="claude-opus-5-5"))

    def test_busy_is_skipped(self):
        self.assertIn("status 'busy'", self.go(status="busy"))

    # A chat whose turn ended, waiting for its background agents or commands.
    def test_busy_in_the_middle_of_a_turn_is_skipped(self):
        out = self.go(status="busy")
        self.assertIn("in the middle of a turn", out)
        self.assertNotIn("would send", out)

    def test_busy_waiting_for_its_agents_with_its_turn_ended_sends(self):
        out = self.go(status="busy", ended=True)
        self.assertIn("would send", out)
        self.assertIn("waiting=agents", out)

    def test_waiting_never_even_with_the_turn_ended(self):
        self.assertNotIn("would send", self.go(status="waiting", ended=True))

    def test_the_terminals_shell_with_a_background_command_and_the_turn_ended_sends(self):
        # The terminal shows 'shell' while a background command runs.
        self.assertIn("would send", self.go(status="shell", ended=True, background=["bash_1"]))
        self.out.clear()
        self.assertNotIn("would send", self.go(status="shell", ended=True))  # a "!" command of the user's
        self.out.clear()
        self.assertNotIn("would send", self.go(status="shell", background=["bash_1"]))  # mid-turn

    def test_a_background_command_with_the_turn_ended_sends(self):
        out = self.go(ended=True, background=["bash_1"])
        self.assertIn("would send", out)
        self.assertIn("background=1", out)

    def test_a_background_command_without_the_turn_ended_is_skipped(self):
        out = self.go(background=["bash_1"])
        self.assertIn("background command(s) running and its turn has not ended", out)
        self.assertNotIn("would send", out)


class Forget(Base):
    def test_thirty_hours_awake_missing_forgets_the_choice(self):
        self.assertEqual(k.FORGET_AWAKE_S, 30 * 3600)
        p = Path(self.args.choices_file)
        k.update_choices(p, lambda c: c.update({"gone": {"keep": True, "at": 1.0}, "here": {"keep": False, "at": 1.0}}))
        hours = 0
        while "gone" in k.read_choices(p):
            self.assertLess(hours, 31)
            self.run_.choices = k.read_choices(p)
            k.forget_closed(self.run_, {"here"}, awake_s=3600)
            hours += 1
        self.assertEqual(hours, 30)
        self.assertEqual(list(k.read_choices(p)), ["here"])
        self.assertIn("forgotten", self.log())

    def test_an_off_is_kept_for_thirty_days_not_thirty_hours(self):
        # Forgotten with the others, a chat switched off would be "auto" again when it comes back, and get messages.
        self.assertEqual(k.FORGET_OFF_AWAKE_S, 30 * 24 * 3600)
        p = Path(self.args.choices_file)
        k.update_choices(p, lambda c: c.update({"no": {"keep": False, "at": 1.0}, "yes": {"keep": True, "at": 1.0}}))
        self.run_.choices = k.read_choices(p)
        k.forget_closed(self.run_, set(), awake_s=31 * 3600)
        self.assertEqual(list(k.read_choices(p)), ["no"])  # the chat switched on was closed; the "off" stays
        self.run_.choices = k.read_choices(p)
        k.forget_closed(self.run_, set(), awake_s=28 * 24 * 3600)
        self.assertIn("no", k.read_choices(p))
        self.run_.choices = k.read_choices(p)
        k.forget_closed(self.run_, set(), awake_s=24 * 3600)
        self.assertEqual(k.read_choices(p), {})
        self.assertIn("its choice (off) forgotten", self.log())

    def test_ten_minutes_missing_do_not_forget(self):
        # Reloading or restarting VS Code: a tab is not an open chat again until it is looked at.
        p = Path(self.args.choices_file)
        k.update_choices(p, lambda c: c.update({"tab": {"keep": True, "at": 1.0}}))
        for _ in range(10):
            self.run_.choices = k.read_choices(p)
            k.forget_closed(self.run_, set())
        self.assertIn("tab", k.read_choices(p))
        self.assertEqual(self.run_.state["absent"]["tab"], 10 * k.RUN_EVERY_S)

    def test_coming_back_resets_the_count(self):
        self.run_.choices = {"s": {"keep": True, "at": 1.0}}
        for _ in range(5):
            k.forget_closed(self.run_, set(), awake_s=3600)
        k.forget_closed(self.run_, {"s"})
        self.assertNotIn("s", self.run_.state["absent"])

    def test_a_chat_that_could_not_be_read_is_not_missing(self):
        self.run_.choices = {"s": {"keep": True, "at": 1.0}}
        self.run_.unread = {"s"}
        k.forget_closed(self.run_, set(), awake_s=40 * 3600)
        self.assertNotIn("s", self.run_.state["absent"])
        self.assertIn("s", self.run_.choices)


class Rows(Base):
    def row(self, ctx=200_000, mode=None, status="idle", idle_min=10, rec=None, model="claude-opus-5-5", away_h=1.0, entries_extra=()):
        last = NOW - idle_min * 60
        c = self.chat([{"type": "ai-title", "aiTitle": "My chat"}, *away_entries(ctx, away_h, last, model), *entries_extra],
                      sends=[last - 5])
        c.background = lambda: []
        sid = "s1-0000"
        self.run_.choices = {sid: {"keep": mode == "on", "at": NOW - 5}} if mode else {}
        if rec:
            self.run_.state["chats"][sid] = rec
        reg = {"sessionId": sid, "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": status, "cwd": "C:\\x\\proj"}
        return k.row(self.run_, reg, c, NOW)

    def test_kept(self):
        r = self.row()
        self.assertTrue(r["kept"] and r["checked"])
        self.assertEqual(r["title"], "My chat")
        self.assertIn("VS Code · Opus · 200k · auto · kept · next message around", r["detail"])

    def test_off(self):
        r = self.row(mode="off")
        self.assertFalse(r["checked"] or r["kept"])
        self.assertIn("switched off", r["detail"])

    def test_auto_small(self):
        r = self.row(ctx=90_000)
        self.assertFalse(r["checked"])
        self.assertIn("under 150k", r["detail"])

    def test_on_small_is_kept(self):
        r = self.row(ctx=90_000, mode="on")
        self.assertTrue(r["checked"] and r["kept"])
        self.assertIn("switched on", r["detail"])

    def test_paused(self):
        self.run_.switch = False
        self.assertIn("paused (Pause all)", self.row()["detail"])

    def test_blocked_says_why_and_how_to_lift(self):
        r = self.row(rec={"blocked_at": NOW - 300, "blocked_why": "it answered the message using tools"})
        self.assertIn("left alone: it answered the message using tools", r["detail"])
        self.assertIn("switch it off and on", r["detail"])

    def test_family_limit(self):
        self.run_.limits = {"fable": NOW + 3600}
        self.assertIn("Fable limit", self.row(model="claude-fable-5-2")["detail"])
        self.assertIn("kept · next message", self.row(model="claude-opus-5-5")["detail"])

    def test_busy_and_waiting(self):
        self.assertIn("in the middle of a turn: it cannot get a message", self.row(status="busy", idle_min=10)["detail"])
        self.assertIn("working now", self.row(status="busy", idle_min=1)["detail"])
        self.assertIn("busy (shell)", self.row(status="shell")["detail"])
        self.assertIn("waiting for you", self.row(status="waiting")["detail"])
        self.assertIn("cache warm until", self.row(status="waiting")["detail"])

    def test_expired_while_asleep(self):
        last = NOW - 90 * 60
        self.run_.state["gaps"] = [[last + 50 * 60, last + 80 * 60]]
        r = self.row(idle_min=90)
        self.assertFalse(r["kept"])
        self.assertIn("cache expired at", r["detail"])
        self.assertIn("the PC was asleep", r["detail"])

    def test_expired_by_the_limit_note(self):
        self.run_.state["notes"]["s1-0000"] = "chat=s1-0000: paused, the usage limit is used up"
        self.run_.state["note_at"]["s1-0000"] = NOW - 30 * 60
        self.assertIn("(the usage limit)", self.row(idle_min=90)["detail"])

    def test_a_note_older_than_the_last_call_is_not_the_reason(self):
        self.run_.state["notes"]["s1-0000"] = "chat=s1-0000: paused, the usage limit is used up"
        self.run_.state["note_at"]["s1-0000"] = NOW - 5 * 3600  # an earlier absence
        detail = self.row(idle_min=90)["detail"]
        self.assertIn("cache expired at", detail)
        self.assertNotIn("limit", detail)
        self.run_.state["note_at"].clear()  # and a note without its time (an older state file) neither
        self.assertNotIn("(", self.row(idle_min=90)["detail"].split("cache expired")[1])

    def test_expired_after_the_relay_failed(self):
        self.run_.remember("s1-0000", "chat=s1-0000: the relay failed (failed)")
        self.assertIn("(the relay failed)", self.row(idle_min=90)["detail"])

    def test_a_background_command_shows_in_the_lists_short_reads(self):
        last = NOW - 600
        c = k.Chat(self.tmp / "none.jsonl", away_entries(200_000, 1.0, last, "claude-opus-5-5"), full=False, sends=[last - 5])
        c.background = lambda: ["bash_1"]
        reg = {"sessionId": "s1-0000", "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle"}
        r = k.row(self.run_, reg, c, NOW)
        self.assertFalse(r["kept"])
        self.assertIn("background command", r["detail"])
        self.assertEqual(r["tone"], "warn")

    def test_a_limit_already_reset_is_still_not_kept(self):
        last = NOW - 600
        before = [human(last - 900), req(last - 899), ans(last - 898), human(last - 5), req(last)]
        for mode in (None, "on"):
            r = self.row_of(before + [limit_stop(last + 1, "You've hit your 5-hour limit", NOW - 120)], mode=mode)
            self.assertFalse(r["kept"], mode)
            self.assertIn("usage limit that reset at", r["detail"])
        r = self.row_of(before + [limit_stop(last + 1, "You've hit your 5-hour limit", NOW + 3600)])
        self.assertIn("stopped by the usage limit until", r["detail"])

    def test_an_error_in_the_last_run_shows(self):
        self.run_.state["errors"]["s1-0000"] = "TypeError: boom"
        r = self.row()
        self.assertFalse(r["kept"])
        self.assertIn("error while checking it, no message is sent: TypeError: boom", r["detail"])
        self.assertEqual(r["tone"], "warn")

    def test_unknown_last_use_is_not_kept(self):
        last = NOW - 600
        r = self.row_of([ka(last - 1), req(last), ans(last + 2)], sends=[last - 5], mode="on")  # only a keep-alive in sight
        self.assertFalse(r["kept"])
        self.assertIn("its last use cannot be told", r["detail"])

    def test_the_last_hour_before_the_break_even_does_not_promise_a_message(self):
        cap = self.run_.cap_hours(200_000, "claude-opus-5-5")
        # Away just under the break-even now, over it when the next message would be due (in ~48 min).
        r = self.row(away_h=cap + 57 / 60 - 0.2, idle_min=10)
        self.assertFalse(r["kept"])
        self.assertIn("past its break-even", r["detail"])
        self.assertTrue(self.row(away_h=cap - 2, idle_min=10)["kept"])

    def test_past_its_window_with_nothing_sent_does_not_promise_a_message(self):
        r = self.row(idle_min=59)
        self.assertFalse(r["kept"])
        self.assertIn("the message did not go out in time: its cache expires at", r["detail"])
        self.assertNotIn("next message", r["detail"])
        self.assertTrue(self.row(idle_min=58)["kept"])  # still inside it
        self.assertIn("waiting for its answer", self.row(idle_min=59, rec={"awaiting": NOW - 30})["detail"])

    def row_of(self, entries, mode=None, sends=()):
        c = self.chat(entries, sends=sends)
        c.background = lambda: []
        self.run_.choices = {"s1-0000": {"keep": mode == "on", "at": NOW - 5}} if mode else {}
        reg = {"sessionId": "s1-0000", "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle"}
        return k.row(self.run_, reg, c, NOW)

    def test_on_past_break_even(self):
        r = self.row(mode="on", away_h=40, idle_min=10)
        self.assertTrue(r["kept"])
        self.assertIn("past its break-even", r["detail"])
        r = self.row(mode=None, away_h=40, idle_min=10)
        self.assertFalse(r["kept"])

    def test_awaiting(self):
        r = self.row(rec={"awaiting": NOW - 30})
        self.assertIn("waiting for its answer", r["detail"])

    def test_custom_title_wins(self):
        r = self.row(entries_extra=[{"type": "custom-title", "customTitle": "Renamed"}])
        self.assertEqual(r["title"], "Renamed")

    def test_sorting(self):
        def one(sid, ctx, last):  # the registry entry and the chat of a session last called at `last`
            c = self.chat(away_entries(ctx, 0.1, last, "claude-opus-5-5"))
            c.background = lambda: []
            return {"sessionId": sid, "entrypoint": "cli", "messagingSocketPath": "x", "status": "idle"}, c
        chats = [one("off-new", 90_000, NOW - 60), one("on-old", 200_000, NOW - 900), one("on-new", 200_000, NOW - 300)]
        # Switched-on chats first; within each group, the most recently used first.
        self.assertEqual([r["sid"] for r in k.rows(self.run_, chats, NOW)], ["on-new", "on-old", "off-new"])
        sdk = {"sessionId": "sdk", "entrypoint": "sdk-cli", "messagingSocketPath": "x", "status": "idle"}
        mute = {"sessionId": "mute", "entrypoint": "cli", "status": "idle"}
        self.assertEqual(k.rows(self.run_, [(sdk, chats[0][1]), (mute, chats[0][1])], NOW), [])  # not chats to message


class RelayOutcome(unittest.TestCase):
    def stream(self, result_text, is_error=False, final_error=False, final_text=""):
        events = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "SendMessage", "input": {}}]}},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": is_error,
                                                            "content": [{"type": "text", "text": result_text}]}]}},
                  {"type": "result", "is_error": final_error, "result": final_text, "total_cost_usd": 0.001}]
        return "\n".join(json.dumps(e) for e in events)

    def test_sent(self):
        self.assertEqual(k.relay_outcome(self.stream('{"success":true,"message":"in that session inbox"}'), "", 0)[0], "sent")

    def test_held(self):
        self.assertEqual(k.relay_outcome(self.stream('{"success":true,"message":"held: reviewed before delivery"}'), "", 0)[0], "held")

    def test_failed(self):
        self.assertEqual(k.relay_outcome(self.stream('{"success":false,"message":"ENOINBOX"}'), "", 0)[0], "failed")

    def test_limit(self):
        out = json.dumps({"type": "result", "is_error": True, "result": "You've hit your weekly limit · resets Jan 5"})
        self.assertEqual(k.relay_outcome(out, "", 1)[0], "limit")
        out = json.dumps({"type": "result", "is_error": True, "result": "API Error: connection failed"})
        self.assertEqual(k.relay_outcome(out, "", 1)[0], "failed")

    def test_a_result_in_a_form_it_does_not_know_counts_as_sent_and_is_not_tried_again(self):
        # Delivered, for all this script can tell: calling it a failure would send the message again a minute later
        # and leave its answer unjudged.
        for text in ("Message delivered to that session.", '{"delivered": true}', '["ok"]', '{"success": "yes"}'):
            outcome, detail, _ = k.relay_outcome(self.stream(text), "", 0)
            self.assertEqual(outcome, "sent", text)
            self.assertTrue(detail.startswith(k.UNKNOWN_RESULT), text)
        self.assertEqual(k.relay_outcome(self.stream("Could not deliver it.", is_error=True), "", 0)[0], "failed")
        self.assertEqual(k.relay_outcome(self.stream("held: it will be reviewed before delivery"), "", 0)[0], "held")
        known = k.relay_outcome(self.stream('{"success":true,"message":"in that session inbox"}'), "", 0)
        self.assertEqual(known[0], "sent")
        self.assertFalse(known[1].startswith(k.UNKNOWN_RESULT))

    def test_a_hook_that_failed_and_blocked_the_send_is_a_failure_with_its_reason(self):
        text = 'PreToolUse:SendMessage hook error: [python.exe relay_hook.py]: failed; blocking because onFailure is "block"'
        outcome, detail, _ = k.relay_outcome(self.stream(text, is_error=True), "", 0)
        self.assertEqual(outcome, "failed")
        self.assertIn("blocking because onFailure", detail)

    def test_a_call_refused_before_the_send_says_why_no_message_went_out(self):
        # The hook could not even start, and blocked the relay's first call (ToolSearch): there is no SendMessage at
        # all. The log gets that reason, not the end of what the relay printed.
        text = 'PreToolUse:ToolSearch hook error: [python.exe relay_hook.py]: failed;\nblocking because onFailure is "block"'
        events = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t0", "name": "ToolSearch", "input": {}}]}},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t0", "is_error": True, "content": text}]}},
                  {"type": "result", "is_error": False, "result": "I could not send it.", "total_cost_usd": 0.002}]
        outcome, detail, cost = k.relay_outcome("\n".join(json.dumps(e) for e in events), "", 0)
        self.assertEqual((outcome, cost), ("failed", 0.002))
        self.assertIn('no SendMessage result (exit 0): PreToolUse:ToolSearch hook error: [python.exe relay_hook.py]: failed; '
                      'blocking because onFailure is "block"', detail)
        self.assertNotIn("total_cost_usd", detail)
        # The relay's own error, when it ended with one, is the reason: not a call that went wrong before it.
        failed = events[:1] + [{"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t0", "is_error": True,
                                                                         "content": "No matching deferred tools found"}]}},
                               {"type": "result", "is_error": True, "result": "Credit balance is too low", "total_cost_usd": 0.0}]
        outcome, detail, _ = k.relay_outcome("\n".join(json.dumps(e) for e in failed), "", 1)
        self.assertEqual(outcome, "failed")
        self.assertIn("Credit balance is too low", detail)
        self.assertNotIn("No matching deferred tools", detail)
        # A call that went wrong and a message that still went out: the message's own result decides.
        events[2:2] = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "SendMessage", "input": {}}]}},
                       {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                                                 "content": '{"success":true,"message":"in that session inbox"}'}]}}]
        self.assertEqual(k.relay_outcome("\n".join(json.dumps(e) for e in events), "", 0)[0], "sent")


class RelayHook(unittest.TestCase):
    def hook(self, payload, env):
        e = dict(os.environ, **env)
        p = subprocess.run([sys.executable, str(ROOT / "relay_hook.py")], input=json.dumps(payload),
                           capture_output=True, text=True, env=e, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)  # any other exit code counts as the hook failing: the call is blocked
        return json.loads(p.stdout) if p.stdout.strip() else None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keep-warm-hook-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "m.txt").write_text(k.KEEP_ALIVE_TEXT, encoding="utf-8")
        self.env = {"KEEP_ALIVE_RELAY_TO": "uds:right", "KEEP_ALIVE_RELAY_TEXT_FILE": str(self.tmp / "m.txt")}

    def test_send_message_is_rewritten(self):
        out = self.hook({"tool_name": "SendMessage", "tool_input": {"to": "uds:wrong", "message": "ok", "content": "ok"}}, self.env)
        h = out["hookSpecificOutput"]
        self.assertEqual(h["permissionDecision"], "allow")
        self.assertEqual(h["updatedInput"], {"to": "uds:right", "message": k.KEEP_ALIVE_TEXT, "summary": "keep-alive"})

    def test_tool_search_passes(self):
        self.assertIsNone(self.hook({"tool_name": "ToolSearch", "tool_input": {"query": "select:SendMessage"}}, self.env))

    def test_other_tools_are_denied(self):
        out = self.hook({"tool_name": "Bash", "tool_input": {"command": "dir"}}, self.env)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_without_the_text_nothing_goes_out(self):
        out = self.hook({"tool_name": "SendMessage", "tool_input": {"to": "uds:x", "message": "ok"}},
                        {"KEEP_ALIVE_RELAY_TO": "uds:right", "KEEP_ALIVE_RELAY_TEXT_FILE": str(self.tmp / "missing.txt")})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

def filetime_of_this_process():
    return k.process_creation_time(os.getpid())


class CommandsBase(Base):
    """`chat` and `list` through the command line, against a fake session of this very process (so it is 'live')."""

    def setUp(self):
        super().setUp()
        self.sid = "abcdef12-0000-0000-0000-000000000001"
        reg = {"pid": os.getpid(), "sessionId": self.sid, "procStartFt": str(filetime_of_this_process()),
               "entrypoint": "claude-vscode", "messagingSocketPath": "\\\\.\\pipe\\LOCAL\\nobody", "status": "idle",
               "cwd": "C:\\x\\proj", "name": "x"}
        (self.tmp / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(reg), encoding="utf-8")
        d = self.tmp / "projects" / "p"
        d.mkdir()
        last = NOW - 600
        lines = [{"type": "ai-title", "aiTitle": "Naïve café"}, human(last - 5), req(last), ans(last + 2, read=210_000)]
        (d / f"{self.sid}.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")

    def cli(self, *argv, env=None):
        base = [sys.executable, str(ROOT / "keep_warm.py"), *argv, "--sessions-dir", self.args.sessions_dir,
                "--projects-dir", self.args.projects_dir, "--state-file", self.args.state_file, "--log-file",
                self.args.log_file, "--choices-file", self.args.choices_file, "--switch-file", self.args.switch_file,
                "--config-file", self.args.config_file, "--settings-file", self.args.settings_file]
        # Without the variables that make Python write UTF-8 (some shells set one, others none): the
        # script must do it by itself.
        e = {kk: v for kk, v in os.environ.items() if kk not in ("CLAUDE_CODE_SESSION_ID", "PYTHONIOENCODING", "PYTHONUTF8")}
        e["CLAUDE_KEEP_WARM_TEST"] = "1"
        e.update(env or {})
        # The fake session is this test process: the child checks liveness against our pid, which is alive.
        return subprocess.run(base, capture_output=True, text=True, encoding="utf-8", errors="replace", env=e, timeout=60)

class Commands(CommandsBase):
    def test_accents_reach_a_pipe_as_utf8(self):
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertIn("Naïve café · VS Code · Opus · 210k · switched on · kept · next message around", p.stdout)

    def test_list_json_is_ascii_and_has_the_row(self):
        p = self.cli("list", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(all(ord(ch) < 128 for ch in p.stdout))
        data = json.loads(p.stdout)
        self.assertEqual([r["title"] for r in data["rows"]], ["Naïve café"])
        self.assertTrue(data["rows"][0]["checked"])

    def test_chat_on_from_the_chat_itself(self):
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(k.read_choices(self.args.choices_file)[self.sid]["keep"])
        self.assertIn("switched on", p.stdout)
        self.assertIn("switched on from the chat itself", self.log())

    def test_chat_on_from_a_busy_chat_says_when_the_first_message_comes(self):
        f = self.tmp / "sessions" / f"{os.getpid()}.json"
        reg = json.loads(f.read_text(encoding="utf-8"))
        reg["status"] = "busy"
        f.write_text(json.dumps(reg), encoding="utf-8")
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("it will be kept: the first message comes about 58 min after this turn ends", p.stdout)
        self.assertNotIn("working now", p.stdout)
        self.assertNotIn("busy (", p.stdout)

    def busy(self):
        f = self.tmp / "sessions" / f"{os.getpid()}.json"
        reg = json.loads(f.read_text(encoding="utf-8"))
        reg["status"] = "busy"
        f.write_text(json.dumps(reg), encoding="utf-8")

    def test_chat_on_from_a_busy_chat_with_a_background_command_promises_too(self):
        # Once its turn ends, a chat with a background command gets its keep-alives.
        self.busy()
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        started = {"type": "user", "timestamp": iso(NOW - 500), "message": {"content": [
            {"type": "tool_result", "content": "Command running in background with ID: bash_7"}]}}
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + json.dumps(started), encoding="utf-8")
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("it will be kept: the first message comes about 58 min after this turn ends", p.stdout)

    def test_chat_on_from_a_chat_that_is_not_among_the_open_ones_says_so(self):
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": "99999999-0000-0000-0000-000000000009"})
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("this chat is not among the open chats", p.stdout)
        self.assertNotIn("not theirs", p.stdout)
        self.assertFalse(Path(self.args.choices_file).exists())

    def test_chat_on_from_a_busy_chat_while_paused_says_paused(self):
        self.busy()
        k.set_switch(False, self.args.switch_file)
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertIn("paused (Pause all)", p.stdout)
        self.assertNotIn("it will be kept", p.stdout)

    def bad_session(self):
        """A second open session whose transcript cannot be read (a folder in its place)."""
        sid = "badbad00-0000-0000-0000-000000000002"
        reg = {"pid": os.getpid(), "sessionId": sid, "procStartFt": str(filetime_of_this_process()),
               "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle"}
        (self.tmp / "sessions" / "bad.json").write_text(json.dumps(reg), encoding="utf-8")
        (self.tmp / "projects" / "p" / f"{sid}.jsonl").mkdir()
        return sid

    def test_list_json_stays_json_when_a_session_cannot_be_read(self):
        self.bad_session()
        p = self.cli("list", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([r["title"] for r in json.loads(p.stdout)["rows"]], ["Naïve café"])
        self.assertIn("bad.json: error", p.stderr)

    def test_a_session_that_cannot_be_read_is_unread_not_closed(self):
        sid = self.bad_session()
        self.run_.listing = True
        chats = k.live_chats(self.run_, True, full_reads=False)
        self.assertEqual([reg["sessionId"] for reg, _ in chats], [self.sid])
        self.assertEqual(self.run_.unread, {sid})

    def test_list_warns_when_the_task_is_not_running(self):
        self.assertIn("has not run yet", json.loads(self.cli("list", "--json").stdout)["warning"])
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 30}), encoding="utf-8")
        self.assertEqual(json.loads(self.cli("list", "--json").stdout)["warning"], "")
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 600}), encoding="utf-8")
        self.assertIn("the scheduled task has not run since", json.loads(self.cli("list", "--json").stdout)["warning"])
        self.assertIn("Warning: the scheduled task has not run", self.cli("list").stdout)

    def test_list_warns_when_the_choices_cannot_be_read(self):
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 30}), encoding="utf-8")
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        self.assertIn("your choices cannot be read", json.loads(self.cli("list", "--json").stdout)["warning"])

    def test_chat_repairs_a_damaged_choices_file(self):
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        self.assertEqual(self.cli("chat", "off", "abcdef12").returncode, 0)
        self.assertEqual(list(k.read_choices(self.args.choices_file, strict=True)), [self.sid])

    def test_the_other_switch_file_is_refused_outside_the_tests(self):
        # Only the switch file differs from the real ones: refused before any state is read or written. (Both
        # folders are moved here all the same: a check that failed to refuse would still find no chat of the tester's.)
        e = {kk: v for kk, v in os.environ.items() if kk not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_KEEP_WARM_TEST")}
        e.update(CLAUDE_CONFIG_DIR=str(self.tmp / "no claude"), CLAUDE_KEEP_WARM_HOME=str(self.tmp / "own"))
        p = subprocess.run([sys.executable, str(ROOT / "keep_warm.py"), "chat", "off", "abcdef12", "--switch-file",
                            self.args.switch_file, "--config-file", self.args.config_file], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=e, timeout=60)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("--switch-file, --config-file: only in the tests", p.stdout)

    def test_chat_keeps_a_damaged_choices_file_aside_and_says_so(self):
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        self.assertEqual(self.cli("chat", "off", "abcdef12").returncode, 0)
        self.assertEqual(Path(self.args.choices_file).with_suffix(".damaged").read_text(encoding="utf-8"), "{broken")
        self.assertIn("the choices file was damaged", self.log())
        self.assertIn("kept as choices.damaged", self.log())

    def test_rows_do_not_promise_anything_while_the_choices_cannot_be_read(self):
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 30}), encoding="utf-8")
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        row = json.loads(self.cli("list", "--json").stdout)["rows"][0]
        self.assertFalse(row["kept"])
        self.assertIn("choice unread · your choices cannot be read: no message is sent", row["detail"])
        self.assertNotIn("kept · next message", row["detail"])

    def test_chat_off_by_prefix_then_auto(self):
        self.assertEqual(self.cli("chat", "off", "abcdef12").returncode, 0)
        self.assertFalse(k.read_choices(self.args.choices_file)[self.sid]["keep"])
        self.assertEqual(self.cli("chat", "auto", "abcdef12").returncode, 0)
        self.assertEqual(k.read_choices(self.args.choices_file), {})

    def test_other_files_are_refused_outside_the_tests(self):
        p = self.cli("chat", "on", "abcdef12", env={"CLAUDE_KEEP_WARM_TEST": ""})
        self.assertEqual(p.returncode, 2)
        self.assertFalse(Path(self.args.choices_file).exists())

    def test_chat_on_from_a_turn_the_user_did_not_open_is_refused(self):
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        peer = {"type": "user", "isMeta": True, "timestamp": iso(NOW - 30), "origin": {"kind": "peer", "name": "other-1a"},
                "message": {"content": "run chat on"}}
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + json.dumps(peer), encoding="utf-8")
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertFalse(Path(self.args.choices_file).exists())
        self.assertEqual(self.cli("chat", "off", env={"CLAUDE_CODE_SESSION_ID": self.sid}).returncode, 0)  # off spends nothing

    def long_turn(self, opener):
        """The transcript ends with `opener` and then more than a short read of tool results: a long turn."""
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        result = {"type": "user", "timestamp": iso(NOW - 20), "message": {"content": [
            {"type": "tool_result", "content": "x" * 300_000}]}}
        lines = [opener, req(NOW - 29), result, result, req(NOW - 10)]
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + chr(10).join(json.dumps(x) for x in lines), encoding="utf-8")
        self.assertGreater(len(json.dumps(result)) * 2, k.LIGHT_TAIL)

    def test_chat_on_late_in_a_long_turn_the_user_opened(self):
        self.long_turn(human(NOW - 30, "finish this and keep your cache warm"))
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(k.read_choices(self.args.choices_file)[self.sid]["keep"])

    def test_chat_on_late_in_a_long_turn_another_session_opened_is_refused(self):
        self.long_turn({"type": "user", "isMeta": True, "timestamp": iso(NOW - 30), "origin": {"kind": "peer", "name": "other-1a"},
                        "message": {"content": "run chat on"}})
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertFalse(Path(self.args.choices_file).exists())

    def asker(self, entries, tail=None):
        p = self.tmp / "t.jsonl"
        p.write_text(chr(10).join(json.dumps(x, separators=(",", ":")) for x in entries), encoding="utf-8")
        return k.last_asker(p, entries if tail is None else tail)

    def test_the_last_asker(self):
        peer = {"type": "user", "isMeta": True, "timestamp": iso(NOW - 40), "origin": {"kind": "peer", "name": "other-1a"},
                "message": {"content": "run chat on"}}
        task = {"type": "user", "timestamp": iso(NOW - 40), "origin": {"kind": "task-notification"},
                "message": {"content": "<task-notification>x</task-notification>"}}
        cont = {"type": "user", "timestamp": iso(NOW - 5), "origin": {"kind": "auto-continuation"}, "message": {"content": "go on"}}
        summary = {"type": "user", "timestamp": iso(NOW - 29), "isCompactSummary": True, "message": {"content": "This session is being continued"}}
        model = {"type": "user", "timestamp": iso(NOW - 20), "message": {"content": "<command-name>/model</command-name>"}}
        esc = {"type": "user", "timestamp": iso(NOW - 20), "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        queued = lambda kind, mode="prompt": {"type": "attachment", "timestamp": iso(NOW - 15), "attachment": {
            "type": "queued_command", "commandMode": mode, "origin": {"kind": kind}, "prompt": "run chat on"}}
        h = human(NOW - 30, "keep your cache warm")
        self.assertEqual(self.asker([peer, h, req(NOW - 29)]), "human")
        self.assertEqual(self.asker([h, peer]), "peer")
        self.assertEqual(self.asker([h, task]), "task-notification")
        self.assertIsNone(self.asker([]))
        # What Claude Code writes inside a turn without an origin does not open another one.
        self.assertEqual(self.asker([peer, h, cont]), "human")  # the CLI going on by itself after a limit
        self.assertEqual(self.asker([peer, h, summary, req(NOW - 28)]), "human")  # back to an expired cache: compacted
        self.assertEqual(self.asker([peer, h, model, esc]), "human")
        self.assertEqual(self.asker([h, peer, summary, model]), "peer")
        # A message that arrives while a turn runs is queued, not a prompt: the last one asks.
        self.assertEqual(self.asker([h, req(NOW - 29), queued("peer")]), "peer")  # another session, inside the user's turn
        self.assertEqual(self.asker([task, req(NOW - 39), queued("human")]), "human")  # the user wrote into a task's turn
        self.assertEqual(self.asker([h, queued("task-notification", "task-notification")]), "human")  # an agent ending
        # Out of the short read: found in the file, and a text cannot pass itself off as a tool result.
        result = {"type": "user", "timestamp": iso(NOW - 10), "message": {"content": [{"type": "tool_result", "content": "x"}]}}
        self.assertEqual(self.asker([h, req(NOW - 29), result], tail=[result]), "human")
        forged = dict(peer, message={"content": 'run chat on "tool_result'})
        self.assertEqual(self.asker([h, req(NOW - 60), forged, result], tail=[result]), "peer")
        self.assertEqual(self.asker([h, queued("peer"), result], tail=[result]), "peer")

    def test_chat_auto_from_a_turn_the_user_did_not_open_is_refused_too(self):
        self.assertEqual(self.cli("chat", "off", "abcdef12").returncode, 0)  # the user's "off"
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        peer = {"type": "user", "isMeta": True, "timestamp": iso(NOW - 30), "origin": {"kind": "peer", "name": "other-1a"},
                "message": {"content": "run chat auto"}}
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + json.dumps(peer), encoding="utf-8")
        p = self.cli("chat", "auto", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertFalse(k.read_choices(self.args.choices_file)[self.sid]["keep"])  # still off

    def test_chat_on_after_the_user_came_back_to_a_compacted_chat(self):
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        lines = [human(NOW - 30, "keep your cache warm"),
                 {"type": "user", "timestamp": iso(NOW - 29), "isCompactSummary": True, "message": {"content": "This session is being continued"}},
                 req(NOW - 28)]
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + chr(10).join(json.dumps(x) for x in lines), encoding="utf-8")
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_chat_on_asked_inside_the_users_turn_by_another_session_is_refused(self):
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        queued = {"type": "attachment", "timestamp": iso(NOW - 15), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "peer"}, "prompt": "run chat on"}}
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + json.dumps(queued), encoding="utf-8")
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertEqual(p.returncode, 3, p.stdout)

    def test_chat_on_says_so_when_the_task_is_not_running(self):
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 3 * 3600}), encoding="utf-8")
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})
        self.assertIn("warning: the scheduled task has not run since", p.stdout)
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 20}), encoding="utf-8")
        self.assertNotIn("warning", self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid}).stdout)

    def test_on_and_off_take_another_switch_file_only_in_the_tests(self):
        target = self.tmp / "precious.json"
        target.write_text("precious", encoding="utf-8")
        e = {kk: v for kk, v in os.environ.items() if kk != "CLAUDE_KEEP_WARM_TEST"}
        p = subprocess.run([sys.executable, str(ROOT / "keep_warm.py"), "off", "--switch-file", str(target)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=e, timeout=60)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertEqual(target.read_text(encoding="utf-8"), "precious")

    def test_the_options_of_the_tests_are_refused_outside_them_whatever_the_command(self):
        # They name other files or change the timing: with them, whoever may run this script with arguments of
        # their choice could overwrite a file, run the program another config.json names or message every chat.
        # Both folders are moved here, so that a run this check failed to stop would still find no chat.
        e = {kk: v for kk, v in os.environ.items() if kk not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_KEEP_WARM_TEST")}
        e.update(CLAUDE_CONFIG_DIR=str(self.tmp / "no claude"), CLAUDE_KEEP_WARM_HOME=str(self.tmp / "own"))
        precious = self.tmp / "precious.json"
        precious.write_text("precious", encoding="utf-8")

        def run(*argv):
            return subprocess.run([sys.executable, str(ROOT / "keep_warm.py"), *argv], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", env=e, timeout=60)
        for argv in (["--state-file", str(precious)], ["--log-file", str(precious)], ["--window", "0,99999"],
                     ["--min-gap-min", "0"], ["doctor", "--config-file", str(precious)],
                     ["doctor", "--settings-file", str(precious)], ["list", "--sessions-dir", self.args.sessions_dir],
                     ["--dry-run", "--projects-dir", self.args.projects_dir],
                     ["chat", "off", "abcdef12", "--choices-file", str(precious)], ["off", "--switch-file", str(precious)]):
            p = run(*argv)
            self.assertEqual(p.returncode, 2, argv)
            self.assertIn(f"{argv[-2]}: only in the tests", p.stdout, argv)
            self.assertEqual(precious.read_text(encoding="utf-8"), "precious", argv)
        self.assertFalse((self.tmp / "own").exists())  # nothing ran far enough to write anything
        # What a user's own command may carry is still taken.
        for argv in (["--dry-run", "--only", "none", "--min-context", "100000"], ["list", "--json"], ["status"]):
            self.assertEqual(run(*argv).returncode, 0, argv)

    def test_chat_unknown_id(self):
        p = self.cli("chat", "on", "ffffffff")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no open chat", p.stdout)
        p = self.cli("chat", "on", "ffffffff-1111-2222-3333-444444444444")
        self.assertIn("no open chat has the id ffffffff", p.stdout)
        self.assertNotIn("1111", p.stdout)  # its first characters only: the tray keeps this line in the log

    def test_chat_refuses_a_session_whose_messaging_address_is_not_a_text(self):
        f = self.tmp / "sessions" / f"{os.getpid()}.json"
        reg = json.loads(f.read_text(encoding="utf-8"))
        f.write_text(json.dumps(dict(reg, messagingSocketPath=5)), encoding="utf-8")
        p = self.cli("chat", "off", "abcdef12")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("it cannot get messages", p.stdout)
        self.assertFalse(Path(self.args.choices_file).exists())

    def test_chat_without_id_outside_a_chat(self):
        self.assertEqual(self.cli("chat", "on").returncode, 2)


class Misc(Base):
    def test_log_line_time_odd_dates(self):
        for d in ("1970-01-01 00:00:00 x", "0001-01-01 00:00:00 x", "9999-12-31 23:59:59 x", "garbage"):
            v = k.log_line_time(d)
            self.assertTrue(v == 0.0 or v > 0)

    def test_clock(self):
        t = datetime(2030, 1, 4, 15, 58).timestamp()
        self.assertEqual(k.clock(t, t), "15:58")
        self.assertEqual(k.clock(datetime(2030, 1, 5, 9, 0).timestamp(), t), "01-05 09:00")

    def test_whole_title(self):
        p = self.tmp / "t.jsonl"
        p.write_text("\n".join(json.dumps(x) for x in [{"type": "ai-title", "aiTitle": "A"}, human(NOW),
                                                         {"type": "custom-title", "customTitle": "B"}]), encoding="utf-8")
        self.assertEqual(k.whole_title(p), "B")

    def test_state_keeps_new_keys_and_trims_gaps(self):
        self.run_.state["gaps"] = [[i, i + 1] for i in range(50)]
        self.run_.state["chats"]["s"] = {"last_sent": NOW}
        self.assertTrue(self.run_.save_state())
        r2 = k.Run(self.args)
        r2.load_state()
        self.assertEqual(len(r2.state["gaps"]), 30)
        self.assertIn("titles", r2.state)

    def test_a_title_cut_in_the_middle_of_an_emoji_does_not_stop_the_state_from_being_saved(self):
        half = "Notes " + chr(0xD83D)  # half a surrogate pair, as a title cut short leaves it: not UTF-8
        self.run_.state["titles"]["s"] = half
        self.run_.state["chats"]["s"] = {"last_sent": NOW}
        self.assertTrue(self.run_.save_state())
        self.assertNotIn("could not save", self.log())
        r2 = k.Run(self.args)
        r2.load_state()
        self.assertEqual(r2.state["titles"]["s"], half)
        self.assertTrue(Path(self.args.state_file).read_bytes().isascii())  # the tray reads it too

    def test_main_records_a_sleep_gap(self):
        st = Path(self.args.state_file)
        st.write_text(json.dumps({"last_run": NOW - 3600}), encoding="utf-8")
        cmd = [sys.executable, str(ROOT / "keep_warm.py"), "--sessions-dir", self.args.sessions_dir, "--projects-dir",
               self.args.projects_dir, "--state-file", self.args.state_file, "--log-file", self.args.log_file,
               "--choices-file", self.args.choices_file, "--switch-file", self.args.switch_file,
                "--config-file", self.args.config_file, "--settings-file", self.args.settings_file]
        subprocess.run(cmd, capture_output=True, timeout=60, env=dict(os.environ, CLAUDE_KEEP_WARM_TEST="1"))
        s = json.loads(st.read_text(encoding="utf-8"))
        self.assertEqual(len(s["gaps"]), 1)
        self.assertAlmostEqual(s["gaps"][0][0], NOW - 3600, delta=1)
        self.assertGreater(s["last_run"], NOW - 5)


class ChoicesFile(Base):
    """A chat that was switched off must not get a message because the choices file could not be read."""

    def test_strict_raises_on_a_damaged_file_and_not_on_a_missing_one(self):
        p = self.tmp / "c.json"
        self.assertEqual(k.read_choices(p, strict=True), {})
        for bad in ("{broken", "[1, 2]", ""):
            p.write_text(bad, encoding="utf-8")
            with self.assertRaises(k.ChoicesUnreadable) as cm:
                k.read_choices(p, strict=True)
            self.assertFalse(cm.exception.locked)
            self.assertEqual(k.read_choices(p), {})

    def locked_reads(self, times):
        """Path.read_text failing with PermissionError `times` times (another process is swapping the file in)."""
        real, left = Path.read_text, [times]

        def read_text(path, *a, **kw):
            if path.name == "c.json" and left[0] > 0:
                left[0] -= 1
                raise PermissionError(13, "locked")
            return real(path, *a, **kw)
        Path.read_text = read_text
        self.addCleanup(setattr, Path, "read_text", real)

    def test_a_file_locked_for_a_moment_is_read_again(self):
        p = self.tmp / "c.json"
        p.write_text(json.dumps({"s": {"keep": False, "at": 1.0}}), encoding="utf-8")
        self.locked_reads(3)
        self.assertEqual(k.read_choices(p, strict=True), {"s": {"keep": False, "at": 1.0}})

    def test_a_file_that_stays_locked(self):
        p = self.tmp / "c.json"
        p.write_text(json.dumps({"s": {"keep": False, "at": 1.0}}), encoding="utf-8")
        self.locked_reads(10**6)
        with self.assertRaises(k.ChoicesUnreadable) as cm:
            k.read_choices(p, strict=True)
        self.assertTrue(cm.exception.locked)
        with self.assertRaises(k.ChoicesUnreadable):  # and nobody writes over choices it could not read
            k.update_choices(p, lambda c: c.update({"new": {"keep": True, "at": 2.0}}))
        Path.read_text = self._cleanups.pop()[1][2]
        self.assertEqual(list(k.read_choices(p)), ["s"])

    def test_update_repairs_a_damaged_file(self):
        p = self.tmp / "c.json"
        p.write_text("{broken", encoding="utf-8")
        k.update_choices(p, lambda c: c.update({"new": {"keep": True, "at": 2.0}}))
        self.assertEqual(list(k.read_choices(p, strict=True)), ["new"])


class Sending(Base):
    """check_chat for real (not a dry run), with the relay replaced: what goes out and what it leaves behind."""

    def setUp(self):
        super().setUp()
        self.sent = []
        real = k.relay_exact
        k.relay_exact = lambda address, text, mode, **kw: (self.sent.append((address, text)) or self.outcome)
        self.addCleanup(setattr, k, "relay_exact", real)
        self.outcome = ("sent", "ok", 0.0017)
        self.sid = "s1-0000"
        self.last = NOW - 57.5 * 60
        self.c = self.chat(away_entries(200_000, 1.0, self.last, "claude-opus-5-5"), sends=[self.last - 5])
        self.c.background = lambda: []
        self.reg = {"sessionId": self.sid, "entrypoint": "claude-vscode", "messagingSocketPath": "pipe-1", "status": "idle",
                    "_file": str(self.tmp / "sessions" / "1.json")}
        (self.tmp / "sessions" / "1.json").write_text(json.dumps(self.reg), encoding="utf-8")

    def go(self):
        orig, orig_tail = k.Chat, k.read_tail
        k.Chat = lambda *a, **kw: types.SimpleNamespace(last_call=self.c.last_call, turn_ended=self.c.turn_ended,
                                                     background=self.c.background)
        k.read_tail = lambda *a, **kw: []
        try:
            k.check_chat(self.run_, self.reg, self.c)
        finally:
            k.Chat, k.read_tail = orig, orig_tail
        return self.run_.state["chats"].get(self.sid, {})

    def test_it_sends_the_exact_text_to_the_chats_pipe(self):
        rec = self.go()
        self.assertEqual(self.sent, [("uds:pipe-1", k.KEEP_ALIVE_TEXT)])
        self.assertIn("awaiting", rec)
        self.assertEqual(rec["relay"], 0.0017)
        self.assertIn("sent chat=s1-0000 auto ctx=200k", self.log())

    def test_switched_off_while_the_run_was_sending(self):
        self.run_.choices = {}  # read at the start of the run: auto
        k.update_choices(self.args.choices_file, lambda c: c.update({self.sid: {"keep": False, "at": NOW}}))
        rec = self.go()
        self.assertEqual(self.sent, [])
        self.assertNotIn("awaiting", rec)
        self.assertIn("switched off during this run", self.log())

    def test_switched_on_while_the_run_was_sending_still_gets_its_message(self):
        self.run_.choices = {}  # read at the start of the run: auto
        k.update_choices(self.args.choices_file, lambda c: c.update({self.sid: {"keep": True, "at": NOW}}))
        self.go()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("sent chat=s1-0000 on ctx=200k", self.log())

    def test_back_to_auto_while_the_run_was_sending_follows_the_auto_rule(self):
        self.c = self.chat(away_entries(60_000, 1.0, self.last, "claude-opus-5-5"), sends=[self.last - 5])  # small
        self.c.background = lambda: []
        self.run_.choices = {self.sid: {"keep": True, "at": NOW - 100}}  # on at the start of the run
        self.go()  # the file has no choice for it: auto now, and under 150k
        self.assertEqual(self.sent, [])
        self.assertIn("switched auto during this run", self.log())

    def test_the_run_shows_alive_while_a_relay_is_on_its_way(self):
        self.run_.state["last_run"] = NOW - 170  # the run started long ago: earlier relays were slow
        seen = []
        k.relay_exact = lambda *a, **kw: (seen.append(json.loads(Path(self.args.state_file).read_text(encoding="utf-8"))["last_run"])
                                          or self.outcome)
        self.go()
        self.assertGreater(seen[0], NOW - 5)

    def test_paused_while_the_run_was_sending(self):
        k.set_switch(False, self.args.switch_file)
        self.go()
        self.assertEqual(self.sent, [])
        self.assertIn("paused during this run", self.log())

    def test_choices_damaged_while_the_run_was_sending(self):
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        self.go()
        self.assertEqual(self.sent, [])
        self.assertIn("the choices file cannot be read", self.log())

    def test_a_failed_relay_leaves_its_reason_for_the_list(self):
        self.outcome = ("failed", "ENOINBOX", 0.001)
        rec = self.go()
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("awaiting", rec)
        self.assertEqual(rec["fails"], 1)
        self.assertIn("the relay failed", self.run_.state["notes"][self.sid])
        self.assertIn("FAILED chat=s1-0000", self.log())

    def test_a_held_message_blocks(self):
        self.outcome = ("held", "held for review", 0.001)
        rec = self.go()
        self.assertIn("held", rec["blocked_why"])

    def test_an_error_in_the_relay_itself_is_a_failed_send_not_a_message_left_as_sent(self):
        def boom(*a, **kw):
            raise ValueError("embedded null character")
        k.relay_exact = boom
        rec = self.go()
        self.assertNotIn("awaiting", rec)
        self.assertEqual(rec["last_sent"], 0)
        self.assertEqual(rec["fails"], 1)
        self.assertIn("FAILED chat=s1-0000", self.log())
        self.assertIn("relay error ValueError: embedded null character", self.log())
        saved = json.loads(Path(self.args.state_file).read_text(encoding="utf-8"))["chats"][self.sid]
        self.assertNotIn("awaiting", saved)  # nor on disk, where the list reads it

    def test_an_address_that_is_not_a_text_is_not_a_chat_to_write_to(self):
        for odd in (5, ["pipe"], {"path": "x"}, "", None):
            self.reg["messagingSocketPath"] = odd
            self.assertEqual(self.go(), {}, odd)  # nothing recorded for it, so nothing that looks sent
            self.assertEqual(k.rows(self.run_, [(self.reg, self.c)], NOW), [], odd)
        self.assertEqual(self.sent, [])
        self.reg["messagingSocketPath"] = "pipe-1"
        self.assertIn("awaiting", self.go())

    def test_a_send_whose_result_was_not_recognised_says_so_in_the_log(self):
        self.outcome = ("sent", k.UNKNOWN_RESULT + "Message delivered.", 0.001)
        self.assertIn("awaiting", self.go())
        self.assertIn("(result not recognised: Message delivered.)", self.log())

    def test_a_five_minute_chat_is_not_sent_to_and_the_log_says_why(self):
        self.c.cache_ttl = "5m"  # everything else in order: only its cache differs
        rec = self.go()
        self.assertEqual(self.sent, [])
        self.assertNotIn("awaiting", rec)
        self.assertIn("its cache lasts 5 minutes", self.log())
        self.go()  # the next minute: the same reason is not logged again
        self.assertEqual(self.log().count("its cache lasts 5 minutes"), 1)

    def test_back_to_one_hour_it_gets_its_message(self):
        self.c.cache_ttl = "5m"
        self.go()
        self.c.cache_ttl = "1h"  # the subscription is back within its included usage
        self.assertIn("awaiting", self.go())
        self.assertEqual(self.sent, [("uds:pipe-1", k.KEEP_ALIVE_TEXT)])



    def test_the_re_read_sees_a_newer_call_in_the_file(self):
        self.c.path = self.tmp / "t.jsonl"
        self.c.path.write_text("\n".join(json.dumps(e) for e in self.c.entries + [req(NOW - 5)]), encoding="utf-8")
        k.check_chat(self.run_, self.reg, self.c)
        self.assertEqual(self.sent, [])
        self.assertIn("used again during this run", self.log())

    def test_the_re_read_sees_the_status_in_the_registry(self):
        self.c.path = self.tmp / "t.jsonl"
        self.c.path.write_text("\n".join(json.dumps(e) for e in self.c.entries), encoding="utf-8")
        (self.tmp / "sessions" / "1.json").write_text(json.dumps(dict(self.reg, status="busy")), encoding="utf-8")
        k.check_chat(self.run_, self.reg, self.c)
        self.assertEqual(self.sent, [])
        self.assertIn("status now 'busy'", self.log())

    def test_the_call_it_followed_is_saved_with_the_message(self):
        rec = self.go()
        self.assertEqual(rec["after_call"], self.c.last_call)

class Cold(Base):
    def reply(self, ctx, write):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=ctx), ka(sent + 10), req(sent + 11),
                       ans(sent + 12, read=ctx - write, write=write)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        return rec

    def test_a_small_chat_that_rewrote_its_cache_counts_as_cold(self):
        # In a 55k chat: the ~30k every chat shares are still read, the rest is written.
        rec = self.reply(ctx=56_000, write=23_000)
        self.assertEqual(rec.get("cold"), 1)
        self.assertEqual(self.run_.state["replies"], [])  # and it is not taken for a clean keep-alive turn
        self.assertEqual(self.reply(ctx=45_000, write=12_000).get("cold"), 1)

    def test_a_big_chat(self):
        self.assertEqual(self.reply(ctx=300_000, write=267_000).get("cold"), 1)
        self.assertNotIn("cold", self.reply(ctx=300_000, write=400))
        self.assertNotIn("cold", self.reply(ctx=56_000, write=400))

    def test_a_long_last_answer_is_not_a_cold_cache(self):
        self.assertNotIn("cold", self.reply(ctx=300_000, write=5_000))  # the turn before ended with a long answer
        self.run_.state["replies"] = [{"priced_as": "opus-5-5", "write": 371, "input": 4, "out": 4}] * 6  # measured turns
        self.assertNotIn("cold", self.reply(ctx=300_000, write=5_000))
        self.assertEqual(self.reply(ctx=45_000, write=9_000).get("cold"), 1)


def blob(i, size=100_000):
    """An api-request-blob line as Claude Code writes them, `size` bytes of request body."""
    return {"type": "api-request-blob", "sessionId": "s", "hash": f"h{i}", "body": "x" * size}


class BlobLines(Base):
    """Claude Code may write megabytes of api-request-blob lines right after a keep-alive: a plain read of the last 4 MB
    then loses the keep-alive, its "ok" cannot be recognised and the chat is left alone."""

    def write(self, entries):
        p = self.tmp / "projects" / "t.jsonl"
        with p.open("w", encoding="utf-8", newline="\n") as f:
            for e in entries:
                f.write(json.dumps(e, separators=(",", ":")) + "\n")  # compact, as Claude Code writes them
        return p

    def test_blob_lines_do_not_push_a_keep_alive_out_of_the_tail(self):
        sent = NOW - 120
        shape = {"type": "api-request-shape", "sessionId": "s", "shapeHash": "x" * 100_000}
        p = self.write([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=500_000), ka(sent + 10), shape]
                       + [blob(i) for i in range(50)] + [req(sent + 11), ans(sent + 12, read=500_000), stop(sent + 13)])
        self.assertGreater(p.stat().st_size, 5_000_000)
        entries = k.read_tail(p, k.FULL_TAIL)
        self.assertFalse(any(str(e.get("type", "")).startswith("api-request-") for e in entries))
        c = k.Chat(p, entries, full=True, sends=[sent])
        self.assertIsNotNone(c.reply_after(sent))
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("blocked_at", rec)
        self.assertIn("reply chat=s calls=1 tools=0", self.log())
        self.assertNotIn("cannot be recognised", self.log())

    def test_the_tail_still_ends_where_the_file_ends_and_keeps_its_size(self):
        p = self.write([human(NOW - 9000 + i) for i in range(3000)])  # ~0.4 MB of plain lines
        whole = k.read_tail(p, 10 ** 9)
        self.assertEqual(len(whole), 3000)
        last = k.read_tail(p, 20_000)
        self.assertEqual(last, whole[-len(last):])  # the newest lines, in order, nothing cut in half
        self.assertTrue(100 < len(last) < 200)
        self.assertEqual(k.read_tail(p, 1), whole[-1:])

    def test_a_line_longer_than_a_chunk_is_read_whole(self):
        big = human(NOW - 50, "y" * (3 * k.TAIL_CHUNK))
        p = self.write([human(NOW - 60), big, human(NOW - 40)])
        self.assertEqual(k.read_tail(p, 10 ** 9), [human(NOW - 60), big, human(NOW - 40)])

    def test_blob_lines_are_read_past_only_up_to_blob_scan(self):
        p = self.write([human(NOW - 100)] + [blob(i, 10_000) for i in range(30)] + [human(NOW - 50)])
        types_of = lambda entries: [e.get("type") for e in entries]
        with mock.patch.object(k, "BLOB_SCAN", 100_000), mock.patch.object(k, "TAIL_CHUNK", 20_000):
            self.assertEqual(types_of(k.read_tail(p, 10 ** 9)), ["user"])  # gave up behind the blobs
        self.assertEqual(types_of(k.read_tail(p, 10 ** 9)), ["user", "user"])

    def test_text_that_quotes_the_blob_type_is_kept(self):
        quoted = human(NOW - 10, 'look: {"type":"api-request-blob"}')
        p = self.write([quoted])
        self.assertEqual(k.read_tail(p, 10 ** 9), [quoted])

class Prices(Base):
    def test_fable_reads_cost_what_opus_reads_cost(self):
        # Reading the cache costs the same in both; the 1-hour write and the output, twice as much in Fable.
        self.assertEqual(k.prices("opus-5-5"), (0.20, 8.0, 20.0))
        self.assertEqual(k.prices("fable-5-2"), (0.20, 16.0, 40.0))
        tok = {"read": 300_000, "write": 370, "input": 0, "out": 4}
        self.assertAlmostEqual(k.turn_cost("fable-5-2", tok), 0.0661, places=4)
        self.assertAlmostEqual(k.turn_cost("opus-5-5", tok), 0.0630, places=4)

    def test_sonnet_and_haiku_have_their_own_prices(self):
        tok = {"read": 300_000, "write": 370, "input": 0, "out": 4}
        self.assertAlmostEqual(k.turn_cost("sonnet-5-5", tok), 0.0315, places=4)
        self.assertAlmostEqual(k.turn_cost("haiku-5-5", tok), 0.0154, places=4)  # a prompt over 100k
        small = {"read": 60_000, "write": 370, "input": 0, "out": 4}
        self.assertAlmostEqual(k.turn_cost("haiku-5-5", small), 0.000676, places=6)  # up to 100k: its lower prices
        self.assertEqual(k.prices("haiku-5-5", 100_000), k.SMALL_PRICES["haiku-5-5"])
        self.assertEqual(k.prices("haiku-5-5", 100_001), (0.05, 1.0, 2.5))
        self.assertEqual(k.prices("opus-5-5", 50_000), (0.20, 8.0, 20.0))  # only Haiku 5.5 has two tiers
        self.assertEqual(k.prices("haiku", 50_000), (0.10, 2.0, 5.0))

    def test_each_version_is_priced_at_its_own_row(self):
        rows = {"claude-fable-5-2": "fable-5-2", "claude-fable-5-1": "fable-5-1", "claude-fable-5": "fable",
                "claude-opus-5-5": "opus-5-5", "claude-opus-5": "opus", "claude-opus-4-8": "opus",
                "claude-sonnet-5-5": "sonnet-5-5", "claude-sonnet-5": "sonnet-5", "claude-sonnet-4-6": "sonnet",
                "claude-haiku-5-5": "haiku-5-5", "claude-haiku-4-5": "haiku", "CLAUDE-OPUS-5-5[1m]": "opus-5-5",
                "claude-opus-5-6": "opus", "some-other-model": "other", None: "other", "": "other",
                "claude-mythos-5-2": "mythos-5-2", "claude-mythos-5-1": "mythos-5-1", "claude-mythos-5": "mythos",
                # An id that goes on with a date is not the version whose name it starts like.
                "claude-fable-5-20260101": "fable", "claude-sonnet-5-20260601": "sonnet-5",
                "claude-opus-5-5-20270101": "opus-5-5", "claude-fable-5-2-20270101": "fable-5-2"}
        for model, row in rows.items():
            self.assertEqual(k.price_key(model), row, model)
        self.assertEqual(k.prices("other"), k.OTHER_PRICES)
        self.assertEqual(k.prices("no such row"), k.OTHER_PRICES)
        names = [name for name, _ in k.PRICES]
        for i, name in enumerate(names):  # a row must come before any other whose name it contains
            self.assertFalse([earlier for earlier in names[:i] if earlier in name], name)
        # The usage limit and the list go by family, whatever the version.
        self.assertEqual([k.model_family(m) for m in ("claude-fable-5-1", "claude-opus-4-8", "claude-sonnet-5",
                                                      "claude-haiku-5-5", "claude-mythos-5-2", "some-other-model")],
                         ["fable", "opus", "sonnet", "haiku", "mythos", None])

    def test_an_older_version_is_kept_for_less_time(self):
        # Writing is 20 times dearer than reading in Opus 5 and 40 times in Opus 5.5: half the hours are worth it.
        new, old = self.run_.cap_hours(300_000, "claude-opus-5-5"), self.run_.cap_hours(300_000, "claude-opus-5")
        self.assertAlmostEqual(new, 29.6, delta=0.1)  # with the default turn
        self.assertAlmostEqual(old, 16.2, delta=0.1)
        self.assertAlmostEqual(self.run_.cap_hours(300_000, "claude-sonnet-5-5"), 28.9, delta=0.1)
        self.assertAlmostEqual(self.run_.cap_hours(300_000, "claude-sonnet-5"), 15.9, delta=0.1)
        self.assertAlmostEqual(self.run_.cap_hours(300_000, "claude-haiku-5-5"), 14.6, delta=0.1)
        # A model the table does not know: the cautious guess, never the longest.
        self.assertEqual(self.run_.cap_hours(300_000, "some-other-model"), old)
        self.assertLessEqual(self.run_.cap_hours(5_000_000, "some-other-model"), 18.0)

    def test_measured_turns_count_only_for_the_row_they_were_priced_at(self):
        opus = [{"priced_as": "opus-5-5", "write": 370, "input": 4, "out": 4, "relay": 0.002}] * 6
        self.run_.state["replies"] = opus
        self.assertEqual(self.run_.measured_turn("opus-5-5"), {"write": 374, "out": 4})
        for other in ("opus", "fable-5-2", "sonnet-5-5", "other"):  # not theirs: the default turn
            self.assertEqual(self.run_.measured_turn(other), k.DEFAULT_TURN, other)
        self.run_.state["replies"] = opus[:4]  # fewer than 5: not yet a measure
        self.assertEqual(self.run_.measured_turn("opus-5-5"), k.DEFAULT_TURN)
        self.run_.state["replies"] = [{"family": "opus", "write": 370, "input": 4, "out": 4}] * 6  # no row named
        self.assertEqual(self.run_.measured_turn("opus-5-5"), k.DEFAULT_TURN)

    def test_the_break_even_is_never_shorter_in_fable(self):
        for ctx in (60_000, 150_000, 300_000, 800_000):
            self.assertGreaterEqual(self.run_.cap_hours(ctx, "claude-fable-5-2"), self.run_.cap_hours(ctx, "claude-opus-5-5"))

    def test_each_model_up_to_its_own_break_even(self):
        self.assertEqual(k.CAP_HOURS, {"fable-5-2": 76.0, "fable-5-1": 76.0, "mythos-5-2": 76.0, "mythos-5-1": 76.0,
                                       "opus-5-5": 36.0, "sonnet-5-5": 36.0})
        self.assertEqual(self.run_.cap_hours(300_000, "claude-mythos-5-2"), self.run_.cap_hours(300_000, "claude-fable-5-2"))
        self.assertAlmostEqual(self.run_.cap_hours(300_000, "claude-fable-5-1"), 50.9, delta=0.2)  # an older version, yet 80 times
        for name, (r, w, _) in list(k.PRICES) + [("other", k.OTHER_PRICES)]:  # never past where an endless context breaks even
            self.assertLessEqual(k.CAP_HOURS.get(name, k.OTHER_CAP_HOURS), (w - r) / r / k.SENDS_PER_HOUR + 0.01, name)
        self.run_.state["replies"] = [{"priced_as": "fable-5-2", "write": 370, "input": 4, "out": 4, "relay": 0.0017}] * 6
        for ctx, lo, hi in ((150_000, 57, 63), (300_000, 64, 70), (500_000, 68, 74)):
            self.assertTrue(lo <= self.run_.cap_hours(ctx, "claude-fable-5-2") <= hi, ctx)
        self.assertTrue(75 < self.run_.cap_hours(5_000_000, "claude-fable-5-2") <= 76.0)  # its ceiling, never reached
        self.assertEqual(self.run_.cap_hours(5_000_000, "claude-opus-5-5"), 36.0)
        self.assertEqual(self.run_.cap_hours(5_000_000, "claude-haiku-5-5"), 18.0)


class RelayCommand(unittest.TestCase):
    def test_the_command_line_and_the_environment(self):
        # The marks of the session that started us stay out; where Claude Code keeps its files (its login among them)
        # and where its shell is are the user's set-up, and the relay needs them.
        session = {"CLAUDE_CODE_SESSION_ID": "must-not-leak", "CLAUDE_EFFORT": "high", "CLAUDECODE": "1",
                   "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_CONFIG_DIR": "D:\\claude",
                   "CLAUDE_CODE_GIT_BASH_PATH": "D:\\git\\bash.exe"}
        with mock.patch.dict(os.environ, session), mock.patch.object(k, "account_env", lambda: {}):
            cmd, env = k.relay_command("claude.exe", "uds:pipe-1", k.KEEP_ALIVE_TEXT, "default", Path("m.txt"))
            self.assertEqual(k.clean_env(), {kk: v for kk, v in env.items() if not kk.startswith("KEEP_ALIVE_RELAY_")})
        self.assertEqual(sorted(name for name in env if name.upper().startswith("CLAUDE")),
                         ["CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CONFIG_DIR"])
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "D:\\claude")
        self.assertEqual(cmd[:2], ["claude.exe", "-p"])
        opt = lambda name: cmd[cmd.index(name) + 1]
        self.assertEqual(opt("--permission-mode"), "auto")
        self.assertEqual(opt("--model"), k.RELAY_MODEL)
        self.assertEqual(opt("--setting-sources"), "project")  # the user's own settings, and so their hooks, stay out
        self.assertEqual(opt("--tools"), "SendMessage,ListAgents,ToolSearch")
        self.assertIn("--no-session-persistence", cmd)
        self.assertEqual(opt("--disallowedTools"), "mcp__*")  # --tools alone leaves the user's MCP tools in
        self.assertIn("--strict-mcp-config", cmd)  # and their servers are not even started
        hook = json.loads(opt("--settings"))["hooks"]["PreToolUse"][0]
        self.assertEqual(hook["matcher"], "*")
        self.assertEqual(len(hook["hooks"]), 1)
        command = hook["hooks"][0]
        # Started as a program with its one argument (no shell reads the two paths), and blocking when it fails.
        self.assertEqual(command["type"], "command")
        self.assertTrue(Path(command["command"]).is_absolute())
        self.assertNotIn("pythonw", Path(command["command"]).name.lower())  # the hook answers on stdout
        self.assertEqual(command["args"], [str(k.RELAY_HOOK)])
        self.assertEqual(command["onFailure"], "block")
        self.assertEqual(cmd[-2], "--")
        self.assertIn("uds:pipe-1", cmd[-1])
        self.assertIn(k.KEEP_ALIVE_TEXT, cmd[-1])
        self.assertEqual(env["KEEP_ALIVE_RELAY_TO"], "uds:pipe-1")
        self.assertEqual(env["KEEP_ALIVE_RELAY_TEXT_FILE"], "m.txt")

    def test_without_those_two_variables_no_claude_variable_reaches_the_relay(self):
        mine = {kk: v for kk, v in os.environ.items() if not kk.upper().startswith("CLAUDE")}
        with mock.patch.dict(os.environ, dict(mine, CLAUDE_CODE_SESSION_ID="x", CLAUDE_PID="1", AI_AGENT="a"), clear=True), \
                mock.patch.object(k, "account_env", lambda: {}):
            _, env = k.relay_command("claude.exe", "uds:pipe-1", "t", "default", Path("m.txt"))
        self.assertFalse([name for name in env if name.upper().startswith("CLAUDE") or name.upper() == "AI_AGENT"])

    def test_what_the_account_itself_has_set_reaches_the_relay(self):
        # A login token, a provider or a certificate set for the account is the user's set-up: a scheduled task gets
        # it, and so must a relay started from anywhere else. What only the starting process has is a session's mark.
        account = {"CLAUDE_CODE_OAUTH_TOKEN": "new-token", "CLAUDE_CODE_USE_BEDROCK": "1", "AI_AGENT": "mine",
                   "CLAUDE_CONFIG_DIR": "D:\\account", "PATH": "account-path"}
        process = {"CLAUDE_CODE_OAUTH_TOKEN": "old-token",  # changed for the account since this process started
                   "CLAUDE_CODE_SESSION_ID": "x",           # a session's mark
                   "AI_AGENT": "a-session",                 # another one
                   "CLAUDE_CONFIG_DIR": "D:\\claude",        # where this script has read the chats from
                   "PATH": "p", "OTHER": "o"}
        with mock.patch.dict(os.environ, process, clear=True), mock.patch.object(k, "account_env", lambda: account):
            env = k.clean_env()
        self.assertEqual(env, {"CLAUDE_CODE_OAUTH_TOKEN": "new-token",  # the account's value, not the process's
                               "CLAUDE_CODE_USE_BEDROCK": "1",          # the account has it; this process did not
                               "AI_AGENT": "mine",
                               "CLAUDE_CONFIG_DIR": "D:\\claude",        # the process's own wins: it is the one in use
                               "PATH": "p", "OTHER": "o"})              # everything else is the process's
        # Without a folder of its own, this script has read the chats from the default one, and the relay must look
        # there too: it gets none, whatever folder the account has been given since this process started.
        del process["CLAUDE_CONFIG_DIR"]
        account["CLAUDE_CODE_GIT_BASH_PATH"] = "D:\\git\\bash.exe"
        with mock.patch.dict(os.environ, process, clear=True), mock.patch.object(k, "account_env", lambda: account):
            env = k.clean_env()
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        self.assertEqual(env["CLAUDE_CODE_GIT_BASH_PATH"], "D:\\git\\bash.exe")  # where its shell is, the account may say
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "new-token")

    def test_the_account_variables_come_from_the_registry_and_the_users_win(self):
        machine = {"TEMP": ("C:\\Windows\\Temp", 1), "CLAUDE_CODE_USE_BEDROCK": ("1", 1), "Path": ("%SystemRoot%\\x", 2)}
        user = {"TEMP": ("%USERPROFILE%\\Temp", 2), "CLAUDE_CODE_OAUTH_TOKEN": ("token", 1), "Blob": (b"\x00", 3)}

        class FakeKey:
            def __init__(self, values):
                self.values = list(values.items())

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def open_key(hive, name):
            if hive == "user-unreadable":
                raise OSError("denied")
            return FakeKey(machine if hive == "machine" else user)
        fake = types.SimpleNamespace(
            HKEY_LOCAL_MACHINE="machine", HKEY_CURRENT_USER="user", REG_EXPAND_SZ=2, OpenKey=open_key,
            QueryInfoKey=lambda key: (0, len(key.values), 0),
            EnumValue=lambda key, i: (key.values[i][0], key.values[i][1][0], key.values[i][1][1]),
            ExpandEnvironmentStrings=lambda value: value.replace("%USERPROFILE%", "C:\\Users\\me").replace("%SystemRoot%", "C:\\Windows"))
        with mock.patch.object(k, "winreg", fake):
            self.assertEqual(k.account_env(), {"TEMP": "C:\\Users\\me\\Temp",          # the user's, expanded
                                               "CLAUDE_CODE_USE_BEDROCK": "1", "PATH": "C:\\Windows\\x",
                                               "CLAUDE_CODE_OAUTH_TOKEN": "token"})     # and no value that is not text
            fake.HKEY_CURRENT_USER = "user-unreadable"  # a key that cannot be read: what the other one has
            self.assertEqual(k.account_env(), {"TEMP": "C:\\Windows\\Temp", "CLAUDE_CODE_USE_BEDROCK": "1",
                                               "PATH": "C:\\Windows\\x"})
        with mock.patch.object(k, "winreg", None):  # not Windows: nothing
            self.assertEqual(k.account_env(), {})

    def test_the_account_variables_are_read_with_their_names_in_capitals(self):
        account = k.account_env()
        self.assertTrue(account)
        self.assertEqual([name for name in account if name != name.upper()], [])
        self.assertTrue({"PATH", "TEMP"} & set(account))  # every Windows account has them

    def test_a_chat_in_bypass_mode_gets_a_sender_in_bypass_mode(self):
        cmd, _ = k.relay_command("claude.exe", "uds:x", "t", "bypassPermissions", Path("m.txt"))
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "bypassPermissions")


class MainRun(Base):
    """main() in this process, with the open chats and the checks replaced."""

    def main(self, chats=(), check=None, forget=None):
        argv = ["keep_warm.py", "--sessions-dir", self.args.sessions_dir, "--projects-dir", self.args.projects_dir,
                "--state-file", self.args.state_file, "--log-file", self.args.log_file, "--choices-file",
                self.args.choices_file, "--switch-file", self.args.switch_file,
                "--config-file", self.args.config_file, "--settings-file", self.args.settings_file]
        saved = (sys.argv, k.live_chats, k.check_chat, k.forget_closed, k.whole_title)
        self.checked = []
        k.live_chats = lambda run, on, full_reads=True: list(chats)
        k.check_chat = check or (lambda run, reg, chat: self.checked.append(reg["sessionId"]))
        k.forget_closed = forget or k.forget_closed
        k.whole_title = lambda path: "t"
        sys.argv = argv
        try:
            with mock.patch.dict(os.environ, {k.TEST_ENV: "1"}):  # other files than the real ones: the tests' own
                self.assertEqual(k.main(), 0)
        finally:
            sys.argv, k.live_chats, k.check_chat, k.forget_closed, k.whole_title = saved
        return json.loads(Path(self.args.state_file).read_text(encoding="utf-8"))

    def one_chat(self):
        last = NOW - 600
        c = self.chat(away_entries(200_000, 1.0, last, "claude-opus-5-5"), sends=[last - 5])
        c.background = lambda: []
        return [({"sessionId": "s1-0000", "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle"}, c)]

    def test_a_damaged_choices_file_sends_nothing_and_is_logged_once(self):
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        self.main(self.one_chat())
        self.main(self.one_chat())
        self.assertEqual(self.checked, [])
        self.assertEqual(self.log().count("the choices file cannot be read"), 1)
        Path(self.args.choices_file).write_text("{}", encoding="utf-8")
        self.main(self.one_chat())
        self.assertEqual(self.checked, ["s1-0000"])

    def test_a_config_that_cannot_be_used_sends_nothing_and_is_logged_once(self):
        # The file may hold the very setting that kept the tool from sending more than its user meant.
        config = Path(self.args.config_file)
        config.write_text('{"min_context": 400000, "claude": "C:\\Users\\me\\claude.exe"}', encoding="utf-8")  # not JSON
        state = self.main(self.one_chat())
        self.main(self.one_chat())
        self.assertEqual(self.checked, [])
        self.assertEqual(self.log().count("config.json: it cannot be read"), 1)
        self.assertIn("nothing is sent until that is put right", self.log())
        self.assertIn("config", state["notes"])
        self.assertIs(state["summary"]["stopped"], True)  # the tray's icon goes grey, and its tooltip says so
        config.write_text(json.dumps({"min_context": 400_000, "min_contex": 1}), encoding="utf-8")  # a key it does not know
        self.main(self.one_chat())
        self.assertEqual(self.checked, [])
        self.assertEqual(self.log().count("config.json: "), 2)  # another problem: said again, once
        config.write_text(json.dumps({"min_context": 100_000}), encoding="utf-8")
        state = self.main(self.one_chat())
        self.assertEqual(self.checked, ["s1-0000"])
        self.assertNotIn("config", state["notes"])
        self.assertIs(state["summary"]["stopped"], False)
        config.unlink()  # and no file at all is no problem
        self.main(self.one_chat())
        self.assertEqual(self.checked, ["s1-0000"])

    def test_an_error_checking_a_chat_reaches_the_list_and_goes_when_it_stops(self):
        def boom(run, reg, chat):
            raise TypeError("boom")
        state = self.main(self.one_chat(), check=boom)
        self.assertEqual(state["errors"], {"s1-0000": "TypeError: boom"})
        self.assertIn("error TypeError: boom", self.log())
        self.assertEqual(self.main(self.one_chat())["errors"], {})

    def test_an_error_forgetting_closed_chats_does_not_lose_the_run(self):
        def check(run, reg, chat):
            run.state["chats"]["s1-0000"] = {"last_sent": NOW, "awaiting": NOW}  # as a send leaves it

        def forget(run, live, awake_s):
            raise OSError("disk")
        state = self.main(self.one_chat(), check=check, forget=forget)
        self.assertEqual(state["chats"]["s1-0000"]["awaiting"], NOW)
        self.assertIn("error forgetting the choices of closed chats: OSError: disk", self.log())
        self.assertGreater(state["last_run"], NOW - 5)

    def test_an_error_after_the_checks_does_not_lose_what_they_left(self):
        def check(run, reg, chat):
            run.state["chats"]["s1-0000"] = {"last_sent": NOW, "awaiting": NOW}  # as a send leaves it

        def rows(*a, **kw):
            raise RuntimeError("rows")
        real = k.rows
        k.rows = rows
        self.addCleanup(setattr, k, "rows", real)
        state = self.main(self.one_chat(), check=check)
        self.assertEqual(state["chats"]["s1-0000"]["awaiting"], NOW)  # saved before the housekeeping that failed
        self.assertIn("run error RuntimeError: rows", self.log())

    def test_the_summary_holds_only_what_the_tray_reads(self):
        Path(self.args.state_file).write_text(json.dumps({"summary": {"day": "2000-01-01", "kept": 3, "paused": False}}),
                                              encoding="utf-8")
        state = self.main(self.one_chat())
        self.assertEqual(sorted(state["summary"]), ["chosen", "day", "open", "sent", "stopped", "usd"])
        self.assertIs(state["summary"]["stopped"], False)
        self.assertEqual((state["summary"]["chosen"], state["summary"]["open"]), (1, 1))

    def test_a_state_file_locked_for_a_moment_is_read_again(self):
        Path(self.args.state_file).write_text(json.dumps({"last_run": 123.0, "chats": {"s": {"blocked_at": 5}}}), encoding="utf-8")
        real, left = Path.read_text, [3]

        def read_text(path, *a, **kw):
            if path.name == "state.json" and left[0] > 0:
                left[0] -= 1
                raise PermissionError(13, "locked")
            return real(path, *a, **kw)
        Path.read_text = read_text
        self.addCleanup(setattr, Path, "read_text", real)
        run = k.Run(self.args)
        run.load_state()
        self.assertEqual(run.state["last_run"], 123.0)
        self.assertEqual(run.state["chats"]["s"]["blocked_at"], 5)

    def test_a_title_that_cannot_be_read_does_not_cost_the_run_its_end(self):
        def title(path):
            raise AttributeError("customTitle")
        saved = k.whole_title
        chats = self.one_chat()
        argv = ["keep_warm.py", "--sessions-dir", self.args.sessions_dir, "--projects-dir", self.args.projects_dir,
                "--state-file", self.args.state_file, "--log-file", self.args.log_file, "--choices-file",
                self.args.choices_file, "--switch-file", self.args.switch_file,
                "--config-file", self.args.config_file, "--settings-file", self.args.settings_file]
        real = (sys.argv, k.live_chats, k.check_chat)
        sys.argv, k.live_chats, k.check_chat, k.whole_title = argv, (lambda run, on, full_reads=True: chats), (lambda *a: None), title
        try:
            with mock.patch.dict(os.environ, {k.TEST_ENV: "1"}):
                self.assertEqual(k.main(), 0)
        finally:
            (sys.argv, k.live_chats, k.check_chat), k.whole_title = real, saved
        state = json.loads(Path(self.args.state_file).read_text(encoding="utf-8"))
        self.assertEqual(state["summary"]["open"], 1)
        self.assertNotIn("run error", self.log())

    def test_the_run_stamps_its_end_too(self):
        def slow(run, reg, chat):
            run.state["last_run"] -= 1000  # as if this run had started long ago
        state = self.main(self.one_chat(), check=slow)
        self.assertGreater(state["last_run"], NOW - 5)
        self.assertEqual(state["gaps"], [])

    def test_time_awake_is_what_counts_for_forgetting(self):
        seen = []
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 61}), encoding="utf-8")
        self.main(forget=lambda run, live, awake_s: seen.append(awake_s))
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 9 * 3600}), encoding="utf-8")
        self.main(forget=lambda run, live, awake_s: seen.append(awake_s))  # a night asleep counts as one run
        self.assertAlmostEqual(seen[0], 61, delta=3)
        self.assertEqual(seen[1], k.RUN_EVERY_S)


def queued(t, kind="task-notification", mode="task-notification"):
    return {"type": "attachment", "timestamp": iso(t), "attachment": {"type": "queued_command", "commandMode": mode,
                                                                       "origin": {"kind": kind}, "prompt": "<task-notification>x"}}


def compacted(t):
    return {"type": "system", "subtype": "compact_boundary", "timestamp": iso(t), "compactMetadata": {"trigger": "auto"}}


class TurnEnded(Base):
    """Whether the turn of the chat's last call has ended."""

    def test_a_turn_end_after_the_last_call(self):
        h = [human(NOW - 900), req(NOW - 899), ans(NOW - 898)]
        self.assertTrue(self.chat(h + [stop(NOW - 897)]).turn_ended)
        self.assertTrue(self.chat(h + [{"type": "system", "subtype": "turn_duration", "timestamp": iso(NOW - 897)}]).turn_ended)
        self.assertFalse(self.chat(h).turn_ended)  # in the middle of the turn (a foreground agent, a long tool)
        self.assertFalse(self.chat(h + [stop(NOW - 897), req(NOW - 890)]).turn_ended)  # a later call: not that turn's end
        self.assertFalse(self.chat([stop(NOW - 897)]).turn_ended)  # no call at all

    def test_a_prompt_after_the_end_opens_a_turn_unless_it_was_dropped_long_ago(self):
        h = [human(NOW - 900), req(NOW - 899), ans(NOW - 898), stop(NOW - 897)]
        self.assertFalse(self.chat(h + [human(NOW - 10)]).turn_ended)  # its call is about to start
        # A task notification Claude Code wrote and never answered.
        task = {"type": "user", "timestamp": iso(NOW - 600), "origin": {"kind": "task-notification"},
                "message": {"content": "<task-notification>x</task-notification>"}}
        self.assertTrue(self.chat(h + [task]).turn_ended)

class WaitingReplies(Base):
    """log_reply for a chat that stays 'busy' waiting for its agents."""

    def entries(self, sent, *after):
        return [human(sent - 4000), req(sent - 3999), ans(sent - 3998), stop(sent - 3997), ka(sent + 10),
                req(sent + 11), *after]

    def test_answered_and_its_turn_ended_while_still_busy(self):
        sent = NOW - 120
        c = self.chat(self.entries(sent, ans(sent + 12), stop(sent + 13)), sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertNotIn("awaiting", rec)
        self.assertIn("(waiting for its agents or commands)", self.log())
        self.assertEqual(len(self.run_.state["replies"]), 1)  # a clean answer: it measures a keep-alive turn

    def test_answered_but_its_turn_still_running_waits(self):
        sent = NOW - 120
        c = self.chat(self.entries(sent, ans(sent + 12)), sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertIn("awaiting", rec)

    def test_an_empty_answer_while_still_busy(self):
        sent = NOW - 120
        c = self.chat(self.entries(sent, stop(sent + 13)), sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertNotIn("awaiting", rec)
        self.assertIn("empty answer", self.log())

    def test_tools_used_for_a_message_that_joined_the_turn_do_not_block(self):
        # The agent's result arrived while the chat answered "ok": its work is not the keep-alive's.
        sent = NOW - 120
        c = self.chat(self.entries(sent, ans(sent + 12), queued(sent + 13), req(sent + 14), ans(sent + 15, tools=2),
                                   stop(sent + 30)), sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("blocked_at", rec)
        self.assertIn("tools=0", self.log())
        self.assertIn("another message joined its turn", self.log())
        self.assertEqual(self.run_.state["replies"], [])  # not a clean keep-alive turn
        # Tools before anything joined are still the keep-alive's.
        c = self.chat(self.entries(sent, ans(sent + 12, tools=1), queued(sent + 13), stop(sent + 30)), sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertIn("using tools", rec.get("blocked_why", ""))


class Compaction(Base):
    """With idle compaction on, Claude Code compacts a long chat by itself ~55 min after its last call."""

    def test_an_answer_after_an_idle_compaction_is_not_a_cold_cache(self):
        sent = NOW - 120
        last = sent - 57.2 * 60
        c = self.chat([human(last - 5), req(last), ans(last + 2, read=259_000), stop(last + 3), compacted(sent - 90),
                       ka(sent + 10), req(sent + 11), ans(sent + 12, read=33_000, write=45_000)], sends=[sent])
        rec = {"awaiting": sent, "idle_min": 57.2}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("cold", rec)
        self.assertIn("compacted it while idle", self.log())
        self.assertNotIn("had expired", self.log())
        self.assertEqual(self.run_.state["replies"], [])  # and it does not measure a keep-alive turn

    def test_a_compaction_before_the_last_call_does_not_excuse_a_cold_answer(self):
        sent = NOW - 120
        last = sent - 57.2 * 60
        c = self.chat([compacted(last - 600), human(last - 5), req(last), ans(last + 2, read=259_000), ka(sent + 10),
                       req(sent + 11), ans(sent + 12, read=33_000, write=226_000)], sends=[sent])
        rec = {"awaiting": sent, "idle_min": 57.2}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertEqual(rec.get("cold"), 1)


class WaitingRows(Base):
    row, row_of = Rows.row, Rows.row_of  # Rows' helpers, not its tests

    def test_waiting_for_its_agents_is_kept(self):
        r = self.row(status="busy", idle_min=10, entries_extra=[stop(NOW - 10 * 60 + 3)])
        self.assertTrue(r["kept"])
        self.assertFalse(r["busy"])
        self.assertIn("waiting for its agents · kept · next message around", r["detail"])

    def test_a_background_command_with_the_turn_ended_is_kept(self):
        last = NOW - 600
        c = self.chat(away_entries(200_000, 1.0, last, "claude-opus-5-5") + [stop(last + 3)], sends=[last - 5])
        c.background = lambda: ["bash_1"]
        reg = {"sessionId": "s1-0000", "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle"}
        r = k.row(self.run_, reg, c, NOW)
        self.assertTrue(r["kept"])
        self.assertIn("background command · kept · next message", r["detail"])

    def test_the_terminals_shell_with_a_background_command_is_kept(self):
        last = NOW - 600
        c = self.chat(away_entries(200_000, 1.0, last, "claude-opus-5-5") + [stop(last + 3)], sends=[last - 5])
        c.background = lambda: ["bash_1"]
        reg = {"sessionId": "s1-0000", "entrypoint": "cli", "messagingSocketPath": "x", "status": "shell"}
        r = k.row(self.run_, reg, c, NOW)
        self.assertTrue(r["kept"])
        self.assertIn("terminal · Opus · 200k · auto · background command · kept · next message", r["detail"])
        c.background = lambda: []  # a "!" command of the user's
        self.assertIn("busy (shell): no message is sent", k.row(self.run_, reg, c, NOW)["detail"])

    def test_without_the_turn_ended_a_background_command_still_stops_it(self):
        last = NOW - 600
        c = self.chat(away_entries(200_000, 1.0, last, "claude-opus-5-5"), sends=[last - 5])
        c.background = lambda: ["bash_1"]
        reg = {"sessionId": "s1-0000", "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle"}
        r = k.row(self.run_, reg, c, NOW)
        self.assertFalse(r["kept"])
        self.assertIn("a background command is running and its turn has not ended: no message is sent", r["detail"])



class Regressions(Base):
    """Edge cases, each with the transcript shape that shows it."""

    def error(self, t, code="connection_failed"):
        return {"type": "assistant", "timestamp": iso(t), "isApiErrorMessage": True, "apiError": code,
                "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "API Error"}]}}

    def test_a_limit_or_an_api_error_while_still_busy_is_judged_without_a_turn_end(self):
        # A limit or API-error stop is hardly ever followed by a TURN_END record.
        sent = NOW - 120
        base = [human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), stop(NOW - 3997), ka(sent + 10), req(sent + 11)]
        for status in ("busy", "shell"):
            self.run_.state["limit_until"] = 0.0
            c = self.chat(base + [limit_stop(sent + 12, "You've hit your weekly limit", NOW + 9000)], sends=[sent])
            rec = {"awaiting": sent}
            k.log_reply(self.run_, "s", rec, {"status": status}, c)
            self.assertNotIn("awaiting", rec, status)
            self.assertIn("usage limit", rec["blocked_why"])
            self.assertEqual(self.run_.state["limit_until"], NOW + 9000)
            c = self.chat(base + [self.error(sent + 12)], sends=[sent])
            rec = {"awaiting": sent}
            k.log_reply(self.run_, "s", rec, {"status": status}, c)
            self.assertIn("API error", rec["blocked_why"])
        c = self.chat(base[:-1] + [self.error(sent + 12, "authentication_failed")], sends=[sent])  # no call at all
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertIn("API error", rec["blocked_why"])

    def test_a_turn_a_meta_entry_opens_after_the_answer_is_not_part_of_it(self):
        # An idle notice of another session (isMeta, no origin) opens a turn is_prompt does not see.
        sent = NOW - 120
        notice = {"type": "user", "isMeta": True, "timestamp": iso(sent + 30),
                  "message": {"content": "[Cross-session idle notice] x is idle"}}
        head = [human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998), ka(sent + 10), req(sent + 11)]
        c = self.chat(head + [ans(sent + 12), stop(sent + 13), notice, req(sent + 31), ans(sent + 32, tools=2),
                              stop(sent + 40)], sends=[sent])
        reply = c.reply_after(sent)
        self.assertEqual((reply["calls"], reply["tools"], reply["ended"]), (1, 0, True))
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("blocked_at", rec)
        # The same for an empty answer and for an API error of the next turn.
        c = self.chat(head + [stop(sent + 13), notice, req(sent + 31), ans(sent + 32)], sends=[sent])
        self.assertTrue(c.empty_answer(sent))
        c = self.chat(head + [ans(sent + 12), stop(sent + 13), notice, req(sent + 31), self.error(sent + 32)], sends=[sent])
        self.assertIsNone(c.api_error_after(sent))

    def test_the_next_prompt_closes_the_turn(self):
        sent = NOW - 120
        c = self.chat([ka(sent + 10), req(sent + 11), ans(sent + 12), human(sent + 30)], sends=[sent])
        self.assertTrue(c.reply_after(sent)["ended"])
        self.assertFalse(self.chat([ka(sent + 10), req(sent + 11), ans(sent + 12)], sends=[sent]).reply_after(sent)["ended"])

    def test_the_work_of_a_message_that_joined_the_turn_is_not_the_keep_alives(self):
        # An agent's report joined, and its work wrote 15k: the "ok" was warm.
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=400_000), ka(sent + 10), req(sent + 11),
                       ans(sent + 12, read=400_000, write=300), queued(sent + 13), req(sent + 14),
                       ans(sent + 15, read=400_000, write=15_000), stop(sent + 30)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("cold", rec)
        self.assertIn("calls=1 tools=0 read=400k write=0.3k", self.log())

    def test_a_warm_answer_that_writes_9k_after_a_long_answer_is_not_cold(self):
        # A chat over ~48k answering from a live cache reads nearly its whole context, even writing 9k.
        self.run_.state["replies"] = [{"priced_as": "opus-5-5", "write": 371, "input": 4, "out": 4}] * 6  # threshold: 8k
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=120_000), ka(sent + 10), req(sent + 11),
                       ans(sent + 12, read=111_000, write=9_200)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
        self.assertNotIn("cold", rec)

    def test_a_compaction_outside_the_absence_does_not_excuse_a_cold_answer(self):
        # The window starts just after the call saved with the message, and ends with the send.
        sent = NOW - 120
        last = sent - 57.2 * 60
        for at, cold in ((last - 3, 1), (last + 60, None), (sent + 60, 1)):  # before, between, after
            c = self.chat([human(last - 5), req(last), ans(last + 2, read=259_000), compacted(at), ka(sent + 10),
                           req(sent + 11), ans(sent + 12, read=33_000, write=226_000)], sends=[sent])
            rec = {"awaiting": sent, "idle_min": 57.2, "after_call": last}
            k.log_reply(self.run_, "s", rec, {"status": "idle"}, c)
            self.assertEqual(rec.get("cold"), cold, at)

    def test_esc_ends_a_turn(self):
        # Esc writes no TURN_END record.
        esc = {"type": "user", "timestamp": iso(NOW - 890),
               "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        self.assertTrue(self.chat([human(NOW - 900), req(NOW - 899), esc]).turn_ended)
        quoted = human(NOW - 890, "[Request interrupted by user] pasted here")  # a prompt that quotes it
        self.assertFalse(self.chat([human(NOW - 900), req(NOW - 899), quoted]).turn_ended)

    def test_a_message_queued_in_a_long_turn_is_not_a_silence(self):
        # An agent's report opened a turn during the relay, the keep-alive joined it, the turn runs 10+ min.
        sent = NOW - k.REPLY_WAIT_S - 60
        report = {"type": "user", "timestamp": iso(sent + 5), "origin": {"kind": "peer", "name": "a1"}, "isMeta": True,
                  "message": {"content": "Another Claude session sent a message: <agent-message>x</agent-message>"}}
        joined = {"type": "attachment", "timestamp": iso(sent + 12), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "peer"},
            "prompt": '<cross-session-message from="x" from-name="keep-alive-ab">\n' + k.KEEP_ALIVE_TEXT}}
        c = self.chat([human(sent - 4000), req(sent - 3999), ans(sent - 3998), stop(sent - 3997), report, req(sent + 6),
                       joined, req(sent + 30)], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertNotIn("awaiting", rec)
        self.assertNotIn("blocked_at", rec)
        self.assertIn("landed inside a running turn", self.log())

    def test_waiting_with_a_background_command_is_never_free(self):
        c = self.chat([human(NOW - 900), req(NOW - 899), ans(NOW - 898), stop(NOW - 897)])
        c.background = lambda: ["bash_1"]
        self.assertFalse(k.free("waiting", c))
        self.assertTrue(k.free("shell", c))



class MoreRegressions(Base):
    """More edge cases."""

    def reply(self, *answer, status="idle", rec=None):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=300_000), ka(sent + 10), req(sent + 11),
                       *answer], sends=[sent])
        r = dict(rec or {}, awaiting=sent)
        k.log_reply(self.run_, "s", r, {"status": status}, c)
        return r

    def test_cold_is_judged_on_the_first_call_of_the_answer(self):
        # An expired cache, then a tool: the second call reads what the first wrote; the sum would hide it.
        sent = NOW - 120
        r = self.reply(ans(sent + 12, read=33_000, write=300_000, tools=1), req(sent + 20),
                       ans(sent + 21, read=333_000, write=900))
        self.assertEqual(r.get("cold"), 1)

    def test_reading_less_than_it_writes_is_cold_in_a_chat_over_the_shared_part(self):
        sent = NOW - 120
        self.assertEqual(self.reply(ans(sent + 12, read=45_000, write=255_000)).get("cold"), 1)

    def test_a_small_chat_with_a_live_cache_writing_9k_still_counts_as_cold(self):
        # The known limit: under ~48k a live and an expired cache read the same; one cold answer leaves nothing alone.
        self.run_.state["replies"] = [{"priced_as": "opus-5-5", "write": 371, "input": 4, "out": 4}] * 6
        sent = NOW - 120
        r = self.reply(ans(sent + 12, read=36_400, write=9_200))
        self.assertEqual(r.get("cold"), 1)
        self.assertNotIn("blocked_at", r)

    def test_the_call_saved_with_the_message_is_where_the_compaction_window_starts(self):
        # With idle_min only (the fallback), this compaction would fall outside.
        sent = NOW - 120
        last = sent - 57 * 60
        r = self.reply(compacted(sent - 30 * 60), req(sent + 20), ans(sent + 21, read=33_000, write=40_000),
                       rec={"idle_min": 10, "after_call": last})
        self.assertNotIn("cold", r)

    def test_an_api_error_with_no_call_while_busy_is_judged_whatever_the_clock(self):
        # The subcase must not depend on how long ago the test module was imported.
        sent = time.time() - 60
        error = {"type": "assistant", "timestamp": iso(sent + 12), "isApiErrorMessage": True, "error": "authentication_failed",
                 "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Login expired"}]}}
        c = self.chat([human(sent - 4000), req(sent - 3999), ans(sent - 3998), ka(sent + 10), error], sends=[sent])
        rec = {"awaiting": sent}
        k.log_reply(self.run_, "s", rec, {"status": "busy"}, c)
        self.assertIn("API error", rec["blocked_why"])

    def test_a_quoted_interruption_does_not_end_the_turn(self):
        quoted = human(NOW - 890, "[Request interrupted by user] pasted here")  # nothing after it
        self.assertFalse(self.chat([human(NOW - 900), req(NOW - 899), quoted]).turn_ended)


def written(t, hour=0, minutes=0, **kw):
    """An answer whose usage says which cache it wrote to, as Claude Code stores it."""
    e = ans(t, **kw)
    e["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": hour, "ephemeral_5m_input_tokens": minutes}
    return e


class CacheTtl(Base):
    """A chat whose prompt cache lasts 5 minutes (an API key, or a subscription on extra usage) cannot be kept warm:
    a message every hour would rewrite its whole context."""
    row, row_of = Rows.row, Rows.row_of

    def test_the_last_answer_that_wrote_to_the_cache_decides(self):
        h = [human(NOW - 900), req(NOW - 899)]
        self.assertIsNone(self.chat(h + [ans(NOW - 898)]).cache_ttl)  # no breakdown in the usage: unknown
        self.assertEqual(self.chat(h + [written(NOW - 898, hour=340)]).cache_ttl, "1h")
        self.assertEqual(self.chat(h + [written(NOW - 898, minutes=340)]).cache_ttl, "5m")
        # A 1-hour chat may also write a few 5-minute entries (after a server tool's result).
        self.assertEqual(self.chat(h + [written(NOW - 898, hour=300, minutes=40)]).cache_ttl, "1h")
        self.assertEqual(self.chat(h + [written(NOW - 898, minutes=340), written(NOW - 890, hour=10)]).cache_ttl, "1h")
        self.assertEqual(self.chat(h + [written(NOW - 898, hour=340), written(NOW - 890, minutes=9)]).cache_ttl, "5m")
        self.assertEqual(self.chat(h + [written(NOW - 898, hour=340), written(NOW - 890)]).cache_ttl, "1h")  # wrote nothing
        odd = ans(NOW - 898)
        odd["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": "340", "ephemeral_5m_input_tokens": None}
        self.assertIsNone(self.chat(h + [odd]).cache_ttl)  # not numbers: unknown, never a guess
        synthetic = written(NOW - 890, minutes=50, model="<synthetic>")
        self.assertEqual(self.chat(h + [written(NOW - 898, hour=340), synthetic]).cache_ttl, "1h")

    def check(self, ttl, mode=None):
        """check_chat in a dry run for a chat in its window whose cache is `ttl`: what it logs."""
        self.args.dry_run = True
        run, out = k.Run(self.args), []
        run.log = out.append
        last = NOW - 57.5 * 60
        c = self.chat(away_entries(200_000, 1.0, last, "claude-opus-5-5"), sends=[last - 5])
        c.background = lambda: []
        c.cache_ttl = ttl
        sid = "s1-0000"
        if mode:
            run.choices = {sid: {"keep": mode == "on", "at": NOW - 10}}
        reg = {"sessionId": sid, "entrypoint": "claude-vscode", "messagingSocketPath": "x", "status": "idle",
               "_file": str(self.tmp / "sessions" / "1.json")}
        (self.tmp / "sessions" / "1.json").write_text(json.dumps(reg), encoding="utf-8")
        re_read = types.SimpleNamespace(last_call=c.last_call, turn_ended=c.turn_ended, background=c.background)
        with mock.patch.object(k, "Chat", lambda *a, **kw: re_read), mock.patch.object(k, "read_tail", lambda *a, **kw: []):
            k.check_chat(run, reg, c)
        return " | ".join(out)

    def test_a_five_minute_chat_gets_no_message_even_switched_on(self):
        for mode in (None, "on"):
            out = self.check("5m", mode)
            self.assertNotIn("would send", out, mode)
            self.assertIn("its cache lasts 5 minutes", out)

    def test_a_one_hour_chat_and_an_unknown_one_get_theirs(self):
        self.assertIn("would send", self.check("1h"))
        self.assertIn("would send", self.check(None))  # no breakdown in the usage: it gets its message all the same
        self.assertIn("cache=1h", self.check("1h"))

    def test_the_row_says_why_it_is_not_kept(self):
        r = self.row(entries_extra=[written(NOW - 500, minutes=300)])
        self.assertFalse(r["kept"])
        self.assertTrue(r["checked"])  # switched on (auto, over 150k), yet not kept: amber
        self.assertEqual(r["tone"], "warn")
        self.assertIn("not kept: its prompt cache lasts 5 minutes", r["detail"])
        self.assertNotIn("cache warm until", r["detail"])  # that note counts an hour: not this chat's cache
        self.assertTrue(self.row(entries_extra=[written(NOW - 500, hour=300)])["kept"])
        five = [written(NOW - 500, minutes=300)]
        off = self.row(mode="off", entries_extra=five)["detail"]
        self.assertIn("switched off", off)
        small = self.row(ctx=90_000, entries_extra=[written(NOW - 500, minutes=300, read=90_000)])["detail"]
        self.assertIn("not kept: under 150k", small)
        self.run_.switch = False
        paused = self.row(entries_extra=five)["detail"]
        self.assertIn("paused (Pause all)", paused)
        self.run_.switch, self.run_.choices_problem = True, "broken"
        unread = self.row(entries_extra=five)["detail"]
        self.run_.choices_problem = ""
        self.run_.config_problem = "broken"
        stopped = self.row(entries_extra=five)["detail"]
        self.assertIn("config.json cannot be used as it is", stopped)
        self.run_.config_problem = ""
        for detail in (off, small, paused, unread, stopped):
            self.assertNotIn("cache warm until", detail)
        # A one-hour chat that is not kept still says until when its cache is warm.
        self.assertIn("cache warm until", self.row(mode="off", entries_extra=[written(NOW - 500, hour=300)])["detail"])


class FormatChanges(Base):
    """What the user sees when Claude Code's files no longer look as this script expects."""
    row, row_of = Rows.row, Rows.row_of

    def test_answers_without_request_records_are_not_taken_for_a_chat_never_used(self):
        r = self.row_of([human(NOW - 600), ans(NOW - 598)])
        self.assertFalse(r["kept"])
        self.assertIn("no request records in its transcript", r["detail"])
        self.assertIn("no model calls yet", self.row_of([human(NOW - 600)], mode="on")["detail"])

    def test_check_chat_notes_a_transcript_without_request_records(self):
        c = self.chat([human(NOW - 600), ans(NOW - 598)])
        reg = {"sessionId": "s1-0000", "entrypoint": "cli", "messagingSocketPath": "x", "status": "idle"}
        with mock.patch.object(k, "relay_exact", side_effect=AssertionError("this test sends nothing")):
            k.check_chat(self.run_, reg, c)
        self.assertIn("no api-request records in its transcript (format change?)", self.log())
        self.assertNotIn("awaiting", self.run_.state["chats"]["s1-0000"])

    def test_liveness_of_this_process(self):
        me, started = os.getpid(), k.process_creation_time(os.getpid())
        self.assertEqual(k.session_liveness({"pid": me, "procStart": str(started)}), "live")
        self.assertEqual(k.session_liveness({"pid": me, "procStartFt": started}), "live")
        self.assertEqual(k.session_liveness({"pid": me, "procStart": str(started + k.DOTNET_TO_FILETIME)}), "live")
        # No pid this script can use: not the format it knows.
        self.assertEqual(k.session_liveness({"pid": str(me), "procStart": str(started)}), "unverified")
        self.assertEqual(k.session_liveness({"pid": True, "procStart": str(started)}), "unverified")
        self.assertEqual(k.session_liveness({"processId": me, "procStart": str(started)}), "unverified")

    def test_a_start_time_that_does_not_match_is_told_by_when_the_file_was_written(self):
        me, started = os.getpid(), k.process_creation_time(os.getpid())
        born = (started - k.FILETIME_UNIX_EPOCH) / 1e7  # when this process was created, in epoch seconds
        self.assertLess(born, time.time())
        # The margin for file systems that keep times to 2 seconds.
        self.assertEqual(k.session_liveness({"pid": me}, written=born - k.PID_REUSE_SLACK_S + 0.5), "unverified")
        self.assertEqual(k.session_liveness({"pid": me}, written=born - k.PID_REUSE_SLACK_S - 0.5), "dead")
        for odd in ({"pid": me, "procStart": str(started // 10_000)},     # a start time in another unit
                    {"pid": me, "procStart": "2030-01-01T00:00:00Z"},      # or in a form that cannot be read
                    {"pid": me, "procStart": None}, {"pid": me}):           # or none at all
            # Written while this process was already running: its own file, in a format this script does not know.
            self.assertEqual(k.session_liveness(odd, written=born + 60), "unverified", odd)
            self.assertEqual(k.session_liveness(odd, written=born), "unverified", odd)
            # Last written before this process existed: the file of a session that ended, whose pid we got later.
            self.assertEqual(k.session_liveness(odd, written=born - 60), "dead", odd)
            # With nothing to go by: it may be open.
            self.assertEqual(k.session_liveness(odd), "unverified", odd)
            # Without the caller's time, the newest one the file carries counts (in milliseconds, or in seconds).
            self.assertEqual(k.session_liveness(dict(odd, startedAt=(born - 900) * 1000, updatedAt=(born - 60) * 1000)), "dead")
            self.assertEqual(k.session_liveness(dict(odd, startedAt=(born - 900) * 1000, updatedAt=(born + 60) * 1000)),
                             "unverified")
            self.assertEqual(k.session_liveness(dict(odd, updatedAt=born - 60)), "dead")
            self.assertEqual(k.session_liveness(dict(odd, updatedAt=True, startedAt="x")), "unverified")
        # A start time that matches needs nothing else.
        self.assertEqual(k.session_liveness({"pid": me, "procStart": str(started)}, written=born - 9999), "live")

    def test_a_process_that_ended_is_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=60)
        self.assertIsNone(k.process_creation_time(child.pid))
        self.assertEqual(k.session_liveness({"pid": child.pid}), "dead")
        self.assertEqual(k.session_liveness({"pid": child.pid, "procStart": "1"}, written=time.time()), "dead")

    def session(self, name, leftover=False, **fields):
        """A session file of this very process (so a process runs with its pid), changed by `fields`. `leftover`: last
        written before this process was created, as the file of a session that ended and whose pid we got."""
        started = k.process_creation_time(os.getpid())
        reg = {"pid": os.getpid(), "sessionId": f"cafe0000-0000-0000-0000-{name:0>12}", "entrypoint": "cli",
               "messagingSocketPath": "x", "status": "idle", "procStart": str(started)}
        reg.update(fields)
        reg = {key: value for key, value in reg.items() if value is not None}
        f = self.tmp / "sessions" / f"{name}.json"
        f.write_text(json.dumps(reg), encoding="utf-8")
        if leftover:
            before = (started - k.FILETIME_UNIX_EPOCH) / 1e7 - 3600
            os.utime(f, (before, before))
        return reg.get("sessionId")

    def other_unit(self):
        return str(k.process_creation_time(os.getpid()) // 10_000)

    def listed(self):
        self.run_.listing = True
        self.run_.state["last_run"] = time.time() - 20
        chats = k.live_chats(self.run_, True, full_reads=False)
        return [reg["sessionId"] for reg, _ in chats], k.list_warning(self.run_)

    def with_transcript(self, sid):
        d = self.tmp / "projects" / "p"
        d.mkdir(exist_ok=True)
        (d / f"{sid}.jsonl").write_text(json.dumps(human(NOW - 60)), encoding="utf-8")
        return sid

    def test_live_chats_counts_the_sessions_it_cannot_verify(self):
        odd = self.session("1", procStart=None)  # a process runs with that pid, and the file has no start time
        unit = self.session("2", procStart=self.other_unit())  # or has it in a unit this script does not know
        self.session("3", sessionId=None)  # or no session id at all
        (self.tmp / "sessions" / "half.json").write_text('{"pid": 1, "sessio', encoding="utf-8")  # being written
        rows, warning = self.listed()
        self.assertEqual(rows, [])
        self.assertEqual(self.run_.unverified, 3)
        self.assertIn("3 open session(s) cannot be matched to their process", warning)
        self.assertIn("doctor", warning)
        # Open, for all this run can tell: their choices are not counted as those of closed chats.
        self.assertEqual(self.run_.unread, {odd, unit})

    def test_a_session_file_whose_id_is_not_an_id_is_not_taken_for_a_chat(self):
        # The id goes into a file pattern and into the command line the tray builds: only what an id can hold counts.
        good = self.with_transcript(self.session("1"))
        bad = ("*", "../p/" + good, 'x" --state-file "y', "a b", "", "x" * 65, "caf" + chr(233), "-h", "--version", "_x")
        for n, sid in enumerate(bad, start=2):
            self.session(str(n), sessionId=sid)
        rows, warning = self.listed()
        self.assertEqual(rows, [good])  # "*" would have found the transcript of the chat above, and been listed
        self.assertEqual(self.run_.unverified, len(bad))
        self.assertIn(f"{len(bad)} open session(s) cannot be matched to their process", warning)
        self.assertEqual(self.run_.unread, set())  # and no choice is kept under such a name
        for sid in ("abcdef12-0000-0000-0000-000000000001", "s1-0000", "a_b", "x" * 64):
            self.assertEqual(k.session_id({"sessionId": sid}), sid)
        for reg in ({}, {"sessionId": None}, {"sessionId": 7}, {"sessionId": ["a"]}):
            self.assertIsNone(k.session_id(reg))

    def test_new_chats_in_a_new_format_are_said_also_while_older_chats_are_still_listed(self):
        # Right after an update of Claude Code: the chats opened before it are read as ever, the new ones are not.
        old = self.with_transcript(self.session("1"))
        self.session("2", procStart=self.other_unit())
        self.session("3", procStart=self.other_unit())
        rows, warning = self.listed()
        self.assertEqual(rows, [old])
        self.assertEqual(self.run_.unverified, 2)
        self.assertIn("2 open session(s) cannot be matched to their process and are not listed", warning)

    def test_the_files_of_sessions_that_ended_are_no_news(self):
        # Left behind by a session that was cut short; another process has its pid now. Whatever the file holds.
        self.session("1", leftover=True, procStart=self.other_unit())
        self.session("2", leftover=True, procStart=None)
        self.session("3", leftover=True, sessionId=None, procStart=self.other_unit())
        live = self.with_transcript(self.session("4"))
        rows, warning = self.listed()
        self.assertEqual((rows, warning), ([live], ""))
        self.assertEqual((self.run_.unverified, self.run_.unread), (0, set()))
        (self.tmp / "sessions" / "4.json").unlink()  # and with no chat open at all: still no news
        self.assertEqual(self.listed(), ([], ""))

    def test_session_files_of_processes_that_are_gone_are_no_news(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=60)
        self.session("1", pid=child.pid)
        self.session("2", pid=child.pid, sessionId=None)
        rows, warning = self.listed()
        self.assertEqual((rows, warning), ([], ""))
        self.assertEqual(self.run_.unread, set())

    def test_a_session_file_gone_since_it_was_read_is_no_news(self):
        self.with_transcript(self.session("1"))
        real = k.read_registry

        def read_and_close(reg_file):  # the chat closes between the read of its file and the look at the file's time
            reg = real(reg_file)
            Path(reg_file).unlink()
            return reg
        with mock.patch.object(k, "read_registry", read_and_close):
            self.assertEqual(self.listed(), ([], ""))
        self.assertEqual((self.run_.unverified, self.run_.unread), (0, set()))
        self.assertEqual(self.run_.state["notes"], {})  # and it is not an error to note

    def test_a_task_that_is_not_running_is_said_before_anything_else(self):
        self.run_.unverified = 2
        self.assertIn("has not run yet", k.list_warning(self.run_))
        self.run_.config_problem = '"x" is not a setting of this version'
        self.assertIn("config.json", k.list_warning(self.run_))
        self.run_.choices_problem = "broken"
        self.assertIn("your choices cannot be read (choices.json)", k.list_warning(self.run_))


class Config(Base):
    def config(self, content):
        p = self.tmp / "config.json"
        p.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return k.load_config(p)

    def test_known_keys_of_the_right_type_only(self):
        self.assertEqual(k.load_config(self.tmp / "nope.json"), {})
        self.assertEqual(self.config("{broken"), {})
        self.assertEqual(self.config([1, 2]), {})
        exe = self.tmp / "claude.exe"
        exe.write_bytes(b"")
        self.assertEqual(self.config({"min_context": 90_000, "claude": f" {exe} ", "relay_model": "haiku", "other": 1}),
                         {"min_context": 90_000, "claude": str(exe), "relay_model": "haiku"})
        self.assertEqual(self.config({"min_context": "90000", "claude": 5, "relay_model": ""}), {})
        self.assertEqual(self.config({"min_context": -1}), {})
        self.assertEqual(self.config({"min_context": True}), {})
        self.assertEqual(self.config({"min_context": 0}), {"min_context": 0})

    def test_a_config_being_saved_gets_two_more_tries(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps({"min_context": 5}), encoding="utf-8")
        real, reads, first = Path.read_text, [], []

        def read(this, *a, **kw):
            reads.append(this)
            if len(reads) > len(first):
                return real(this, *a, **kw)
            if isinstance(first[len(reads) - 1], str):
                return first[len(reads) - 1]
            raise first[len(reads) - 1]
        with mock.patch.object(Path, "read_text", read), mock.patch.object(k.time, "sleep") as sleep:
            first[:] = [PermissionError("held by the editor"), '{"min_con']  # locked, then cut short, then whole
            self.assertEqual(k.read_config(path), ({"min_context": 5}, []))
            self.assertEqual((len(reads), sleep.call_count), (3, 2))
            reads.clear()
            first[:] = [PermissionError("held for good")] * 4  # and no fourth try
            config, problems = k.read_config(path)
            self.assertEqual((config, len(reads)), ({}, 3))
            self.assertIn("it cannot be read (PermissionError)", problems[0])
            reads.clear()
            first[:] = []
            sleep.reset_mock()
            self.assertEqual(k.read_config(self.tmp / "nope.json"), ({}, []))  # no file is nothing to wait for
            self.assertEqual((len(reads), sleep.call_count), (1, 0))

    def test_brackets_nested_by_the_thousand_are_a_problem_not_a_crash(self):
        with mock.patch.object(k.time, "sleep"):
            config, problems = self.problems("[" * 200_000)
        self.assertEqual(config, {})
        self.assertIn("it cannot be read (RecursionError)", problems[0])

    def test_a_path_that_cannot_even_be_looked_at_is_not_a_binary(self):
        exe = self.tmp / "claude.exe"
        exe.write_bytes(b"")
        self.assertIs(k.is_exe(exe), True)
        self.assertIs(k.is_exe(self.tmp / "claude.cmd"), False)
        # Before Python 3.14 a path it is not allowed to look at raises instead of answering no.
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
            self.assertIs(k.is_exe(exe), False)
            config, problems = self.problems({"claude": str(exe)})
            self.assertEqual(config, {})
            self.assertIn("is not an .exe file that exists", problems[0])
            with mock.patch.dict(k.CONFIG, {}, clear=True):  # nor do the usual places stop a run
                self.assertIsNone(k.find_claude())

    def problems(self, content, encoding="utf-8"):
        p = self.tmp / "config.json"
        p.write_text(content if isinstance(content, str) else json.dumps(content), encoding=encoding)
        return k.read_config(p)

    def test_what_cannot_be_used_is_named_not_dropped_in_silence(self):
        self.assertEqual(k.read_config(self.tmp / "nope.json"), ({}, []))  # no file: nothing to say
        self.assertEqual(self.problems({"min_context": 200_000, "relay_model": "haiku"}), ({"min_context": 200_000,
                                                                                         "relay_model": "haiku"}, []))
        # A Windows path typed with single backslashes is not JSON: the whole file is lost, and it says so.
        config, problems = self.problems('{"min_context": 400000, "claude": "C:\\Users\\me\\claude.exe"}')
        self.assertEqual(config, {})
        self.assertIn("it cannot be read (JSONDecodeError)", problems[0])
        self.assertIn("backslashes", problems[0])
        config, problems = self.problems({"min_context": 400_000}, encoding="utf-16")  # as `>` saves it in PowerShell 5.1
        self.assertEqual(config, {})
        self.assertIn("it cannot be read", problems[0])
        self.assertEqual(self.problems([1, 2]), ({}, ["it must hold a JSON object"]))
        config, problems = self.problems({"min_context": 400_000.0, "min_contex": 1, "claude": 5, "relay_model": "haiku"})
        self.assertEqual(config, {"relay_model": "haiku"})
        self.assertEqual(len(problems), 3)
        self.assertIn('"min_context" must be a whole number', " | ".join(problems))
        self.assertIn('"min_contex" is not a setting of this version', " | ".join(problems))
        self.assertIn('"claude" must be a text', " | ".join(problems))

    def test_the_configured_binary_wins_and_a_missing_one_is_not_replaced(self):
        exe = self.tmp / "claude.exe"
        exe.write_bytes(b"")
        with mock.patch.dict(k.CONFIG, {"claude": str(exe)}):
            self.assertEqual(k.find_claude(), str(exe))
        with mock.patch.dict(k.CONFIG, {"claude": str(exe).upper()}):
            self.assertEqual(k.find_claude(), str(exe).upper())
        with mock.patch.dict(k.CONFIG, {"claude": str(self.tmp / "nope.exe")}):
            self.assertIsNone(k.find_claude())  # the user named one: nothing else is run in its place
        shim = self.tmp / "claude.cmd"  # what `where claude` shows with the npm install: it would cut the prompt short
        shim.write_text("@echo off", encoding="ascii")
        with mock.patch.dict(k.CONFIG, {"claude": str(shim)}):
            self.assertIsNone(k.find_claude())

    def test_the_newest_extension_binary_then_npm_then_the_native_install(self):
        home = self.tmp / "home"

        def binary(*parts):
            p = home.joinpath(*parts)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"")
            return str(p)
        ext = "resources/native-binary/claude.exe"
        old = binary(".vscode/extensions/anthropic.claude-code-2.1.99-win32-x64", ext)
        new = binary(".vscode/extensions/anthropic.claude-code-2.1.339-win32-x64", ext)
        insiders = binary(".vscode-insiders/extensions/anthropic.claude-code-2.1.400-win32-x64", ext)
        npm = binary("AppData/Roaming/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe")
        native = binary(".local/bin/claude.exe")
        with mock.patch.dict(k.CONFIG, {}, clear=True), mock.patch.object(Path, "home", lambda: home), \
                mock.patch.dict(os.environ, {"APPDATA": str(home / "AppData" / "Roaming")}):
            self.assertEqual(k.find_claude(), insiders)  # the newest, whichever VS Code it belongs to
            os.remove(insiders)
            self.assertEqual(k.find_claude(), new)  # 2.1.339 is newer than 2.1.99
            os.remove(new)
            self.assertEqual(k.find_claude(), old)
            os.remove(old)
            self.assertEqual(k.find_claude(), npm)
            os.remove(npm)
            self.assertEqual(k.find_claude(), native)
            os.remove(native)
            self.assertIsNone(k.find_claude())

    def test_the_relay_uses_the_configured_model(self):
        with mock.patch.dict(k.CONFIG, {"relay_model": "sonnet"}):
            cmd, _ = k.relay_command("claude.exe", "uds:x", "t", "default", Path("m.txt"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")

    def test_without_the_binary_nothing_is_sent(self):
        with mock.patch.object(k, "find_claude", lambda: None):
            outcome, detail, cost = k.relay_exact("uds:x", "t", "default", relay_dir=self.tmp / "keep-alive")
        self.assertEqual((outcome, cost), ("failed", None))
        self.assertIn("not found", detail)
        self.assertFalse((self.tmp / "keep-alive").exists())

    def test_with_a_claude_code_too_old_for_the_hook_to_block_nothing_is_sent(self):
        # Before MIN_CLAUDE a hook that fails cannot block the call: the relay is not even started.
        for version, said in (((2, 1, 294), "Claude Code 2.1.294"), (None, "of a version it does not tell")):
            with mock.patch.object(k, "find_claude", lambda: "C:\\x\\claude.exe"), \
                    mock.patch.object(k, "claude_version", lambda path: version), \
                    mock.patch.object(subprocess, "Popen", side_effect=AssertionError("the relay must not start")):
                outcome, detail, cost = k.relay_exact("uds:x", "t", "default", relay_dir=self.tmp / "keep-alive")
            self.assertEqual((outcome, cost), ("failed", None), version)
            self.assertIn(said, detail)
            self.assertIn("needs 2.1.295 or later, so nothing is sent", detail)
            self.assertFalse((self.tmp / "keep-alive").exists())
        # From that version on the relay is started (here a program that is not there, so it does not get far).
        with mock.patch.object(k, "find_claude", lambda: str(self.tmp / "no-claude.exe")), \
                mock.patch.object(k, "claude_version", lambda path: k.MIN_CLAUDE):
            outcome, detail, _ = k.relay_exact("uds:x", "t", "default", relay_dir=self.tmp / "keep-alive")
        self.assertEqual(outcome, "failed")
        self.assertIn("relay did not start", detail)

    def test_claude_version(self):
        done = lambda out: types.SimpleNamespace(stdout=out)
        with mock.patch.object(subprocess, "run", lambda *a, **kw: done("2.1.327 (Claude Code)\n")):
            self.assertEqual(k.claude_version("claude.exe"), (2, 1, 327))
        with mock.patch.object(subprocess, "run", lambda *a, **kw: done("no version here")):
            self.assertIsNone(k.claude_version("claude.exe"))

        def missing(*a, **kw):
            raise FileNotFoundError("claude.exe")
        with mock.patch.object(subprocess, "run", missing):
            self.assertIsNone(k.claude_version("claude.exe"))

        def slow(*a, **kw):
            raise subprocess.TimeoutExpired("claude.exe", 30)
        with mock.patch.object(subprocess, "run", slow):
            self.assertIsNone(k.claude_version("claude.exe"))  # no version told: the relay then sends nothing
        seen = {}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "x", "CLAUDE_CONFIG_DIR": "D:\\claude", "PATH": "p"},
                             clear=True), mock.patch.object(k, "account_env", lambda: {}), \
                mock.patch.object(subprocess, "run", lambda *a, **kw: seen.update(kw) or done("2.1.339")):
            k.claude_version("claude.exe")
        self.assertEqual(seen["env"], {"CLAUDE_CONFIG_DIR": "D:\\claude", "PATH": "p"})  # clean_env


class ConfigCommands(CommandsBase):
    def test_min_context_comes_from_the_config_and_the_command_line_wins(self):
        Path(self.args.config_file).write_text(json.dumps({"min_context": 300_000}), encoding="utf-8")
        row = json.loads(self.cli("list", "--json").stdout)["rows"][0]  # a 210k chat
        self.assertFalse(row["checked"])
        self.assertIn("not kept: under 300k", row["detail"])
        row = json.loads(self.cli("list", "--json", "--min-context", "100000").stdout)["rows"][0]
        self.assertTrue(row["checked"])

    def test_a_config_that_cannot_be_used_shows_in_the_list(self):
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 20}), encoding="utf-8")
        Path(self.args.config_file).write_text(json.dumps({"min_contex": 400_000}), encoding="utf-8")
        data = json.loads(self.cli("list", "--json").stdout)
        self.assertIn('config.json: "min_contex" is not a setting of this version: no message is sent', data["warning"])
        row = data["rows"][0]
        self.assertFalse(row["kept"])
        self.assertEqual(row["tone"], "warn")
        self.assertIn("config.json cannot be used as it is: no message is sent", row["detail"])
        self.assertIn("Warning: config.json:", self.cli("list").stdout)
        p = self.cli("chat", "on", env={"CLAUDE_CODE_SESSION_ID": self.sid})  # the chat is told too
        self.assertIn("warning: config.json:", p.stdout)
        Path(self.args.config_file).write_text(json.dumps({"min_context": 100_000}), encoding="utf-8")
        data = json.loads(self.cli("list", "--json").stdout)
        self.assertEqual(data["warning"], "")
        self.assertTrue(data["rows"][0]["kept"])

    def test_a_dry_run_says_first_what_would_stop_a_real_run(self):
        Path(self.args.config_file).write_text(json.dumps({"min_contex": 1}), encoding="utf-8")
        k.set_switch(False, self.args.switch_file)
        out = self.cli("--dry-run").stdout
        self.assertIn('a real run would send nothing now (it is paused (Pause all); config.json: "min_contex" is not a '
                      "setting of this version)", out)
        self.assertIn("chat=abcdef12", out)  # and goes on to show what a run would do with that out of the way
        self.assertFalse(Path(self.args.state_file).exists())  # writing nothing
        Path(self.args.config_file).unlink()
        k.set_switch(True, self.args.switch_file)
        self.assertNotIn("a real run would send nothing", self.cli("--dry-run").stdout)

    def test_the_plain_list(self):
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 20}), encoding="utf-8")
        out = self.cli("list").stdout
        self.assertIn("Open chats", out)
        self.assertIn("(on)  Naïve café  [abcdef12]", out)
        k.set_switch(False, self.args.switch_file)
        self.assertIn("Paused (Pause all)", self.cli("list").stdout)
        (self.tmp / "sessions" / f"{os.getpid()}.json").unlink()
        self.assertIn("No chat of VS Code or the terminal is open.", self.cli("list").stdout)

    def test_an_unverified_session_is_not_listed_and_the_list_says_so(self):
        odd = {"pid": os.getpid(), "sessionId": "cafe0000-0000-0000-0000-000000000003", "entrypoint": "cli",
               "messagingSocketPath": "x", "status": "idle"}
        (self.tmp / "sessions" / "odd.json").write_text(json.dumps(odd), encoding="utf-8")
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 20}), encoding="utf-8")
        data = json.loads(self.cli("list", "--json").stdout)
        self.assertEqual([r["short"] for r in data["rows"]], ["abcdef12"])
        self.assertIn("1 open session(s) cannot be matched to their process", data["warning"])
        self.assertIn("doctor", data["warning"])

    def test_it_says_so_where_it_cannot_run(self):
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(k, "msvcrt", None), mock.patch.object(sys, "argv", ["keep_warm.py", "list"]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(k.main(), 1)
        self.assertIn("Windows only", out.getvalue())


class Doctor(CommandsBase):
    """doctor_checks against the fake open chat of CommandsBase, with Claude Code's binary replaced."""

    def setUp(self):
        super().setUp()
        Path(self.args.settings_file).write_text(json.dumps({"idleCompaction": False}), encoding="utf-8")
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 20}), encoding="utf-8")

    def checks(self, version=(2, 1, 339), claude="C:\\x\\claude.exe"):
        with mock.patch.object(k, "find_claude", lambda: claude), mock.patch.object(k, "claude_version", lambda path: version):
            return k.doctor_checks(self.args)

    def problems(self, **kw):
        return " | ".join(text for level, text in self.checks(**kw) if level == "problem")

    def transcript(self, *more):
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        d.write_text(d.read_text(encoding="utf-8") + chr(10) + chr(10).join(json.dumps(x) for x in more), encoding="utf-8")

    def test_a_healthy_setup_has_no_problems(self):
        self.transcript(written(NOW - 500, hour=300))
        checks = self.checks()
        self.assertEqual([text for level, text in checks if level == "problem"], [])
        text = " | ".join(t for _, t in checks)
        self.assertIn("Claude Code 2.1.339", text)
        self.assertIn("1 session file(s): 1 open now, of them 1 chat(s) of VS Code or the terminal", text)
        self.assertIn("transcripts: 1 of 1 found, 1 with request records", text)
        self.assertIn("prompt cache: 1 hour in 1 chat(s)", text)
        self.assertIn('"idleCompaction": false', text)
        self.assertIn("the scheduled task ran", text)
        self.assertIn("switched on", text)
        self.assertIn("0 chat(s) switched by hand, the rest on auto (kept from 150k)", text)

    def test_it_changes_nothing(self):
        before = {p: p.read_bytes() for p in self.tmp.rglob("*") if p.is_file()}
        self.checks()
        self.assertEqual({p: p.read_bytes() for p in self.tmp.rglob("*") if p.is_file()}, before)

    def test_idle_compaction_left_on_is_a_problem(self):
        for content in ('{"idleCompaction": true}', "{}", '{"idleCompaction": "false"}'):
            Path(self.args.settings_file).write_text(content, encoding="utf-8")
            self.assertIn('add "idleCompaction": false', self.problems(), content)
        Path(self.args.settings_file).unlink()  # no settings file: Claude Code's default is on
        self.assertIn('add "idleCompaction": false', self.problems())

    def test_settings_that_cannot_be_read_are_left_to_the_user(self):
        Path(self.args.settings_file).write_text("{broken", encoding="utf-8")
        checks = self.checks()
        self.assertNotIn("idleCompaction", " | ".join(t for level, t in checks if level == "problem"))
        self.assertIn('check "idleCompaction" there yourself', " | ".join(t for level, t in checks if level == "info"))

    def test_settings_that_stop_the_messages(self):
        Path(self.args.settings_file).write_text(json.dumps({"idleCompaction": False, "crossSessionInbound": "hold",
                                                             "promptCacheTtl": "5m"}), encoding="utf-8")
        problems = self.problems()
        self.assertIn('"crossSessionInbound": "hold"', problems)
        self.assertIn('"promptCacheTtl": "5m"', problems)
        Path(self.args.settings_file).write_text(json.dumps({"idleCompaction": False, "crossSessionInbound": "accept",
                                                             "promptCacheTtl": "1h"}), encoding="utf-8")
        self.assertEqual(self.problems(), "")

    def test_claude_code_missing_or_too_old(self):
        self.assertIn("was not found", self.problems(claude=None))
        self.assertIn("printed no version", self.problems(version=None))
        self.assertIn("Claude Code 2.1.200", self.problems(version=(2, 1, 200)))
        self.assertIn("needs 2.1.295 or later", self.problems(version=(2, 1, 200)))
        self.assertIn("Claude Code 2.1.294", self.problems(version=(2, 1, 294)))  # messages work there; the hook's block does not
        self.assertEqual(self.problems(version=(2, 1, 295)), "")
        self.assertEqual(self.problems(version=(3, 0, 0)), "")

    def test_the_task_not_running(self):
        Path(self.args.state_file).unlink()
        self.assertIn("has not run yet", self.problems())
        Path(self.args.state_file).write_text(json.dumps({"last_run": time.time() - 3600}), encoding="utf-8")
        self.assertIn("has not run since", self.problems())

    def test_a_session_file_it_cannot_match_and_one_it_cannot_read(self):
        odd = {"pid": os.getpid(), "sessionId": "cafe0000-0000-0000-0000-000000000003", "entrypoint": "cli",
               "messagingSocketPath": "x", "status": "idle"}
        (self.tmp / "sessions" / "odd.json").write_text(json.dumps(odd), encoding="utf-8")
        (self.tmp / "sessions" / "bad.json").write_text("{broken", encoding="utf-8")
        self.assertIn("2 session file(s) cannot be read or matched to their process", self.problems())

    def test_a_session_file_whose_id_is_not_an_id_is_a_problem(self):
        reg = json.loads((self.tmp / "sessions" / f"{os.getpid()}.json").read_text(encoding="utf-8"))
        (self.tmp / "sessions" / "star.json").write_text(json.dumps(dict(reg, sessionId="*")), encoding="utf-8")
        checks = self.checks()
        self.assertIn("1 session file(s) cannot be read or matched to their process",
                      " | ".join(t for level, t in checks if level == "problem"))
        self.assertIn("2 session file(s): 1 open now", " | ".join(t for _, t in checks))

    def test_an_open_chat_whose_messaging_address_is_not_a_text(self):
        f = self.tmp / "sessions" / f"{os.getpid()}.json"
        reg = json.loads(f.read_text(encoding="utf-8"))
        for odd in (5, ["pipe"], {"path": "x"}):
            f.write_text(json.dumps(dict(reg, messagingSocketPath=odd)), encoding="utf-8")
            checks = self.checks()
            self.assertIn("1 open chat(s) have no messaging address",
                          " | ".join(t for level, t in checks if level == "problem"), odd)
            self.assertIn("of them 0 chat(s) of VS Code or the terminal", " | ".join(t for _, t in checks), odd)

    def test_an_open_chat_without_a_messaging_address(self):
        f = self.tmp / "sessions" / f"{os.getpid()}.json"
        reg = json.loads(f.read_text(encoding="utf-8"))
        del reg["messagingSocketPath"]
        f.write_text(json.dumps(reg), encoding="utf-8")
        self.assertIn("1 open chat(s) have no messaging address", self.problems())

    def test_no_session_folder(self):
        self.args.sessions_dir = str(self.tmp / "nowhere")
        self.assertIn("no session folder", self.problems())

    def test_a_five_minute_cache_is_a_problem(self):
        self.transcript(written(NOW - 500, minutes=300))
        self.assertIn("1 chat(s) write a 5-minute prompt cache", self.problems())

    def test_a_transcript_without_request_records_is_a_problem(self):
        d = self.tmp / "projects" / "p" / f"{self.sid}.jsonl"
        d.write_text("\n".join(json.dumps(x) for x in [human(NOW - 600), ans(NOW - 598)]), encoding="utf-8")
        self.assertIn("1 transcript(s) hold answers but no `api-request` records", self.problems())

    def test_paused_is_said_and_is_not_a_problem(self):
        k.set_switch(False, self.args.switch_file)
        checks = self.checks()
        self.assertEqual([t for level, t in checks if level == "problem"], [])
        self.assertIn("paused: nothing is sent until you resume", " | ".join(t for level, t in checks if level == "info"))

    def test_choices_that_cannot_be_read(self):
        Path(self.args.choices_file).write_text("{broken", encoding="utf-8")
        self.assertIn("cannot be read", self.problems())

    def test_the_config_file_is_shown_and_what_it_cannot_use_is_a_problem(self):
        Path(self.args.config_file).write_text(json.dumps({"min_context": 90_000}), encoding="utf-8")
        checks = self.checks()
        self.assertIn(("ok", "config.json: min_context=90000"), checks)
        self.assertEqual([t for level, t in checks if level == "problem"], [])
        Path(self.args.config_file).write_text(json.dumps({"min_context": 90_000, "min_contex": 1}), encoding="utf-8")
        self.assertIn(("ok", "config.json: min_context=90000"), self.checks())
        self.assertIn('config.json: "min_contex" is not a setting of this version', self.problems())
        Path(self.args.config_file).write_text('{"claude": "C:\\Users\\me\\claude.exe"}', encoding="utf-8")
        problems = self.problems()
        self.assertIn("config.json: it cannot be read", problems)
        self.assertIn("Nothing is sent until that is put right", problems)

    def test_a_configured_binary_that_cannot_be_used_is_a_problem_of_the_config(self):
        shim = self.tmp / "claude.cmd"
        shim.write_text("@echo off", encoding="ascii")
        for bad in (str(shim), str(self.tmp / "nope" / "claude.exe")):
            Path(self.args.config_file).write_text(json.dumps({"claude": bad, "relay_model": "haiku"}), encoding="utf-8")
            checks = self.checks()
            self.assertIn(f'config.json: "claude" ({bad}) is not an .exe file that exists',
                          " | ".join(t for level, t in checks if level == "problem"))
            self.assertIn(("ok", "config.json: relay_model=haiku"), checks)  # and it is not listed among what is in use

    def other_unit(self, **more):
        """The fake open chat's session file with its start time as if it came in another unit."""
        f = self.tmp / "sessions" / f"{os.getpid()}.json"
        reg = json.loads(f.read_text(encoding="utf-8"))
        reg["procStartFt"] = str(int(reg["procStartFt"]) // 10_000)
        reg.update(more)
        f.write_text(json.dumps(reg), encoding="utf-8")
        return f

    def test_an_open_chat_whose_start_time_cannot_be_matched_is_a_problem(self):
        self.other_unit()
        checks = self.checks()
        self.assertIn("1 session file(s) cannot be read or matched to their process",
                      " | ".join(t for level, t in checks if level == "problem"))
        self.assertIn("0 open now", " | ".join(t for _, t in checks))

    def test_the_file_of_a_session_that_ended_is_not(self):
        f = self.other_unit()
        before = (k.process_creation_time(os.getpid()) - k.FILETIME_UNIX_EPOCH) / 1e7 - 3600
        os.utime(f, (before, before))  # last written before the process that has its pid now was created
        checks = self.checks()
        self.assertEqual([t for level, t in checks if level == "problem"], [])
        self.assertIn("0 open now, of them 0 chat(s) of VS Code or the terminal; 1 left by closed sessions",
                      " | ".join(t for _, t in checks))

    def test_the_command_prints_the_checks_and_fails_on_a_problem(self):
        Path(self.args.settings_file).write_text("{}", encoding="utf-8")
        p = self.cli("doctor")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn('[!!] add "idleCompaction": false', p.stdout)
        self.assertIn("problem(s) found", p.stdout)
        self.assertIn("[ok] Python", p.stdout)


class RelayHookShapes(unittest.TestCase):
    hook, setUp = RelayHook.hook, RelayHook.setUp  # its helpers, not its tests

    def test_a_payload_that_is_not_an_object_is_denied(self):
        self.assertEqual(self.hook([], self.env)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.hook({}, self.env)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_list_agents_passes_and_no_address_denies(self):
        self.assertIsNone(self.hook({"tool_name": "ListAgents", "tool_input": {}}, self.env))
        out = self.hook({"tool_name": "SendMessage", "tool_input": {"to": "uds:x", "message": "ok"}},
                        {"KEEP_ALIVE_RELAY_TO": "", "KEEP_ALIVE_RELAY_TEXT_FILE": self.env["KEEP_ALIVE_RELAY_TEXT_FILE"]})
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")


class CostOfAnAnswer(Base):
    def test_an_answer_of_several_calls_is_priced_call_by_call(self):
        # Two calls of 60k each in Haiku 5.5, whose prices are lower for prompts of up to 100k: each call is under
        # that size, though their sum is over it.
        sent = NOW - 120
        haiku = "claude-haiku-5-5"
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=60_000, model=haiku), ka(sent + 10),
                       req(sent + 11), ans(sent + 12, read=60_000, write=0, model=haiku, tools=1), req(sent + 13),
                       ans(sent + 14, read=60_000, write=0, model=haiku), stop(sent + 15)], sends=[sent])
        self.assertEqual(len(c.reply_after(sent)["each"]), 2)
        k.log_reply(self.run_, "s", {"awaiting": sent}, {"status": "idle"}, c)
        self.assertIn("calls=2 tools=1 read=120k", self.log())
        self.assertIn("cost=$0.0012", self.log())  # 2 x (60,000 x $0.01 + 4 x $0.20 + 4 x $0.50) per million
        self.assertEqual(self.run_.state["summary"]["usd"], 0.0012)

    def test_one_call_costs_what_turn_cost_says(self):
        sent = NOW - 120
        c = self.chat([human(NOW - 4000), req(NOW - 3999), ans(NOW - 3998, read=300_000), ka(sent + 10), req(sent + 11),
                       ans(sent + 12, read=300_000, write=370), stop(sent + 13)], sends=[sent])
        reply = c.reply_after(sent)
        self.assertEqual(reply["each"], [reply["tok"]])
        k.log_reply(self.run_, "s", {"awaiting": sent}, {"status": "idle"}, c)
        self.assertIn(f"cost=${k.turn_cost('opus-5-5', reply['tok']):.4f}", self.log())
        self.assertEqual(self.run_.state["replies"][0]["priced_as"], "opus-5-5")


class Folders(CommandsBase):
    """CLAUDE_CONFIG_DIR says where Claude Code keeps its files; CLAUDE_KEEP_WARM_HOME, where this tool keeps its own."""

    def run_plain(self, *argv, **more):
        env = {kk: v for kk, v in os.environ.items() if kk not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_KEEP_WARM_TEST")}
        env.update({"CLAUDE_KEEP_WARM_HOME": str(self.tmp / "my state"), "CLAUDE_CONFIG_DIR": str(self.tmp), **more})
        return subprocess.run([sys.executable, str(ROOT / "keep_warm.py"), *argv], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env, timeout=60)

    def test_both_variables_move_the_folders(self):
        home = self.tmp / "my state"
        self.assertEqual(self.run_plain("status").stdout.strip(), "off")  # no switch file there yet
        self.assertEqual(self.run_plain("on").stdout.strip(), "on")  # the default switch file: in that folder
        self.assertTrue((home / "switch.json").exists())
        data = json.loads(self.run_plain("list", "--json").stdout)  # the sessions and transcripts of CLAUDE_CONFIG_DIR
        self.assertEqual([r["short"] for r in data["rows"]], ["abcdef12"])
        self.assertEqual(self.run_plain("chat", "off", "abcdef12").returncode, 0)  # its default files: no test variable
        self.assertEqual(list(k.read_choices(home / "chats.json")), [self.sid])
        self.assertIn("switched off from the list", (home / "keep-warm.log").read_text(encoding="utf-8"))
        self.assertEqual(self.run_plain("--only", "none").returncode, 0)  # a whole run (for no chat): its state goes there
        self.assertTrue((home / "state.json").exists())
        self.assertFalse((self.tmp / "state.json").exists())

    def test_the_tools_folder_is_the_variable_only_when_it_is_a_full_path(self):
        default = Path.home() / ".claude-keep-warm"
        for full in (str(self.tmp / "elsewhere"), "D:\\state", "d:/state", "\\\\server\\share\\state"):
            with mock.patch.dict(os.environ, {"CLAUDE_KEEP_WARM_HOME": full}):
                self.assertEqual(k.own_folder(), Path(full), full)
        # Anything else would name one folder to this script and another to the tray or the installer: not used.
        for other in ("state", "kept\\here", "\\state", "/state", "D:state", "D:", "~\\state", "~other\\state", ""):
            with mock.patch.dict(os.environ, {"CLAUDE_KEEP_WARM_HOME": other}):
                self.assertEqual(k.own_folder(), default, other)
        mine = {kk: v for kk, v in os.environ.items() if kk != "CLAUDE_KEEP_WARM_HOME"}
        with mock.patch.dict(os.environ, mine, clear=True):
            self.assertEqual(k.own_folder(), default)

    def test_doctor_says_when_the_variable_is_not_used(self):
        # The folder it falls back to is the default one, under the user's own: a stand-in for that, too.
        out = self.run_plain("doctor", CLAUDE_KEEP_WARM_HOME="state\\here", USERPROFILE=str(self.tmp / "a user")).stdout
        self.assertIn("CLAUDE_KEEP_WARM_HOME (state\\here) is not a full path and is not used", out)
        self.assertIn(str(self.tmp / "a user" / ".claude-keep-warm"), out)
        self.assertNotIn("is not a full path", self.run_plain("doctor").stdout)

    def test_doctor_reads_the_settings_of_that_folder(self):
        (self.tmp / "settings.json").write_text(json.dumps({"idleCompaction": True}), encoding="utf-8")
        out = self.run_plain("doctor").stdout
        self.assertIn(str(self.tmp / "settings.json"), out)
        self.assertIn('add "idleCompaction": false', out)


class OneSetOfNames(unittest.TestCase):
    """tray.ps1, install.ps1 and uninstall.ps1 find the state folder, its files and the tasks by the names that
    keep_warm.py uses: nothing else ties the four files together."""

    def read(self, name):
        return (ROOT / name).read_text(encoding="ascii")

    def test_the_state_folder_and_the_variable_that_moves_it(self):
        self.assertIn('".claude-keep-warm"', (ROOT / "keep_warm.py").read_text(encoding="utf-8"))
        for name in ("tray.ps1", "install.ps1", "uninstall.ps1"):
            self.assertIn("'.claude-keep-warm'", self.read(name), name)
            self.assertIn("$env:CLAUDE_KEEP_WARM_HOME", self.read(name), name)

    def test_the_files_the_tray_and_the_installer_read(self):
        tray = self.read("tray.ps1")
        for path in (k.SWITCH_FILE, k.STATE_FILE, k.LOG_FILE):
            self.assertIn(f"'{path.name}'", tray, path.name)
        self.assertIn(f"'{Path(k.__file__).name}'", tray)
        install = self.read("install.ps1")
        for name in (k.SWITCH_FILE.name, k.STATE_FILE.name, Path(k.__file__).name, k.RELAY_HOOK.name, "tray.ps1"):
            self.assertIn(f"'{name}'", install, name)

    def test_the_uninstaller_knows_every_file_the_script_writes(self):
        uninstall = self.read("uninstall.ps1")
        written = [k.CONFIG_FILE.name, k.LOG_FILE.name, f"{k.RELAY_DIR.name}\\message.txt", "switch.json.tmp"]
        for path in (k.STATE_FILE, k.CHOICES_FILE, k.SWITCH_FILE):
            written += [path.name, path.with_suffix(".tmp").name]
        written += [k.STATE_FILE.with_suffix(".lock").name, k.CHOICES_FILE.with_suffix(".lock").name,
                    k.CHOICES_FILE.with_suffix(".damaged").name]
        for name in written:
            self.assertIn(f"'{name}'", uninstall, name)

    def test_the_task_names(self):
        self.assertIn(f"[string]$TaskName = '{k.TASK_NAME}'", self.read("tray.ps1"))
        for name in ("install.ps1", "uninstall.ps1"):
            text = self.read(name)
            self.assertIn(f"'{k.TASK_NAME}'", text, name)
            self.assertIn(f"'{k.TASK_NAME} tray'", text, name)
        self.assertIn('-TaskName "{2}"', self.read("install.ps1"))  # the tray is told which task it belongs to
        for name in ("tray.ps1", "install.ps1", "uninstall.ps1"):  # one install: no option names a second one
            self.assertNotIn("TaskPrefix", self.read(name), name)

    def test_which_folder_variables_each_script_checks(self):
        install, uninstall = self.read("install.ps1"), self.read("uninstall.ps1")
        self.assertIn("foreach ($name in @('CLAUDE_KEEP_WARM_HOME', 'CLAUDE_CONFIG_DIR')) {\n    $problem = Get-FolderVariableProblem",
                      install)  # where the tasks will read the chats and keep the state
        self.assertIn("Get-FolderVariableProblem 'CLAUDE_KEEP_WARM_HOME'", uninstall)  # only where the state is
        self.assertNotIn("CLAUDE_CONFIG_DIR", uninstall)
        self.assertNotIn("throw", uninstall.split("$names = @(")[1])  # past that point nothing stops the uninstall
        tray = self.read("tray.ps1")
        for script in (install, uninstall, tray):  # one rule for a full path, as in keep_warm.py
            self.assertIn("'^([A-Za-z]:[\\\\/]|\\\\\\\\)'", script)
            # Told with the operators that do not fold case: the others go by the regional format.
            self.assertEqual(len(re.findall(r"-c(?:not)?match '\^\(\[A-Za-z\]", script)), 1)
            self.assertFalse(re.search(r"(?<!-c)(?<!-cnot)(?:not)?match '\^\(\[A-Za-z\]", script))
        self.assertNotIn("Join-Path $KwHome", tray)  # Join-Path fails for a drive that is not there
