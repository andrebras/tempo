"""Handing the user's answers, follow-ups and dismissals to Claude: the hooks (their background wait
among them) and `tempo wait` take the entries not delivered yet and mark them delivered.

Several Claude sessions can run in one project. A question remembers the session that
asked it (questions.session) and that session's process (questions.session_pid). A
session asking for news gets the news of its own questions, and of questions no running
session owns: those asked before Tempo kept track, outside a session, or by a session
that has since ended. It never takes the news of another session that still runs.
A question asked from the same Claude process counts as the session's own even under
another id (after /clear, or from a subagent), so its news is never stuck."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Iterator

from tempo.store import common
from tempo.store.common import Entries, Entry, Ids, Names, StoreBase
from tempo.store.questions import _entry_dict


class DeliveryStore(StoreBase):
    """The Store's delivery methods."""

    def undelivered(self, project: str | None = None) -> Entries:
        return _for_session(self._undelivered(project), None, None)

    def take_undelivered(
        self,
        project: str | None = None,
        session: str | None = None,
        running: Running | None = None,
        pid: int | None = None,
    ) -> Entries:
        """Return the user's undelivered entries and mark them delivered in one
        transaction, so two readers at once (two sessions' hooks, or a prompt's hook and
        the background wait) never both pass on the same entry. With a session, only
        the entries meant for it (see the module's note)."""
        with self.delivering(project, session, running, pid) as entries:
            return entries

    @contextlib.contextmanager
    def delivering(
        self,
        project: str | None = None,
        session: str | None = None,
        running: Running | None = None,
        pid: int | None = None,
    ) -> Iterator[Entries]:
        """take_undelivered for a caller that still has work to do with the entries, such
        as building the text that hands them over: they are marked delivered only when
        that work ends without an error, so a failure never loses them. Only the entries
        still in the list then are marked: a caller that hands over just some of them
        removes the others from the list, and they stay undelivered."""
        with self._transaction():
            entries = _for_session(self._undelivered(project), session, running, pid)
            yield entries
            self.mark_delivered([entry["id"] for entry in entries if entry["kind"] != "dismiss"])
            self._mark_dismissals_delivered(
                [entry["id"] for entry in entries if entry["kind"] == "dismiss"]
            )

    def _undelivered(self, project: str | None) -> Entries:
        """The user's entries not handed over yet, and their dismissals that still stand as
        entries of kind "dismiss" (their ids are the dismissals' own), in the order they
        were made."""
        sql = (
            "SELECT e.*, q.project, q.number, q.session AS owner,"
            " q.session_pid AS owner_pid FROM entries e"
            " JOIN questions q ON q.id = e.question_id"
            " WHERE e.author = 'user' AND e.delivered_at IS NULL"
        )
        dismissed = (
            "SELECT d.*, q.project, q.number, q.session AS owner,"
            " q.session_pid AS owner_pid FROM dismissals d"
            " JOIN questions q ON q.id = d.question_id"
            " WHERE d.author = 'user' AND d.delivered_at IS NULL"
            # A dismissal the user reopened before Claude heard of it is no news: the
            # question is open again.
            " AND d.reopened_at IS NULL"
        )
        params: Names = []
        # Only None means every project: an empty name (a session in "/") is no project.
        if project is not None:
            sql += " AND q.project = ?"
            dismissed += " AND q.project = ?"
            params.append(project)
        entries = [
            dict(_entry_dict(row), **_where(row))
            for row in self.db.execute(sql + " ORDER BY e.id", params)
        ]
        entries += [
            {
                "id": row["id"],
                "kind": "dismiss",
                "author": row["author"],
                "body": row["body"],
                "choice": None,
                "version": row["version"],
                "created_at": row["created_at"],
                "delivered": False,
                **_where(row),
            }
            for row in self.db.execute(dismissed + " ORDER BY d.id", params)
        ]
        # Stable, so entries made in the same second keep their own order.
        return sorted(entries, key=lambda entry: entry["created_at"])

    def unanswered_follow_ups(
        self,
        project: str,
        before: str,
        session: str | None = None,
        running: Running | None = None,
        pid: int | None = None,
    ) -> Entries:
        """The latest follow-up of each question in the project, open or answered, that
        reached Claude before the given time with nothing after it: no context or reword
        from Claude (a join's note that the question moved doesn't count), and no answer
        from the user. With a session, only those of the
        questions meant for it (see the module's note)."""
        rows = self.db.execute(
            "SELECT e.*, q.project, q.number, q.session AS owner,"
            " q.session_pid AS owner_pid FROM entries e"
            " JOIN questions q ON q.id = e.question_id"
            " WHERE q.project = ? AND q.status != 'archived'"
            " AND e.id = (SELECT MAX(id) FROM entries WHERE question_id = q.id"
            " AND kind = 'followup' AND author = 'user')"
            " AND e.delivered_at < ?"
            " AND NOT EXISTS (SELECT 1 FROM entries c WHERE c.question_id = q.id"
            " AND c.kind != 'followup' AND c.id > e.id"
            # A join's note that the question moved is no reply.
            " AND NOT (c.kind = 'context' AND c.author = 'claude' AND c.body LIKE ?))"
            " ORDER BY q.number",
            (project, before, common.MOVE_NOTE_LIKE),
        )
        entries = [dict(_entry_dict(row), **_where(row)) for row in rows]
        return _for_session(entries, session, running, pid)

    def asked_elsewhere(
        self,
        project: str,
        number: int,
        session: str | None,
        running: Running | None,
        pid: int | None = None,
    ) -> bool:
        """Whether the question was asked by another session than this one (session,
        process pid) that still runs, so its news is that session's (see owned_elsewhere)."""
        row = self.db.execute(
            "SELECT session, session_pid FROM questions WHERE project = ? AND number = ?",
            (project, number),
        ).fetchone()
        if row is None:
            return False
        return owned_elsewhere(row["session"], row["session_pid"], session, running, pid)

    def _mark_dismissals_delivered(self, dismissal_ids: Ids) -> None:
        if not dismissal_ids:
            return
        # Only "?" placeholders are joined into the SQL; the ids are bound as parameters.
        placeholders = ",".join("?" * len(dismissal_ids))
        self.db.execute(
            "UPDATE dismissals SET delivered_at = ? WHERE id IN (%s)" % placeholders,  # noqa: S608  # nosec B608
            [common.now(), *dismissal_ids],
        )

    def mark_delivered(self, entry_ids: Ids) -> None:
        if not entry_ids:
            return
        # Only "?" placeholders are joined into the SQL; the ids are bound as parameters.
        placeholders = ",".join("?" * len(entry_ids))
        self.db.execute(
            "UPDATE entries SET delivered_at = ? WHERE id IN (%s)" % placeholders,  # noqa: S608  # nosec B608
            [common.now(), *entry_ids],
        )


# Whether a session's process still runs, given its pid.
Running = Callable[[int], bool]


def _where(row: sqlite3.Row) -> Entry:
    """The question an entry belongs to, and the session that owns it, for _for_session."""
    return {
        "project": row["project"],
        "number": row["number"],
        "owner": row["owner"],
        "owner_pid": row["owner_pid"],
    }


def _for_session(
    entries: Entries, session: str | None, running: Running | None, pid: int | None = None
) -> Entries:
    """The entries meant for the session, whose process is pid (see the module's note),
    without the owner keys. Without a session, such as `tempo inbox` in the user's own
    shell, all of them. Each owner's process is checked once."""
    checked: dict[int, bool] = {}

    def elsewhere(entry: Entry) -> bool:
        owner, owner_pid = entry.pop("owner"), entry.pop("owner_pid")
        return owned_elsewhere(owner, owner_pid, session, running, pid, checked)

    return [entry for entry in entries if not elsewhere(entry)]


def owned_elsewhere(
    owner: str | None,
    owner_pid: int | None,
    session: str | None,
    running: Running | None,
    pid: int | None = None,
    checked: dict[int, bool] | None = None,
) -> bool:
    """Whether a question owned by the session owner, whose process is owner_pid, belongs
    to another session than this one (session, process pid) that still runs, so its news
    is that session's and not this one's (see the module's note). checked remembers each
    owner process already checked."""
    if not session or not owner or owner == session or owner_pid is None:
        return False
    if owner_pid == pid or running is None:
        return False
    checked = {} if checked is None else checked
    if owner_pid not in checked:
        checked[owner_pid] = running(owner_pid)
    return checked[owner_pid]
