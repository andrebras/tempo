"""Stale questions: open questions with no news for a while, which Claude checks against
the repo now and then, so settled or out-of-date ones don't linger.

A question is stale when nothing happened to it (asked, reworded, or Claude added
context: its activity) and Claude hasn't checked it either, for STALE_AFTER. A check is
kept apart from the activity, so it never shows on the page as news. A session names a
project's stale questions at most once every NUDGE_EVERY."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tempo.store import common
from tempo.store.common import QuestionError, Questions
from tempo.store.questions import QuestionStore

# An open question with no news and no check for this long is stale.
STALE_AFTER = timedelta(days=14)
# A session names a project's stale questions at most this often.
NUDGE_EVERY = timedelta(days=7)

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class StaleStore(QuestionStore):
    """The Store's methods for stale questions."""

    def stale(self, project: str) -> Questions:
        """The project's stale open questions, the longest quiet first. Each also has
        quiet_since, the later of its activity and its last check, and quiet_days."""
        return stale_among(self.list(project, "open"))

    def checked(self, project: str, number: int) -> None:
        """Claude checked an open question against the repo and kept it: it isn't stale
        again for STALE_AFTER. Not news for the user, so its activity stays the same."""
        with self._transaction():
            question = self._find(project, number)
            if question["status"] != "open":
                raise QuestionError("Only open questions can be marked checked")
            self.db.execute(
                "UPDATE questions SET checked_at = ? WHERE id = ?", (common.now(), question["id"])
            )

    def claim_stale_nudge(self, project: str) -> bool:
        """Whether a session may name the project's stale questions now: true at most once
        every NUDGE_EVERY, and the time is recorded. One statement, so two sessions that
        start at once can't both get it."""
        current = common.now()
        with self._transaction():
            cursor = self.db.execute(
                "UPDATE projects SET stale_nudged_at = ? WHERE name = ?"
                " AND (stale_nudged_at IS NULL OR stale_nudged_at <= ?)",
                (current, project, _before(current, NUDGE_EVERY)),
            )
        return cursor.rowcount == 1


def stale_among(questions: Questions) -> Questions:
    """The stale ones among some open questions, the longest quiet first, each with
    quiet_since and quiet_days added."""
    current = common.now()
    cutoff = _before(current, STALE_AFTER)
    found = []
    for question in questions:
        quiet_since = max(question["activity"], question["checked_at"] or "")
        if quiet_since <= cutoff:
            item = dict(question)
            item["quiet_since"] = quiet_since
            item["quiet_days"] = (_parse(current) - _parse(quiet_since)).days
            found.append(item)
    found.sort(key=lambda question: (question["quiet_since"], question["number"]))
    return found


def _parse(moment: str) -> datetime:
    return datetime.strptime(moment, TIME_FORMAT).replace(tzinfo=timezone.utc)


def _before(moment: str, span: timedelta) -> str:
    return (_parse(moment) - span).strftime(TIME_FORMAT)
