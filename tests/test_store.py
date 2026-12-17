import os
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

from tempo.store import (
    MIGRATIONS,
    SCHEMA,
    QuestionError,
    Store,
    _add_column,
    _add_folder_paths,
    _migrate,
    branch_db,
    connect,
    db_path,
)
from tempo.store import schema as store_schema
from tests.helpers import DatabaseTest


class ActivityTest(DatabaseTest):
    def test_each_project_has_its_latest_news_from_claude(self):
        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-02T00:00:00Z", self.add, project="other")
        self.assertEqual(
            self.store.project_activity(),
            {"demo": "2026-01-01T00:00:00Z", "other": "2026-01-02T00:00:00Z"},
        )
        # A reword and Claude's context count; the user's own follow-up and answer do not.
        self.at("2026-01-03T00:00:00Z", self.store.reword, "demo", 1, "Clearer", title="Which?")
        self.at("2026-01-04T00:00:00Z", self.store.add_context, "other", 1, "More detail")
        self.at("2026-01-05T00:00:00Z", self.store.follow_up, "demo", 1, "Why?")
        self.assertEqual(
            self.store.project_activity(),
            {"demo": "2026-01-03T00:00:00Z", "other": "2026-01-04T00:00:00Z"},
        )

    def test_a_project_with_nothing_open_has_no_activity(self):
        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-02T00:00:00Z", self.add, project="other")
        # Answered elsewhere, say in the terminal: there is nothing new to look at.
        self.at("2026-01-03T00:00:00Z", self.store.answer, "other", 1, "a", "")
        self.at("2026-01-04T00:00:00Z", self.store.add_context, "other", 1, "Done")
        self.assertEqual(self.store.project_activity(), {"demo": "2026-01-01T00:00:00Z"})

    def test_each_listed_question_has_its_latest_news_from_claude(self):
        def activity():
            by_number = sorted(self.store.list("demo"), key=lambda q: q["number"])
            return [q["activity"] for q in by_number]

        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-02T00:00:00Z", self.add)
        self.assertEqual(activity(), ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"])
        self.at("2026-01-03T00:00:00Z", self.store.reword, "demo", 1, "Clearer", title="Which?")
        self.at("2026-01-04T00:00:00Z", self.store.add_context, "demo", 2, "More detail")
        self.at("2026-01-05T00:00:00Z", self.store.follow_up, "demo", 1, "Why?")
        self.assertEqual(activity(), ["2026-01-03T00:00:00Z", "2026-01-04T00:00:00Z"])

    def test_a_project_without_questions_has_no_activity(self):
        self.store.see_folder("empty")
        self.assertEqual(self.store.project_activity(), {})


class AddTest(DatabaseTest):
    def test_a_project_named_dot_or_dot_dot_is_refused(self):
        # The page's links could not reach it: the browser reads them as folder steps.
        for name in (".", "..", " .. "):
            with self.subTest(name=name):
                with self.assertRaisesRegex(QuestionError, "can't be called"):
                    self.add(project=name)
                with self.assertRaisesRegex(QuestionError, "can't be called"):
                    self.store.set_next(name, 5)
        self.add()
        with self.assertRaisesRegex(QuestionError, "can't be called"):
            self.store.rename_project("demo", "..")

    def test_numbers_questions_per_project(self):
        self.assertEqual(self.add()["label"], "Q1")
        self.assertEqual(self.add()["label"], "Q2")
        self.assertEqual(self.add(project="other")["label"], "Q1")

    def test_letters_options_and_keeps_the_recommendation(self):
        question = self.add(options=["Left", "Right", "Back"], recommended="B")
        self.assertEqual([o["letter"] for o in question["options"]], ["a", "b", "c"])
        self.assertEqual(question["recommended"], "b")

    def test_refuses_incomplete_questions(self):
        for overrides in [
            dict(project=" "),
            dict(title=""),
            dict(context=""),
            dict(options=["Only one"]),
            dict(options=["Left", " "]),
            dict(recommended="z"),
        ]:
            with self.subTest(overrides=overrides), self.assertRaises(QuestionError):
                self.add(**overrides)

    def test_never_reuses_a_number(self):
        self.add(number=40)
        self.assertEqual(self.add()["label"], "Q41")
        with self.assertRaises(QuestionError):
            self.add(number=12)

    def test_set_next_only_moves_forward(self):
        self.store.set_next("demo", 281)
        self.assertEqual(self.add()["label"], "Q281")
        with self.assertRaises(QuestionError):
            self.store.set_next("demo", 5)


class ThreadTest(DatabaseTest):
    def test_reword_adds_a_version_and_keeps_the_old_one(self):
        self.add(recommended="a")
        question = self.store.reword("demo", 1, "Clearer", title="Left or right?")
        self.assertEqual(question["version"], 2)
        self.assertEqual(question["title"], "Left or right?")
        self.assertEqual(question["context"], "We need to pick one.")
        self.assertEqual(question["recommended"], "a")
        self.assertEqual(question["versions"][0]["title"], "Which way?")
        self.assertEqual(question["entries"][-1]["kind"], "reword")

    def test_reword_drops_a_recommendation_whose_option_is_gone(self):
        # Letter (a) still exists, but "Left" is gone, so the recommendation goes with it.
        self.add(options=["Left", "Right", "Back"], recommended="a")
        question = self.store.reword("demo", 1, "Other options", options=["Up", "Down"])
        self.assertIsNone(question["recommended"])

    def test_reword_keeps_the_recommendation_on_its_option_at_a_new_letter(self):
        self.add(options=["Postgres", "MySQL"], recommended="b")
        options = ["SQLite", "Redis", "MySQL"]
        question = self.store.reword("demo", 1, "More options", options=options)
        self.assertEqual(question["recommended"], "c")

    def test_reword_with_recommended_names_the_letter_itself(self):
        self.add(options=["Postgres", "MySQL"], recommended="b")
        options = ["SQLite", "Redis", "MySQL"]
        question = self.store.reword("demo", 1, "More options", options=options, recommended="a")
        self.assertEqual(question["recommended"], "a")

    def test_answer_by_option_records_the_version_seen(self):
        self.add()
        self.store.reword("demo", 1, "Clearer", title="Left or right?")
        question = self.store.answer("demo", 1, "B", "Because of the view")
        self.assertEqual(question["status"], "answered")
        self.assertEqual(question["answer"]["choice"], "b")
        self.assertEqual(question["answer"]["version"], 2)

    def test_an_answer_to_an_older_wording_is_refused(self):
        self.add(options=["Keep them", "Delete them"])
        self.store.reword("demo", 1, "Swapped", options=["Delete them", "Keep them"])
        # The user picked (b) "Delete them" on version 1; on version 2, (b) means "Keep them".
        refused = r"Q1 changed since you looked at it \(now version 2\); check it again"
        with self.assertRaisesRegex(QuestionError, refused):
            self.store.answer("demo", 1, "b", version=1)
        self.assertEqual(self.store.get("demo", 1)["status"], "open")
        self.assertEqual(self.store.answer("demo", 1, "b", version=2)["answer"]["version"], 2)

    def test_a_changed_wording_is_named_before_an_option_it_removed(self):
        self.add(options=["Left", "Right", "Back"])
        self.store.reword("demo", 1, "Fewer", options=["Up", "Down"])
        with self.assertRaisesRegex(QuestionError, "changed since you looked"):
            self.store.answer("demo", 1, "c", version=1)

    def test_a_second_answer_needs_the_question_reopened(self):
        self.add()
        self.store.answer("demo", 1, "a")
        with self.assertRaises(QuestionError):
            self.store.answer("demo", 1, "b")
        self.assertEqual(self.store.reopen("demo", 1)["status"], "open")
        question = self.store.answer("demo", 1, "b")
        self.assertEqual([e["choice"] for e in question["entries"]], ["a", "b"])
        self.assertEqual(question["answer"]["choice"], "b")

    def test_a_dismissed_question_is_archived_and_says_so(self):
        self.add()
        question = self.store.dismiss("demo", 1, "  Not needed any more  ")
        self.assertEqual(question["status"], "archived")
        self.assertIsNone(question["answer"])
        self.assertEqual(question["dismissed"]["body"], "Not needed any more")
        self.assertEqual(question["dismissed"]["author"], "user")
        [listed] = self.store.list("demo", "archived")
        self.assertTrue(listed["dismissed"])
        self.assertEqual(self.store.list("demo", "open"), [])

    def test_only_open_questions_can_be_dismissed(self):
        self.add()
        self.store.answer("demo", 1, "a")
        with self.assertRaisesRegex(QuestionError, "Only open questions"):
            self.store.dismiss("demo", 1)
        self.store.archive_answered("demo")
        with self.assertRaisesRegex(QuestionError, "Only open questions"):
            self.store.dismiss("demo", 1)

    def test_a_dismissed_question_can_be_reopened_and_answered(self):
        self.add()
        self.store.dismiss("demo", 1)
        question = self.store.reopen("demo", 1)
        self.assertEqual(question["status"], "open")
        self.assertIsNone(question["dismissed"])
        self.assertIsNotNone(question["dismissals"][0]["reopened_at"])
        self.assertFalse(self.store.list("demo", "open")[0]["dismissed"])
        self.assertEqual(self.store.answer("demo", 1, "a")["status"], "answered")

    def test_a_question_archived_after_its_answer_cannot_be_reopened(self):
        self.add()
        self.store.answer("demo", 1, "a")
        self.store.archive_answered("demo")
        with self.assertRaises(QuestionError):
            self.store.reopen("demo", 1)

    def test_a_dismissal_waits_for_delivery_after_earlier_entries(self):
        self.add()
        self.add(project="other")
        self.store.follow_up("demo", 1, "Why?")
        self.store.dismiss("demo", 1, "Never mind")
        self.store.dismiss("other", 1)
        pending = self.store.undelivered("demo")
        self.assertEqual([entry["kind"] for entry in pending], ["followup", "dismiss"])
        self.assertEqual(pending[1]["body"], "Never mind")
        self.assertEqual(len(self.store.take_undelivered("demo")), 2)
        self.assertEqual(self.store.undelivered("demo"), [])
        self.assertEqual(len(self.store.undelivered("other")), 1)

    def test_a_dismissal_left_out_of_a_hand_over_stays_undelivered(self):
        self.add()
        self.add()
        self.store.answer("demo", 1, "a")
        self.store.dismiss("demo", 2)
        with self.store.delivering("demo") as entries:
            del entries[1:]
        self.assertEqual([entry["kind"] for entry in self.store.undelivered("demo")], ["dismiss"])

    def test_a_dismissal_reopened_before_delivery_is_never_delivered(self):
        self.add()
        self.store.dismiss("demo", 1, "Never mind")
        self.store.reopen("demo", 1)
        self.assertEqual(self.store.undelivered("demo"), [])
        self.assertEqual(self.store.take_undelivered("demo"), [])
        # Dismissed again: only the new dismissal reaches Claude.
        self.store.dismiss("demo", 1, "Really, never mind")
        taken = self.store.take_undelivered("demo")
        self.assertEqual(
            [(e["kind"], e["body"]) for e in taken], [("dismiss", "Really, never mind")]
        )

    def test_a_dismissal_typed_in_the_session_can_be_written_already_delivered(self):
        self.add()
        self.store.dismiss("demo", 1, delivered=True)
        self.assertEqual(self.store.undelivered("demo"), [])

    def test_claude_withdraws_a_question_with_a_reason_the_user_can_reopen(self):
        self.add()
        with self.assertRaisesRegex(QuestionError, "reason"):
            self.store.withdraw("demo", 1, "  ")
        question = self.store.withdraw("demo", 1, "Found the answer in the code")
        self.assertEqual(question["status"], "archived")
        self.assertEqual(question["dismissed"]["author"], "claude")
        [listed] = self.store.list("demo", "archived")
        self.assertEqual(listed["dismissed_by"], "claude")
        # Claude wrote it, so there is nothing to hand over.
        self.assertEqual(self.store.undelivered("demo"), [])
        self.assertEqual(self.store.reopen("demo", 1)["status"], "open")
        self.store.answer("demo", 1, "a")
        with self.assertRaisesRegex(QuestionError, "Only open questions"):
            self.store.withdraw("demo", 1, "Late")

    def test_only_answered_questions_can_be_reopened(self):
        self.add()
        with self.assertRaises(QuestionError):
            self.store.reopen("demo", 1)

    def test_answer_needs_a_real_option_or_text(self):
        self.add()
        with self.assertRaises(QuestionError):
            self.store.answer("demo", 1, "c")
        with self.assertRaises(QuestionError):
            self.store.answer("demo", 1, None, "  ")
        self.assertEqual(self.store.answer("demo", 1, None, "Neither")["status"], "answered")

    def test_a_blank_option_letter_counts_as_no_option(self):
        self.add()
        with self.assertRaisesRegex(QuestionError, "Pick an option or write an answer"):
            self.store.answer("demo", 1, "  ", "")
        question = self.store.answer("demo", 1, "  ", "Neither")
        self.assertEqual(question["answer"]["choice"], None)
        self.assertEqual(question["answer"]["body"], "Neither")

    def test_rewording_an_answered_question_opens_it_again(self):
        self.add()
        self.store.answer("demo", 1, None, "Give me more options")
        question = self.store.reword("demo", 1, "More options", options=["Up", "Down", "Left"])
        self.assertEqual(question["status"], "open")
        self.assertEqual(question["answer"]["version"], 1)

    def test_archived_questions_cannot_be_reworded(self):
        self.add()
        self.store.answer("demo", 1, "a")
        self.store.archive_answered("demo")
        with self.assertRaises(QuestionError):
            self.store.reword("demo", 1, "Too late", title="New")

    def test_user_entries_wait_for_delivery_and_claude_entries_do_not(self):
        self.add()
        self.store.add_context("demo", 1, "More detail")
        self.store.follow_up("demo", 1, "What does left mean?")
        pending = self.store.undelivered("demo")
        self.assertEqual([entry["kind"] for entry in pending], ["followup"])
        self.store.mark_delivered([entry["id"] for entry in pending])
        self.assertEqual(self.store.undelivered("demo"), [])

    def test_words_typed_in_the_session_can_be_written_already_delivered(self):
        self.add()
        self.add()
        self.store.follow_up("demo", 1, "Why left?", delivered=True)
        self.store.answer("demo", 2, "b", "Fine", delivered=True)
        self.assertEqual(self.store.undelivered("demo"), [])
        self.assertTrue(self.store.get("demo", 2)["answer"]["delivered"])

    def test_undelivered_is_scoped_by_project(self):
        self.add()
        self.add(project="other")
        self.store.follow_up("other", 1, "Hm?")
        self.assertEqual(self.store.undelivered("demo"), [])
        self.assertEqual(len(self.store.undelivered()), 1)

    def test_an_empty_project_name_is_no_project(self):
        # A session in "/" has an empty project name; it must not take every project's news.
        self.add()
        self.store.follow_up("demo", 1, "Hm?")
        self.assertEqual(self.store.take_undelivered(""), [])
        self.assertEqual(len(self.store.undelivered("demo")), 1)

    def test_entries_stay_undelivered_when_handing_them_over_fails(self):
        self.add()
        self.store.follow_up("demo", 1, "Hm?")
        with self.assertRaises(RuntimeError), self.store.delivering("demo") as entries:
            self.assertEqual(len(entries), 1)
            raise RuntimeError("could not describe them")
        self.assertEqual(len(self.store.undelivered("demo")), 1)
        with self.store.delivering("demo") as entries:
            self.assertEqual(len(entries), 1)
        self.assertEqual(self.store.undelivered("demo"), [])

    def test_unanswered_follow_ups_reached_claude_a_while_ago_and_have_no_reply(self):
        for _ in range(6):
            self.add()
        self.add(project="other")
        self.store.answer("demo", 6, "a")
        for number in (1, 2, 3, 4, 6):
            self.store.follow_up("demo", number, "Why %d?" % number)
        self.store.follow_up("other", 1, "Why?")
        self.store.take_undelivered()
        self.store.db.execute(
            "UPDATE entries SET delivered_at = '2026-01-01T10:00:00Z' WHERE kind = 'followup'"
        )
        self.store.add_context("demo", 2, "Because.")  # Claude replied.
        self.store.answer("demo", 3, "a")  # The user answered anyway.
        self.store.follow_up("demo", 4, "And?")  # Asked again, not yet seen.
        self.store.follow_up("demo", 5, "Hm?")
        with self.store.delivering("demo"):
            pass  # Q4's and Q5's new follow-ups reach Claude just now.
        unanswered = self.store.unanswered_follow_ups("demo", before="2026-01-01T10:05:00Z")
        self.assertEqual(
            [(e["number"], e["body"]) for e in unanswered], [(1, "Why 1?"), (6, "Why 6?")]
        )
        self.assertEqual(
            self.store.unanswered_follow_ups("demo", before="2026-01-01T09:00:00Z"), []
        )

    def test_a_join_keeps_an_unanswered_follow_up_unanswered(self):
        self.add(project="acme-shop")
        self.add(project="oakshop")
        self.at("2026-01-01T10:00:00Z", self.store.follow_up, "oakshop", 1, "Why?", delivered=True)

        def unanswered():
            found = self.store.unanswered_follow_ups("acme-shop", before="2026-01-01T11:00:00Z")
            return [entry["number"] for entry in found]

        # The note "Moved from oakshop Q1 ..." is written as Claude's context, but it is
        # not Claude's reply: the follow-up still waits for one.
        self.store.rename_project("oakshop", "acme-shop")
        self.assertEqual(unanswered(), [2])
        self.store.add_context("acme-shop", 2, "Because.")  # Claude replied.
        self.assertEqual(unanswered(), [])

    def test_a_session_gets_only_its_own_news_while_the_asking_session_runs(self):
        self.add(session="mine", session_pid=101)
        self.add(session="theirs", session_pid=202)
        self.add(session="ended", session_pid=303)
        self.add()  # Asked before Tempo kept track of sessions, or outside one.
        for number in (1, 2, 3, 4):
            self.store.answer("demo", number, "a")
        running = {101, 202}.__contains__
        taken = self.store.take_undelivered("demo", "mine", running)
        self.assertEqual([entry["number"] for entry in taken], [1, 3, 4])
        self.assertNotIn("owner", taken[0])
        # The other session still gets its own answer.
        self.assertEqual(
            [e["number"] for e in self.store.take_undelivered("demo", "theirs", running)], [2]
        )

    def test_a_question_from_the_same_claude_process_is_the_sessions_own(self):
        # After /clear, or from a subagent, the id can differ while the process is the same.
        self.add(session="before-clear", session_pid=101)
        self.add(session="theirs", session_pid=202)
        for number in (1, 2):
            self.store.answer("demo", number, "a")
        taken = self.store.take_undelivered("demo", "after-clear", lambda pid: True, pid=101)
        self.assertEqual([entry["number"] for entry in taken], [1])

    def test_without_a_session_every_answer_is_taken(self):
        self.add(session="theirs", session_pid=202)
        self.store.answer("demo", 1, "a")
        self.assertEqual(len(self.store.take_undelivered("demo", None, lambda pid: True)), 1)

    def test_a_follow_up_left_unanswered_is_raised_only_in_the_asking_session(self):
        self.add(session="theirs", session_pid=202)
        self.add(session="mine", session_pid=101)
        for number in (1, 2):
            self.store.follow_up("demo", number, "Why?")
        self.store.take_undelivered()
        unanswered = self.store.unanswered_follow_ups(
            "demo", "2999-01-01T00:00:00Z", "mine", lambda pid: True
        )
        self.assertEqual([entry["number"] for entry in unanswered], [2])


class ListTest(DatabaseTest):
    def test_statuses_gives_each_of_a_projects_questions_by_number(self):
        self.add()
        self.add()
        self.add(project="oakshop")
        self.store.answer("demo", 2, "a")
        self.assertEqual(self.store.statuses("demo"), {1: "open", 2: "answered"})
        self.assertEqual(self.store.statuses("nothing"), {})

    def test_lists_whether_a_follow_up_is_waiting_on_claude(self):
        for _ in range(3):
            self.add()
        self.store.follow_up("demo", 2, "Why?")
        self.store.follow_up("demo", 3, "And?")
        self.store.mark_delivered(
            [e["id"] for e in self.store.undelivered("demo") if e["number"] == 3]
        )
        self.assertEqual([q["waiting"] for q in self.store.list("demo")], ["seen", "sent", None])
        self.store.add_context("demo", 3, "Because.")
        self.assertIsNone(self.store.list("demo")[0]["waiting"])

    def test_groups_open_questions_by_goal_newest_group_and_question_first(self):
        def titles():
            return [q["title"] for q in self.store.list(status="open")]

        self.at("2026-01-01T00:00:00Z", self.add, title="Release one", goal="Release 0.4")
        self.at("2026-01-02T00:00:00Z", self.add, title="Settings one", goal="Q5 settings")
        self.at("2026-01-03T00:00:00Z", self.add, title="Release two", goal="Release 0.4")
        self.at("2026-01-04T00:00:00Z", self.add, title="Loose")
        self.at("2026-01-05T00:00:00Z", self.add, title="Other project", project="other")
        # Questions without a goal are sorted like any other group, not always last.
        self.assertEqual(
            titles(),
            ["Loose", "Release two", "Release one", "Settings one", "Other project"],
        )
        # News on an older question moves nothing: the order is by when each was asked.
        self.at("2026-01-06T00:00:00Z", self.store.reword, "demo", 2, "Clearer")
        self.at("2026-01-07T00:00:00Z", self.store.add_context, "demo", 1, "More.")
        self.assertEqual(
            titles(),
            ["Loose", "Release two", "Release one", "Settings one", "Other project"],
        )

    def test_questions_asked_in_the_same_second_put_the_higher_number_first(self):
        self.add(goal="Release")
        self.add(goal="Release")
        self.assertEqual([q["number"] for q in self.store.list("demo")], [2, 1])

    def test_start_here_comes_first_in_its_goal_and_only_one_per_goal(self):
        self.add(goal="Release")
        self.add(goal="Release")
        self.add(goal="Docs", start_here="unlocks the docs")
        self.add(goal="Release", start_here="unlocks Q1 and Q2")
        self.assertEqual([q["number"] for q in self.store.list("demo")], [4, 2, 1, 3])
        self.store.set_goal("demo", 2, start_here="  sets the  pattern ")
        marked = {q["number"]: q["start_here"] for q in self.store.list("demo")}
        self.assertEqual(marked, {1: None, 2: "sets the pattern", 3: "unlocks the docs", 4: None})
        self.assertEqual([q["number"] for q in self.store.list("demo")], [2, 4, 1, 3])

    def test_start_here_needs_a_goal_and_a_reason(self):
        with self.assertRaises(QuestionError):
            self.add(start_here="unlocks everything")
        with self.assertRaises(QuestionError):
            self.add(goal="Release", start_here=" ")
        self.add()
        with self.assertRaises(QuestionError):
            self.store.set_goal("demo", 1, start_here="unlocks everything")

    def test_set_goal_keeps_the_wording_and_a_new_goal_drops_the_mark(self):
        self.add(goal="Release", start_here="unlocks the rest")
        question = self.store.set_goal("demo", 1, goal="  Docs  site ")
        self.assertEqual((question["goal"], question["start_here"]), ("Docs site", None))
        self.assertEqual((question["version"], question["entries"]), (1, []))
        question = self.store.set_goal("demo", 1, goal="Release", start_here="unlocks Q2")
        self.assertEqual(question["start_here"], "unlocks Q2")
        self.assertIsNone(self.store.set_goal("demo", 1, clear_start_here=True)["start_here"])
        self.assertIsNone(self.store.set_goal("demo", 1, goal="")["goal"])
        with self.assertRaises(QuestionError):
            self.store.set_goal("demo", 1)

    def test_reword_can_change_the_goal_and_mark(self):
        self.add(goal="Release")
        self.add(goal="Release", start_here="unlocks Q1")
        question = self.store.reword("demo", 1, "Clearer", goal="Release", start_here="unlocks Q2")
        self.assertEqual((question["version"], question["start_here"]), (2, "unlocks Q2"))
        self.assertIsNone(self.store.get("demo", 2)["start_here"])
        question = self.store.reword("demo", 1, "Moved", goal="Docs")
        self.assertEqual((question["goal"], question["start_here"]), ("Docs", None))
        question = self.store.reword("demo", 1, "Same goal", title="New title")
        self.assertEqual(question["goal"], "Docs")

    def test_quick_means_recommended_few_options_and_never_reworded(self):
        cases = {
            "recommended": (dict(recommended="a"), True),
            "no recommendation": (dict(), False),
            "four options": (dict(options=["a", "b", "c", "d"], recommended="a"), False),
        }
        for name, (fields, quick) in cases.items():
            with self.subTest(name):
                number = self.add(**fields)["number"]
                self.assertEqual(self.store.get("demo", number)["quick"], quick)
                listed = next(q for q in self.store.list("demo") if q["number"] == number)
                self.assertEqual(listed["quick"], quick)
        self.add(recommended="a")
        self.assertFalse(self.store.reword("demo", 4, "Clearer", title="T")["quick"])

    def test_a_reworded_question_keeps_when_it_was_first_asked(self):
        self.add()
        self.store.db.execute("UPDATE questions SET created_at = '2026-01-01T00:00:00Z'")
        question = self.store.reword("demo", 1, "Clearer", title="T")
        self.assertEqual(question["created_at"], "2026-01-01T00:00:00Z")

    def test_lists_answered_questions_newest_answer_first(self):
        for _ in range(3):
            self.add()
        # Answered in the order Q2, Q3, Q1, an hour apart.
        for hours_ago, number in ((3, 2), (2, 3), (1, 1)):
            self.store.answer("demo", number, "a")
            self.store.db.execute(
                "UPDATE entries SET created_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)"
                " WHERE question_id = (SELECT id FROM questions WHERE number = ?)",
                ("-%d hours" % hours_ago, number),
            )
        self.assertEqual([q["number"] for q in self.store.list("demo", "answered")], [1, 3, 2])

    def test_upgrades_a_database_that_still_has_the_urgent_flag(self):
        path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(path)
        old.executescript(
            SCHEMA.replace(
                "priority TEXT NOT NULL DEFAULT 'soon'"
                " CHECK (priority IN ('now', 'soon', 'later'))",
                "urgent INTEGER NOT NULL DEFAULT 0",
            )
        )
        old.execute("INSERT INTO projects (name) VALUES ('demo')")
        old.execute(
            "INSERT INTO questions (project, number, urgent, created_at, updated_at)"
            " VALUES ('demo', 1, 1, 'x', 'x'), ('demo', 2, 0, 'x', 'x')"
        )
        old.execute(
            "INSERT INTO versions (question_id, version, title, context, options, created_at)"
            " VALUES (1, 1, 'Which way?', 'We need to pick one.', '[]', 'x')"
        )
        old.execute("INSERT INTO folders (folder) VALUES ('webapp')")
        old.commit()
        old.close()
        with Store(connect(path)) as store:
            rows = store.db.execute("SELECT number, priority FROM questions ORDER BY number")
            self.assertEqual([tuple(row) for row in rows], [(1, "now"), (2, "soon")])
            title = store.db.execute("SELECT title FROM versions").fetchone()[0]
            self.assertEqual(title, "Which way?")
            self.assertEqual(store.folders()[0]["project"], "webapp")
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))
            self.assertIsNone(store.get("demo", 1)["goal"])

    def test_reading_never_waits_for_another_writer(self):
        # Opening and listing take no write lock when there is nothing to change, so a
        # slow writer elsewhere doesn't hold up the page's reads.
        self.add()
        self.store.answer("demo", 1, "a")
        writer = sqlite3.connect(os.environ["TEMPO_DB"], isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        db = connect(os.environ["TEMPO_DB"])
        self.addCleanup(db.close)
        db.execute("PRAGMA busy_timeout = 0")
        with Store(db) as store:
            self.assertEqual([q["status"] for q in store.list("demo", "all")], ["answered"])
        writer.execute("ROLLBACK")

    def test_answers_older_than_a_week_are_archived_when_listing(self):
        for _ in range(3):
            self.add()
        self.store.answer("demo", 1, "a")
        self.store.answer("demo", 2, "a")
        self.store.db.execute(
            "UPDATE entries SET created_at = '2020-01-01T00:00:00Z' WHERE question_id ="
            " (SELECT id FROM questions WHERE number = 1)"
        )
        self.assertEqual(
            [q["status"] for q in self.store.list("demo", "all")], ["open", "answered", "archived"]
        )

    def test_archived_lists_the_newest_answer_or_dismissal_first(self):
        for _ in range(3):
            self.add()
        with mock.patch("tempo.store.common.now", return_value="2026-01-01T00:00:00Z"):
            self.store.answer("demo", 1, "a")
        with mock.patch("tempo.store.common.now", return_value="2026-01-03T00:00:00Z"):
            self.store.dismiss("demo", 2)
        with mock.patch("tempo.store.common.now", return_value="2026-01-02T00:00:00Z"):
            self.store.answer("demo", 3, "a")
        self.store.archive_answered("demo")
        self.assertEqual([q["number"] for q in self.store.list("demo", "archived")], [2, 3, 1])

    def test_archive_moves_only_answered_questions(self):
        self.add()
        self.add()
        self.store.answer("demo", 1, "a")
        self.assertEqual(self.store.archive_answered("demo"), 1)
        self.assertEqual(
            [q["status"] for q in self.store.list("demo", "all")], ["open", "archived"]
        )


class ProjectsTest(DatabaseTest):
    def test_a_new_folder_is_filed_under_its_own_name(self):
        self.store.see_folder("oakshop")
        self.assertEqual(self.store.project_for("oakshop"), "oakshop")
        self.assertEqual(self.store.project_for("never-seen"), "never-seen")
        self.assertEqual(
            self.store.project_summaries(),
            [
                {
                    "name": "oakshop",
                    "questions": 0,
                    "folders": [{"folder": "oakshop", "path": None, "shown": None}],
                }
            ],
        )

    def test_rename_moves_questions_numbering_and_folders(self):
        self.add(project="oakshop")
        self.store.set_next("oakshop", 40)
        self.add(project="oakshop")
        self.store.follow_up("oakshop", 40, "Why?")
        self.store.see_folder("oakshop")
        self.store.rename_project("oakshop", "Oak Shop")
        self.assertEqual(self.store.projects(), ["Oak Shop"])
        self.assertEqual([q["label"] for q in self.store.list("Oak Shop")], ["Q40", "Q1"])
        self.assertEqual(self.add(project="Oak Shop")["label"], "Q41")
        self.assertEqual(self.store.undelivered("Oak Shop")[0]["project"], "Oak Shop")
        self.assertEqual(self.store.project_for("oakshop"), "Oak Shop")
        self.store.see_folder("oakshop")
        self.assertEqual(self.store.project_for("oakshop"), "Oak Shop")

    def test_rename_maps_a_folder_that_was_never_seen(self):
        self.add(project="oakshop")
        self.store.rename_project("oakshop", "Oak Shop")
        self.assertEqual(self.store.project_for("oakshop"), "Oak Shop")

    def test_renaming_an_empty_project_into_another_joins_its_folders(self):
        self.add(project="oakshop")
        self.store.see_folder("oakshop")
        self.store.see_folder("oakshop-api")
        self.store.rename_project("oakshop-api", "oakshop")
        self.assertEqual(
            self.store.project_summaries(),
            [
                {
                    "name": "oakshop",
                    "questions": 1,
                    "folders": [
                        {"folder": "oakshop", "path": None, "shown": None},
                        {"folder": "oakshop-api", "path": None, "shown": None},
                    ],
                }
            ],
        )

    def test_renaming_only_changes_the_case_keeps_everything(self):
        # What happened for real: webapp became WebApp, and its folder stayed behind
        # as an empty webapp project.
        self.add(project="webapp")
        self.store.see_folder("webapp")
        self.store.rename_project("webapp", "WebApp")
        self.assertEqual(
            self.store.project_summaries(),
            [
                {
                    "name": "WebApp",
                    "questions": 1,
                    "folders": [{"folder": "webapp", "path": None, "shown": None}],
                }
            ],
        )

    def test_rename_merges_into_a_project_without_questions(self):
        self.add(project="oakshop")
        self.store.rename_project("oakshop", "Oak Shop")
        self.assertEqual(self.store.get("Oak Shop", 1)["label"], "Q1")
        self.assertEqual(self.add(project="Oak Shop")["label"], "Q2")

    def test_joining_a_project_numbered_with_set_next_moves_after_its_numbers(self):
        # set-next keeps Q1-Q9 for an older list: joined questions must not take them.
        for _ in range(2):
            self.add(project="oakshop")
        self.store.set_next("Oak Shop", 10)
        moves = self.store.rename_project("oakshop", "Oak Shop")
        self.assertEqual(moves, [{"from": 1, "to": 10}, {"from": 2, "to": 11}])
        self.assertEqual([q["number"] for q in self.store.list("Oak Shop", "all")], [11, 10])
        self.assertEqual(self.add(project="Oak Shop")["label"], "Q12")

    def test_rename_joins_two_projects_that_both_have_questions(self):
        # What happened for real: a folder rename split Tempo (Q1-Q27) and a new tempo.
        for _ in range(3):
            self.add(project="Tempo")
        self.store.set_next("Tempo", 28)
        self.add(project="tempo")
        self.store.set_next("tempo", 4)
        self.add(project="tempo", title="Second")
        self.add(project="tempo", title="Third")
        self.store.see_folder("tempo")
        moves = self.store.rename_project("tempo", "Tempo")
        self.assertEqual(
            moves, [{"from": 1, "to": 28}, {"from": 4, "to": 29}, {"from": 5, "to": 30}]
        )
        self.assertEqual(self.store.projects(), ["Tempo"])
        self.assertEqual(
            [(q["label"], q["title"]) for q in self.store.list("Tempo")][:3],
            [("Q30", "Third"), ("Q29", "Second"), ("Q28", "Which way?")],
        )
        self.assertEqual(self.store.get("Tempo", 1)["label"], "Q1")
        self.assertEqual(self.add(project="Tempo")["label"], "Q31")
        self.assertEqual(self.store.project_for("tempo"), "Tempo")
        trace = self.store.get("Tempo", 29)["entries"][-1]
        self.assertEqual(
            (trace["kind"], trace["author"], trace["body"]),
            ("context", "claude", "Moved from tempo Q4 when tempo joined Tempo."),
        )
        self.assertEqual(self.store.get("Tempo", 3)["entries"], [])

    def test_a_join_keeps_one_start_here_per_goal(self):
        self.add(project="Tempo", goal="Release", start_here="unlocks the rest")
        self.add(project="tempo", goal="Release", start_here="sets the pattern")
        self.add(project="tempo", goal="Docs", start_here="unlocks the docs")
        self.store.rename_project("tempo", "Tempo")
        marked = {q["number"]: q["start_here"] for q in self.store.list("Tempo")}
        self.assertEqual(marked, {1: "unlocks the rest", 2: None, 3: "unlocks the docs"})

    def test_rename_into_a_project_with_questions_keeps_numbers_when_it_has_none(self):
        self.add(project="oakshop")
        self.store.see_folder("oakshop-api")
        self.assertEqual(self.store.rename_project("oakshop-api", "oakshop"), [])
        self.assertEqual([q["label"] for q in self.store.list("oakshop")], ["Q1"])
        self.assertEqual(self.store.project_for("oakshop-api"), "oakshop")

    def test_rename_refuses_bad_names_and_changes_nothing(self):
        self.add(project="oakshop")
        self.add(project="Oak Shop")
        for old, new in [
            ("oakshop", " "),
            ("oakshop", "oakshop"),
            ("missing", "Anything"),
        ]:
            with self.subTest(old=old, new=new), self.assertRaises(QuestionError):
                self.store.rename_project(old, new)
        self.assertEqual(self.store.projects(), ["Oak Shop", "oakshop"])
        self.assertEqual(len(self.store.list("oakshop")), 1)

    def test_a_folder_is_known_by_its_path(self):
        self.assertTrue(self.store.see_folder("api", "/work/api"))
        self.assertFalse(self.store.see_folder("api", "/work/api"))
        self.store.rename_project("api", "Work API")
        # Another folder with the same name is a folder of its own.
        self.assertTrue(self.store.see_folder("api", "/home/api"))
        self.assertEqual(self.store.project_for("api", "/work/api"), "Work API")
        self.assertEqual(self.store.project_for("api", "/home/api"), "api")
        self.assertEqual(self.store.project_for("api", "/never/api"), "api")
        self.assertEqual(
            [(f["path"], f["project"]) for f in self.store.folders()],
            [("/home/api", "api"), ("/work/api", "Work API")],
        )

    def test_a_second_folder_of_a_name_gets_its_own_project(self):
        self.store.see_folder("api", "/work/api")
        self.add(project="api")
        self.assertTrue(self.store.see_folder("api", "/personal/api"))
        self.assertEqual(self.store.project_for("api", "/work/api"), "api")
        self.assertEqual(self.store.project_for("api", "/personal/api"), "api (personal)")
        # A third one, whose parent's name is taken too, gets a number.
        self.store.see_folder("api", "/old/personal/api")
        self.assertEqual(self.store.project_for("api", "/old/personal/api"), "api (personal) 2")
        # Questions filed under a folder's name before folders were remembered are the
        # first folder's of that name: only another folder makes the name taken.
        self.add(project="shop")
        self.store.see_folder("shop", "/lab/shop")
        self.assertEqual(self.store.project_for("shop", "/lab/shop"), "shop")

    def test_a_folder_known_by_name_only_gets_its_path(self):
        # Rows from before paths were stored: the first session in that name adopts one.
        self.store.db.execute(
            "INSERT INTO folders (folder, project) VALUES ('open-questions', 'Tempo')"
        )
        self.assertEqual(self.store.project_for("open-questions", "/lab/open-questions"), "Tempo")
        self.assertFalse(self.store.see_folder("open-questions", "/lab/open-questions"))
        folder = self.store.folders()[0]
        self.assertEqual((folder["path"], folder["project"]), ("/lab/open-questions", "Tempo"))
        self.assertIsNotNone(folder["seen_at"])
        # Once adopted, a second folder of that name starts on its own.
        self.assertTrue(self.store.see_folder("open-questions", "/elsewhere/open-questions"))
        self.assertEqual(
            self.store.project_for("open-questions", "/elsewhere/open-questions"), "open-questions"
        )

    def test_paths_in_the_home_folder_are_shown_with_a_tilde(self):
        home = os.path.expanduser("~")
        self.store.see_folder("tempo", os.path.join(home, "Lab", "tempo"))
        self.assertEqual(self.store.folders()[0]["shown"], "~/Lab/tempo")
        self.assertEqual(self.store.project_summaries()[0]["folders"][0]["shown"], "~/Lab/tempo")

    def test_an_empty_project_whose_folders_are_gone_is_forgotten(self):
        here = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, here)
        self.store.see_folder("fork", "/nowhere/scratchpad/fork")
        self.store.see_folder("proj", "/nowhere/exp/proj")
        self.store.see_folder("tempo", here)
        self.assertEqual(self.store.forget_gone_folders(), 2)
        self.assertEqual([p["name"] for p in self.store.project_summaries()], ["tempo"])
        # Nothing more to forget: the database isn't written again.
        self.assertEqual(self.store.forget_gone_folders(), 0)

    def test_a_folder_in_a_temporary_folder_is_not_remembered(self):
        scratchpad = os.path.join(tempfile.gettempdir(), "claude", "scratchpad", "fork")
        with mock.patch("tempo.store.projects.TEMPORARY", ("/tmp",)):
            self.assertFalse(self.store.see_folder("fork", "/tmp/claude/scratchpad/fork"))
            self.assertTrue(self.store.see_folder("tmpfiles", "/tmpfiles"))
        self.assertEqual([p["name"] for p in self.store.project_summaries()], ["tmpfiles"])
        # Its questions still go to a project named after it, as anywhere else.
        self.assertEqual(self.store.project_for("fork", scratchpad), "fork")

    def test_an_empty_project_in_a_temporary_folder_is_forgotten_though_it_is_there(self):
        here = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, here)
        self.store.see_folder("fork", here)
        self.add(project="kept")
        self.store.see_folder("kept", os.path.join(here, "kept"))
        with mock.patch("tempo.store.projects.TEMPORARY", (os.path.dirname(here),)):
            self.assertEqual(self.store.forget_gone_folders(), 1)
        self.assertEqual([p["name"] for p in self.store.project_summaries()], ["kept"])

    def test_projects_with_questions_numbering_or_a_folder_left_are_kept(self):
        here = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, here)
        self.add(project="asked")
        self.store.see_folder("asked", "/nowhere/asked")
        self.store.set_next("numbered", 30)
        self.store.see_folder("numbered", "/nowhere/numbered")
        # One of two folders is still on disk.
        self.store.see_folder("api", "/nowhere/api")
        self.store.see_folder("api-new", here)
        self.store.rename_project("api-new", "api")
        # A folder whose path isn't known can't be checked.
        self.store.see_folder("legacy")
        self.assertEqual(self.store.forget_gone_folders(), 0)
        self.assertEqual(len(self.store.folders()), 5)
        self.assertEqual(
            [p["name"] for p in self.store.project_summaries()],
            ["api", "asked", "legacy", "numbered"],
        )

    def test_renaming_a_never_seen_project_twice_keeps_one_folder_row(self):
        self.add(project="oakshop")
        self.store.rename_project("oakshop", "Oak Shop")
        self.store.rename_project("Oak Shop", "Oak")
        self.assertEqual(
            [(f["folder"], f["project"]) for f in self.store.folders()], [("oakshop", "Oak")]
        )

    def test_old_folders_without_a_project_are_filed_under_their_name(self):
        self.store.db.execute("INSERT INTO folders (folder) VALUES ('webapp')")
        self.store.db.execute("PRAGMA user_version = 0")
        _migrate(self.store.db)
        self.assertEqual(self.store.folders()[0]["project"], "webapp")


class SessionFolderTest(DatabaseTest):
    """The folder each Claude session started in, which its SessionStart hook records."""

    def test_a_session_is_found_by_its_id_then_by_its_process(self):
        self.store.see_session("s-1", 4242, "/x/oakshop")
        self.assertEqual(self.store.session_path("s-1"), "/x/oakshop")
        # Another id in the same process, such as a subagent's.
        self.assertEqual(self.store.session_path("s-2", 4242), "/x/oakshop")
        self.assertIsNone(self.store.session_path("s-2", 999))
        self.assertIsNone(self.store.session_path(None))

    def test_starting_again_updates_the_record(self):
        self.store.see_session("s-1", 4242, "/x/oakshop")
        self.store.see_session("s-1", 4343, "/x/acme-shop")
        self.assertEqual(self.store.session_path("s-1"), "/x/acme-shop")
        self.assertEqual(self.store.session_path("gone", 4343), "/x/acme-shop")

    def test_a_process_keeps_only_its_latest_session_and_old_ones_go(self):
        self.store.see_session("before-clear", 4242, "/x/oakshop")
        self.store.db.execute(
            "INSERT INTO sessions VALUES ('old', 77, '/x/old', '2020-01-01T00:00:00Z')"
        )
        self.store.see_session("after-clear", 4242, "/x/oakshop")
        ids = [row["id"] for row in self.store.db.execute("SELECT id FROM sessions")]
        self.assertEqual(ids, ["after-clear"])

    def test_sessions_whose_process_ended_are_forgotten(self):
        self.store.see_session("ended", 77, "/x/old")
        self.store.see_session("running", 88, "/x/acme-shop")
        self.store.see_session("s-1", 4242, "/x/oakshop", alive=lambda pid: pid == 88)
        ids = [row["id"] for row in self.store.db.execute("SELECT id FROM sessions ORDER BY id")]
        self.assertEqual(ids, ["running", "s-1"])
        self.assertIsNone(self.store.session_path("new", 77))

    def test_a_session_without_a_process_forgets_no_other(self):
        self.store.see_session("s-1", None, "/x/oakshop")
        self.store.see_session("s-2", None, "/x/acme-shop")
        self.assertEqual(self.store.session_path("s-1"), "/x/oakshop")
        self.assertEqual(self.store.session_path("s-2"), "/x/acme-shop")


class RaceTest(DatabaseTest):
    """Another connection (a second tab, the page and the tempo command) writes between
    this store's checks and its own write."""

    def meanwhile(self, change):
        """Run change on a second connection just before this store's next transaction."""
        real = self.store._transaction

        def first_the_other():
            self.store._transaction = real
            with Store(connect(self.env["TEMPO_DB"])) as other:
                change(other)
            return real()

        self.store._transaction = first_the_other

    def answers(self, number):
        return [e for e in self.store.get("demo", number)["entries"] if e["kind"] == "answer"]

    def test_an_error_after_sqlite_ended_the_transaction_is_the_one_raised(self):
        # SQLite rolls back by itself after some errors, such as a full disk; rolling back
        # again would hide the real error behind "no transaction is active".
        with self.assertRaisesRegex(ValueError, "the real error"), self.store._transaction():
            self.store.db.execute("ROLLBACK")
            raise ValueError("the real error")

    def test_a_second_answer_at_the_same_moment_is_refused(self):
        self.add()
        self.meanwhile(lambda other: other.answer("demo", 1, "a"))
        with self.assertRaisesRegex(QuestionError, "already answered"):
            self.store.answer("demo", 1, "b")
        self.assertEqual([e["choice"] for e in self.answers(1)], ["a"])

    def test_an_answer_for_an_option_a_reword_just_removed_is_refused(self):
        self.add(options=["Left", "Right", "Up"])
        self.meanwhile(lambda other: other.reword("demo", 1, "Fewer", options=["Left", "Right"]))
        with self.assertRaisesRegex(QuestionError, r"Option \(c\) does not exist"):
            self.store.answer("demo", 1, "c")
        self.assertEqual(self.answers(1), [])

    def test_a_follow_up_on_a_question_archived_meanwhile_is_refused(self):
        self.add()
        self.store.answer("demo", 1, "a")
        self.meanwhile(lambda other: other.archive_answered("demo"))
        with self.assertRaisesRegex(QuestionError, "archived"):
            self.store.follow_up("demo", 1, "Why?")

    def test_an_entry_taken_by_another_reader_meanwhile_is_not_taken_again(self):
        self.add()
        self.store.follow_up("demo", 1, "Why?")
        taken = []
        self.meanwhile(lambda other: taken.extend(other.take_undelivered("demo")))
        self.assertEqual(self.store.take_undelivered("demo"), [])
        self.assertEqual([entry["body"] for entry in taken], ["Why?"])
        self.assertEqual(self.store.undelivered("demo"), [])

    def test_two_rewords_at_the_same_moment_both_save(self):
        self.add()
        self.meanwhile(lambda other: other.reword("demo", 1, "First", title="One?"))
        question = self.store.reword("demo", 1, "Second", title="Two?")
        self.assertEqual((question["version"], question["title"]), (3, "Two?"))


class MigrateTest(DatabaseTest):
    def test_folders_keyed_by_name_keep_their_projects(self):
        path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(path)
        old.executescript(SCHEMA.replace("seen_at TEXT,\n  path TEXT\n", "seen_at TEXT\n"))
        old.execute(
            "INSERT INTO folders (folder, project, seen_at) VALUES"
            " ('open-questions', 'Tempo', 'x'), ('tempo', 'Tempo', NULL),"
            " ('oakshop', 'Oak Shop', NULL)"
        )
        old.execute("PRAGMA user_version = 3")
        old.commit()
        old.close()
        with Store(connect(path)) as store:
            self.assertEqual(
                [(f["folder"], f["path"], f["project"], f["seen_at"]) for f in store.folders()],
                [
                    ("oakshop", None, "Oak Shop", None),
                    ("open-questions", None, "Tempo", "x"),
                    ("tempo", None, "Tempo", None),
                ],
            )
            self.assertEqual(store.project_for("tempo", "/lab/tempo"), "Tempo")
        with Store(connect(path)) as store:
            self.assertEqual(len(store.folders()), 3)
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))

    def test_an_older_tempo_can_still_write_folders_after_the_upgrade(self):
        # A Tempo from before paths may still run on the same database: its statement
        # must keep working, and a name it adds is adopted by the next session there.
        self.store.see_folder("api", "/work/api")
        self.store.db.execute(
            "INSERT INTO folders (folder, project, seen_at) VALUES (?, ?, ?)"
            " ON CONFLICT (folder) DO UPDATE SET seen_at = excluded.seen_at",
            ("web", "web", "x"),
        )
        self.assertEqual(self.store.project_for("web", "/work/web"), "web")
        self.assertFalse(self.store.see_folder("web", "/work/web"))
        # Running the step again, as on a database that is already upgraded, changes nothing.
        _add_folder_paths(self.store.db)
        self.assertEqual(len(self.store.folders()), 2)

    def test_a_fresh_database_ends_at_the_latest_version(self):
        self.assertEqual(_user_version(self.store.db), len(MIGRATIONS))

    def test_adds_goals_to_a_database_from_before_them(self):
        path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(path)
        old.executescript(SCHEMA.replace("  goal TEXT,\n  start_here TEXT,\n", ""))
        old.execute("PRAGMA user_version = 2")
        old.execute("INSERT INTO projects (name) VALUES ('demo')")
        old.execute(
            "INSERT INTO questions (project, number, priority, created_at, updated_at)"
            " VALUES ('demo', 1, 'now', 'x', 'x')"
        )
        old.execute(
            "INSERT INTO versions (question_id, version, title, context, options, created_at)"
            " VALUES (1, 1, 'Which way?', 'We need to pick one.', '[]', 'x')"
        )
        old.commit()
        old.close()
        with Store(connect(path)) as store:
            question = store.get("demo", 1)
            self.assertEqual((question["goal"], question["start_here"]), (None, None))
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))

    def test_an_unversioned_database_that_already_has_the_changes_upgrades(self):
        # Databases from before user_version: current shape, but at version 0.
        self.add(goal="Release", start_here="unlocks the rest")
        self.store.db.execute("INSERT INTO folders (folder, project) VALUES ('web', 'demo')")
        self.store.db.execute("PRAGMA user_version = 0")
        with Store(connect(os.environ["TEMPO_DB"])) as store:
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))
            self.assertEqual(store.get("demo", 1)["goal"], "Release")
            self.assertEqual(store.get("demo", 1)["start_here"], "unlocks the rest")
            self.assertEqual(store.folders()[0]["project"], "demo")

    def test_a_database_from_a_newer_tempo_is_refused_untouched(self):
        # A newer Tempo ran a step this code doesn't know, and dropped a table on the way.
        path = os.path.join(self.tmp.name, "newer.db")
        newer = sqlite3.connect(path)
        newer.executescript(SCHEMA)
        newer.execute("DROP TABLE folders")
        newer.execute("PRAGMA user_version = %d" % (len(MIGRATIONS) + 1))
        newer.commit()
        newer.close()
        with self.assertRaisesRegex(QuestionError, "newer Tempo"):
            connect(path)
        check = sqlite3.connect(path)
        self.addCleanup(check.close)
        tables = [row[0] for row in check.execute("SELECT name FROM sqlite_master")]
        self.assertNotIn("folders", tables)
        self.assertEqual(_user_version(check), len(MIGRATIONS) + 1)

    def test_connecting_again_does_not_redo_the_steps(self):
        # Filling folder projects is a step; a second connect must leave this one alone.
        self.store.db.execute("INSERT INTO folders (folder) VALUES ('webapp')")
        with Store(connect(os.environ["TEMPO_DB"])) as store:
            self.assertIsNone(store.folders()[0]["project"])
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))


class AdditionTest(DatabaseTest):
    """A compatible change is made on every open, and leaves user_version alone."""

    def note(self, db):
        _add_column(db, "folders", "note", "TEXT")
        db.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY)")
        self.locked.append(db.in_transaction)

    def setUp(self):
        super().setUp()
        self.locked = []
        patcher = mock.patch.object(store_schema, "ADDITIONS", [self.note])
        patcher.start()
        self.addCleanup(patcher.stop)

    def columns(self, db):
        return [row["name"] for row in db.execute("PRAGMA table_info(folders)")]

    def test_an_existing_database_gets_it_without_a_new_version(self):
        self.store.see_folder("web", "/work/web")
        self.assertNotIn("note", self.columns(self.store.db))
        for _ in range(2):  # Opening again finds it there and adds nothing.
            with Store(connect(os.environ["TEMPO_DB"])) as store:
                self.assertIn("note", self.columns(store.db))
                self.assertEqual(_user_version(store.db), len(MIGRATIONS))
                self.assertEqual(store.folders()[0]["path"], "/work/web")
                store.db.execute("SELECT * FROM notes")
        # The first open adds it inside the write lock; the next only checks that it is
        # there, with writes turned off.
        self.assertEqual(self.locked, [True, False])

    def test_an_unversioned_database_gets_it_before_the_steps(self):
        path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(path)
        old.executescript(SCHEMA.replace("seen_at TEXT,\n  path TEXT,", "seen_at TEXT,"))
        old.close()
        with Store(connect(path)) as store:
            self.assertIn("note", self.columns(store.db))
            self.assertIn("path", self.columns(store.db))
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))

    def test_a_newer_numbered_step_is_still_refused(self):
        self.store.db.execute("PRAGMA user_version = %d" % (len(MIGRATIONS) + 1))
        with self.assertRaisesRegex(QuestionError, "newer Tempo"):
            connect(os.environ["TEMPO_DB"])
        self.assertNotIn("note", self.columns(self.store.db))


class StaleTest(DatabaseTest):
    def numbers(self, when):
        return [q["number"] for q in self.at(when, self.store.stale, "demo")]

    def test_open_questions_quiet_for_two_weeks_are_stale_the_longest_quiet_first(self):
        self.at("2026-01-03T00:00:00Z", self.add)
        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-10T00:00:00Z", self.add)
        self.at("2026-01-01T00:00:00Z", self.add, project="other")
        self.assertEqual(self.numbers("2026-01-14T23:59:59Z"), [])
        # Exactly 14 days counts.
        self.assertEqual(self.numbers("2026-01-15T00:00:00Z"), [2])
        self.assertEqual(self.numbers("2026-01-20T00:00:00Z"), [2, 1])
        stale = self.at("2026-01-20T00:00:00Z", self.store.stale, "demo")
        self.assertEqual(stale[0]["activity"], "2026-01-01T00:00:00Z")
        self.assertEqual(stale[0]["quiet_days"], 19)

    def test_news_from_claude_makes_it_fresh_but_the_users_follow_up_does_not(self):
        for _ in range(3):
            self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-10T00:00:00Z", self.store.reword, "demo", 1, "Clearer", title="Which?")
        self.at("2026-01-10T00:00:00Z", self.store.add_context, "demo", 2, "More detail")
        self.at("2026-01-10T00:00:00Z", self.store.follow_up, "demo", 3, "Why?")
        self.assertEqual(self.numbers("2026-01-20T00:00:00Z"), [3])

    def test_closed_questions_are_never_stale(self):
        for _ in range(3):
            self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-02T00:00:00Z", self.store.answer, "demo", 1, "a", "")
        self.at("2026-01-02T00:00:00Z", self.store.withdraw, "demo", 2, "Settled")
        self.assertEqual(self.numbers("2026-02-01T00:00:00Z"), [3])

    def test_a_checked_question_is_not_stale_again_for_two_weeks_and_shows_no_news(self):
        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-20T00:00:00Z", self.store.checked, "demo", 1)
        question = self.store.list("demo")[0]
        self.assertEqual(question["checked_at"], "2026-01-20T00:00:00Z")
        self.assertEqual(question["activity"], "2026-01-01T00:00:00Z")
        self.assertEqual(question["updated_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(self.numbers("2026-02-02T23:59:59Z"), [])
        self.assertEqual(self.numbers("2026-02-03T00:00:00Z"), [1])

    def test_a_checked_question_keeps_its_place_and_its_days_by_activity(self):
        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-10T00:00:00Z", self.add)
        self.at("2026-01-15T00:00:00Z", self.store.checked, "demo", 1)
        stale = self.at("2026-02-01T00:00:00Z", self.store.stale, "demo")
        self.assertEqual([(q["number"], q["quiet_days"]) for q in stale], [(1, 31), (2, 22)])

    def test_a_reopened_question_is_not_stale_again_for_two_weeks_and_shows_no_news(self):
        self.at("2026-01-01T00:00:00Z", self.add)
        self.at("2026-01-20T00:00:00Z", self.store.withdraw, "demo", 1, "Settled")
        self.at("2026-01-21T00:00:00Z", self.store.reopen, "demo", 1)
        question = self.store.list("demo")[0]
        self.assertEqual(question["checked_at"], "2026-01-21T00:00:00Z")
        self.assertEqual(question["activity"], "2026-01-01T00:00:00Z")
        self.assertEqual(self.numbers("2026-02-03T23:59:59Z"), [])
        self.assertEqual(self.numbers("2026-02-04T00:00:00Z"), [1])

    def test_only_open_questions_can_be_marked_checked(self):
        self.add()
        self.store.answer("demo", 1, "a", "")
        with self.assertRaisesRegex(QuestionError, "Only open questions"):
            self.store.checked("demo", 1)
        with self.assertRaises(QuestionError):
            self.store.checked("demo", 9)

    def test_a_project_is_nudged_at_most_once_a_week(self):
        self.add()
        self.add(project="other")

        def claim(when, project="demo"):
            return self.at(when, self.store.claim_stale_nudge, project)

        self.assertTrue(claim("2026-01-01T00:00:00Z"))
        self.assertFalse(claim("2026-01-07T23:59:59Z"))
        self.assertTrue(claim("2026-01-03T00:00:00Z", "other"))
        self.assertTrue(claim("2026-01-08T00:00:00Z"))
        self.assertFalse(claim("2026-01-08T00:00:01Z"))
        # A project with no row (no question ever asked) has nothing to nudge about.
        self.assertFalse(claim("2026-01-08T00:00:00Z", "empty"))

    def test_a_renamed_or_joined_project_keeps_its_weekly_nudge(self):
        def claim(when, project):
            return self.at(when, self.store.claim_stale_nudge, project)

        self.add(project="oakshop")
        self.assertTrue(claim("2026-01-01T00:00:00Z", "oakshop"))
        self.store.rename_project("oakshop", "Oak Shop")
        self.assertFalse(claim("2026-01-02T00:00:00Z", "Oak Shop"))
        # Joined into a project with questions that was never nudged: still this week's.
        self.add(project="acme-shop")
        self.store.rename_project("Oak Shop", "acme-shop")
        self.assertFalse(claim("2026-01-03T00:00:00Z", "acme-shop"))
        self.assertTrue(claim("2026-01-08T00:00:00Z", "acme-shop"))

    def test_a_nudge_already_given_this_week_is_refused_without_taking_the_lock(self):
        self.add()
        self.at("2026-01-01T00:00:00Z", self.store.claim_stale_nudge, "demo")
        statements = []
        self.store.db.set_trace_callback(statements.append)
        self.addCleanup(self.store.db.set_trace_callback, None)
        self.assertFalse(self.at("2026-01-02T00:00:00Z", self.store.claim_stale_nudge, "demo"))
        self.assertFalse(any("BEGIN" in statement for statement in statements), statements)

    def test_an_existing_database_gets_the_columns_without_a_new_version(self):
        path = os.path.join(self.tmp.name, "old.db")
        old = sqlite3.connect(path)
        old.executescript(
            SCHEMA.replace("  checked_at TEXT,\n", "").replace(",\n  stale_nudged_at TEXT", "")
        )
        old.execute("PRAGMA user_version = %d" % len(MIGRATIONS))
        old.close()
        with Store(connect(path)) as store:
            for table, column in (("questions", "checked_at"), ("projects", "stale_nudged_at")):
                columns = [row["name"] for row in store.db.execute("PRAGMA table_info(%s)" % table)]
                self.assertIn(column, columns)
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))


class SettingsTest(DatabaseTest):
    def test_sessions_do_not_start_the_page_by_default(self):
        self.assertFalse(self.store.start_page())

    def test_turning_the_page_on_and_off_is_kept(self):
        self.store.set_start_page(True)
        with Store(connect(os.environ["TEMPO_DB"])) as store:
            self.assertTrue(store.start_page())
            store.set_start_page(False)
        self.assertFalse(self.store.start_page())

    def test_the_sidebar_is_off_until_turned_on_and_its_state_is_kept(self):
        self.assertFalse(self.store.tmux_sidebar())
        self.store.set_tmux_sidebar(True)
        with Store(connect(os.environ["TEMPO_DB"])) as store:
            self.assertTrue(store.tmux_sidebar())
            store.set_tmux_sidebar(False)
        self.assertFalse(self.store.tmux_sidebar())

    def test_an_existing_database_gets_the_table_without_a_new_version(self):
        self.store.db.execute("DROP TABLE settings")
        with Store(connect(os.environ["TEMPO_DB"])) as store:
            self.assertFalse(store.start_page())
            self.assertEqual(_user_version(store.db), len(MIGRATIONS))


def _user_version(db):
    return db.execute("PRAGMA user_version").fetchone()[0]


class DbPathTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        patcher = mock.patch.dict("os.environ", {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("TEMPO_DB", "OQ_DB"):
            os.environ.pop(key, None)
        # These tests may run from a worktree, which would pick its own database.
        branch = mock.patch("tempo.store.schema.branch_db", return_value=None)
        branch.start()
        self.addCleanup(branch.stop)

    def create(self, folder):
        path = os.path.join(self.home, ".claude", folder, "questions.db")
        os.makedirs(os.path.dirname(path))
        open(path, "w").close()
        return path

    def test_defaults_to_the_tempo_folder(self):
        self.assertEqual(db_path(), os.path.join(self.home, ".claude", "tempo", "questions.db"))

    def test_uses_the_old_database_where_it_is_when_there_is_no_new_one(self):
        old = self.create("open-questions")
        self.assertEqual(db_path(), old)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "tempo")))

    def test_prefers_the_new_database_when_both_exist(self):
        self.create("open-questions")
        new = self.create("tempo")
        self.assertEqual(db_path(), new)

    def test_a_worktree_uses_its_own_database(self):
        with mock.patch(
            "tempo.store.schema.branch_db", return_value="/branch/.tempo-dev/questions.db"
        ):
            self.assertEqual(db_path(), "/branch/.tempo-dev/questions.db")

    def test_an_explicit_path_wins_over_a_worktree(self):
        with (
            mock.patch.dict("os.environ", {"TEMPO_DB": "/elsewhere/questions.db"}),
            mock.patch(
                "tempo.store.schema.branch_db", return_value="/branch/.tempo-dev/questions.db"
            ),
        ):
            self.assertEqual(db_path(), "/elsewhere/questions.db")

    def test_an_explicit_path_wins(self):
        self.create("open-questions")
        with mock.patch.dict("os.environ", {"OQ_DB": "/elsewhere/questions.db"}):
            self.assertEqual(db_path(), "/elsewhere/questions.db")

    def test_an_explicit_path_may_be_relative_or_start_with_a_tilde(self):
        old = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(os.chdir, old)
        with mock.patch.dict("os.environ", {"TEMPO_DB": "questions.db"}):
            self.assertEqual(db_path(), os.path.join(os.path.realpath(self.home), "questions.db"))
            connect().close()
        with mock.patch.dict("os.environ", {"TEMPO_DB": "~/data/questions.db"}):
            self.assertEqual(db_path(), os.path.join(self.home, "data", "questions.db"))
            connect().close()
        self.assertTrue(os.path.exists(os.path.join(self.home, "data", "questions.db")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "~")))

    def test_connect_takes_a_bare_file_name(self):
        old = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(os.chdir, old)
        connect("questions.db").close()
        self.assertTrue(os.path.exists(os.path.join(self.home, "questions.db")))


class PermissionsTest(unittest.TestCase):
    """Questions and answers are private: other accounts on the machine cannot read them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "data", "questions.db")

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_a_new_folder_and_database_are_private(self):
        with Store(connect(self.path)) as store:
            store.add("demo", "Which way?", "We need to pick one.", ["Left", "Right"])
            self.assertEqual(self.mode(self.path + "-wal"), 0o600)
        self.assertEqual(self.mode(os.path.dirname(self.path)), 0o700)
        self.assertEqual(self.mode(self.path), 0o600)

    def test_an_existing_database_is_made_private(self):
        os.makedirs(os.path.dirname(self.path), mode=0o755)
        connect(self.path).close()
        os.chmod(self.path, 0o644)
        connect(self.path).close()
        self.assertEqual(self.mode(self.path), 0o600)
        # A folder Tempo did not create is left as it is.
        self.assertEqual(self.mode(os.path.dirname(self.path)), 0o755)


class BranchDbTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def test_a_worktree_gets_a_database_inside_it(self):
        # In a worktree, .git is a file pointing at the main checkout.
        with open(os.path.join(self.root, ".git"), "w") as git:
            git.write("gitdir: /elsewhere\n")
        self.assertEqual(
            branch_db(self.root), os.path.join(self.root, ".tempo-dev", "questions.db")
        )

    def head(self, text):
        os.makedirs(os.path.join(self.root, ".git"), exist_ok=True)
        with open(os.path.join(self.root, ".git", "HEAD"), "w") as head:
            head.write(text)

    def test_the_installed_plugin_and_the_main_checkout_on_main_get_none(self):
        self.assertIsNone(branch_db(self.root))
        self.head("ref: refs/heads/main\n")
        self.assertIsNone(branch_db(self.root))

    def test_the_main_checkout_on_another_branch_or_no_branch_gets_its_own(self):
        # Code being built on a branch must not migrate the real database.
        for head in (
            "ref: refs/heads/feature/new-step\n",
            "9e813c1aa0f1d2c3b4a5968778695a4b3c2d1e0f\n",
        ):
            with self.subTest(head=head):
                self.head(head)
                self.assertEqual(
                    branch_db(self.root), os.path.join(self.root, ".tempo-dev", "questions.db")
                )
