"""The hooks as Claude Code runs them: `bin/tempo hook …` in a separate process, with the
JSON Claude Code sends on stdin, against a temporary database. An answer saved the way
the page saves it must reach Claude exactly once, and a follow-up left unanswered is
raised when the reply ends."""

import json
import os
import subprocess
import tempfile
import unittest

from tempo.store import CODE_ROOT, Store, connect
from tests import TEST_PORT

TEMPO = os.path.join(CODE_ROOT, "bin", "tempo")
SESSION = "5f0c9a1e-3b7d-4c2a-9e61-0d8f2b4a7c35"
OTHER = "0d3e7c2a-9b1f-4e5d-8a6c-7f2b1e9d4c83"


class HooksEndToEndTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The session's folder, outside git, so its project is named after it.
        self.cwd = os.path.join(tmp.name, "shop")
        os.mkdir(self.cwd)
        home = os.path.join(tmp.name, "home")
        os.mkdir(home)
        self.db = os.path.join(tmp.name, "questions.db")
        self.transcript = os.path.join(tmp.name, "%s.jsonl" % SESSION)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("TEMPO_", "OQ_"))
            and key not in ("PYTHONPATH", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID")
        }
        self.env.update(HOME=home, TEMPO_DB=self.db, TEMPO_PORT=str(TEST_PORT))
        self.reply("Carry on", "Done: the tests pass.")

    def reply(self, prompt, text):
        """Write a transcript in which the user asked something and Claude answered."""
        lines = [
            {
                "type": "user",
                "sessionId": SESSION,
                "cwd": self.cwd,
                "message": {"role": "user", "content": prompt},
            },
            {
                "type": "assistant",
                "sessionId": SESSION,
                "cwd": self.cwd,
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            },
        ]
        with open(self.transcript, "w", encoding="utf-8") as file:
            file.writelines(json.dumps(line) + "\n" for line in lines)

    def tempo(self, *args, payload=None, typed=None, cwd=None, env=None):
        if typed is None:
            typed = json.dumps(payload) if payload is not None else ""
        result = subprocess.run(
            ["sh", TEMPO, *args],
            cwd=cwd or self.cwd,
            env=dict(self.env, **(env or {})),
            input=typed,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def prompt(self):
        """What the UserPromptSubmit hook adds to the session's context, or ""."""
        out = self.tempo(
            "hook",
            "user-prompt-submit",
            payload={
                "session_id": SESSION,
                "transcript_path": self.transcript,
                "cwd": self.cwd,
                "permission_mode": "default",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "Carry on",
            },
        )
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def start(self):
        """Run the SessionStart hook as Claude Code does, in the session's folder."""
        self.tempo(
            "hook",
            "session-start",
            payload={
                "session_id": SESSION,
                "transcript_path": self.transcript,
                "cwd": self.cwd,
                "hook_event_name": "SessionStart",
                "source": "startup",
            },
        )

    def stop(self, active=False, session=SESSION):
        """Why the Stop hook sends Claude back, or ""."""
        out = self.tempo(
            "hook",
            "stop",
            payload={
                "session_id": session,
                "transcript_path": self.transcript,
                "cwd": self.cwd,
                "permission_mode": "default",
                "hook_event_name": "Stop",
                "stop_hook_active": active,
            },
        )
        if not out:
            return ""
        # Context, not a block: Claude Code shows a block as "Stop hook error".
        output = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "Stop")
        return output["additionalContext"]

    def ask_and_answer(self):
        added = self.tempo(
            "add", "--title", "Which DB?", "--context", "C", "--option", "Postgres",
            "--option", "SQLite",
        )  # fmt: skip
        self.assertIn("Added Q1 in shop", added)
        # The page saves an answer through the store, as here.
        with Store(connect(self.db)) as store:
            store.answer("shop", 1, "b", "Smaller")

    def test_an_answer_reaches_the_next_prompt_once(self):
        self.ask_and_answer()
        context = self.prompt()
        self.assertIn("shop Q1 (Which DB?) answered (b) SQLite / Note: Smaller", context)
        self.assertEqual(self.prompt(), "")
        self.assertEqual(self.stop(), "")

    def claude(self):
        """A stand-in for a session's Claude process: a program named claude."""
        claude = os.path.join(os.path.dirname(self.db), "claude")
        if not os.path.exists(claude):
            os.symlink("/bin/sleep", claude)
        process = subprocess.Popen([claude, "30"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_an_answer_goes_to_the_session_that_asked_while_it_runs(self):
        process = self.claude()
        self.env.update(CLAUDE_CODE_SESSION_ID=SESSION, CLAUDE_PID=str(process.pid))
        self.ask_and_answer()
        del self.env["CLAUDE_CODE_SESSION_ID"], self.env["CLAUDE_PID"]
        self.assertEqual(self.stop(session=OTHER), "")
        self.assertIn("shop Q1 (Which DB?) answered (b) SQLite", self.stop())
        # Once that session ends, its news goes to any session of the project.
        with Store(connect(self.db)) as store:
            store.follow_up("shop", 1, "Why?")
        process.kill()
        process.wait()
        self.assertIn("asks for more: Why?", self.stop(session=OTHER))

    def slash_in_another_session(self, command, typed, asker_ended=False):
        """The session SESSION adds Q1; the user then types /tempo:<command> in the
        session OTHER, while SESSION still runs or once it ended. Returns the output."""
        asker = self.claude()
        self.env.update(CLAUDE_CODE_SESSION_ID=SESSION, CLAUDE_PID=str(asker.pid))
        self.tempo(
            "add", "--title", "Which DB?", "--context", "C", "--option", "Postgres",
            "--option", "SQLite",
        )  # fmt: skip
        if asker_ended:
            asker.kill()
            asker.wait()
        self.env.update(CLAUDE_CODE_SESSION_ID=OTHER, CLAUDE_PID=str(self.claude().pid))
        out = self.tempo("slash", command, "--cwd", self.cwd, typed=typed)
        del self.env["CLAUDE_CODE_SESSION_ID"], self.env["CLAUDE_PID"]
        return out

    def test_a_slash_answer_in_another_session_reaches_the_session_that_asked(self):
        out = self.slash_in_another_session("answer", "1 b Smaller")
        self.assertIn("Recorded your answer to Q1 in shop (Which DB?): (b) SQLite", out)
        self.assertIn("Another session asked this question and still runs", out)
        self.assertEqual(self.stop(session=OTHER), "")
        self.assertIn("shop Q1 (Which DB?) answered (b) SQLite / Note: Smaller", self.stop())
        self.assertEqual(self.stop(), "")

    def test_a_slash_follow_up_or_dismissal_in_another_session_reaches_the_asker(self):
        self.slash_in_another_session("dive", "1 Why SQLite?")
        self.assertIn("asks for more: Why SQLite?", self.stop())
        self.env.update(CLAUDE_CODE_SESSION_ID=OTHER, CLAUDE_PID=str(self.claude().pid))
        self.tempo("slash", "dismiss", "--cwd", self.cwd, typed="1 Not needed")
        del self.env["CLAUDE_CODE_SESSION_ID"], self.env["CLAUDE_PID"]
        self.assertEqual(self.stop(session=OTHER), "")
        self.assertIn("Not needed", self.stop())

    def test_a_slash_answer_stays_where_typed_once_the_asker_ended(self):
        out = self.slash_in_another_session("answer", "1 b", asker_ended=True)
        self.assertNotIn("Another session", out)
        self.assertEqual(self.stop(session=OTHER), "")
        self.assertEqual(self.stop(), "")

    def test_a_question_asked_after_a_cd_goes_to_the_session_that_asked(self):
        # Claude Code gives hooks the folder the session started in, but not Bash
        # commands, whose folder follows each `cd`.
        self.env["CLAUDE_PROJECT_DIR"] = self.cwd
        self.start()
        other = os.path.join(os.path.dirname(self.cwd), "acme-shop")
        os.mkdir(other)
        added = self.tempo(
            "add", "--title", "Which DB?", "--context", "C", "--option", "Postgres",
            "--option", "SQLite", "--json", cwd=other,
            env={"CLAUDE_PROJECT_DIR": "", "CLAUDE_CODE_SESSION_ID": SESSION},
        )  # fmt: skip
        # The user answers the question wherever it was filed.
        project = json.loads(added)["project"]
        with Store(connect(self.db)) as store:
            store.answer(project, 1, "b", "Smaller")
        self.assertIn("Q1 (Which DB?) answered (b) SQLite", self.prompt())
        self.assertEqual(project, "shop")

    def test_an_answer_reaches_the_end_of_the_reply_once(self):
        self.ask_and_answer()
        self.assertIn("shop Q1 (Which DB?) answered (b) SQLite", self.stop())
        self.assertEqual(self.stop(active=True), "")
        self.assertEqual(self.stop(), "")
        self.assertEqual(self.prompt(), "")
        with Store(connect(self.db)) as store:
            self.assertEqual(store.undelivered(), [])

    def test_an_answer_from_the_terminal_reaches_the_next_prompt_once(self):
        self.tempo(
            "add", "--title", "Which DB?", "--context", "C", "--option", "Postgres",
            "--option", "SQLite",
        )  # fmt: skip
        self.assertEqual(
            self.tempo("answer", "1", "b", "--note", "Smaller"),
            "Answered Q1: (b) SQLite / Note: Smaller\n",
        )
        context = self.prompt()
        self.assertIn("shop Q1 (Which DB?) answered (b) SQLite / Note: Smaller", context)
        self.assertEqual(self.prompt(), "")
        self.assertEqual(self.stop(), "")

    def test_a_follow_up_left_unanswered_is_raised_until_answered(self):
        self.tempo("add", "--title", "Ship?", "--context", "C", "--option", "Yes", "--option", "No")
        with Store(connect(self.db)) as store:
            store.follow_up("shop", 1, "What is left?")
        self.assertIn("shop Q1 (Ship?) asks for more: What is left?", self.prompt())
        # The reply that got it ended without an answer, and some minutes went by.
        with Store(connect(self.db)) as store:
            store.db.execute("UPDATE entries SET delivered_at = '2026-01-01T10:00:00Z'")
        reason = self.stop()
        self.assertIn("shop Q1 (Ship?) asked: What is left?", reason)
        self.assertIn("`tempo reword 1 --context`", reason)
        self.assertEqual(self.stop(active=True), "")
        self.tempo("reword", "1", "--note", "Answered the follow-up", "--context", "Docs only.")
        # Answered, so it is not raised again.
        self.assertNotIn("What is left?", self.stop())


if __name__ == "__main__":
    unittest.main()
