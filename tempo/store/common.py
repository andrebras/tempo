"""What every part of the store shares: the shapes it passes around, its error, the
clock, the write transaction, and the connection (StoreBase)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, Optional, TypeVar

# The shapes passed around, as plain dicts that turn straight into JSON. A question has
# the keys of _question_dict, plus its latest version, thread and answer from get().
Question = dict[str, Any]
# One entry of a thread, see _entry_dict.
Entry = dict[str, Any]
# One lettered option: {"letter": "a", "text": "..."}.
Option = dict[str, str]
# Store has a list() method, which hides the builtin inside the class, so the lists its
# methods take and return are named here.
Questions = list[Question]
Entries = list[Entry]
Options = list[Option]
Names = list[str]
Folders = list[dict[str, Optional[str]]]
Summaries = list[dict[str, Any]]
Ids = list[int]
# Questions moved by a join: {"from": old number, "to": new number}.
Moves = list[dict[str, int]]


# The note a join writes in each moved question's thread, as Claude's context entry: the
# entries table has no kind for it, and a new kind would break an older Tempo still running
# on the database. It is not Claude's reply to anything, so the check for unanswered
# follow-ups skips entries that match MOVE_NOTE_LIKE (the same text as an SQL LIKE pattern).
MOVE_NOTE = "Moved from %s Q%d when %s joined %s."
MOVE_NOTE_LIKE = MOVE_NOTE.replace("%s", "%").replace("%d", "%")


class QuestionError(ValueError):
    """Raised when a request breaks the question format or rules."""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Transaction:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def __enter__(self) -> None:
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if kind is None:
            self.db.execute("COMMIT")
        # SQLite rolls back by itself after some errors; a second rollback would fail and
        # hide the error that caused it.
        elif self.db.in_transaction:
            self.db.execute("ROLLBACK")


def _required(value: str | None, name: str) -> str:
    value = (value or "").strip()
    if not value:
        raise QuestionError("A question needs a %s" % name)
    return value


def _project_name(name: str) -> str:
    """A project's name as given, unless it is "." or "..": the page's links could not reach
    such a project, since a browser reads them as steps between folders."""
    if name in (".", ".."):
        raise QuestionError('A project can\'t be called "%s"' % name)
    return name


This = TypeVar("This", bound="StoreBase")


class StoreBase:
    """The database connection every part of the Store works on, closed when a `with`
    block ends."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def __enter__(self: This) -> This:
        return self

    def __exit__(self, *exc: object) -> None:
        self.db.close()

    def _transaction(self) -> _Transaction:
        return _Transaction(self.db)
