"""The user's slash commands in a Claude Code session: /tempo:list, /tempo:show,
/tempo:answer, /tempo:dive, /tempo:dismiss and /tempo:tidy.

Each one is a skill (skills/<name>/SKILL.md) that runs `tempo slash <name>` before
Claude reads it, with the text typed after the command on stdin through a quoted
heredoc, so the shell doesn't read the user's words. Claude Code puts the words in place
as typed, so a line that is exactly the heredoc's end marker would end them early; the
marker is one nobody types by chance. What this prints becomes the skill's text, so
Claude sees what was recorded. Answers, follow-ups and dismissals are written already
delivered: the output hands them to Claude, and the hooks must not hand them over again.
Except when another session asked the question and still runs: they are left for that
session's hooks, and the output says so (see _delivered_here).
On an error (an unknown question or option) nothing is written, and the output says so
and why, for Claude to pass on.

Also here: reading an option the way the user names it, by letter or by its text, which
`tempo answer` uses too.
"""

from __future__ import annotations

import argparse
import os
import re
import string
import sys

from tempo.store import Option, Question, QuestionError, Store, connect, setting

# What the user may type after the command, before anything else: 57, Q57, q57.
NUMBER = re.compile(r"\s*q?(\d+)(.*)", re.IGNORECASE | re.DOTALL)
# A letter on its own after the number: "57a", "57 a", "57 a)", "57a) note", "57(a)", and
# with a mark between it and the note: "57a, note", "57a. note", "57 a: note". The mark
# must end the word, so "e.g." and "a.m." stay words, and a "(" needs its ")".
LETTER = re.compile(
    r"\s*(?P<open>\()?(?P<letter>[a-z])"
    r"(?(open)\)[.,:;]?|(?:\)|[.,:;](?=\s|$)|(?=\s)|$))(?P<note>.*)",
    re.IGNORECASE | re.DOTALL,
)
TRAILING = string.punctuation + string.whitespace
# The follow-up /tempo:dive records when the user types only the number.
DEFAULT_FOLLOW_UP = "Tell me more."


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    slash = commands.add_parser(
        "slash", help="Run by the plugin's slash commands (reads the typed text on stdin)"
    )
    slash.add_argument("name", choices=list(COMMANDS))
    slash.add_argument("--cwd", help="The session's project folder; defaults to this one")
    slash.set_defaults(run=run_slash)


def run_slash(args: argparse.Namespace) -> None:
    from tempo import cli

    project = setting("PROJECT") or cli.project_name(args.cwd or os.getcwd())
    typed = sys.stdin.read().strip()
    with Store(connect()) as store:
        try:
            print(COMMANDS[args.name](store, project, typed))
        except QuestionError as error:
            # Exiting 0 keeps the command going, so Claude tells the user; a failing exit
            # would stop it, and in some sessions (claude -p) nobody would see why.
            print("Nothing was recorded: %s." % str(error).rstrip("."))


def slash_list(store: Store, project: str, typed: str) -> str:
    from tempo import cli

    questions = store.list(project, "open")
    if not questions:
        return "No open questions in %s." % project
    lines = ["Open questions in %s:" % project]
    for question in questions:
        facts = [cli.open_for(question["created_at"])]
        if question["goal"]:
            facts.insert(0, "goal: %s" % question["goal"])
        lines.append("%s %s (%s)" % (question["label"], question["title"], ", ".join(facts)))
    return "\n".join(lines)


def slash_show(store: Store, project: str, typed: str) -> str:

    number, _ = split_number(typed)
    return _shown(store.get(project, number))


def slash_answer(store: Store, project: str, typed: str) -> str:
    from tempo import cli

    number, rest = split_number(typed)
    letter, note = split_answer(store.get(project, number), rest)
    here = _delivered_here(store, project, number)
    question = store.answer(project, number, letter, note, delivered=here)
    return "Recorded your answer to %s in %s (%s): %s%s\n\n%s" % (
        cli.answered_label(question),
        project,
        question["title"],
        cli._describe_answer(question, question["answer"]),
        _passed_on(here),
        _shown(question),
    )


def slash_dive(store: Store, project: str, typed: str) -> str:

    number, rest = split_number(typed)
    question = store.get(project, number)
    body = rest.strip()
    # Only a letter typed against the number ("57b") names an option: "57 a lot more"
    # is a follow-up that happens to start with "a".
    glued = LETTER.match(rest) if rest[:1].isalpha() else None
    option = _option(question, glued.group("letter")) if glued else None
    if glued and option:
        body = "About (%s) %s: %s" % (
            option["letter"],
            option["text"],
            glued.group("note").strip() or DEFAULT_FOLLOW_UP,
        )
    here = _delivered_here(store, project, number)
    question = store.follow_up(project, number, body or DEFAULT_FOLLOW_UP, delivered=here)
    return "Recorded your follow-up on %s in %s (%s): %s%s\n\n%s" % (
        question["label"],
        project,
        question["title"],
        question["entries"][-1]["body"],
        _passed_on(here),
        _shown(question),
    )


def slash_dismiss(store: Store, project: str, typed: str) -> str:

    number, rest = split_number(typed)
    here = _delivered_here(store, project, number)
    question = store.dismiss(project, number, rest.strip(), delivered=here)
    note = question["dismissed"]["body"]
    return "Dismissed %s in %s (%s)%s%s\n\n%s" % (
        question["label"],
        project,
        question["title"],
        ". Note: %s" % note if note else ".",
        _passed_on(here),
        _shown(question),
    )


def slash_tidy(store: Store, project: str, typed: str) -> str:
    """Every stale question in the project, with no cap, and what to do with each."""
    from tempo import cli

    questions = store.stale(project)
    text = cli.describe_stale(project, questions)
    return "%s\n\n%s" % (text, cli.STALE_STEPS) if questions else text


def _delivered_here(store: Store, project: str, number: int) -> bool:
    """Whether what the user types about the question is handed over by this command's
    output alone: unless another session that still runs asked the question. That
    session's hooks then pass it on, as for an answer given on the page."""
    from tempo import cli

    session, pid = cli.claude_session(), cli.claude_pid()
    return not store.asked_elsewhere(project, number, session, cli.claude_running, pid)


def _passed_on(here: bool) -> str:
    """The line that tells Claude another session asked the question and is told too."""
    if here:
        return ""
    return "\nAnother session asked this question and still runs: Tempo passes it on there."


def _shown(question: Question) -> str:
    """The question in full, then where the user finds it, for Claude to link."""
    from tempo import cli

    return "%s\n\nLink: %s" % (cli.format_question(question), cli._pointer(question))


COMMANDS = {
    "list": slash_list,
    "show": slash_show,
    "answer": slash_answer,
    "dive": slash_dive,
    "dismiss": slash_dismiss,
    "tidy": slash_tidy,
}


def split_number(typed: str) -> tuple[int, str]:
    """The question number at the start of the typed text, and the rest of it."""
    match = NUMBER.match(typed)
    if not match:
        raise QuestionError("Start with a question number, such as 57 or 57a")
    return int(match.group(1)), match.group(2)


def split_answer(question: Question, rest: str) -> tuple[str, str]:
    """The option letter and the note in what follows the number: a letter ("a", "a)",
    "(a)", "a,"), or the start of an option's text ("yes keep it" on a Yes/No question). A
    valid letter wins over an option's text. Text that names no option is passed on as it was,
    so the store says the option does not exist."""
    letter = LETTER.match(rest)
    if letter and _option(question, letter.group("letter")):
        return letter.group("letter").lower(), letter.group("note").strip()
    found = [
        (option["letter"], rest.strip()[len(_text(option)) :])
        for option in question["options"]
        if _starts_with(rest.strip(), _text(option))
    ]
    if len(found) == 1:
        return found[0][0], found[0][1].lstrip(TRAILING).strip()
    if letter:
        return letter.group("letter").lower(), letter.group("note").strip()
    if not rest.strip():
        raise QuestionError("Give the option's letter, such as %sa" % question["label"])
    word = rest.split()[0]
    return word, rest.strip()[len(word) :].strip()


def option_letter(question: Question, typed: str) -> str:
    """The letter of the option the user named for `tempo answer N <option>`: the letter
    itself, or the option's whole text in any case, without trailing punctuation, when
    exactly one option has that text. Anything else comes back as typed."""
    if _option(question, typed.strip()):
        return typed.strip().lower()
    wanted = typed.strip().rstrip(TRAILING).casefold()
    found = [o["letter"] for o in question["options"] if _text(o).casefold() == wanted]
    return found[0] if len(found) == 1 else typed


def _option(question: Question, letter: str) -> Option | None:
    return next((o for o in question["options"] if o["letter"] == letter.lower()), None)


def _text(option: Option) -> str:
    return option["text"].strip().rstrip(TRAILING)


def _starts_with(typed: str, text: str) -> bool:
    """Whether the typed words begin with the option's text, ending at a word's end."""
    head = typed[: len(text)]
    return (
        bool(text) and head.casefold() == text.casefold() and not typed[len(text) :][:1].isalnum()
    )
