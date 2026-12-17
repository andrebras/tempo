"""Questions: asking and rewording them, their versions and threads, answers, and the
lists the page and the tempo command show."""

from __future__ import annotations

import json
import sqlite3
import string
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from tempo.store import common
from tempo.store.common import (
    Entry,
    Names,
    Options,
    Question,
    QuestionError,
    Questions,
    StoreBase,
    _project_name,
    _required,
)

# Answered questions move to Archived this long after their latest answer.
ARCHIVE_AFTER = timedelta(days=7)

# A question is quick to answer when it has a recommended option, at most this many
# options, and its first wording still stands.
QUICK_OPTIONS = 3


class QuestionStore(StoreBase):
    """The Store's question methods."""

    # Writing, by Claude

    def add(
        self,
        project: str,
        title: str,
        context: str,
        options: Names,
        recommended: str | None = None,
        goal: str | None = None,
        start_here: str | None = None,
        number: int | None = None,
        session: str | None = None,
        session_pid: int | None = None,
    ) -> Question:
        """Add a question. session and session_pid name the Claude session that asks it
        and its process, so the user's answer goes back to that session (see delivery)."""
        project = _project_name(_required(project, "project"))
        title = _required(title, "title")
        context = _required(context, "context")
        lettered = _letter(options)
        recommended = _recommended(recommended, lettered)
        goal = _goal(goal)
        start_here = _start_here(start_here, goal)
        with self._transaction():
            self.db.execute("INSERT OR IGNORE INTO projects (name) VALUES (?)", (project,))
            next_number = self._next_number(project)
            if number is None:
                number = next_number
            elif number < next_number:
                raise QuestionError(
                    "Q%d is already used or skipped in %s; the next free number is Q%d"
                    % (number, project, next_number)
                )
            stamp = common.now()
            cursor = self.db.execute(
                "INSERT INTO questions"
                " (project, number, goal, created_at, updated_at, session, session_pid)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project, number, goal, stamp, stamp, session or None, session_pid),
            )
            # An INSERT always sets lastrowid; it is only None for other statements.
            question_id = cast(int, cursor.lastrowid)
            if start_here:
                self._mark_start_here(question_id, project, goal, start_here)
            self._insert_version(question_id, 1, title, context, lettered, recommended)
            self.db.execute(
                "UPDATE projects SET next_number = ? WHERE name = ?", (number + 1, project)
            )
        return self.get(project, number)

    def set_next(self, project: str, number: int) -> None:
        project = _project_name(_required(project, "project"))
        with self._transaction():
            self.db.execute("INSERT OR IGNORE INTO projects (name) VALUES (?)", (project,))
            current = self._next_number(project)
            if number < current:
                raise QuestionError(
                    "Numbers are never reused: %s is already at Q%d" % (project, current)
                )
            self.db.execute("UPDATE projects SET next_number = ? WHERE name = ?", (number, project))

    def add_context(self, project: str, number: int, body: str) -> Question:
        body = _required(body, "context")
        question = self._find(project, number)
        self._insert_entry(question, "context", "claude", body)
        return self.get(project, number)

    def reword(
        self,
        project: str,
        number: int,
        note: str,
        title: str | None = None,
        context: str | None = None,
        options: Names | None = None,
        recommended: str | None = None,
        goal: str | None = None,
        start_here: str | None = None,
        clear_start_here: bool = False,
    ) -> Question:
        note = _required(note, "note (why it was reworded)")
        # The current version is read inside the lock, so two rewords at once number
        # their versions one after the other instead of both taking the same number.
        with self._transaction():
            question = self._find(project, number)
            if question["status"] == "archived":
                raise QuestionError("Archived questions cannot be reworded")
            goals = self._goal_change(question, goal, start_here, clear_start_here)
            current = self._current_version(question["id"])
            old_options = json.loads(current["options"])
            lettered = _letter(options) if options is not None else old_options
            if recommended is None and lettered is not None:
                recommended = _follow_recommended(current["recommended"], old_options, lettered)
            recommended = _recommended(recommended, lettered)
            version = current["version"] + 1
            self._insert_version(
                question["id"],
                version,
                _required(title, "title") if title is not None else current["title"],
                _required(context, "context") if context is not None else current["context"],
                lettered,
                recommended,
            )
            self._insert_entry(question, "reword", "claude", note, version=version)
            if goals is not None:
                self._set_goal(question, *goals)
            # A reword after an answer means the answer asked for more, so the question
            # is open again until the user answers the new version.
            self.db.execute("UPDATE questions SET status = 'open' WHERE id = ?", (question["id"],))
        return self.get(project, number)

    def withdraw(self, project: str, number: int, reason: str) -> Question:
        """Claude closes one of its open questions that no longer matters, saying why. It
        moves to Archived, marked withdrawn with the reason, and the user can reopen it."""
        reason = _required(reason, "reason (why the question no longer matters)")
        with self._transaction():
            question = self._find(project, number)
            if question["status"] != "open":
                raise QuestionError("Only open questions can be withdrawn")
            self._close_unanswered(question, "claude", reason, delivered=True)
        return self.get(project, number)

    def set_goal(
        self,
        project: str,
        number: int,
        goal: str | None = None,
        start_here: str | None = None,
        clear_start_here: bool = False,
    ) -> Question:
        """Change a question's goal or its "start here" mark without rewording it.

        goal None keeps the goal and an empty goal removes it. A new goal drops the mark,
        which was about the old goal's questions, unless start_here gives a new one.
        """
        question = self._find(project, number)
        goals = self._goal_change(question, goal, start_here, clear_start_here)
        if goals is None:
            raise QuestionError("Give a goal, --start-here or --no-start-here")
        with self._transaction():
            self._set_goal(question, *goals)
        return self.get(project, number)

    def archive_old(self) -> int:
        """Archive every answered question whose latest answer is ARCHIVE_AFTER old."""
        cutoff = (datetime.now(timezone.utc) - ARCHIVE_AFTER).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Every list runs this. An UPDATE takes the write lock even when it changes nothing,
        # so it runs only when a quick read finds something to archive.
        found = self.db.execute(
            "SELECT 1 FROM questions WHERE status = 'answered' AND (SELECT MAX(created_at)"
            " FROM entries WHERE question_id = questions.id AND kind = 'answer') <= ? LIMIT 1",
            (cutoff,),
        ).fetchone()
        if not found:
            return 0
        return self.db.execute(
            "UPDATE questions SET status = 'archived', updated_at = ?"
            " WHERE status = 'answered' AND (SELECT MAX(created_at) FROM entries"
            " WHERE question_id = questions.id AND kind = 'answer') <= ?",
            (common.now(), cutoff),
        ).rowcount

    def archive_answered(self, project: str) -> int:
        cursor = self.db.execute(
            "UPDATE questions SET status = 'archived', updated_at = ?"
            " WHERE project = ? AND status = 'answered'",
            (common.now(), project),
        )
        return cursor.rowcount

    # Writing, by the user

    def follow_up(
        self, project: str, number: int, body: str, *, delivered: bool = False
    ) -> Question:
        """delivered=True marks it handed to Claude in the same write, for a follow-up
        typed in the session itself (a slash command), so no hook passes it on again."""
        body = _required(body, "follow-up")
        with self._transaction():
            question = self._find(project, number)
            if question["status"] == "archived":
                raise QuestionError("This question is archived")
            self._insert_entry(question, "followup", "user", body, delivered=delivered)
        return self.get(project, number)

    def answer(
        self,
        project: str,
        number: int,
        choice: str | None = None,
        body: str | None = "",
        *,
        delivered: bool = False,
        version: int | None = None,
    ) -> Question:
        """delivered=True: as for follow_up.

        version is the wording the user saw, from the page, the terminal screen or `tempo
        answer --version`. When Claude has reworded the question since, the answer is
        refused: the same letter may now name another option. None answers the current
        wording, as `tempo answer` does without --version.
        """
        body = (body or "").strip()
        choice = (choice or "").strip().lower()
        # The checks run inside the write's lock, so a second answer or a reword from
        # another tab or the tempo command cannot slip in between them and the write.
        with self._transaction():
            question = self._find(project, number)
            if question["status"] == "archived":
                raise QuestionError("This question is archived")
            if question["status"] == "answered":
                raise QuestionError("This question is already answered; reopen it to answer again")
            current = self._current_version(question["id"])
            if version is not None and version != current["version"]:
                raise QuestionError(
                    "Q%d changed since you looked at it (now version %d); check it again"
                    % (question["number"], current["version"])
                )
            letters = [option["letter"] for option in json.loads(current["options"])]
            if choice:
                if choice not in letters:
                    raise QuestionError("Option (%s) does not exist" % choice)
            elif not body:
                raise QuestionError("Pick an option or write an answer")
            self._insert_entry(
                question,
                "answer",
                "user",
                body,
                choice=choice or None,
                version=current["version"],
                delivered=delivered,
            )
            self.db.execute(
                "UPDATE questions SET status = 'answered', updated_at = ? WHERE id = ?",
                (common.now(), question["id"]),
            )
        return self.get(project, number)

    def dismiss(
        self, project: str, number: int, body: str | None = "", *, delivered: bool = False
    ) -> Question:
        """Close an open question without an answer: it no longer matters. It moves to
        Archived, and Claude is told, with the user's note if any, so it doesn't wait on the
        question or ask it again. delivered: as for follow_up."""
        body = (body or "").strip()
        with self._transaction():
            question = self._find(project, number)
            if question["status"] != "open":
                raise QuestionError("Only open questions can be dismissed")
            self._close_unanswered(question, "user", body, delivered=delivered)
        return self.get(project, number)

    def reopen(self, project: str, number: int) -> Question:
        """Open an answered or dismissed question again so the user can give a new answer.

        The earlier answers and the dismissal stay in the thread; the next answer is
        delivered as a change. Reopening counts as a check: the user wants it, so it isn't
        stale again for two weeks, and it shows no news, since the news is the user's.
        """
        with self._transaction():
            question = self._find(project, number)
            dismissal = self._dismissal(question["id"])
            if question["status"] != "answered" and dismissal is None:
                raise QuestionError("Only answered or dismissed questions can be reopened")
            if dismissal is not None:
                self.db.execute(
                    "UPDATE dismissals SET reopened_at = ? WHERE id = ?",
                    (common.now(), dismissal["id"]),
                )
            self.db.execute(
                "UPDATE questions SET status = 'open', updated_at = ?, checked_at = ? WHERE id = ?",
                (common.now(), common.now(), question["id"]),
            )
        return self.get(project, number)

    # Reading

    def get(self, project: str, number: int) -> Question:
        question = self._find(project, number)
        versions = [
            _version_dict(row)
            for row in self.db.execute(
                "SELECT * FROM versions WHERE question_id = ? ORDER BY version", (question["id"],)
            )
        ]
        entries = [
            _entry_dict(row)
            for row in self.db.execute(
                "SELECT * FROM entries WHERE question_id = ? ORDER BY id", (question["id"],)
            )
        ]
        result = _question_dict(question)
        result.update(versions[-1])
        # The question's own creation time, not its latest version's, says how long it is open.
        result["created_at"] = question["created_at"]
        result["quick"] = _quick(result["version"], result["options"], result["recommended"])
        result["versions"] = versions
        result["entries"] = entries
        answers = [entry for entry in entries if entry["kind"] == "answer"]
        result["answer"] = answers[-1] if answers else None
        result["dismissals"] = [
            _dismissal_dict(row)
            for row in self.db.execute(
                "SELECT * FROM dismissals WHERE question_id = ? ORDER BY id", (question["id"],)
            )
        ]
        current = self._dismissal(question["id"])
        result["dismissed"] = _dismissal_dict(current) if current is not None else None
        return result

    def statuses(self, project: str) -> dict[int, str]:
        """Each of a project's questions by number, with its status. One small read with no
        writes, so a hook can afford it."""
        rows = self.db.execute("SELECT number, status FROM questions WHERE project = ?", (project,))
        return {row["number"]: row["status"] for row in rows}

    def list(self, project: str | None = None, status: str | None = "open") -> Questions:
        # Every list, on the page or from the command, first moves old answers to Archived.
        self.archive_old()
        sql = (
            "SELECT q.*, v.title, v.context, v.version, v.options, v.recommended,"
            # Whether the user's last word is a follow-up Claude hasn't answered yet: 'sent'
            # until a session picks it up, 'seen' once one has, else NULL.
            " (SELECT CASE WHEN e.kind = 'followup' AND e.author = 'user' THEN"
            " CASE WHEN e.delivered_at IS NULL THEN 'sent' ELSE 'seen' END END"
            " FROM entries e WHERE e.question_id = q.id ORDER BY e.id DESC LIMIT 1) AS waiting,"
            # Its latest news, as in project_activity: asked, reworded, or Claude's context.
            " MAX(q.created_at, v.created_at, COALESCE((SELECT MAX(created_at) FROM entries"
            " WHERE question_id = q.id AND author = 'claude' AND kind IN ('context', 'reword')),"
            " '')) AS activity,"
            # When it was dismissed, while it stays dismissed.
            " (SELECT MAX(created_at) FROM dismissals WHERE question_id = q.id"
            " AND reopened_at IS NULL) AS dismissed_at,"
            " (SELECT author FROM dismissals WHERE question_id = q.id"
            " AND reopened_at IS NULL ORDER BY id DESC LIMIT 1) AS dismissed_by"
            " FROM questions q"
            " JOIN versions v ON v.question_id = q.id"
            " AND v.version = (SELECT MAX(version) FROM versions WHERE question_id = q.id)"
            " WHERE 1 = 1"
        )
        params: Names = []
        if project:
            sql += " AND q.project = ?"
            params.append(project)
        if status and status != "all":
            sql += " AND q.status = ?"
            params.append(status)
        if status in ("answered", "archived"):
            # Newest decision first, so the latest answer or dismissal is at the top.
            sql += (
                " ORDER BY q.project, MAX(COALESCE((SELECT MAX(created_at) FROM entries"
                " WHERE question_id = q.id AND kind = 'answer'), ''), COALESCE(dismissed_at, ''))"
                " DESC, q.number DESC"
            )
        else:
            sql += " ORDER BY q.project, q.created_at, q.number"
        rows: Questions = []
        for row in self.db.execute(sql, params):
            item = _question_dict(row)
            item["title"] = row["title"]
            item["context"] = row["context"]
            item["version"] = row["version"]
            item["waiting"] = row["waiting"]
            item["activity"] = row["activity"]
            item["dismissed"] = row["dismissed_at"] is not None
            # Who closed it: "user" (dismissed) or "claude" (withdrawn), else None.
            item["dismissed_by"] = row["dismissed_by"]
            item["quick"] = _quick(row["version"], json.loads(row["options"]), row["recommended"])
            rows.append(item)
        return rows if status in ("answered", "archived") else _by_goal(rows)

    def project_activity(self) -> dict[str, str]:
        """Each project's latest news for the user: when an open question was last asked
        or reworded, or Claude last added context to one (its reply to a follow-up). Only
        open questions count, so a project with nothing open has no news to show."""
        rows = self.db.execute(
            "SELECT q.project, MAX(MAX(q.created_at), MAX(COALESCE(v.created_at, '')),"
            " MAX(COALESCE(e.created_at, ''))) AS latest FROM questions q"
            " LEFT JOIN versions v ON v.question_id = q.id"
            " LEFT JOIN entries e ON e.question_id = q.id AND e.author = 'claude'"
            " AND e.kind IN ('context', 'reword')"
            " WHERE q.status = 'open'"
            " GROUP BY q.project"
        )
        return {row["project"]: row["latest"] for row in rows}

    # Helpers

    def _next_number(self, project: str) -> int:
        row = self.db.execute(
            "SELECT next_number FROM projects WHERE name = ?", (project,)
        ).fetchone()
        return row["next_number"] if row else 1

    def _find(self, project: str, number: int | str) -> sqlite3.Row:
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM questions WHERE project = ? AND number = ?", (project, int(number))
        ).fetchone()
        if row is None:
            raise QuestionError("Q%s does not exist in %s" % (number, project))
        return row

    def _goal_change(
        self,
        question: sqlite3.Row,
        goal: str | None,
        start_here: str | None,
        clear_start_here: bool,
    ) -> tuple[str | None, str | None] | None:
        """The goal and mark a question ends up with, checked, or None for no change."""
        if goal is None and start_here is None and not clear_start_here:
            return None
        if start_here is not None and clear_start_here:
            raise QuestionError("Pass either a start-here reason or no-start-here, not both")
        new_goal = question["goal"] if goal is None else _goal(goal)
        if clear_start_here:
            mark = None
        elif start_here is not None:
            mark = start_here
        else:
            mark = question["start_here"] if new_goal == question["goal"] else None
        return new_goal, _start_here(mark, new_goal)

    def _set_goal(self, question: sqlite3.Row, goal: str | None, start_here: str | None) -> None:
        self.db.execute(
            "UPDATE questions SET goal = ?, start_here = NULL, updated_at = ? WHERE id = ?",
            (goal, common.now(), question["id"]),
        )
        if start_here:
            self._mark_start_here(question["id"], question["project"], goal, start_here)

    def _mark_start_here(
        self, question_id: int, project: str, goal: str | None, reason: str
    ) -> None:
        """Mark one question as the one to answer first; only one per project and goal."""
        self.db.execute(
            "UPDATE questions SET start_here = NULL WHERE project = ? AND goal IS ? AND id != ?",
            (project, goal, question_id),
        )
        self.db.execute("UPDATE questions SET start_here = ? WHERE id = ?", (reason, question_id))

    def _close_unanswered(
        self, question: sqlite3.Row, author: str, body: str, *, delivered: bool
    ) -> None:
        """Archive an open question with a dismissal row: the user's (dismissed) or
        Claude's (withdrawn). Claude's needs no hand-over, as Claude wrote it."""
        stamp = common.now()
        self.db.execute(
            "INSERT INTO dismissals"
            " (question_id, author, body, version, created_at, delivered_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                question["id"],
                author,
                body,
                self._current_version(question["id"])["version"],
                stamp,
                stamp if delivered or author == "claude" else None,
            ),
        )
        self.db.execute(
            "UPDATE questions SET status = 'archived', updated_at = ? WHERE id = ?",
            (stamp, question["id"]),
        )

    def _dismissal(self, question_id: int) -> sqlite3.Row | None:
        """The question's dismissal while it stands: not reopened since."""
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM dismissals WHERE question_id = ? AND reopened_at IS NULL"
            " ORDER BY id DESC LIMIT 1",
            (question_id,),
        ).fetchone()
        return row

    def _current_version(self, question_id: int) -> sqlite3.Row:
        version: sqlite3.Row = self.db.execute(
            "SELECT * FROM versions WHERE question_id = ? ORDER BY version DESC LIMIT 1",
            (question_id,),
        ).fetchone()
        return version

    def _insert_version(
        self,
        question_id: int,
        version: int,
        title: str,
        context: str,
        options: Options,
        recommended: str | None,
    ) -> None:
        self.db.execute(
            "INSERT INTO versions"
            " (question_id, version, title, context, options, recommended, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (question_id, version, title, context, json.dumps(options), recommended, common.now()),
        )

    def _insert_entry(
        self,
        question: sqlite3.Row,
        kind: str,
        author: str,
        body: str,
        choice: str | None = None,
        version: int | None = None,
        delivered: bool = False,
    ) -> None:
        stamp = common.now()
        if version is None:
            version = self._current_version(question["id"])["version"]
        self.db.execute(
            "INSERT INTO entries"
            " (question_id, kind, author, body, choice, version, created_at, delivered_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                question["id"],
                kind,
                author,
                body,
                choice,
                version,
                stamp,
                stamp if author == "claude" or delivered else None,
            ),
        )
        self.db.execute("UPDATE questions SET updated_at = ? WHERE id = ?", (stamp, question["id"]))


def _letter(options: Sequence[str | None] | None) -> Options:
    texts = [(option or "").strip() for option in (options or [])]
    if len(texts) < 2 or not all(texts):
        raise QuestionError("A question needs at least two options, each written out")
    if len(texts) > 26:
        raise QuestionError("A question can have at most 26 options")
    return [{"letter": letter, "text": text} for letter, text in zip(string.ascii_lowercase, texts)]


def _follow_recommended(recommended: str | None, old: Options | None, new: Options) -> str | None:
    """The letter that the recommended option has among the new options: the first option
    with the same text, or None when no option has that text any more."""
    text = next((o["text"] for o in old or [] if o["letter"] == recommended), None)
    return next((o["letter"] for o in new if o["text"] == text), None)


def _goal(goal: str | None) -> str | None:
    """A goal on one line, or None for no goal."""
    return " ".join((goal or "").split()) or None


def _start_here(reason: str | None, goal: str | None) -> str | None:
    """The one-line reason a question is the one to answer first, or None."""
    if reason is None:
        return None
    reason = " ".join(reason.split())
    if not reason:
        raise QuestionError("Say what answering it first unlocks, for example 'unlocks Q5 and Q6'")
    if goal is None:
        raise QuestionError("Give the question a goal first: start here marks one per goal")
    return reason


def _quick(version: int, options: Options, recommended: str | None) -> bool:
    """Quick to answer: a recommended option, few options, and never reworded."""
    return version == 1 and recommended is not None and len(options) <= QUICK_OPTIONS


def _by_goal(questions: Questions) -> Questions:
    """Open questions grouped by goal within each project, newest asked first, so a new
    question never lands at the bottom: groups in order of their newest question, the
    questions without a goal sorted like any other group; within a group the "start here"
    question first, then the highest number. A reword or new context moves nothing. The
    questions arrive per project."""
    projects: dict[str, int] = {}
    groups: dict[tuple[str, str | None], int] = {}
    for index, question in enumerate(questions):
        projects.setdefault(question["project"], index)
        group = (question["project"], question["goal"])
        groups[group] = max(groups.get(group, 0), question["number"])
    # Stable sorts, last key first: newest question, start here, newest group, project.
    ordered = sorted(questions, key=lambda q: q["number"], reverse=True)
    ordered.sort(key=lambda q: not q["start_here"])
    ordered.sort(key=lambda q: groups[(q["project"], q["goal"])], reverse=True)
    ordered.sort(key=lambda q: projects[q["project"]])
    return ordered


def _recommended(recommended: str | None, options: Options) -> str | None:
    if not recommended:
        return None
    recommended = recommended.strip().lower()
    if recommended not in [option["letter"] for option in options]:
        raise QuestionError("The recommended option (%s) does not exist" % recommended)
    return recommended


def _question_dict(row: sqlite3.Row) -> Question:
    return {
        "project": row["project"],
        "number": row["number"],
        "label": "Q%d" % row["number"],
        "status": row["status"],
        "goal": row["goal"],
        "start_here": row["start_here"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        # When Claude last checked the open question and kept it, if ever. Not news, so
        # it stays out of the activity.
        "checked_at": row["checked_at"],
    }


def _version_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "version": row["version"],
        "title": row["title"],
        "context": row["context"],
        "options": json.loads(row["options"]),
        "recommended": row["recommended"],
        "created_at": row["created_at"],
    }


def _dismissal_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "author": row["author"],
        "body": row["body"],
        "version": row["version"],
        "created_at": row["created_at"],
        "reopened_at": row["reopened_at"],
    }


def _entry_dict(row: sqlite3.Row) -> Entry:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "author": row["author"],
        "body": row["body"],
        "choice": row["choice"],
        "version": row["version"],
        "created_at": row["created_at"],
        "delivered": row["delivered_at"] is not None,
    }
