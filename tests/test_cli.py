import contextlib
import io
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

from tempo import cli
from tests import REAL_START_SERVER, REAL_TEMPO_LINKED, TEST_PORT, RealServerStart
from tests.helpers import DatabaseTest


def continued(out):
    """What the Stop hook gives Claude to keep the turn going, from its output: context
    for the Stop event, never a block, which Claude Code shows as "Stop hook error"."""
    output = json.loads(out or "{}")
    if not output:
        return ""
    assert "decision" not in output, output
    assert output["hookSpecificOutput"]["hookEventName"] == "Stop", output
    return output["hookSpecificOutput"]["additionalContext"]


def bash(command, tool_id):
    """A Bash tool call as a Claude Code transcript records it."""
    return {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}


def result(tool_id, output, error=False):
    """A tool call's result as a Claude Code transcript records it."""
    return {"type": "tool_result", "tool_use_id": tool_id, "content": output, "is_error": error}


# How a `tempo wait` process started by bin/tempo shows in ps.
WAIT = "/usr/bin/python3 /plugin/tempo/__main__.py wait --timeout 1800"
HOOK_WAIT = "/usr/bin/python3 /plugin/tempo/__main__.py hook wait"


def run(*argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with (
        redirect_stdout(out),
        redirect_stderr(err),
        mock.patch.object(sys, "stdin", io.StringIO(stdin)),
    ):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class FakeClock:
    """Stands in for time.time and time.sleep: sleeping moves the clock on at once."""

    def __init__(self):
        self.now = 1_000_000.0
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class CliTest(DatabaseTest):
    def setUp(self):
        super().setUp()
        # The `tempo wait` processes running, by pid, with their commands: none unless a
        # test adds one, so waits running on this computer for real never count.
        self.waits = {}
        waits = mock.patch.object(cli, "_wait_processes", side_effect=lambda: dict(self.waits))
        waits.start()
        self.addCleanup(waits.stop)
        # Most of these tests are about the page's links, so the page is on; the tests of
        # the default and of the page off say so.
        self.store.set_start_page(True)

    def test_add_prints_the_number_and_link(self):
        code, out, _ = run(
            "add", "--title", "T", "--context", "C", "--option", "x", "--option", "y"
        )
        self.assertEqual(code, 0)
        self.assertIn("Added Q1 in demo: http://127.0.0.1:%d/#/demo/1" % TEST_PORT, out)

    def test_add_explains_what_is_missing(self):
        code, _, err = run("add", "--title", "T", "--context", "C", "--option", "x")
        self.assertEqual(code, 2)
        self.assertIn("at least two options", err)

    def test_add_takes_a_goal_and_a_start_here_reason(self):
        add = ("add", "--title", "T", "--context", "C", "--option", "x", "--option", "y")
        run(*add, "--goal", "Release 0.4")
        code, _, _ = run(*add, "--goal", "Release 0.4", "--start-here", "unlocks Q1")
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get("demo", 2)["start_here"], "unlocks Q1")
        _, out, _ = run("list")
        self.assertEqual(
            out.splitlines(),
            [
                "Q2 [open, v1, goal: Release 0.4, start here, open 1 minute] T",
                "Q1 [open, v1, goal: Release 0.4, open 1 minute] T",
            ],
        )

    def test_add_ignores_the_old_priority_with_a_note(self):
        add = ("add", "--title", "T", "--context", "C", "--option", "x", "--option", "y")
        code, out, err = run(*add, "--priority", "now")
        self.assertEqual(code, 0)
        self.assertIn("Added Q1", out)
        self.assertIn("priorities are no longer used", err)
        code, _, err = run("priority", "1", "later")
        self.assertEqual(code, 0)
        self.assertIn("--goal", err)

    def test_goal_sets_and_clears_without_rewording(self):
        self.add(goal="Release")
        self.add(goal="Release", start_here="unlocks Q1")
        code, out, _ = run("goal", "1", "Release", "--start-here", "unlocks Q2")
        self.assertEqual(code, 0)
        self.assertEqual(out, "Q1 goal: Release; start here: unlocks Q2.\n")
        self.assertIsNone(self.store.get("demo", 2)["start_here"])
        _, out, _ = run("goal", "1", "--no-start-here")
        self.assertEqual(out, "Q1 goal: Release.\n")
        _, out, _ = run("goal", "1", "")
        self.assertEqual(out, "Q1 no goal.\n")
        self.assertEqual(self.store.get("demo", 1)["version"], 1)
        code, _, err = run("goal", "1", "--start-here", "unlocks Q2")
        self.assertEqual(code, 2)
        self.assertIn("goal first", err)

    def test_reword_can_move_the_start_here_mark(self):
        self.add(goal="Release", start_here="unlocks Q2")
        self.add(goal="Release")
        run("reword", "2", "--note", "Clearer", "--start-here", "unlocks Q1")
        self.assertIsNone(self.store.get("demo", 1)["start_here"])
        self.assertEqual(self.store.get("demo", 2)["start_here"], "unlocks Q1")
        run("reword", "2", "--note", "No longer first", "--no-start-here")
        self.assertIsNone(self.store.get("demo", 2)["start_here"])

    def test_show_gives_the_goal_and_the_plain_facts(self):
        self.add(goal="Release", start_here="unlocks the rest", recommended="a")
        _, out, _ = run("show", "1")
        self.assertIn(
            "demo Q1 (open, version 1, goal: Release; start here: unlocks the rest, quick,"
            " open 1 minute)",
            out,
        )

    def test_open_for_uses_the_largest_whole_unit(self):
        def ago(**delta):
            stamp = datetime.now(timezone.utc) - timedelta(**delta)
            return cli.open_for(stamp.strftime("%Y-%m-%dT%H:%M:%SZ"))

        self.assertEqual(ago(seconds=5), "open 1 minute")
        self.assertEqual(ago(minutes=59), "open 59 minutes")
        self.assertEqual(ago(hours=2, minutes=5), "open 2 hours")
        self.assertEqual(ago(days=3, hours=23), "open 3 days")
        self.assertEqual(ago(days=1), "open 1 day")

    def test_accepts_q_prefixed_numbers(self):
        self.add()
        code, out, _ = run("show", "q1")
        self.assertEqual(code, 0)
        self.assertIn("(a) Left", out)

    def test_show_takes_the_short_code_of_an_option(self):
        # The user names an answer as "1b"; show gives that question.
        self.add()
        for code in ("1b", "Q1B"):
            with self.subTest(code=code):
                status, out, _ = run("show", code)
                self.assertEqual(status, 0)
                self.assertIn("(b) Right", out)

    def test_user_prompt_hook_delivers_answers_once(self):
        self.add(title="Left or right?")
        self.store.answer("demo", 1, "b", "Nicer view")
        with mock.patch.object(cli, "project_name", return_value="demo"):
            _, out, _ = run("hook", "user-prompt-submit", stdin=json.dumps({"cwd": "/x/demo"}))
            context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("demo Q1 (Left or right?) answered (b) Right", context)
            self.assertIn("Note: Nicer view", context)
            _, again, _ = run("hook", "user-prompt-submit", stdin=json.dumps({"cwd": "/x/demo"}))
        self.assertEqual(again, "")

    def test_two_inbox_reads_at_once_deliver_an_answer_once(self):
        # A hook in a second session (or tempo wait) reads the inbox while this one does.
        self.add()
        self.store.answer("demo", 1, "b")
        read = cli.Store.undelivered
        other = []

        def read_then_the_other(store, project=None):
            entries = read(store, project)
            if not other:
                other.append(None)
                other[0] = cli.take_inbox("demo")
            return entries

        with mock.patch.object(cli.Store, "undelivered", read_then_the_other):
            texts = [cli.take_inbox("demo"), *other]
        self.assertEqual(sum("answered (b) Right" in (text or "") for text in texts), 1)

    def prompt_context(self, payload="{}"):
        """What the UserPromptSubmit hook hands Claude, or "" when it says nothing."""
        out = run("hook", "user-prompt-submit", stdin=payload)[1]
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_hooks_keep_the_session_project_after_claude_cds_into_another(self):
        # A session started in shop has cd'd into blog: the hook input's cwd follows the cd,
        # CLAUDE_PROJECT_DIR stays where the session started.
        del os.environ["TEMPO_PROJECT"]
        for project in ("shop", "blog"):
            self.add(project=project)
            self.store.answer(project, 1, "a")
        payload = json.dumps({"cwd": "/x/blog"})
        with mock.patch.dict("os.environ", {"CLAUDE_PROJECT_DIR": "/x/shop"}):
            context = self.prompt_context(payload)
            self.add(project="shop")
            self.store.answer("shop", 2, "b")
            stop = run("hook", "stop", stdin=payload)[1]
        self.assertIn("shop Q1", context)
        self.assertNotIn("blog", context)
        self.assertIn("shop Q2", continued(stop))
        self.assertEqual(len(self.store.undelivered("blog")), 1)
        # Without CLAUDE_PROJECT_DIR (an older Claude Code), the cwd still names it.
        self.assertIn("blog Q1", self.prompt_context(payload))

    def test_wait_uses_the_session_project_folder_when_claude_code_names_it(self):
        del os.environ["TEMPO_PROJECT"]
        self.add(project="shop")
        self.store.follow_up("shop", 1, "Hm?")
        with mock.patch.dict("os.environ", {"CLAUDE_PROJECT_DIR": "/x/shop"}):
            _, out, _ = run("wait", "--timeout", "5", "--interval", "0.1")
        self.assertIn("shop Q1 (Which way?) asks for more: Hm?", out)

    def test_a_hook_hands_over_only_what_fits_and_leaves_the_rest(self):
        # Claude Code shows a hook's text past 10,000 characters only as a short preview.
        for number in range(1, 61):
            self.add(title="Question %d" % number)
            self.store.answer("demo", number, "a", "A long note. " * 20)
        context = self.prompt_context()
        self.assertLessEqual(len(context), cli.HOOK_TEXT_LIMIT)
        left = len(self.store.undelivered("demo"))
        self.assertGreater(left, 0)
        self.assertIn(cli.MORE_NEWS % left, context)
        self.assertNotIn("demo Q%d " % (61 - left), context)
        # The next prompt brings the next batch, in order.
        self.assertIn("demo Q%d " % (61 - left), self.prompt_context())

    def test_a_note_too_long_alone_is_cut_short_but_delivered(self):
        self.add()
        self.store.answer("demo", 1, "a", "x" * 20000)
        self.add()
        self.store.follow_up("demo", 2, "y" * 20000)
        context = self.prompt_context()
        self.assertLessEqual(len(context), cli.HOOK_TEXT_LIMIT)
        self.assertIn(cli.CUT_SHORT, context)
        self.assertIn(cli.MORE_NEWS % 1, context)
        self.assertEqual([e["number"] for e in self.store.undelivered("demo")], [2])

    def test_the_restart_line_counts_toward_the_hook_limit(self):
        for number in range(1, 61):
            self.add()
            self.store.answer("demo", number, "a", "A long note. " * 20)
        with mock.patch.object(cli, "restart_note", return_value="r" * 3000):
            context = self.prompt_context()
        self.assertLessEqual(len(context), cli.HOOK_TEXT_LIMIT)

    def test_the_stop_hook_hands_over_only_what_fits(self):
        for number in range(1, 61):
            self.add()
            self.store.answer("demo", number, "a", "A long note. " * 20)
        reason = continued(run("hook", "stop", stdin="{}")[1])
        self.assertLessEqual(len(reason), cli.HOOK_TEXT_LIMIT)
        self.assertIn(cli.MORE_NEWS % len(self.store.undelivered("demo")), reason)

    def test_the_session_note_lists_only_the_open_questions_that_fit(self):
        for number in range(1, 201):
            self.add(title="An open question with a fairly long title, number %d" % number)
        with mock.patch.object(cli, "start_server", return_value=True):
            out = run("hook", "session-start", stdin="{}")[1]
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(context), cli.HOOK_TEXT_LIMIT)
        listed = context.count("- Q")
        self.assertGreater(listed, 10)
        self.assertIn(cli.MORE_QUESTIONS % (200 - listed), context)

    def session_start(self, when):
        with mock.patch.object(cli, "start_server", return_value=True):
            out = self.at(when, run, "hook", "session-start", stdin="{}")[1]
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_a_session_names_up_to_five_stale_questions_once_a_week(self):
        for day in range(7, 0, -1):
            self.at("2026-01-%02dT00:00:00Z" % day, self.add, title="Quiet %d" % day)
        self.at("2026-01-20T00:00:00Z", self.add, title="Fresh")
        self.at("2026-01-01T00:00:00Z", self.add, project="other", title="Elsewhere")
        context = self.session_start("2026-01-22T00:00:00Z")
        self.assertIn(cli.STALE_NUDGE % ("demo", 14), context)
        self.assertIn(cli.STALE_STEPS, context)
        named = [line for line in context.splitlines() if "(no news for" in line]
        self.assertEqual(
            named,
            ["- Q%d Quiet %d (no news for %d days)" % (8 - d, d, 22 - d) for d in range(1, 6)],
        )
        # Not again the same week, but the open questions are still listed.
        context = self.session_start("2026-01-28T23:59:59Z")
        self.assertNotIn(cli.STALE_NUDGE % ("demo", 14), context)
        self.assertIn("- Q8 Fresh", context)
        self.assertIn(cli.STALE_NUDGE % ("demo", 14), self.session_start("2026-01-29T00:00:00Z"))

    def test_a_week_with_nothing_stale_does_not_use_up_the_nudge(self):
        self.at("2026-01-01T00:00:00Z", self.add)
        self.assertNotIn("no news for", self.session_start("2026-01-10T00:00:00Z"))
        self.assertIn("no news for", self.session_start("2026-01-15T00:00:00Z"))

    def test_the_stale_nudge_survives_a_long_list(self):
        for number in range(1, 201):
            self.at("2026-01-01T00:00:00Z", self.add, title="A fairly long title, %d" % number)
        context = self.session_start("2026-02-01T00:00:00Z")
        self.assertLessEqual(len(context), cli.HOOK_TEXT_LIMIT)
        self.assertIn(cli.STALE_STEPS, context)
        self.assertIn("- Q5 A fairly long title, 5 (no news for 31 days)", context)

    def test_dismiss_archives_the_question_and_tells_claude(self):
        self.add(title="Which DB?")
        code, out, _ = run("dismiss", "1", "--note", "We dropped the feature")
        self.assertEqual(code, 0)
        self.assertIn("Dismissed Q1.", out)
        self.assertIn("dismissed", run("list", "--status", "archived")[1])
        self.assertIn("user dismissed (v1): We dropped the feature", run("show", "1")[1])
        inbox = run("inbox")[1]
        self.assertIn("demo Q1 (Which DB?) dismissed: it no longer matters", inbox)
        self.assertIn("Note: We dropped the feature", inbox)
        self.assertEqual(run("dismiss", "1")[0], 2)

    def test_stale_lists_the_quiet_open_questions_and_checked_keeps_one(self):
        self.at("2026-01-01T00:00:00Z", self.add, title="Which DB?")
        self.at("2026-01-05T00:00:00Z", self.add, title="Which port?")
        self.at("2026-01-20T00:00:00Z", self.add, title="Fresh")
        code, out, _ = self.at("2026-01-21T00:00:00Z", run, "stale")
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            [
                "Open questions in demo with no news for 14 days or more, the oldest first:",
                "- Q1 Which DB? (no news for 20 days)",
                "- Q2 Which port? (no news for 16 days)",
            ],
        )
        code, out, _ = self.at("2026-01-21T00:00:00Z", run, "checked", "Q1")
        self.assertEqual(code, 0)
        self.assertIn("Marked Q1 checked: it isn't stale again for 14 days.", out)
        listed = json.loads(self.at("2026-01-21T00:00:00Z", run, "stale", "--json")[1])
        self.assertEqual([q["number"] for q in listed], [2])
        self.assertEqual(listed[0]["quiet_days"], 16)
        self.store.answer("demo", 2, "a", "")
        self.assertEqual(
            self.at("2026-01-21T00:00:00Z", run, "stale")[1].strip(), "No stale questions in demo."
        )
        self.assertEqual(run("checked", "2")[0], 2)

    def test_withdraw_needs_a_reason_and_shows_it(self):
        self.add()
        self.assertEqual(run("withdraw", "1", "--note", " ")[0], 2)
        code, out, _ = run("withdraw", "1", "--note", "Settled by Q2")
        self.assertEqual(code, 0)
        self.assertIn("Withdrew Q1.", out)
        self.assertIn("[withdrawn,", run("list", "--status", "archived")[1])
        self.assertIn("claude withdrawn (v1): Settled by Q2", run("show", "1")[1])
        self.assertEqual(run("inbox")[1].strip(), "Nothing new from the user.")

    def test_inbox_hands_over_everything_at_once(self):
        # `tempo inbox` and `tempo wait` print to a Bash tool, which has a larger limit.
        for number in range(1, 61):
            self.add()
            self.store.answer("demo", number, "a", "A long note. " * 20)
        out = run("inbox")[1]
        self.assertIn("demo Q60 ", out)
        self.assertEqual(self.store.undelivered("demo"), [])

    def test_an_answer_whose_text_cannot_be_built_is_not_lost(self):
        self.add(title="Which DB?", options=["Postgres", "SQLite"])
        self.store.answer("demo", 1, "a")
        with mock.patch.object(cli, "_describe_inbox", side_effect=RuntimeError("broken")):
            _, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        self.assertEqual(out, "")
        self.assertEqual(len(self.store.undelivered("demo")), 1)
        self.assertIn("answered (a) Postgres", run("inbox")[1])

    def test_an_answer_naming_a_letter_its_version_lacks_is_still_delivered(self):
        # An older bug could save an answer whose letter its question version does not have.
        self.add()
        self.store.answer("demo", 1, "a")
        run("inbox")
        self.store.db.execute("UPDATE entries SET choice = 'c' WHERE kind = 'answer'")
        self.store.reopen("demo", 1)
        self.store.answer("demo", 1, "b", "Changed my mind")
        _, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("changed the answer to (b) Right / Note: Changed my mind", context)
        self.assertIn("Before: (c)", context)
        self.assertEqual(self.store.undelivered("demo"), [])

    def test_a_session_in_the_root_folder_takes_no_news(self):
        # "/" has no folder name, so its project name is empty, which is no project.
        del os.environ["TEMPO_PROJECT"]
        self.add(project="shop")
        self.store.answer("shop", 1, "a")
        payload = json.dumps({"cwd": "/", "stop_hook_active": False})
        for event in ("user-prompt-submit", "stop"):
            self.assertEqual(run("hook", event, stdin=payload)[1], "", event)
        self.assertEqual(len(self.store.undelivered("shop")), 1)

    def test_session_start_hook_stays_quiet_in_a_thread(self):
        with (
            mock.patch.dict("os.environ", {"TEMPO_IN_THREAD": "1"}),
            mock.patch.object(cli, "start_server") as start,
        ):
            code, out, _ = run("hook", "session-start", stdin="{}")
        self.assertEqual((code, out), (0, ""))
        start.assert_not_called()

    def test_user_prompt_hook_stays_quiet_in_a_thread(self):
        self.add()
        self.store.answer("demo", 1, "b")
        with mock.patch.dict("os.environ", {"TEMPO_IN_THREAD": "1"}):
            code, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("answered (b) Right", run("inbox")[1])

    def test_stop_hook_stays_quiet_in_a_thread(self):
        with (
            mock.patch.dict("os.environ", {"TEMPO_IN_THREAD": "1"}),
            mock.patch.object(cli, "stop_outcome", return_value=("Carry on", "demo", "")) as reason,
        ):
            code, out, _ = run("hook", "stop", stdin="{}")
        self.assertEqual((code, out), (0, ""))
        reason.assert_not_called()

    def test_a_changed_answer_says_what_it_was_before(self):
        self.add()
        self.store.answer("demo", 1, "a")
        run("inbox")
        self.store.reopen("demo", 1)
        self.store.answer("demo", 1, None, "Neither, go up")
        _, out, _ = run("inbox")
        self.assertIn("changed the answer to Neither, go up", out)
        self.assertIn("Before: (a) Left", out)

    def test_answer_records_the_answer_as_the_page_does(self):
        self.add(title="Left or right?")
        code, out, _ = run("answer", "Q1", "B", "--note", "Nicer view")
        self.assertEqual((code, out), (0, "Answered Q1: (b) Right / Note: Nicer view\n"))
        question = self.store.get("demo", 1)
        self.assertEqual(question["status"], "answered")
        self.assertEqual(
            (question["answer"]["author"], question["answer"]["choice"]), ("user", "b")
        )

    def test_answer_takes_a_code_such_as_12b(self):
        # As `tempo show 1b` and `/tempo:answer 1b` do, and as the README says.
        self.add()
        self.assertEqual(run("answer", "1b"), (0, "Answered Q1: (b) Right\n", ""))
        self.add()
        code, out, _ = run("answer", "Q2B", "--note", "Nicer view")
        self.assertEqual((code, out), (0, "Answered Q2: (b) Right / Note: Nicer view\n"))
        self.add()
        self.assertEqual(run("answer", "3a", "a")[:2], (0, "Answered Q3: (a) Left\n"))
        # The letter may still come after an option, as before it became optional.
        self.add()
        code, out, _ = run("answer", "4", "--note", "Nicer view", "b")
        self.assertEqual((code, out), (0, "Answered Q4: (b) Right / Note: Nicer view\n"))

    def test_answer_needs_one_option_and_a_code_that_agrees(self):
        self.add(options=["Yes", "No"])
        code, _, err = run("answer", "1b", "a")
        self.assertEqual(
            (code, err), (2, "tempo: Q1b names option (b), but option (a) was given too\n")
        )
        code, _, err = run("answer", "1a", "no")
        self.assertEqual(
            (code, err), (2, "tempo: Q1a names option (a), but option (b) was given too\n")
        )
        code, _, err = run("answer", "1")
        self.assertEqual((code, err), (2, "tempo: Give the option's letter, such as Q1a\n"))
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(["answer", "1", "--bogus"])
        self.assertIn("unrecognized arguments: --bogus", err.getvalue())
        for typed in ("1bc", "abc"):
            with self.subTest(typed=typed):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as end:
                    cli.main(["answer", typed])
                self.assertEqual(end.exception.code, 2)
                self.assertIn("use a number such as 12, or a code such as 12b", err.getvalue())
        self.assertEqual(self.store.get("demo", 1)["status"], "open")

    def test_answer_names_the_version_it_answered_once_reworded(self):
        self.add()
        self.store.reword("demo", 1, "Swapped", options=["Right", "Left"])
        code, out, _ = run("answer", "1", "b")
        self.assertEqual((code, out), (0, "Answered Q1 (version 2): (b) Left\n"))

    def test_answer_with_the_version_read_answers_it(self):
        self.add()
        self.store.reword("demo", 1, "Swapped", options=["Right", "Left"])
        code, out, _ = run("answer", "1", "b", "--version", "2")
        self.assertEqual((code, out), (0, "Answered Q1 (version 2): (b) Left\n"))

    def test_answer_refuses_a_version_claude_has_reworded_since(self):
        self.add(options=["Left", "Right", "Up"])
        self.store.reword("demo", 1, "Fewer", options=["Up", "Down"])
        stale = "tempo: Q1 changed since you looked at it (now version 2); check it again\n"
        # (c) is gone from the new wording: the refusal still says why, not "no such option".
        for letter in ("a", "c"):
            code, out, err = run("answer", "1", letter, "--version", "1")
            self.assertEqual((code, out, err), (2, "", stale))
        self.assertEqual(self.store.get("demo", 1)["status"], "open")

    def test_answer_rejects_an_unknown_option_or_question(self):
        self.add()
        code, _, err = run("answer", "1", "z")
        self.assertEqual((code, err), (2, "tempo: Option (z) does not exist\n"))
        code, _, err = run("answer", "9", "a")
        self.assertEqual((code, err), (2, "tempo: Q9 does not exist in demo\n"))
        self.assertEqual(self.store.get("demo", 1)["status"], "open")

    def test_answer_takes_an_options_text_in_any_case(self):
        self.add(title="Ship it?", options=["Yes", "No."])
        code, out, _ = run("answer", "Q1", "yes")
        self.assertEqual((code, out), (0, "Answered Q1: (a) Yes\n"))
        self.add(title="Ship it?", options=["Yes", "No."])
        self.assertEqual(run("answer", "2", "NO")[1], "Answered Q2: (b) No.\n")

    def test_answer_and_reply_take_another_project(self):
        self.add(project="shop")
        self.assertEqual(run("reply", "1", "Why?", "--project", "shop")[0], 0)
        self.assertEqual(run("answer", "1", "a", "--project", "shop")[0], 0)
        self.assertEqual(self.store.get("shop", 1)["status"], "answered")

    def test_an_answer_from_the_terminal_reaches_claude_like_one_from_the_page(self):
        self.add(title="Left or right?")
        run("answer", "1", "b", "--note", "Nicer view")
        terminal = run("inbox")[1]
        self.assertEqual(run("inbox")[1], "Nothing new from the user.\n")
        self.store.reopen("demo", 1)
        self.store.db.execute("DELETE FROM entries")
        self.store.answer("demo", 1, "b", "Nicer view")
        self.assertEqual(terminal, run("inbox")[1])
        self.assertIn("demo Q1 (Left or right?) answered (b) Right / Note: Nicer view", terminal)

    def test_reply_records_a_follow_up_that_reaches_claude(self):
        self.add(title="Left or right?")
        code, out, _ = run("reply", "1", "What is on the left?")
        self.assertEqual((code, out), (0, "Added your follow-up to Q1.\n"))
        _, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("demo Q1 (Left or right?) asks for more: What is on the left?", context)
        self.assertEqual(run("inbox")[1], "Nothing new from the user.\n")

    def test_a_note_or_follow_up_starting_with_a_dash_is_text(self):
        # The note as --note=..., the follow-up after --.
        self.add()
        self.assertEqual(run("reply", "1", "--project", "demo", "--", "-x")[0], 0)
        self.assertEqual(run("answer", "1", "a", "--note=--force")[0], 0)
        entries = self.store.get("demo", 1)["entries"]
        self.assertEqual([e["body"] for e in entries], ["-x", "--force"])

    def test_reply_needs_some_text(self):
        self.add()
        code, _, err = run("reply", "1", "  ")
        self.assertEqual(code, 2)
        self.assertIn("follow-up", err)
        self.assertEqual(self.store.get("demo", 1)["entries"], [])

    def test_status_counts_this_project_or_every_project(self):
        self.add()
        self.add()
        self.add()
        self.add(project="shop")
        self.store.answer("demo", 2, "a")
        self.assertEqual(run("status"), (0, "? 2\n", ""))
        self.assertEqual(run("status", "--all"), (0, "? 3\n", ""))
        self.assertEqual(run("status", "--project", "shop"), (0, "? 1\n", ""))
        self.assertEqual(run("status", "--project", "none"), (0, "", ""))

    def test_status_counts_the_project_the_folder_is_filed_under(self):
        repo = os.path.realpath(self.tmp.name)
        self.add(project="shop")
        self.add(project="other")
        self.store.see_folder(os.path.basename(repo), repo)
        self.store.db.execute("UPDATE folders SET project = 'shop' WHERE path = ?", (repo,))
        self.store.db.commit()
        env = {key: value for key, value in os.environ.items() if key != "TEMPO_PROJECT"}
        with (
            mock.patch.dict("os.environ", env, clear=True),
            mock.patch.object(cli, "folder_path", return_value=repo),
        ):
            self.assertEqual(run("status"), (0, "? 1\n", ""))
        with (
            mock.patch.dict("os.environ", env, clear=True),
            mock.patch.object(cli, "folder_path", return_value=os.path.join(repo, "unknown")),
        ):
            self.assertEqual(run("status"), (0, "", ""))

    def test_status_prints_nothing_when_nothing_is_open(self):
        self.add()
        self.store.answer("demo", 1, "a")
        self.assertEqual(run("status"), (0, "", ""))

    def test_status_never_creates_a_database(self):
        missing = os.path.join(self.tmp.name, "nowhere", "questions.db")
        with mock.patch.dict("os.environ", {"TEMPO_DB": missing}):
            self.assertEqual(run("status"), (0, "", ""))
        self.assertFalse(os.path.exists(os.path.dirname(missing)))

    def test_status_never_migrates_and_reads_what_it_can(self):
        path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE questions (project TEXT, number INTEGER, status TEXT)")
        old.execute("INSERT INTO questions VALUES ('demo', 1, 'open')")
        old.commit()
        old.close()
        empty = os.path.join(self.tmp.name, "empty.db")
        open(empty, "w").close()
        with mock.patch.dict("os.environ", {"TEMPO_DB": path}):
            self.assertEqual(run("status"), (0, "? 1\n", ""))
        with mock.patch.dict("os.environ", {"TEMPO_DB": empty}):
            self.assertEqual(run("status"), (0, "", ""))
        old = sqlite3.connect(path)
        self.addCleanup(old.close)
        tables = [row[0] for row in old.execute("SELECT name FROM sqlite_master")]
        self.assertEqual(
            (tables, old.execute("PRAGMA user_version").fetchone()[0]), (["questions"], 0)
        )

    def test_status_reads_a_database_no_one_has_open(self):
        # With no connection open, a WAL database has no -shm file; status must still read it.
        self.add()
        self.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.store.db.close()
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.env["TEMPO_DB"] + suffix)
        self.assertEqual(run("status"), (0, "? 1\n", ""))

    def test_status_never_writes_a_log_left_by_a_killed_process(self):
        # A process killed with writes still in the write-ahead log leaves it behind. A
        # read-write connection would copy the log into the file when it closes.
        self.add()
        self.store.db.close()
        path = self.env["TEMPO_DB"]
        script = (
            "import os, sqlite3, sys\n"
            "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "db.execute('PRAGMA wal_autocheckpoint = 0')\n"
            "db.execute(\"UPDATE questions SET project = 'shop'\")\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script, path], check=True)

        def state():
            with open(path, "rb") as file:
                return file.read(), os.path.getsize(path + "-wal")

        before = state()
        self.assertGreater(before[1], 0)
        # The count comes from the log: the question moved to shop only there.
        self.assertEqual(run("status", "--project", "shop"), (0, "? 1\n", ""))
        self.assertEqual(state(), before)

    def test_session_start_tells_claude_to_use_tempo_and_lists_open_questions(self):
        self.add()
        self.add(title="Ship it?", goal="Release 0.4", start_here="unlocks the rest")
        with mock.patch.object(cli, "start_server") as start:
            _, out, _ = run("hook", "session-start", stdin="{}")
        start.assert_called_once()
        context = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "SessionStart")
        self.assertIn("goes in Tempo with `tempo add`", context["additionalContext"])
        self.assertIn(
            "Q1 Which way? http://127.0.0.1:%d/#/demo/1" % TEST_PORT, context["additionalContext"]
        )
        self.assertIn(
            "Q2 Ship it? [Release 0.4, start here] http://127.0.0.1:%d/#/demo/2" % TEST_PORT,
            context["additionalContext"],
        )
        self.assertIn("Give every question a goal", context["additionalContext"])
        self.assertIn("only when its answer really unlocks", context["additionalContext"])

    def stop(self, *replies, active=False):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as transcript:
            self.addCleanup(os.remove, transcript.name)
            for kind, content in replies:
                transcript.write(json.dumps({"type": kind, "message": {"content": content}}))
                transcript.write("\n")
        payload = {"transcript_path": transcript.name, "stop_hook_active": active}
        return run("hook", "stop", stdin=json.dumps(payload))[1]

    def test_stop_sends_back_options_asked_only_in_chat(self):
        out = self.stop(
            ("user", "Which one?"),
            ("assistant", [{"type": "text", "text": "Pick one:\n- (a) Left\n- (b) Right"}]),
        )
        self.assertTrue(continued(out))
        # The example link names the page's own port (TEMPO_PORT here), not 2204.
        self.assertIn("[Q5](http://127.0.0.1:%d/#/…)" % TEST_PORT, continued(out))

    def test_stop_sends_back_questions_the_closing_list_does_not_record(self):
        closing = "\n\nOpen questions in demo:\n- Q1: Which way? http://127.0.0.1:2204/#/demo/1"
        cases = {
            "options": "Pick one:\n- (a) Left\n- (b) Right",
            "options and the closing list": "Pick one:\n- (a) Left\n- (b) Right" + closing,
            "yes or no": "May I clean up the database? Reply yes or no.",
            "permission over steps": "May I do this?\n1. Back up\n2. Clean up" + closing,
            "should I": "Done.\n\nShould I also update the docs?",
            "do you want": "- Do you want me to push it?",
            "bold closing list": "May I push?\n\n- **Q1** Which way? [Release] http://127.0.0.1:2204/#/demo/1",
            "tempo add named, not run": "(a) Left (b) Right. I will run tempo add next.",
        }
        for name, text in cases.items():
            with self.subTest(name):
                out = self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))
                self.assertTrue(continued(out))
                self.assertIn("tempo add", continued(out))

    def test_stop_ignores_code_quotes_and_statements(self):
        cases = {
            "code block": "Fixed:\n```\nif ask:\n    print('May I go? Reply yes')\n```",
            "inline code": "The hook now matches `Should I …?`.",
            "quoted line": "You wrote:\n> May I clean up the database? Reply yes or no.",
            "quoted phrase": 'The text "May I clean up? Reply yes or no." was missed before.',
            "statement": "I can update the docs next. Steps:\n1. Back up\n2. Clean up",
            "how can I": "How can I tell? The log shows it.",
        }
        for name, text in cases.items():
            with self.subTest(name):
                reply = [("user", "Go"), ("assistant", [{"type": "text", "text": text}])]
                self.assertEqual(self.stop(*reply), "")

    def test_stop_catches_questions_in_their_many_forms(self):
        # From the second bug hunt's replies (stop_detect.py, stop_detect2.py).
        cases = [
            "Should I go ahead and delete the old branch?",
            "Which do you prefer:\n(a) Postgres\n(b) SQLite",
            "Which do you prefer:\n- a) Postgres\n- b) SQLite",
            "Which do you prefer?\n1. Postgres\n2. SQLite",
            "Which do you prefer:\n**A.** Postgres\n**B.** SQLite",
            "Shall we merge it now?",
            "Let me know if you want me to push the branch.",
            "Want me to open the PR?",
            "I'll push it once you confirm: should I push to origin?",
            "Next steps for you:\n- Say whether I should delete the branch.",
            'Should I delete "old-branch" now?',
            "Should I run `git push --force` now?",
            "Is it OK if I delete the branch?",
            "Would you prefer Postgres or SQLite?",
            "Ready to merge — go ahead?",
            "Should I merge? I recommend yes, the tests pass.",
            # A dot inside the question: versions, file names, paths, abbreviations.
            "Should I tag v0.5.4 now?",
            "Should I edit README.md as well?",
            "May I delete ~/.claude/tempo/server.log?",
            "Do you want me to bump it to 0.6.0?",
            "Should I open the PR, e.g. against main?",
            "Should I tag v0.5.4 now? (y/n)",
        ]
        for text in cases:
            with self.subTest(text):
                out = self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))
                self.assertTrue(continued(out))

    def test_stop_lets_statements_and_questions_it_answers_itself_through(self):
        cases = [
            "I asked myself: should I refactor this? No, it's fine as is.",
            'The docs say: "Can I use WAL mode?" Yes.',
            "Fixed the bug where (a) the hook crashed and (b) the server hung.",
            "Done. The test asks `Should I retry?` and returns.",
            "Do you want to know why? Because the lock was missing.",
            "Two bugs: (a) the race and (b) the leak. Both fixed.",
            "Let me know if anything looks off.",
            "Tell me if I missed something.",
            "Let me know whether the page loads now.",
        ]
        for text in cases:
            with self.subTest(text):
                reply = [("user", "Go"), ("assistant", [{"type": "text", "text": text}])]
                self.assertEqual(self.stop(*reply), "")

    def test_stop_catches_a_request_to_pick_between_choices(self):
        cases = [
            "**Pending steps for you:** tell me A, B or C.",
            "**Pending steps for you:** reply with A, B or C.",
            "Pick A or B.",
            "Choose one of 1a or 1b.",
            "Answer with a, b, or c.",
            "Reply with **A** or **B** and I will carry on.",
            "Tell me: A or B?",
            "Please choose either 1 or 2.",
        ]
        for text in cases:
            with self.subTest(text):
                out = self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))
                self.assertTrue(continued(out))

    def test_stop_lets_a_request_to_do_something_through(self):
        cases = [
            "run bin/setup",
            "tell me when it finishes",
            "reply here if it fails",
            "Pending steps: run tempo serve --background",
            "Pick a name you like or keep the old one.",
            "Tell me what you think or leave a note.",
            "Choose a port or use the default.",
        ]
        for text in cases:
            with self.subTest(text):
                reply = [("user", "Go"), ("assistant", [{"type": "text", "text": text}])]
                self.assertEqual(self.stop(*reply), "")

    def test_stop_exempts_a_request_to_pick_that_tempo_already_has(self):
        # The open question the link names.
        for _ in range(4):
            self.add()
        ask = "Tell me A, B or C."
        cases = {
            "ran tempo add": [
                ("user", "Go"),
                ("assistant", [bash("tempo add --title T", "t1")]),
                ("user", [result("t1", "Added Q1")]),
                ("assistant", [{"type": "text", "text": ask}]),
            ],
            "ran tempo reword": [
                ("user", "Go"),
                ("assistant", [bash("tempo reword 3 --note N", "t2")]),
                ("user", [result("t2", "Reworded Q3")]),
                ("assistant", [{"type": "text", "text": ask}]),
            ],
            "ran tempo context": [
                ("user", "Go"),
                ("assistant", [bash("tempo context 3 --note N", "t3")]),
                ("user", [result("t3", "Added context to Q3")]),
                ("assistant", [{"type": "text", "text": ask}]),
            ],
            "linked": [
                ("user", "Go"),
                (
                    "assistant",
                    [{"type": "text", "text": ask + " See http://127.0.0.1:2204/#/demo/4"}],
                ),
            ],
            "code": [("user", "Go"), ("assistant", [{"type": "text", "text": "`%s`" % ask}])],
            "quoted": [("user", "Go"), ("assistant", [{"type": "text", "text": "> %s" % ask}])],
        }
        for name, replies in cases.items():
            with self.subTest(name):
                self.assertEqual(self.stop(*replies), "")

    def test_stop_lets_tempo_questions_and_old_replies_through(self):
        # The open questions the replies link to.
        for _ in range(5):
            self.add()
        options = [{"type": "text", "text": "(a) Left (b) Right"}]
        linked = [{"type": "text", "text": "(a) Left (b) Right http://127.0.0.1:2204/#/demo/1"}]
        added = [bash("tempo add --title T", "toolu_1")]
        reworded = [bash("tempo reword 3 --note N", "toolu_2")]
        yes_no = [{"type": "text", "text": "May I clean up? Reply yes or no.\n- Q1: T http://x"}]
        heading = [{"type": "text", "text": "**Q5: Push?** http://127.0.0.1:2204/#/demo/5\nMay I?"}]
        cases = {
            "linked": [("user", "Q?"), ("assistant", linked)],
            "linked in a heading": [("user", "Q?"), ("assistant", heading)],
            "yes or no added": [("user", "Q?"), ("assistant", added), ("assistant", yes_no)],
            "reworded": [("user", "Q?"), ("assistant", reworded), ("assistant", options)],
            "added": [("user", "Q?"), ("assistant", added), ("assistant", options)],
            "earlier reply": [("assistant", options), ("user", "Thanks"), ("assistant", [])],
            "after a tool result": [
                ("user", "Q?"),
                ("assistant", added),
                ("user", [result("toolu_1", "Added Q1")]),
                ("assistant", options),
            ],
            "added from a path, after cd and a setting": [
                ("user", "Q?"),
                ("assistant", [bash("cd ~/x && TEMPO_PROJECT=x bin/tempo add --title T", "t3")]),
                ("user", [result("t3", "Added Q1")]),
                ("assistant", options),
            ],
            "linked in the same paragraph": [
                ("user", "Q?"),
                (
                    "assistant",
                    [{"type": "text", "text": "Added Q4 http://127.0.0.1:2204/#/demo/4. May I?"}],
                ),
            ],
        }
        for name, replies in cases.items():
            with self.subTest(name):
                self.assertEqual(self.stop(*replies), "")
        self.assertEqual(self.stop(("user", "Q?"), ("assistant", options), active=True), "")
        self.assertEqual(run("hook", "stop", stdin="{}")[1], "")

    def test_stop_is_not_fooled_by_a_failed_or_unrelated_tempo_add_or_a_far_link(self):
        ask = "Should I delete the old branch?"
        closing = "http://127.0.0.1:2204/#/demo/3"
        cases = {
            "grep for tempo add": [bash("grep -rn 'tempo add' skills/", "t1"), result("t1", "")],
            "failed tempo add": [
                bash("tempo add --title 'Delete it?'", "t1"),
                result("t1", "tempo: the following arguments are required: --context", True),
            ],
            "tempo add named in another tool": [
                {"type": "tool_use", "id": "t1", "name": "Write", "input": {"content": "tempo add"}}
            ],
            "numbered closing list": "\n\nOpen questions:\n1. Q3 Pick a DB " + closing,
            "closing list as a table": "\n\n| Q3 | Pick a DB | %s |" % closing,
            "closing list after a blank line": "\n\nOpen questions:\n- Q3 Pick a DB " + closing,
        }
        for name, extra in cases.items():
            with self.subTest(name):
                if isinstance(extra, str):
                    reply = [("assistant", [{"type": "text", "text": ask + extra}])]
                else:
                    uses = [block for block in extra if block["type"] == "tool_use"]
                    results = [block for block in extra if block["type"] == "tool_result"]
                    reply = [("assistant", uses)]
                    reply += [("user", results)] if results else []
                    reply += [("assistant", [{"type": "text", "text": ask}])]
                out = self.stop(("user", "Go"), *reply)
                self.assertTrue(continued(out))

    def test_stop_hands_over_new_answers_once(self):
        self.add(title="Left or right?")
        self.store.answer("demo", 1, "b")
        reply = [("user", "Go"), ("assistant", [{"type": "text", "text": "Done."}])]
        self.assertEqual(self.stop(*reply, active=True), "")
        out = continued(self.stop(*reply))
        self.assertIn("demo Q1 (Left or right?) answered (b) Right", out)
        self.assertEqual(self.stop(*reply), "")

    def test_stop_hands_over_answers_before_anything_else(self):
        self.add()
        self.add()
        self.store.answer("demo", 1, "a")
        options = [("user", "Go"), ("assistant", [{"type": "text", "text": "(a) Up (b) Down"}])]
        self.assertIn("answered (a) Left", continued(self.stop(*options)))
        self.assertIn("tempo add", continued(self.stop(*options)))

    def test_stop_raises_follow_ups_left_unanswered(self):
        self.add(title="Ship it?")
        self.add()
        self.store.follow_up("demo", 1, "What is left?")
        self.marker(os.getpid())  # A wait is running, so only the follow-up can block.
        reply = [("user", "Go"), ("assistant", [{"type": "text", "text": "Done."}])]
        # New news is handed over first; the follow-up then gets a few minutes.
        self.assertIn("asks for more: What is left?", continued(self.stop(*reply)))
        self.assertEqual(self.stop(*reply), "")
        self.store.db.execute("UPDATE entries SET delivered_at = '2026-01-01T10:00:00Z'")
        out = continued(self.stop(*reply))
        self.assertIn("demo Q1 (Ship it?) asked: What is left?", out)
        self.assertIn("`tempo reword 1 --context`", out)
        self.assertEqual(self.stop(*reply, active=True), "")
        self.store.reword("demo", 1, "Answered the follow-up", context="Only the docs.")
        self.assertEqual(self.stop(*reply), "")
        # On an answered question, the reply goes in the thread: a reword would reopen it.
        self.store.answer("demo", 2, "a")
        self.store.follow_up("demo", 2, "Sure?")
        self.store.take_undelivered("demo")
        self.store.db.execute("UPDATE entries SET delivered_at = '2026-01-01T10:00:00Z'")
        self.assertIn("`tempo context 2`", continued(self.stop(*reply)))
        self.assertIn("hook stop demo blocked: unanswered follow-ups 1", self.hook_log())

    def test_stop_no_longer_asks_for_a_wait_while_questions_are_open(self):
        # The hooks start the wait themselves, so Claude never has to.
        reply = [("user", "Go"), ("assistant", [{"type": "text", "text": "Done."}])]
        self.add()
        self.assertEqual(self.stop(*reply), "")

    def test_stop_lets_the_reply_end_on_any_error(self):
        self.add()
        with mock.patch.object(cli, "deliver_inbox", side_effect=RuntimeError):
            self.assertEqual(run("hook", "stop", stdin="{}")[1], "")

    def test_hooks_never_block_the_session_on_a_tempo_error(self):
        # A session started in / has no folder name, so finding its project fails.
        del os.environ["TEMPO_PROJECT"]
        with mock.patch.object(cli, "start_server") as start:
            for event in ("user-prompt-submit", "session-start"):
                code, out, _ = run("hook", event, stdin=json.dumps({"cwd": "/"}))
                self.assertEqual((code, out), (0, ""), event)
        start.assert_called_once()

    def hook_log(self):
        """The hook lines of server.log, without their times."""
        with open(os.path.join(self.tmp.name, "server.log"), encoding="utf-8") as file:
            lines = [line.split(" ", 1)[1] for line in file.read().splitlines()]
        return [line for line in lines if line.startswith("hook ")]

    def test_each_hook_run_writes_one_log_line(self):
        reply = [("user", "Go"), ("assistant", [{"type": "text", "text": "Done."}])]
        options = [("user", "Go"), ("assistant", [{"type": "text", "text": "(a) Up (b) Down"}])]
        self.add()
        with mock.patch.object(cli, "start_server", return_value=True):
            run("hook", "session-start", stdin="{}")
        run("hook", "user-prompt-submit", stdin="{}")
        self.store.answer("demo", 1, "b", "A private note")
        run("hook", "user-prompt-submit", stdin="{}")
        self.add()
        self.stop(*options)
        self.stop(*reply)
        self.stop(*reply, active=True)
        with mock.patch.dict("os.environ", {"TEMPO_IN_THREAD": "1"}):
            run("hook", "stop", stdin="{}")
        with (
            mock.patch.object(cli, "start_server", return_value=True),
            mock.patch.object(cli, "session_note", side_effect=RuntimeError("broken")),
        ):
            run("hook", "session-start", stdin="{}")
        self.assertEqual(
            self.hook_log(),
            [
                "hook session-start demo note sent, page start requested",
                "hook user-prompt-submit demo nothing new",
                "hook user-prompt-submit demo delivered 1",
                "hook stop demo blocked: unrecorded question",
                "hook stop demo let through",
                "hook stop - let through: already sent back once",
                "hook stop - quiet: TEMPO_IN_THREAD",
                "hook session-start demo error: broken",
            ],
        )

    def test_a_log_problem_never_breaks_a_hook(self):
        self.add()
        self.store.answer("demo", 1, "b")
        with mock.patch.object(cli.log, "open_log", side_effect=OSError("disk full")):
            code, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        self.assertEqual(code, 0)
        self.assertIn("answered (b) Right", out)

    def test_hooks_ignore_input_that_is_not_an_object(self):
        for event in ("user-prompt-submit", "stop"):
            code, out, _ = run("hook", event, stdin="[]")
            self.assertEqual((code, out), (0, ""), event)

    def test_user_prompt_hook_ignores_other_projects(self):
        self.add(project="other")
        self.store.follow_up("other", 1, "Why?")
        with mock.patch.object(cli, "project_name", return_value="demo"):
            _, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        self.assertEqual(out, "")

    def test_user_prompt_hook_uses_the_project_override(self):
        self.add(project="Oak Shop")
        self.store.follow_up("Oak Shop", 1, "Why?")
        with mock.patch.dict("os.environ", {"TEMPO_PROJECT": "Oak Shop"}):
            _, out, _ = run("hook", "user-prompt-submit", stdin=json.dumps({"cwd": "/x/oakshop"}))
        self.assertIn("Oak Shop Q1", out)

    def test_user_prompt_hook_uses_the_folder_project_and_remembers_the_folder(self):
        del os.environ["TEMPO_PROJECT"]
        self.add(project="oakshop")
        hook = json.dumps({"cwd": "/x/oakshop"})
        _, out, _ = run("hook", "user-prompt-submit", stdin=hook)
        self.assertEqual(out, "")
        self.assertEqual(self.store.folders()[0]["project"], "oakshop")
        self.assertEqual(self.store.folders()[0]["path"], os.path.realpath("/x/oakshop"))
        self.store.rename_project("oakshop", "Oak Shop")
        self.store.follow_up("Oak Shop", 1, "Why?")
        _, out, _ = run("hook", "user-prompt-submit", stdin=hook)
        self.assertIn("Oak Shop Q1", out)

    def test_the_project_override_skips_the_folder(self):
        run("hook", "user-prompt-submit", stdin=json.dumps({"cwd": "/x/oakshop"}))
        self.assertEqual(self.store.folders(), [])

    def test_add_remembers_the_folder_and_uses_its_project(self):
        del os.environ["TEMPO_PROJECT"]
        add = ("add", "--title", "T", "--context", "C", "--option", "x", "--option", "y")
        with mock.patch.object(cli, "repo_path", return_value="/x/tempo-settings"):
            _, out, _ = run(*add)
            self.assertIn("Added Q1 in tempo-settings", out)
            self.store.rename_project("tempo-settings", "Tempo")
            _, out, _ = run(*add)
        self.assertIn("Added Q2 in Tempo", out)

    def test_still_reads_the_old_oq_settings(self):
        self.add(project="Oak Shop")
        self.store.follow_up("Oak Shop", 1, "Why?")
        with mock.patch.dict("os.environ", {"OQ_PROJECT": "Oak Shop", "OQ_PORT": "2299"}):
            del os.environ["TEMPO_PROJECT"], os.environ["TEMPO_PORT"]
            _, out, _ = run("hook", "user-prompt-submit", stdin=json.dumps({"cwd": "/x/oakshop"}))
        self.assertIn("Oak Shop Q1", out)
        self.assertIn("http://127.0.0.1:2299/", out)

    def test_the_new_settings_win_over_the_old_ones(self):
        with mock.patch.dict("os.environ", {"OQ_PROJECT": "old", "TEMPO_PROJECT": "new"}):
            self.assertEqual(cli._project(None), "new")

    def test_follow_ups_come_with_instructions(self):
        self.add()
        self.store.follow_up("demo", 1, "What is left?")
        _, out, _ = run("inbox")
        self.assertIn("asks for more: What is left?", out)
        self.assertIn("tempo reword", out)

    def test_a_note_that_asks_something_needs_a_reply(self):
        self.add()
        self.add()
        self.store.answer("demo", 1, "a", "Fine. Do we still need the skill?")
        self.store.answer("demo", 2, "b", "Nicer view")
        _, out, _ = run("inbox")
        self.assertIn("answer it in the question with `tempo context 1`", out)
        self.assertEqual(out.count("The note asks something"), 1)
        self.assertNotIn("reword", out)

    def test_wait_returns_as_soon_as_something_arrives(self):
        self.add()
        self.store.follow_up("demo", 1, "Hm?")
        code, out, _ = run("wait", "--timeout", "5", "--interval", "0.1")
        self.assertEqual(code, 0)
        self.assertIn("asks for more: Hm?", out)

    def test_wait_gives_up_after_the_timeout(self):
        clock = FakeClock()
        with (
            mock.patch.object(cli.time, "time", clock.time),
            mock.patch.object(cli.time, "sleep", clock.sleep),
        ):
            _, out, _ = run("wait", "--timeout", "1", "--interval", "0.25")
        self.assertIn("Nothing new", out)
        # It checked the inbox every 0.25 seconds until the second was up, without waiting.
        self.assertEqual(clock.slept, [0.25] * 4)

    def marker(self, pid, project="demo", wait=True, session=None):
        """Leave a wait marker for the pid; with wait, the pid also runs `tempo wait`."""
        path = os.path.join(self.tmp.name, "wait-%d.json" % pid)
        with open(path, "w") as file:
            json.dump({"pid": pid, "project": project, "session": session}, file)
        if wait:
            self.waits[pid] = WAIT
        return path

    def test_wait_leaves_a_marker_while_it_runs(self):
        seen = []

        def inbox(project, limit=None, session=None):
            seen.append(cli.wait_running("demo"))
            return "Answered"

        self.waits[os.getpid()] = WAIT  # The wait runs in this process.
        with mock.patch.object(cli, "take_inbox", side_effect=inbox):
            run("wait", "--timeout", "5")
        self.waits.clear()
        self.assertEqual(seen, [True])
        self.assertFalse(cli.wait_running("demo"))
        self.assertEqual([n for n in os.listdir(self.tmp.name) if n.startswith("wait-")], [])

    def test_inbox_for_every_project_shows_news_without_taking_it(self):
        self.add(project="blog")
        self.store.answer("blog", 1, "a")
        _, out, _ = run("inbox", "--all-projects")
        self.assertIn("blog Q1 (Which way?) answered (a) Left", out)
        self.assertIn("only shown", out)
        self.assertEqual(len(self.store.undelivered("blog")), 1)

    def test_wait_no_longer_waits_for_every_project(self):
        # One session's wait took other sessions' news; the option stays for one release.
        self.add(project="blog")
        self.store.answer("blog", 1, "a")
        self.add()
        self.store.follow_up("demo", 1, "Hm?")
        code, out, err = run("wait", "--all-projects", "--timeout", "5", "--interval", "0.1")
        self.assertEqual(code, 0)
        self.assertIn("demo Q1 (Which way?) asks for more: Hm?", out)
        self.assertNotIn("blog", out)
        self.assertIn("--all-projects is no longer used", err)
        self.assertEqual(len(self.store.undelivered("blog")), 1)

    def test_wait_ends_when_its_session_is_gone(self):
        # Once the session's shell is gone, the wait belongs to the system (pid 1), and news
        # it took would reach nobody.
        self.add()
        parents = iter([4242, 4242, 1])

        def meanwhile(seconds):
            self.store.follow_up("demo", 1, "Hm?")

        with (
            mock.patch.object(cli.os, "getppid", lambda: next(parents)),
            mock.patch.object(cli.time, "sleep", meanwhile),
        ):
            code, out, _ = run("wait", "--timeout", "5", "--interval", "0.1")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(len(self.store.undelivered("demo")), 1)

    def test_a_stopped_wait_removes_its_marker(self):
        # Claude Code stops the hooks' wait with SIGTERM on /exit.
        self.add()
        self.waits[os.getpid()] = HOOK_WAIT
        before = signal.getsignal(signal.SIGTERM)

        def stopped(seconds):
            os.kill(os.getpid(), signal.SIGTERM)

        with mock.patch.object(cli.time, "sleep", stopped), self.assertRaises(SystemExit) as end:
            run("hook", "wait", stdin="{}")
        self.assertEqual(end.exception.code, 128 + signal.SIGTERM)
        self.assertEqual([n for n in os.listdir(self.tmp.name) if n.startswith("wait-")], [])
        self.assertIn("hook wait demo ended: stopped", self.hook_log())
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_the_hooks_wait_wakes_claude_only_with_news(self):
        self.add()
        # The wait runs in this process, and has no marker yet when it looks for other
        # waits, so it must not count itself.
        self.waits[os.getpid()] = HOOK_WAIT

        def meanwhile(seconds):
            self.store.follow_up("demo", 1, "Hm?")

        with mock.patch.object(cli.time, "sleep", meanwhile):
            code, out, err = run("hook", "wait", stdin="{}")
        # Exit code 2 wakes Claude and shows it stderr.
        self.assertEqual((code, out), (2, ""))
        self.assertIn("demo Q1 (Which way?) asks for more: Hm?", err)
        self.assertEqual([n for n in os.listdir(self.tmp.name) if n.startswith("wait-")], [])
        self.assertIn("hook wait demo woke the session", self.hook_log())

    def test_the_hooks_wait_ends_quietly_after_its_timeout(self):
        self.add()
        clock = FakeClock()
        with (
            mock.patch.object(cli, "HOOK_WAIT_SECONDS", 4),
            mock.patch.object(cli.time, "time", clock.time),
            mock.patch.object(cli.time, "sleep", clock.sleep),
        ):
            self.assertEqual(run("hook", "wait", stdin="{}"), (0, "", ""))
        self.assertEqual(clock.slept, [2.0] * 2)
        self.assertEqual(self.hook_log(), ["hook wait demo waiting", "hook wait demo ended"])

    def test_the_hooks_wait_ends_at_once_with_nothing_to_wait_for(self):
        with mock.patch.object(cli.time, "sleep", side_effect=AssertionError("waited")):
            # No open questions.
            self.assertEqual(run("hook", "wait", stdin="{}"), (0, "", ""))
            # Another wait already covers the project.
            self.add()
            self.marker(4242)
            self.assertEqual(run("hook", "wait", stdin="{}"), (0, "", ""))
        self.assertEqual(
            self.hook_log(),
            ["hook wait demo quiet: no open questions", "hook wait demo quiet: a wait is running"],
        )

    def test_wait_follows_its_folder_when_the_project_is_renamed(self):
        del os.environ["TEMPO_PROJECT"]
        self.store.see_folder("shop", "/x/shop")
        self.add(project="shop")
        self.waits[os.getpid()] = WAIT  # The wait runs in this process.
        seen = []

        def meanwhile(seconds):
            # The user renames the project in Settings, then follows up under the new name.
            if not seen:
                self.store.rename_project("shop", "Shop")
            else:
                self.store.follow_up("Shop", 1, "Why?")
            seen.append(cli.wait_running("Shop"))

        with (
            mock.patch.object(cli, "folder_path", return_value="/x/shop"),
            mock.patch.object(cli.time, "sleep", meanwhile),
        ):
            _, out, _ = run("wait", "--timeout", "5", "--interval", "0.1")
        self.assertIn("Shop Q1 (Which way?) asks for more: Why?", out)
        # Its marker named the new project from the first check after the rename.
        self.assertEqual(seen, [False, True])

    def test_wait_running_matches_the_project_and_drops_dead_markers(self):
        self.marker(os.getpid(), project="other")
        self.assertFalse(cli.wait_running("demo"))
        self.marker(os.getpid(), project=None)
        self.assertTrue(cli.wait_running("demo"))
        ended = subprocess.Popen(["true"])
        ended.wait()
        dead = self.marker(ended.pid, wait=False)
        self.assertTrue(cli.wait_running("demo"))
        self.assertFalse(os.path.exists(dead))

    def test_each_session_has_a_wait_of_its_own(self):
        self.marker(os.getpid(), session="theirs")
        self.assertFalse(cli.wait_running("demo", "mine"))
        self.assertTrue(cli.wait_running("demo", "theirs"))
        # A wait for no session in particular, such as `tempo wait` in a shell, covers all.
        self.marker(os.getpid(), session=None)
        self.assertTrue(cli.wait_running("demo", "mine"))

    def older_marker(self, pid, command):
        """Leave the marker a Tempo older than 0.17.2 writes: no "session" key at all."""
        with open(os.path.join(self.tmp.name, "wait-%d.json" % pid), "w") as file:
            json.dump({"pid": pid, "project": "demo"}, file)
        self.waits[pid] = command

    def test_an_older_tempos_hook_wait_does_not_cover_a_session(self):
        # A session started before 0.17.2 runs the old hook wait, which takes every
        # answer in the project. The newer session must still start a wait of its own.
        self.older_marker(os.getpid(), HOOK_WAIT)
        self.assertFalse(cli.wait_running("demo", "mine"))
        # Without a session, as before: the project has a wait.
        self.assertTrue(cli.wait_running("demo"))

    def test_an_older_tempos_wait_in_a_shell_still_covers_a_session(self):
        self.older_marker(os.getpid(), WAIT)
        self.assertTrue(cli.wait_running("demo", "mine"))

    def session_start_note(self):
        with mock.patch.object(cli, "start_server", return_value=False):
            _, out, _ = run("hook", "session-start", stdin="{}")
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_a_new_session_names_older_sessions_taking_its_answers(self):
        older = "/usr/bin/python3 /cache/tempo/tempo/0.16.1/tempo/__main__.py hook wait"
        self.older_marker(4001, older)
        with mock.patch.object(cli, "_process_cwd", return_value="/work/shop"):
            note = self.session_start_note()
        self.assertIn(
            "A session started earlier in this project (/work/shop, Tempo 0.16.1, wait process"
            " 4001) runs a Tempo older than 0.17.2, which takes answers meant for other"
            " sessions, this one included. Tell the user to restart it: `/exit` in that"
            " session, then `claude --resume`.",
            note,
        )

    def test_only_older_hook_waits_of_this_project_are_named(self):
        self.older_marker(4001, WAIT)  # An older `tempo wait` in a shell.
        self.marker(4002, session=None)  # This Tempo's own marker.
        self.marker(4003, session="theirs")
        with open(os.path.join(self.tmp.name, "wait-4004.json"), "w") as file:
            json.dump({"pid": 4004, "project": "other"}, file)
        self.waits[4004] = HOOK_WAIT
        self.waits[4002] = self.waits[4003] = HOOK_WAIT
        self.assertNotIn("older than 0.17.2", self.session_start_note())

    def test_many_older_sessions_are_counted_past_the_first_few(self):
        for pid in range(4001, 4006):
            self.older_marker(pid, HOOK_WAIT)
        with mock.patch.object(cli, "_process_cwd", return_value=None) as cwd:
            note = self.session_start_note()
        self.assertEqual(cwd.call_count, cli.OLDER_NAMED)
        self.assertIn(
            "5 sessions started earlier in this project (wait process 4001; wait process"
            " 4002; wait process 4003; 2 more) run a Tempo older than 0.17.2",
            note,
        )
        self.assertIn("Tell the user to restart them: `/exit` in each", note)

    def test_an_older_marker_counts_when_ps_cannot_tell_its_command(self):
        self.older_marker(os.getpid(), HOOK_WAIT)
        with mock.patch.object(cli, "_wait_processes", return_value=None):
            self.assertTrue(cli.wait_running("demo", "mine"))

    def test_add_records_the_claude_session_that_asks(self):
        session = {"CLAUDE_CODE_SESSION_ID": "s-1", "CLAUDE_PID": "4242"}
        with mock.patch.dict(os.environ, session):
            options = ["--option", "Left", "--option", "Right"]
            run("add", "--title", "Which way?", "--context", "Pick.", *options)
        row = self.store.db.execute("SELECT session, session_pid FROM questions").fetchone()
        self.assertEqual((row["session"], row["session_pid"]), ("s-1", 4242))

    def test_a_hook_takes_only_its_own_sessions_news(self):
        self.store.add("demo", "Mine?", "Pick.", ["L", "R"], session="mine", session_pid=101)
        self.store.add("demo", "Theirs?", "Pick.", ["L", "R"], session="theirs", session_pid=202)
        self.store.answer("demo", 1, "a")
        self.store.answer("demo", 2, "a")
        with mock.patch.object(cli, "claude_running", return_value=True):
            text = cli.take_inbox("demo", session="mine")
        self.assertIn("Q1", text)
        self.assertNotIn("Q2", text)
        self.assertEqual([e["number"] for e in self.store.undelivered("demo")], [2])

    def test_claude_running_needs_the_pid_to_still_run_claude(self):
        def ps(command):
            listing = subprocess.CompletedProcess([], 0, stdout=command + "\n")
            return mock.patch.object(cli.subprocess, "run", return_value=listing)

        pid = os.getpid()  # Alive; what ps says it runs is made up below.
        for command, expected in [
            ("claude", True),
            ("/usr/local/bin/node /usr/local/bin/claude --continue", True),
            # A reused pid, even one whose path has a .claude folder in it.
            ("/Users/a/.claude/worktrees/x/.venv/bin/python -m unittest", False),
        ]:
            with mock.patch.dict(cli._claude_seen, clear=True), ps(command):
                self.assertEqual(cli.claude_running(pid), expected, command)
        ended = subprocess.Popen(["true"])
        ended.wait()
        with mock.patch.dict(cli._claude_seen, clear=True):
            self.assertFalse(cli.claude_running(ended.pid))

    def test_claude_running_asks_ps_at_most_every_half_minute(self):
        clock = FakeClock()
        listing = subprocess.CompletedProcess([], 0, stdout="claude\n")
        with (
            mock.patch.dict(cli._claude_seen, clear=True),
            mock.patch.object(cli.time, "time", clock.time),
            mock.patch.object(cli.subprocess, "run", return_value=listing) as ps,
        ):
            cli.claude_running(os.getpid())
            clock.now += 29
            cli.claude_running(os.getpid())
            self.assertEqual(ps.call_count, 1)
            clock.now += 2
            cli.claude_running(os.getpid())
            self.assertEqual(ps.call_count, 2)

    def test_a_marker_whose_pid_now_runs_something_else_is_dropped(self):
        # A killed wait's pid can be given to another process, which is alive but no wait.
        reused = self.marker(os.getpid(), wait=False)
        self.assertFalse(cli.wait_running("demo"))
        self.assertFalse(os.path.exists(reused))

    def test_a_wait_that_left_no_marker_counts_for_its_folder_or_named_project(self):
        # An install from before markers, or one using another folder, runs `tempo wait`
        # without leaving a marker here.
        del os.environ["TEMPO_PROJECT"]
        self.marker(4242, project="other")
        self.assertFalse(cli.wait_running("demo"))
        folders = {4343: "/x/demo", 4444: "/x/other", 4545: None, 4747: "/x/other"}
        overrides = {4747: "Oak Shop"}
        with (
            mock.patch.object(cli, "_process_cwd", side_effect=folders.get),
            mock.patch.object(cli, "_process_project_setting", side_effect=overrides.get),
        ):
            self.waits[4444] = WAIT
            self.assertFalse(cli.wait_running("demo"))
            self.waits[4343] = WAIT
            self.assertTrue(cli.wait_running("demo"))
            self.assertFalse(cli.wait_running("shop"))
            self.waits[4646] = WAIT + " --project shop"
            self.assertTrue(cli.wait_running("shop"))
            self.assertFalse(cli.wait_running("Oak Shop"))
            self.waits[4747] = WAIT  # Run with TEMPO_PROJECT="Oak Shop".
            self.assertTrue(cli.wait_running("Oak Shop"))
            # A wait whose folder cannot be found counts for every project.
            self.waits[4545] = WAIT
            self.assertTrue(cli.wait_running("blog"))

    def test_without_ps_a_marker_counts_while_its_process_lives(self):
        self.marker(os.getpid(), wait=False)
        with mock.patch.object(cli, "_wait_processes", return_value=None):
            self.assertTrue(cli.wait_running("demo"))

    # The page turned off with `tempo config page off`

    def test_config_shows_and_changes_the_page_setting(self):
        self.assertEqual(
            run("config"),
            (
                0,
                "page on: each session starts the page at http://127.0.0.1:%d/\n"
                "install-hint on: sessions offer /tempo:install while tempo isn't installed\n"
                % TEST_PORT,
                "",
            ),
        )
        code, out, _ = run("config", "page", "off")
        self.assertEqual(code, 0)
        self.assertIn("page off", out)
        self.assertIn("tempo serve --background", out)
        self.assertFalse(self.store.start_page())
        self.assertIn("page off", run("config", "page")[1])
        run("config", "page", "on")
        self.assertTrue(self.store.start_page())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["config", "page", "maybe"])

    def test_with_the_page_off_the_session_start_hook_leaves_it_alone(self):
        self.add()
        self.store.set_start_page(False)
        with mock.patch.object(cli, "start_server") as start:
            _, out, _ = run("hook", "session-start", stdin="{}")
        start.assert_not_called()
        note = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("127.0.0.1", note)
        self.assertIn("never give page links", note)
        self.assertIn("- Q1 Which way? `tempo show 1`, answer with `tempo answer 1 <letter>`", note)
        self.assertIn("as in `Added Q3; Q2 answered.`", note)
        self.assertIn("Don't list the other open questions", note)
        self.assertIn("hook session-start demo note sent, page off", self.hook_log())

    def test_a_page_that_fails_to_start_does_not_stop_the_session_note(self):
        self.add()
        with mock.patch.object(cli, "start_server", side_effect=OSError("no room")):
            code, out, err = run("hook", "session-start", stdin="{}")
        self.assertEqual(code, 0)
        self.assertIn("Q1", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("the page did not start: no room", err)
        self.assertIn("hook session-start demo note sent, page not started", self.hook_log())

    def test_an_unreadable_page_setting_counts_as_off(self):
        with mock.patch.object(cli, "Store", side_effect=OSError("locked")):
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertFalse(cli.page_on())
        self.assertIn("page setting not read: locked", err.getvalue())

    def test_the_session_note_asks_for_linked_question_numbers(self):
        with mock.patch.object(cli, "start_server"):
            _, out, _ = run("hook", "session-start", stdin="{}")
        note = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("each added question's number as a link", note)
        # The page's own port, not the default one: TEMPO_PORT here.
        self.assertIn("`Added [Q3](http://127.0.0.1:%d/#/shop/3); Q2 answered.`" % TEST_PORT, note)
        self.assertIn("Never print a bare link.", note)
        # An answer is an answer: no extra approval step for some kinds of action.
        self.assertNotIn("never approves", note)
        self.assertNotIn("on the Tempo page", note)

    def test_with_the_page_off_serve_still_starts_it(self):
        self.store.set_start_page(False)
        with mock.patch.object(cli, "start_server", return_value=True) as start:
            self.assertEqual(run("serve", "--background")[0], 0)
        start.assert_called_once()

    def test_answers_arrive_with_one_wording_wherever_they_were_given(self):
        self.add()
        run("answer", "1", "a")
        _, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        heading = "New from the user in Tempo (http://127.0.0.1:"
        self.assertTrue(context.startswith(heading), context)
        self.assertNotIn("on the Tempo page", context)

    def test_with_the_page_off_texts_point_to_the_terminal(self):
        self.store.set_start_page(False)
        _, out, _ = run("add", "--title", "T", "--context", "C", "--option", "x", "--option", "y")
        self.assertEqual(
            out, "Added Q1 in demo: `tempo show 1`, answer with `tempo answer 1 <letter>`\n"
        )
        self.store.answer("demo", 1, "a")
        _, out, _ = run("hook", "user-prompt-submit", stdin="{}")
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.startswith("New from the user in Tempo:"), context)

    def test_with_the_page_off_a_question_number_counts_as_its_link(self):
        self.add()
        self.store.set_start_page(False)
        self.marker(os.getpid())

        def reply(text):
            return self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))

        self.assertEqual(reply("Q1 asks which way. (a) Left (b) Right"), "")
        reason = continued(reply("May I push?"))
        self.assertIn("give its number (such as Q5)", reason)
        self.assertNotIn("link", reason)
        # The closing list names Q1, but that doesn't record the question asked above it.
        self.assertTrue(continued(reply("May I push?\n\n- Q1 Which way? `tempo show 1`")))

    def test_a_number_that_is_not_an_open_question_does_not_link_an_ask(self):
        self.add()
        self.add()
        self.store.answer("demo", 2, "a")
        self.store.take_undelivered()  # The answer is old news, so the inbox stays quiet.
        self.store.set_start_page(False)

        def reply(text):
            return self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))

        # A number guessed before `tempo add` ran is sent back, naming the number.
        reason = continued(reply("Q7: should I apply the fixes? Tell me to apply them."))
        self.assertIn("Q7 isn't in Tempo: add it with `tempo add` before naming it", reason)
        reason = continued(reply("Q7 and Q8: (a) Left (b) Right"))
        self.assertIn("Q7 and Q8 aren't in Tempo", reason)
        reason = continued(reply("Pending steps:\n- Q7: should I apply the fixes?"))
        self.assertIn("Q7 isn't in Tempo", reason)
        # An answered question's number doesn't link a new ask either, but it is in Tempo.
        reason = continued(reply("Q2 is done. Should I push it?"))
        self.assertNotIn("in Tempo:", reason)
        # An open question's number still links the ask.
        self.assertEqual(reply("Q1: should I push it?"), "")

    def test_with_the_page_on_a_link_to_an_unknown_number_does_not_link_an_ask(self):
        self.add()

        def reply(text):
            return self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))

        reason = continued(reply("May I push? See [Q7](http://127.0.0.1:2204/#/demo/7)"))
        self.assertIn("Q7 isn't in Tempo", reason)
        reason = continued(reply("[Q7](http://127.0.0.1:2204/#/demo/7): should I push?"))
        self.assertIn("Q7 isn't in Tempo", reason)
        self.assertEqual(reply("May I push? See [Q1](http://127.0.0.1:2204/#/demo/1)"), "")
        # Another project's questions, and links that name no question, aren't checked.
        self.assertEqual(reply("May I push? See [Q9](http://127.0.0.1:2204/#/oakshop/9)"), "")
        self.assertEqual(reply("May I push? See http://127.0.0.1:2204/#/"), "")

    def test_when_the_database_cannot_be_read_any_number_links_an_ask(self):
        self.store.set_start_page(False)
        self.marker(os.getpid())

        def reply(text):
            return self.stop(("user", "Go"), ("assistant", [{"type": "text", "text": text}]))

        with mock.patch.object(cli.Store, "statuses", side_effect=sqlite3.OperationalError):
            self.assertEqual(reply("Q7: should I apply the fixes?"), "")
            # A plain ask is still sent back, as before.
            reason = continued(reply("Should I apply the fixes?"))
            self.assertNotIn("in Tempo:", reason)


class SessionFolderTest(DatabaseTest):
    """A session that `cd`s into another project still asks under its own: the folder it
    started in, which its SessionStart hook records."""

    def setUp(self):
        super().setUp()
        del os.environ["TEMPO_PROJECT"]
        self.home = os.path.join(os.path.realpath(self.tmp.name), "oakshop")
        self.away = os.path.join(os.path.realpath(self.tmp.name), "acme-shop")
        os.mkdir(self.home)
        os.mkdir(self.away)
        before = os.getcwd()
        os.chdir(self.away)  # Where Claude `cd`ed to.
        self.addCleanup(os.chdir, before)
        self.session = {"CLAUDE_CODE_SESSION_ID": "s-1", "CLAUDE_PID": "4242"}
        with mock.patch.dict(os.environ, {"CLAUDE_PID": "4242"}):
            start = {"session_id": "s-1", "cwd": self.home, "source": "startup"}
            run("hook", "session-start", stdin=json.dumps(start))

    def add(self, *args, **session):
        options = ["--title", "Which way?", "--context", "Pick.", "--option", "L", "--option", "R"]
        with mock.patch.dict(os.environ, session or self.session):
            return run("add", *options, *args)[1]

    def test_a_question_asked_after_a_cd_is_filed_under_the_sessions_project(self):
        self.assertIn("Added Q1 in oakshop", self.add())
        self.store.answer("oakshop", 1, "a")
        with mock.patch.dict(os.environ, self.session):
            self.assertIn("oakshop Q1 (Which way?) answered (a) L", run("inbox")[1])
            self.assertEqual(cli.project_folder(), self.home)

    def test_wait_takes_the_sessions_news_after_a_cd(self):
        self.add()
        self.store.answer("oakshop", 1, "b")
        with mock.patch.dict(os.environ, self.session):
            out = run("wait", "--timeout", "1", "--interval", "0.1")[1]
        self.assertIn("oakshop Q1 (Which way?) answered (b) R", out)

    def test_a_session_after_clear_keeps_its_folder(self):
        # A new id in the same process, before or without its own start being recorded.
        self.assertIn("in oakshop", self.add(CLAUDE_CODE_SESSION_ID="s-2", CLAUDE_PID="4242"))

    def test_a_named_project_still_wins(self):
        self.assertIn("in named", self.add("--project", "named"))
        with mock.patch.dict(os.environ, {"TEMPO_PROJECT": "set"}):
            self.assertIn("in set", self.add())

    def test_without_a_recorded_session_the_current_folder_counts(self):
        self.assertIn("in acme-shop", self.add(CLAUDE_CODE_SESSION_ID="other", CLAUDE_PID="1"))
        self.assertIn("in acme-shop", self.add(CLAUDE_CODE_SESSION_ID=""))

    def test_a_failed_record_still_sends_the_note(self):
        with mock.patch.object(cli.Store, "see_session", side_effect=OSError("disk full")):
            _, out, err = run("hook", "session-start", stdin='{"session_id": "s-3"}')
        self.assertIn("hookSpecificOutput", out)
        self.assertIn("session folder not recorded: disk full", err)


class GitTest(DatabaseTest):
    """Runs real git commands in temporary folders. Git's own variables, set when the
    tests run from a git hook or `git rebase --exec`, would point those commands at the
    repo running the tests instead, so they are cleared. The developer's own git settings
    (hooks through core.hooksPath, a template folder for git init) are left out too."""

    def setUp(self):
        super().setUp()
        clean = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)


class RenamedFolderTest(GitTest):
    """A session starts in a folder Tempo has never seen while a known one is gone."""

    def test_a_renamed_folder_starts_its_own_project_and_nothing_is_said(self):
        del os.environ["TEMPO_PROJECT"]
        lab = os.path.realpath(self.tmp.name)
        old, new = os.path.join(lab, "open-questions"), os.path.join(lab, "tempo")
        subprocess.run(["git", "init", "-q", old], check=True)
        self.store.see_folder("open-questions", old)
        self.store.rename_project("open-questions", "Tempo")
        os.rename(old, new)
        with mock.patch.object(cli, "start_server"):
            _, out, _ = run("hook", "session-start", stdin=json.dumps({"cwd": new}))
        note = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("renamed", note)
        self.assertNotIn("Link to", note)
        self.assertEqual(self.store.project_for("tempo", new), "tempo")
        self.assertEqual(self.store.project_for("open-questions", old), "Tempo")


class ProjectNameTest(GitTest):
    def test_uses_the_main_checkout_folder_from_subfolders_and_worktrees(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "shop")
        # No signing: the test must not depend on how the developer signs commits.
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q", repo], check=True)
        subprocess.run([*git, "-C", repo, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        os.makedirs(os.path.join(repo, "sub"))
        worktree = os.path.join(tmp.name, "shop-feature")
        subprocess.run([*git, "-C", repo, "worktree", "add", "-q", worktree], check=True)
        for folder in [repo, os.path.join(repo, "sub"), worktree]:
            with self.subTest(folder=folder):
                self.assertEqual(cli.folder_path(folder), os.path.realpath(repo))
                self.assertEqual(cli.project_name(folder), "shop")

    def test_wait_names_a_bare_repo_project_as_the_hooks_do(self):
        # A worktree of shop.git is the project "shop" for the hooks; the wait looked for
        # "shop.git", which nobody writes to, until the folder was recorded.
        self.assertEqual(cli._folder_project("/x/shop.git"), "shop")

    def test_worktrees_of_a_bare_repo_share_the_repo_project(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        bare = os.path.join(tmp.name, "shop.git")
        subprocess.run([*git, "init", "-q", "--bare", bare], check=True)
        # A first commit, so the bare repo has a branch to check out.
        seed = os.path.join(tmp.name, "seed")
        subprocess.run([*git, "clone", "-q", bare, seed], check=True, capture_output=True)
        subprocess.run([*git, "-C", seed, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run([*git, "-C", bare, "fetch", "-q", seed, "HEAD:main"], check=True)
        main = os.path.join(tmp.name, "shop-main")
        subprocess.run([*git, "-C", bare, "worktree", "add", "-q", main, "main"], check=True)
        self.assertEqual(cli.folder_path(main), os.path.realpath(bare))
        self.assertEqual(cli.project_name(main), "shop")

    def test_a_slow_git_gives_up_and_the_folder_is_still_recorded(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(os.path.realpath(tmp.name), "shop")
        subprocess.run(["git", "init", "-q", repo], check=True)
        timeouts = []

        def slow_git(command, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with mock.patch.object(cli.subprocess, "run", side_effect=slow_git):
            self.assertEqual(cli.project_name(repo, record=True), "shop")
        self.assertEqual(set(timeouts), {cli.GIT_TIMEOUT})
        self.assertLess(cli.GIT_TIMEOUT, 10)
        row = self.store.db.execute("SELECT folder, path FROM folders").fetchall()
        self.assertEqual([tuple(r) for r in row], [("shop", repo)])

    def test_a_submodule_is_a_project_of_its_own(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        app, lib = os.path.join(tmp.name, "app"), os.path.join(tmp.name, "lib")
        for repo in (app, lib):
            subprocess.run([*git, "init", "-q", repo], check=True)
            subprocess.run(
                [*git, "-C", repo, "commit", "-q", "--allow-empty", "-m", "x"], check=True
            )
        add = ["-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "vendor/lib"]
        subprocess.run([*git, "-C", app, *add], check=True, capture_output=True)
        submodule = os.path.join(app, "vendor", "lib")
        self.assertEqual(cli.folder_path(submodule), os.path.realpath(submodule))
        self.assertEqual(cli.project_name(submodule), "lib")

    def test_uses_the_folder_itself_outside_git(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assertEqual(cli.folder_path(tmp.name), os.path.realpath(tmp.name))


class StartServerTest(unittest.TestCase):
    """What the SessionStart hook does with whatever already listens on the port."""

    def setUp(self):
        from tempo import server

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.listening = True
        self.folder = tmp.name
        database = mock.patch.dict(os.environ, {"TEMPO_DB": os.path.join(tmp.name, "tempo.db")})
        database.start()
        self.addCleanup(database.stop)
        self.current = {
            "app": "tempo",
            "version": server.version(),
            "root": server.ROOT,
            "pid": 42,
            "db": cli.db_path(),
        }
        # The real start_server; the suite swaps in one that fails (see tests/__init__.py).
        self.patch("start_server", new=REAL_START_SERVER)
        self.patch("_listening", side_effect=lambda port: self.listening)
        self.fetch = self.patch("_fetch")
        self.tempo_pid = self.patch("_tempo_pid", return_value=None)
        self.kill = self.patch("kill", cli.os, side_effect=self.stopped)
        self.popen = self.patch("Popen", cli.subprocess, side_effect=self.started)
        self.patch("sleep", cli.time)
        self.serve()

    def patch(self, name, target=cli, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def stopped(self, pid, sig):
        self.listening = False

    def started(self, *args, **kwargs):
        """The server just started takes the port and answers as this version."""
        self.listening = True
        self.serve(health=self.current)

    def serve(self, health=None, page=None):
        """What the server on the port answers; None stands for an error or no answer."""
        body = json.dumps(health).encode() if health else None
        self.fetch.side_effect = lambda port, path: {"/health": body, "/": page}[path]

    def test_starts_when_the_port_is_free(self):
        self.listening = False
        self.assertTrue(cli.start_server(2204))
        self.popen.assert_called_once()

    def test_the_log_is_private(self):
        self.listening = False
        cli.start_server(2204)
        mode = os.stat(os.path.join(self.folder, "server.log")).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_keeps_a_current_tempo(self):
        self.serve(health=self.current)
        self.assertFalse(cli.start_server(2204))
        self.kill.assert_not_called()
        self.popen.assert_not_called()

    def test_replaces_an_older_tempo(self):
        for change in [{"version": "0.0.1"}, {"version": None}, {"version": "dev"}]:
            with self.subTest(change=change):
                self.listening = True
                self.kill.reset_mock()
                self.serve(health={**self.current, **change})
                self.assertTrue(cli.start_server(2204))
                self.kill.assert_called_once_with(42, cli.signal.SIGTERM)

    def test_keeps_a_tempo_of_the_same_or_a_newer_version_from_another_folder(self):
        # With the installed plugin and a checkout both in use, neither keeps replacing
        # the other's page.
        for change in [{"root": "/Users/me/Lab/tempo"}, {"version": "99.0.0", "root": "/x"}]:
            with self.subTest(change=change):
                self.serve(health={**self.current, **change})
                self.assertFalse(cli.start_server(2204))
                self.kill.assert_not_called()
                self.popen.assert_not_called()

    def test_keeps_a_tempo_on_another_database_even_an_older_one(self):
        # A worktree's server on the real page's port, or the real one on a worktree's:
        # replacing it would switch the page to another set of questions.
        self.serve(health={**self.current, "version": "0.0.1", "db": "/branch/questions.db"})
        self.assertFalse(cli.start_server(2204))
        self.kill.assert_not_called()
        self.popen.assert_not_called()

    def test_keeps_a_tempo_that_does_not_name_its_database_unless_this_is_the_real_one(self):
        # 0.5 and older leave the database out of /health. The 0.6.0 release's tests, on a
        # test database, once replaced the user's 0.5.4 page this way.
        old = {key: value for key, value in self.current.items() if key != "db"}
        self.serve(health={**old, "version": "0.0.1"})
        self.assertFalse(cli.start_server(2204))
        self.kill.assert_not_called()
        self.popen.assert_not_called()
        # Code on the real database still replaces it, so a 0.5 page is upgraded.
        with mock.patch.object(cli, "default_db", return_value=cli.db_path()):
            self.assertTrue(cli.start_server(2204))
        self.kill.assert_called_once_with(42, cli.signal.SIGTERM)

    def test_keeps_an_old_server_whose_page_works(self):
        self.serve(page=b"<title>Tempo</title>")
        self.tempo_pid.return_value = 42
        self.assertFalse(cli.start_server(2204))
        self.kill.assert_not_called()

    def test_replaces_a_broken_old_tempo(self):
        self.tempo_pid.return_value = 42
        self.assertTrue(cli.start_server(2204))
        self.kill.assert_called_once_with(42, cli.signal.SIGTERM)
        self.popen.assert_called_once()

    def test_leaves_anything_it_cannot_show_is_tempo(self):
        for health in [None, {"app": "other", "pid": 42}]:
            with self.subTest(health=health):
                self.serve(health=health)
                self.assertFalse(cli.start_server(2204))
                self.kill.assert_not_called()
                self.popen.assert_not_called()

    def test_replaces_an_older_tempo_that_took_the_port_as_this_one_started(self):
        # An older session found the port free at the same moment and started its server;
        # this one's then can't bind.
        self.listening = False
        old = {**self.current, "version": "0.0.1", "pid": 43}
        starts = []

        def start(*args, **kwargs):
            starts.append(args)
            self.listening = True
            self.serve(health=old if len(starts) == 1 else self.current)

        self.popen.side_effect = start
        self.assertTrue(cli.start_server(2204))
        self.kill.assert_called_once_with(43, cli.signal.SIGTERM)
        self.assertEqual(len(starts), 2)

    def test_waits_at_most_two_seconds_for_the_started_server(self):
        # A listener that never answers must not keep the SessionStart hook past its time.
        self.listening = False
        self.popen.side_effect = None
        clock = FakeClock()

        def no_answer(port, path):
            clock.now += 1  # Each try waits a second for an answer.

        self.fetch.side_effect = no_answer
        with mock.patch.object(cli.time, "monotonic", clock.time):
            self.assertTrue(cli.start_server(2204))
        self.assertLessEqual(self.fetch.call_count, 3)

    def test_leaves_a_newer_tempo_that_took_the_port_as_this_one_started(self):
        self.listening = False
        newer = {**self.current, "version": "99.0.0", "pid": 43}

        def start(*args, **kwargs):
            self.listening = True
            self.serve(health=newer)

        self.popen.side_effect = start
        self.assertTrue(cli.start_server(2204))
        self.kill.assert_not_called()
        self.popen.assert_called_once()

    def test_does_not_start_while_the_old_server_holds_the_port(self):
        self.serve(health={**self.current, "version": "0.0.1"})
        self.kill.side_effect = None
        self.assertFalse(cli.start_server(2204))
        self.popen.assert_not_called()


class PortTest(unittest.TestCase):
    """Code on a branch database serves its page on a port of its own."""

    def setUp(self):
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for key in ("TEMPO_PORT", "OQ_PORT", "TEMPO_DB", "OQ_DB"):
            os.environ.pop(key, None)

    def branch(self, path):
        return mock.patch("tempo.cli.branch_db", return_value=path)

    def test_the_real_database_uses_the_default_port(self):
        with self.branch(None):
            self.assertEqual(cli._port(), 2204)

    def test_a_branch_database_gets_its_own_steady_port(self):
        ports = set()
        for path in ("/a/.tempo-dev/questions.db", "/b/.tempo-dev/questions.db"):
            with self.branch(path):
                port = cli._port()
                self.assertEqual(cli._port(), port)
                self.assertNotIn(port, (2204, 2205))
                ports.add(port)
        self.assertEqual(len(ports), 2)

    def test_an_explicit_database_or_port_wins(self):
        with self.branch("/a/.tempo-dev/questions.db"):
            with mock.patch.dict(os.environ, {"TEMPO_DB": "/elsewhere/questions.db"}):
                self.assertEqual(cli._port(), 2204)
            with mock.patch.dict(os.environ, {"TEMPO_PORT": "3000"}):
                self.assertEqual(cli._port(), 3000)


class NoRealServerTest(DatabaseTest):
    """The suite never starts or stops a real page server. A test once ran the SessionStart
    hook without mocking start_server: it started a server on 2204, on the test's database,
    that replaced the user's page and kept running after the tests."""

    def test_the_tests_page_is_not_the_real_one(self):
        self.assertEqual(cli._port(), TEST_PORT)
        self.assertNotEqual(TEST_PORT, cli.DEFAULT_PORT)
        self.assertNotIn(TEST_PORT, cli.BRANCH_PORTS)

    def test_a_hook_that_would_start_the_page_fails_the_test(self):
        # The hook turns any Exception into "page not started"; this one gets through.
        self.store.set_start_page(True)
        with self.assertRaises(RealServerStart):
            run("hook", "session-start", stdin="{}")

    def test_serving_in_the_background_fails_the_test(self):
        with self.assertRaises(RealServerStart):
            run("serve", "--background")


class OlderTest(unittest.TestCase):
    def test_compares_versions_by_number(self):
        self.assertTrue(cli._older("0.4.0", "0.5.0"))
        self.assertTrue(cli._older("0.9.0", "0.10.0"))
        self.assertFalse(cli._older("0.5.0", "0.5.0"))
        self.assertFalse(cli._older("0.10.0", "0.9.0"))

    def test_an_unknown_running_version_is_older_but_an_unknown_own_one_replaces_nothing(self):
        self.assertTrue(cli._older(None, "0.5.0"))
        self.assertTrue(cli._older("dev", "0.5.0"))
        self.assertFalse(cli._older("0.4.0", None))


class RestartNoteTest(DatabaseTest):
    """The hooks of a session older than the installed plugin ask for a restart, once."""

    def setUp(self):
        super().setUp()
        self.installed = os.path.join(self.tmp.name, "installed_plugins.json")
        self.root = os.path.join(self.tmp.name, "plugin")  # An installed copy: no .git.
        os.mkdir(self.root)
        for patch in (
            mock.patch.object(cli, "INSTALLED_PLUGINS", self.installed),
            mock.patch.object(cli, "CODE_ROOT", self.root),
            mock.patch("tempo.server.version", return_value="0.4.0"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def install(self, *versions):
        entries = [{"scope": "user", "version": v, "installPath": "/x/" + v} for v in versions]
        with open(self.installed, "w") as file:
            json.dump({"version": 2, "plugins": {"tempo@tempo": entries}}, file)

    def hook(self, event, session="s1"):
        _, out, _ = run("hook", event, stdin=json.dumps({"cwd": "/x", "session_id": session}))
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_an_older_session_is_told_once(self):
        self.install("0.5.4", "0.5.1")
        note = cli.restart_note("s1")
        self.assertEqual(
            note,
            "Tempo in this session is 0.4.0 but 0.5.4 is installed: tell the user to restart"
            " this session (`claude --continue`) to use it.",
        )
        self.assertEqual(cli.restart_note("s1"), "")
        self.assertEqual(cli.restart_note("s2"), note)

    def test_the_prompt_hook_puts_the_line_first_and_says_it_once(self):
        self.install("0.5.4")
        self.add()
        self.store.answer("demo", 1, "b")
        context = self.hook("user-prompt-submit")
        self.assertTrue(context.startswith("Tempo in this session is 0.4.0 but 0.5.4"))
        self.assertIn("answered (b) Right", context)
        self.assertEqual(self.hook("user-prompt-submit"), "")

    def test_the_session_start_hook_says_it(self):
        self.install("0.5.4")
        with mock.patch.object(cli, "start_server"):
            self.assertIn("restart this session", self.hook("session-start"))

    def test_the_same_or_a_newer_session_is_not_told(self):
        for version in ("0.4.0", "0.3.9"):
            with self.subTest(version=version):
                self.install(version)
                self.assertEqual(cli.restart_note("s1"), "")

    def test_an_unreadable_list_says_nothing(self):
        self.assertEqual(cli.restart_note("s1"), "")  # No file at all.
        for content in ("not json", "[]", '{"plugins": {"tempo@tempo": "0.5.4"}}', "{}"):
            with self.subTest(content=content):
                with open(self.installed, "w") as file:
                    file.write(content)
                self.assertEqual(cli.restart_note("s1"), "")

    def test_a_checkout_or_worktree_says_nothing(self):
        self.install("0.5.4")
        for make in (os.mkdir, lambda path: open(path, "w").close()):
            with self.subTest(make=make):
                git = os.path.join(self.root, ".git")
                make(git)
                self.assertEqual(cli.restart_note("s1"), "")
                (os.rmdir if os.path.isdir(git) else os.remove)(git)

    def test_no_session_id_or_own_version_says_nothing(self):
        self.install("0.5.4")
        self.assertEqual(cli.restart_note(None), "")
        with mock.patch("tempo.server.version", return_value=None):
            self.assertEqual(cli.restart_note("s1"), "")

    def test_a_marker_that_cannot_be_used_says_nothing(self):
        self.install("0.5.4")
        os.mkdir(os.path.join(self.tmp.name, "restart-noted"))  # A folder, not a file.
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.restart_note("s1"), "")
        self.assertIn("version check skipped", err.getvalue())


class TempoPidTest(unittest.TestCase):
    def test_only_names_a_process_running_tempo_serve(self):
        def ran(stdout):
            return subprocess.CompletedProcess([], 0, stdout=stdout)

        for command, pid in [
            ("/usr/bin/python3 -m tempo serve --port 2204\n", 4242),
            ("/usr/bin/python3 /plugin/tempo/__main__.py serve --port 2204\n", 4242),
            ("/usr/bin/python3 -m http.server 2204\n", None),
        ]:
            with self.subTest(command=command):
                runs = [ran("4242\n"), ran(command)]
                with mock.patch.object(cli.subprocess, "run", side_effect=runs):
                    self.assertEqual(cli._tempo_pid(2204), pid)


class WaitProcessesTest(unittest.TestCase):
    def start(self, *args, env=None):
        """Start a Python that sleeps, and return once it runs.

        Popen returns as soon as the new program is loaded, which can be before Linux has
        filled in its command line and environment in /proc. Waiting for the child to print
        a line means its Python is already running, so both are in place.
        """
        code = "import sys, time; print('ready', flush=True); time.sleep(30)"
        process = subprocess.Popen(
            [sys.executable, "-c", code, *args], env=env, stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "ready\n")
        return process

    def test_lists_the_processes_running_tempo_wait(self):
        wait = self.start("-m", "tempo", "wait", "--timeout", "1800")
        hook = self.start("/plugin/tempo/__main__.py", "hook", "wait")
        other = self.start("-m", "tempo", "serve")
        waits = cli._wait_processes()
        self.assertIn("-m tempo wait --timeout 1800", waits[wait.pid])
        self.assertIn("/plugin/tempo/__main__.py hook wait", waits[hook.pid])
        self.assertNotIn(other.pid, waits)
        self.assertNotIn(os.getpid(), waits)

    def test_none_when_ps_cannot_run(self):
        with mock.patch.object(cli.subprocess, "run", side_effect=OSError):
            self.assertIsNone(cli._wait_processes())

    def test_finds_a_process_folder(self):
        folder = cli._process_cwd(os.getpid())
        self.assertEqual(os.path.realpath(folder), os.path.realpath(os.getcwd()))
        self.assertIsNone(cli._process_cwd(-1))

    def test_finds_a_process_project_setting(self):
        process = self.start(env=dict(os.environ, TEMPO_PROJECT="Oak Shop"))
        self.assertEqual(cli._process_project_setting(process.pid), "Oak Shop")
        plain = {k: v for k, v in os.environ.items() if not k.endswith("_PROJECT")}
        other = self.start(env=plain)
        self.assertIsNone(cli._process_project_setting(other.pid))


class HomeTest(unittest.TestCase):
    """A temporary HOME with Claude Code's plugin folders, so nothing touches the real one."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        plugins = os.path.join(self.home, ".claude", "plugins")
        self.cache = os.path.join(plugins, "cache", "tempo", "tempo", "0.11.0")
        self.marketplace = os.path.join(plugins, "marketplaces", "tempo")
        self.clone = os.path.join(self.home, "code", "tempo")
        for root in (self.cache, self.marketplace, self.clone):
            os.makedirs(os.path.join(root, "bin"))
            os.makedirs(os.path.join(root, "tempo"))
            for name in ("bin/tempo", "tempo/__main__.py"):
                open(os.path.join(root, name), "w").close()
        os.mkdir(os.path.join(self.clone, ".git"))
        patch = mock.patch.dict(os.environ, {"HOME": self.home})
        patch.start()
        self.addCleanup(patch.stop)

    def code_in(self, root):
        patch = mock.patch.object(cli, "CODE_ROOT", root)
        patch.start()
        self.addCleanup(patch.stop)


class StableTempoTest(HomeTest):
    def test_the_plugin_cache_names_the_marketplace_copy(self):
        self.code_in(self.cache)
        self.assertEqual(cli.stable_tempo(), os.path.join(self.marketplace, "bin", "tempo"))

    def test_the_marketplace_names_itself_though_it_is_a_git_clone(self):
        os.mkdir(os.path.join(self.marketplace, ".git"))
        self.code_in(self.marketplace)
        self.assertEqual(cli.stable_tempo(), os.path.join(self.marketplace, "bin", "tempo"))

    def test_a_clone_names_its_own(self):
        self.code_in(self.clone)
        self.assertEqual(cli.stable_tempo(), os.path.join(self.clone, "bin", "tempo"))

    def test_the_cache_without_a_marketplace_copy_names_its_own(self):
        os.remove(os.path.join(self.marketplace, "bin", "tempo"))
        self.code_in(self.cache)
        self.assertEqual(cli.stable_tempo(), os.path.join(self.cache, "bin", "tempo"))


class InstallTest(HomeTest, DatabaseTest):
    """`tempo install` links ~/.local/bin/tempo to the stable bin/tempo; uninstall undoes it.
    Outside tmux, with a temporary HOME and database, so nothing touches the real ones."""

    def setUp(self):
        super().setUp()
        self.code_in(self.cache)
        self.bin = os.path.join(self.home, ".local", "bin")
        self.link = os.path.join(self.bin, "tempo")
        self.target = os.path.join(self.marketplace, "bin", "tempo")
        self.on_path(True)
        self.conf = os.path.join(self.home, ".tmux.conf")
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("TMUX", "XDG_CONFIG_HOME"):
            os.environ.pop(name, None)
        # Whether tmux is installed is up to each test, not the machine.
        which = mock.patch.object(cli.shutil, "which", return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def on_path(self, on):
        path = (self.bin + os.pathsep if on else "") + "/usr/bin:/bin"
        patch = mock.patch.dict(os.environ, {"PATH": path})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_fresh_install_makes_the_folder_and_the_link(self):
        self.assertEqual(
            run("install"),
            (0, "Made %s.\nLinked %s to %s.\n" % (self.bin, self.link, self.target), ""),
        )
        self.assertEqual(os.readlink(self.link), self.target)

    def test_from_a_clone_it_links_the_clones_own(self):
        self.code_in(self.clone)
        self.assertEqual(run("install")[0], 0)
        self.assertEqual(os.readlink(self.link), os.path.join(self.clone, "bin", "tempo"))

    def test_installing_twice_changes_nothing_and_says_so(self):
        run("install")
        self.assertEqual(
            run("install"),
            (0, "Already installed: %s links to %s.\n" % (self.link, self.target), ""),
        )

    def test_off_path_it_prints_the_line_to_add(self):
        self.on_path(False)
        code, out, _ = run("install")
        self.assertEqual(code, 0)
        self.assertIn("%s is not on your PATH" % self.bin, out)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', out)

    def test_a_file_already_there_is_left_alone(self):
        os.makedirs(self.bin)
        with open(self.link, "w") as file:
            file.write("mine")
        code, out, err = run("install")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("%s is already there, a file" % self.link, err)
        with open(self.link) as file:
            self.assertEqual(file.read(), "mine")

    def test_a_link_elsewhere_is_left_alone(self):
        os.makedirs(self.bin)
        clone = os.path.join(self.clone, "bin", "tempo")
        os.symlink(clone, self.link)
        code, _, err = run("install")
        self.assertEqual(code, 1)
        self.assertIn("a link to %s" % clone, err)
        self.assertIn("`tempo uninstall` does", err)
        self.assertEqual(os.readlink(self.link), clone)

    def test_for_the_slash_command_a_refusal_goes_to_stdout_and_exits_0(self):
        os.makedirs(self.bin)
        open(self.link, "w").close()
        code, out, err = run("install", "--slash")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("%s is already there, a file" % self.link, out)

    def test_uninstall_removes_the_link(self):
        run("install")
        self.assertEqual(
            run("uninstall"),
            (0, "Removed %s, which linked to %s.\n" % (self.link, self.target), ""),
        )
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(
            run("uninstall"), (0, "Nothing to remove: %s isn't there.\n" % self.link, "")
        )

    def test_uninstall_removes_a_link_to_a_tempo_that_is_gone(self):
        os.makedirs(self.bin)
        os.symlink(os.path.join(self.cache, "bin", "tempo"), self.link)
        shutil.rmtree(self.cache)
        self.assertEqual(run("uninstall")[0], 0)
        self.assertFalse(os.path.lexists(self.link))

    def test_uninstall_leaves_a_file_or_a_link_to_something_else(self):
        os.makedirs(self.bin)
        open(self.link, "w").close()
        code, _, err = run("uninstall")
        self.assertEqual(code, 1)
        self.assertIn("%s is a file, not a link to Tempo's bin/tempo" % self.link, err)
        os.remove(self.link)
        os.symlink("/usr/bin/true", self.link)
        self.assertEqual(run("uninstall")[0], 1)
        self.assertEqual(os.readlink(self.link), "/usr/bin/true")

    def write_conf(self, text, path=None):
        with open(path or self.conf, "w") as file:
            file.write(text)

    def read_conf(self, path=None):
        with open(path or self.conf) as file:
            return file.read()

    def session_note(self):
        with mock.patch.object(cli, "tempo_linked", REAL_TEMPO_LINKED):
            return cli.session_note("demo", TEST_PORT)

    def test_sessions_offer_the_slash_command_until_tempo_is_installed(self):
        self.assertIn(cli.INSTALL_HINT, self.session_note())
        run("install")
        self.assertNotIn(cli.INSTALL_HINT, self.session_note())
        self.assertFalse(self.store.install_hint())

    def test_sessions_stop_offering_it_once_the_user_says_no(self):
        code, out, _ = run("config", "install-hint", "off")
        self.assertEqual(
            (code, out), (0, "install-hint off: sessions don't offer /tempo:install\n")
        )
        self.assertNotIn(cli.INSTALL_HINT, self.session_note())
        run("config", "install-hint", "on")
        self.assertIn(cli.INSTALL_HINT, self.session_note())

    def test_a_link_to_something_else_still_gets_the_offer(self):
        os.makedirs(self.bin)
        os.symlink("/usr/bin/true", self.link)
        self.assertIn(cli.INSTALL_HINT, self.session_note())

    def test_the_session_start_hook_offers_it_second(self):
        with (
            mock.patch.object(cli, "tempo_linked", REAL_TEMPO_LINKED),
            mock.patch.object(cli, "page_on", return_value=False),
        ):
            out = run("hook", "session-start", stdin="{}")[1]
        lines = json.loads(out)["hookSpecificOutput"]["additionalContext"].splitlines()
        self.assertEqual(lines[1], cli.INSTALL_HINT)

    def tmux_there(self):
        which = mock.patch.object(cli.shutil, "which", return_value="/usr/bin/tmux")
        which.start()
        self.addCleanup(which.stop)

    def test_tmux_prints_the_line_and_never_makes_the_conf(self):
        self.tmux_there()
        code, out, _ = run("install", "--tmux")
        self.assertEqual(code, 0)
        self.assertIn("add this line to the end of %s, which tmux reads" % self.conf, out)
        self.assertIn("Tempo didn't change that file", out)
        self.assertIn("    " + cli.TMUX_LINE, out)
        self.assertIn("comes on when tmux next starts", out)
        self.assertFalse(os.path.lexists(self.conf))
        self.assertTrue(self.store.tmux_sidebar())

    def test_tmux_leaves_the_users_conf_as_it_is(self):
        self.write_conf("set -g mouse on")
        code, out, _ = run("install", "--tmux")
        self.assertEqual(code, 0)
        self.assertIn(cli.TMUX_LINE, out)
        self.assertEqual(self.read_conf(), "set -g mouse on")

    def test_tmux_says_when_the_conf_already_has_a_restore_line(self):
        for line in (cli.TMUX_LINE, 'run-shell -b "tempo sidebar --restore"'):
            self.write_conf("set -g mouse on\n%s\n" % line)
            out = run("install", "--tmux")[1]
            self.assertIn("%s already brings the sidebar back" % self.conf, out)
            self.assertNotIn("add this line", out)
            self.assertEqual(self.read_conf(), "set -g mouse on\n%s\n" % line)

    def test_a_symlinked_conf_is_named_and_left_alone(self):
        dotfiles = os.path.join(self.home, "dotfiles")
        os.mkdir(dotfiles)
        real = os.path.join(dotfiles, "tmux.conf")
        self.write_conf("set -g mouse on\n", real)
        os.symlink(real, self.conf)
        out = run("install", "--tmux")[1]
        self.assertIn("end of %s, which tmux reads" % self.conf, out)
        self.assertEqual(os.readlink(self.conf), real)
        self.assertEqual(self.read_conf(real), "set -g mouse on\n")
        with open(real, "a") as file:
            file.write(cli.TMUX_LINE + "\n")
        self.assertIn("already brings the sidebar back", run("install", "--tmux")[1])

    def test_a_conf_link_to_no_regular_file_just_gets_the_line(self):
        gone = os.path.join(self.home, "gone.conf")
        os.symlink(gone, self.conf)
        code, out, _ = run("install", "--tmux")
        self.assertEqual(code, 0)
        self.assertIn(cli.TMUX_LINE, out)
        self.assertFalse(os.path.lexists(gone))

    def test_the_xdg_conf_is_named_when_it_is_the_only_one(self):
        xdg = os.path.join(self.home, ".config", "tmux", "tmux.conf")
        os.makedirs(os.path.dirname(xdg))
        self.write_conf("set -g mouse on\n", xdg)
        out = run("install", "--tmux")[1]
        self.assertIn("end of %s, which tmux reads" % xdg, out)
        self.assertFalse(os.path.lexists(self.conf))
        self.assertEqual(self.read_conf(xdg), "set -g mouse on\n")

    def test_plain_install_prints_the_line_while_tmux_is_there(self):
        self.assertNotIn(cli.TMUX_LINE, run("install")[1])
        out = run("install", "--tmux")[1]
        self.assertIn("tmux isn't installed, so there is nothing to set up for it.", out)
        self.assertFalse(self.store.tmux_sidebar())
        self.tmux_there()
        out = run("install")[1]
        self.assertIn("add this line to the end of %s" % self.conf, out)
        self.assertNotIn("saved as on", out)
        self.assertFalse(os.path.lexists(self.conf))
        self.write_conf(cli.TMUX_LINE + "\n")
        self.assertNotIn("sidebar", run("install")[1])

    def test_inside_tmux_it_turns_the_sidebar_on(self):
        self.tmux_there()
        with (
            mock.patch.dict(os.environ, {"TMUX": "/tmp/fake,1,0"}),
            mock.patch.object(cli, "run_sidebar", return_value=0) as sidebar,
        ):
            self.assertEqual(run("install", "--tmux")[0], 0)
        self.assertEqual(sidebar.call_args.args[0].action, "on")
        self.assertFalse(os.path.lexists(self.conf))

    def test_a_refused_link_stops_before_tmux(self):
        self.tmux_there()
        os.makedirs(self.bin)
        open(self.link, "w").close()
        code, _, err = run("install", "--tmux")
        self.assertEqual(code, 1)
        self.assertNotIn(cli.TMUX_LINE, err)
        self.assertFalse(self.store.tmux_sidebar())

    def test_uninstall_leaves_the_conf_and_lists_tempos_lines(self):
        run("install")
        old = "set -g mouse on\n%s\n%s\n%s\nbind T display-popup\n" % (
            cli.OLD_TMUX_MARKS[0],
            cli.TMUX_LINE,
            cli.OLD_TMUX_MARKS[1],
        )
        self.write_conf(old)
        code, out, _ = run("uninstall")
        self.assertEqual(code, 0)
        self.assertIn("%s still has Tempo's lines, and Tempo didn't change it" % self.conf, out)
        for line in (*cli.OLD_TMUX_MARKS, cli.TMUX_LINE):
            self.assertIn("    " + line + "\n", out)
        self.assertNotIn("mouse", out)
        self.assertIn("Removed %s" % self.link, out)
        self.assertEqual(self.read_conf(), old)
        self.assertFalse(os.path.lexists(self.link))

    def test_uninstall_says_nothing_of_a_conf_without_tempos_lines(self):
        run("install")
        self.write_conf("set -g mouse on\n")
        out = run("uninstall")[1]
        self.assertEqual(out, "Removed %s, which linked to %s.\n" % (self.link, self.target))
        self.assertEqual(self.read_conf(), "set -g mouse on\n")
