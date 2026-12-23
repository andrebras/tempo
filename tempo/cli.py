"""The `tempo` command: how Claude adds, rewords and reads questions, how hooks
hand the user's answers back to Claude, and how the user answers from the terminal."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import string
import subprocess
import sys
import time
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any

from tempo import log, slash
from tempo.store import (
    CODE_ROOT,
    STALE_AFTER,
    Entries,
    Entry,
    Question,
    QuestionError,
    Questions,
    Store,
    branch_db,
    connect,
    db_path,
    default_db,
    setting,
    stale_among,
)

DEFAULT_PORT = 2204
# Code on a branch database serves its page on a port in this range, picked from the
# database's path, so it never takes the real page's port.
BRANCH_PORTS = range(22100, 23000)
# Where Claude Code lists the installed plugins and their versions.
INSTALLED_PLUGINS = "~/.claude/plugins/installed_plugins.json"


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    # Older Pythons, such as 3.9, parse `tempo answer 12 --note x b` with no letter, since
    # it is optional, and leave b over: it is still the letter.
    late = len(extra) == 1 and not extra[0].startswith("-")
    if late and getattr(args, "command", None) == "answer" and args.letter is None:
        args.letter = extra.pop()
    if extra:
        parser.error("unrecognized arguments: %s" % " ".join(extra))
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    try:
        return args.run(args) or 0
    except QuestionError as error:
        print("tempo: %s" % error, file=sys.stderr)
        return 2
    finally:
        while _opened:
            _opened.pop().db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tempo", description="Open questions between you and Claude, kept in SQLite."
    )
    commands = parser.add_subparsers(dest="command")

    _ask_commands(commands)
    _read_commands(commands)
    _change_commands(commands)
    _delivery_commands(commands)
    _user_commands(commands)
    _config_commands(commands)
    _run_commands(commands)
    slash.register(commands)
    return parser


def _ask_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Asking: add a question."""
    add = commands.add_parser("add", help="Add a question (prints its number)")
    add.add_argument("--project", default=None, help="Defaults to the current git repo's name")
    add.add_argument("--title", required=True, help="The question itself, one sentence")
    add.add_argument("--context", required=True, help="Everything needed to answer it cold")
    add.add_argument(
        "--option",
        action="append",
        dest="options",
        required=True,
        help="One option, written out; repeat for each (lettered a, b, c...)",
    )
    add.add_argument("--recommended", help="Letter of the option Claude recommends")
    add.add_argument(
        "--goal", help='The piece of work the answer moves forward, e.g. "Release 0.4"'
    )
    add.add_argument(
        "--start-here",
        metavar="REASON",
        help='Answer this one first in its goal, and why, e.g. "unlocks Q5 and Q6"',
    )
    # Priorities were replaced by goals; the option is still accepted for one release.
    add.add_argument("--priority", help=argparse.SUPPRESS)
    add.add_argument("--number", type=int, help="Use this number (must be the next free or higher)")
    add.add_argument("--json", action="store_true")
    add.set_defaults(run=run_add)


def _read_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Reading: show one question, or list them."""
    show = commands.add_parser("show", help="Show a question with its whole thread")
    show.add_argument("number", type=_code, help="A number such as 12, Q12, or 12b for an option")
    show.add_argument("--project")
    show.add_argument("--json", action="store_true")
    show.set_defaults(run=run_show)

    list_ = commands.add_parser("list", help="List questions (open by default)")
    list_.add_argument("--project")
    list_.add_argument("--all-projects", action="store_true")
    list_.add_argument("--status", default="open", choices=["open", "answered", "archived", "all"])
    list_.add_argument("--json", action="store_true")
    list_.set_defaults(run=run_list)

    stale = commands.add_parser(
        "stale", help="List the open questions with no news for 14 days or more"
    )
    stale.add_argument("--project")
    stale.add_argument("--json", action="store_true")
    stale.set_defaults(run=run_stale)


def _change_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Changing a question or a project after it was asked."""
    context = commands.add_parser("context", help="Add context to a question's thread")
    context.add_argument("number", type=_number)
    context.add_argument("body")
    context.add_argument("--project")
    context.set_defaults(run=run_context)

    withdraw = commands.add_parser(
        "withdraw", help="Close a question of yours that no longer matters, saying why"
    )
    withdraw.add_argument("number", type=_number)
    withdraw.add_argument(
        "--note", required=True, help="Why it no longer matters; the user reads it"
    )
    withdraw.add_argument("--project")
    withdraw.set_defaults(run=run_withdraw)

    checked = commands.add_parser(
        "checked", help="Mark an open question checked and still valid, so it isn't stale"
    )
    checked.add_argument("number", type=_number)
    checked.add_argument("--project")
    checked.set_defaults(run=run_checked)

    reword = commands.add_parser("reword", help="Save a new version of a question")
    reword.add_argument("number", type=_number)
    reword.add_argument("--note", required=True, help="Why it was reworded, shown in the thread")
    reword.add_argument("--title")
    reword.add_argument("--context")
    reword.add_argument(
        "--option", action="append", dest="options", help="Replace all options; repeat for each"
    )
    reword.add_argument("--recommended")
    reword.add_argument("--goal")
    _start_here_arguments(reword)
    reword.add_argument("--project")
    reword.set_defaults(run=run_reword)

    goal = commands.add_parser(
        "goal", help="Set a question's goal or start-here mark without rewording it"
    )
    goal.add_argument("number", type=_number)
    goal.add_argument("goal", nargs="?", help='The goal; "" removes it')
    _start_here_arguments(goal)
    goal.add_argument("--project")
    goal.set_defaults(run=run_goal)

    # Priorities were replaced by goals; the command still runs, doing nothing, for one
    # release, so sessions that learned it earlier aren't stopped by an error.
    priority = commands.add_parser("priority")
    priority.add_argument("number", type=_number)
    priority.add_argument("priority")
    priority.add_argument("--project")
    priority.set_defaults(run=run_priority)

    archive = commands.add_parser("archive", help="Archive a project's answered questions")
    archive.add_argument("--project")
    archive.set_defaults(run=run_archive)

    next_ = commands.add_parser("set-next", help="Continue numbering from a given Q number")
    next_.add_argument("number", type=_number)
    next_.add_argument("--project")
    next_.set_defaults(run=run_set_next)


def _delivery_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Handing the user's answers and follow-ups to Claude."""
    inbox = commands.add_parser("inbox", help="Print answers and follow-ups not yet seen")
    inbox.add_argument("--project")
    inbox.add_argument(
        "--all-projects",
        action="store_true",
        help="Show every project's news without marking it seen, so its sessions still get it",
    )
    inbox.set_defaults(run=run_inbox)

    wait = commands.add_parser(
        "wait", help="Block until the user answers or follows up, print it, then exit"
    )
    wait.add_argument("--project")
    # Waiting for every project took other sessions' news; the option is still accepted,
    # with a note, for one release.
    wait.add_argument("--all-projects", action="store_true", help=argparse.SUPPRESS)
    wait.add_argument("--timeout", type=int, default=0, help="Seconds; 0 waits forever")
    wait.add_argument("--interval", type=float, default=2.0)
    wait.set_defaults(run=run_wait)


def _user_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The user's commands in the terminal: answer and follow up as on the page, and a badge."""
    answer = commands.add_parser(
        "answer", help="Answer a question with an option, as the page does"
    )
    answer.add_argument(
        "number", type=_answer_code, help="A number such as 12 or Q12, or a code such as 12b"
    )
    answer.add_argument(
        "letter",
        nargs="?",
        help="The option's letter, such as b, or its text, such as yes; not needed after a code",
    )
    answer.add_argument("--note", default="", help="A note to go with the answer")
    answer.add_argument(
        "--version",
        type=int,
        help="The version of the question you read; refused if Claude reworded it since",
    )
    answer.add_argument("--project")
    answer.set_defaults(run=run_answer)

    reply = commands.add_parser(
        "reply", help="Ask Claude for more on a question, as the page's follow-up does"
    )
    reply.add_argument("number", type=_number)
    reply.add_argument("body", help="What is unclear or what you would like to know")
    reply.add_argument("--project")
    reply.set_defaults(run=run_reply)

    dismiss = commands.add_parser(
        "dismiss", help="Close a question that no longer matters, without answering it"
    )
    dismiss.add_argument("number", type=_number)
    dismiss.add_argument("--note", default="", help="Why, for Claude")
    dismiss.add_argument("--project")
    dismiss.set_defaults(run=run_dismiss)

    status = commands.add_parser(
        "status", help="Print a short badge for the tmux status bar, such as '? 3'"
    )
    which = status.add_mutually_exclusive_group()
    which.add_argument("--project", help="Count this project instead of the folder's")
    which.add_argument("--all", action="store_true", help="Count every project")
    status.set_defaults(run=run_status)

    tui = commands.add_parser(
        "tui", help="Answer in a full-screen terminal view, with panels like the page's"
    )
    tui.add_argument("--project", help="Start on this project; the folder's by default")
    tui.add_argument(
        "--sidebar",
        action="store_true",
        help="A compact view for a narrow pane beside Claude's, such as a tmux split",
    )
    tui.add_argument(
        "--question",
        type=int,
        metavar="N",
        help="Only this question, closing once it is answered (what the sidebar's popup shows)",
    )
    tui.set_defaults(run=run_tui)

    sidebar = commands.add_parser(
        "sidebar", help="Turn the questions' sidebar on or off in every tmux window"
    )
    sidebar.add_argument(
        "action",
        nargs="?",
        choices=["on", "off", "toggle"],
        default="toggle",
        help="on or off everywhere; toggle (the default) flips it",
    )
    sidebar.add_argument(
        "--side", choices=SIDES, help="Which side of each window it goes on; remembered"
    )
    # What tmux's hooks run for a new window, so it gets a sidebar too.
    sidebar.add_argument("--window", help=argparse.SUPPRESS)
    # What tmux's hooks run when a pane closes, so a sidebar left alone closes too.
    sidebar.add_argument("--tidy", action="store_true", help=argparse.SUPPRESS)
    sidebar.add_argument(
        "--restore",
        action="store_true",
        help="Turn it back on, quietly, if it was on when tmux stopped; for ~/.tmux.conf",
    )
    sidebar.set_defaults(run=run_sidebar)


def _config_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The user's settings, from the terminal: the same ones the page's Settings show."""
    config = commands.add_parser(
        "config",
        help="Your settings: show them, or change one, such as `tempo config page off`",
    )
    config.add_argument(
        "name",
        nargs="?",
        choices=["page", "install-hint"],
        help="page: start the page with each session; install-hint: have sessions offer"
        " /tempo:install while tempo isn't in your shell",
    )
    config.add_argument("value", nargs="?", choices=["on", "off"])
    config.set_defaults(run=run_config)

    install = commands.add_parser(
        "install", help="Put tempo on your shell's PATH: a link in ~/.local/bin to bin/tempo"
    )
    # What /tempo:install runs: a refusal goes to stdout and exits 0, as `tempo slash` does,
    # so the command goes on and Claude tells the user why.
    install.add_argument("--slash", action="store_true", help=argparse.SUPPRESS)
    install.add_argument(
        "--tmux",
        action="store_true",
        help="Also turn the tmux sidebar on, and print the line for your tmux config that"
        " brings it back when tmux starts",
    )
    install.set_defaults(run=run_install)
    uninstall = commands.add_parser(
        "uninstall", help="Remove the link; Tempo's lines in your tmux config are yours to remove"
    )
    uninstall.set_defaults(run=run_uninstall)


def _run_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Run by Claude Code and by Tempo itself: the hooks and the page."""
    hook = commands.add_parser("hook", help="Claude Code hook entry point (reads JSON on stdin)")
    hook.add_argument("event", choices=["session-start", "user-prompt-submit", "stop", "wait"])
    hook.add_argument("--port", type=int, default=_port())
    hook.set_defaults(run=run_hook)

    serve = commands.add_parser("serve", help="Run the web page")
    serve.add_argument("--port", type=int, default=_port())
    serve.add_argument(
        "--background",
        action="store_true",
        help="Start detached; keeps a current Tempo already on the port, replaces a stale one",
    )
    serve.set_defaults(run=run_serve)


def _start_here_arguments(parser: argparse.ArgumentParser) -> None:
    mark = parser.add_mutually_exclusive_group()
    mark.add_argument(
        "--start-here",
        metavar="REASON",
        help='Answer this one first in its goal, and why, e.g. "unlocks Q5 and Q6"',
    )
    mark.add_argument("--no-start-here", action="store_true", help="Remove the start-here mark")


PRIORITY_GONE = (
    "tempo: priorities are no longer used, so the priority was ignored."
    " Give each question a --goal instead (see `tempo goal --help`)."
)


WAIT_ALL_GONE = (
    "tempo: wait --all-projects is no longer used, because it took news meant for other"
    " sessions. This waits for this session's project only."
)


# Commands


def run_add(args: argparse.Namespace) -> None:
    if args.priority is not None:
        print(PRIORITY_GONE, file=sys.stderr)
    question = _store().add(
        _project(args.project, record=True),
        args.title,
        args.context,
        args.options,
        recommended=args.recommended,
        goal=args.goal,
        start_here=args.start_here,
        number=args.number,
        session=claude_session(),
        session_pid=claude_pid(),
    )
    if args.json:
        print(json.dumps(question, indent=2))
    else:
        print("Added %s in %s: %s" % (question["label"], question["project"], _pointer(question)))


def run_show(args: argparse.Namespace) -> None:
    question = _store().get(_project(args.project), args.number)
    print(json.dumps(question, indent=2) if args.json else format_question(question))


def run_list(args: argparse.Namespace) -> None:
    project = None if args.all_projects else _project(args.project)
    questions = _store().list(project, args.status)
    if args.json:
        print(json.dumps(questions, indent=2))
        return
    if not questions:
        print("No %s questions." % args.status)
    for question in questions:
        facts = [
            closed_label(question["dismissed_by"]) or question["status"],
            "v%d" % question["version"],
        ]
        if question["goal"]:
            facts.append("goal: %s" % question["goal"])
        if question["start_here"]:
            facts.append("start here")
        if question["status"] == "open":
            facts += ["quick"] if question["quick"] else []
            facts.append(open_for(question["created_at"]))
        print(
            "%s%s [%s] %s"
            % (
                "" if project else question["project"] + " ",
                question["label"],
                ", ".join(facts),
                question["title"],
            )
        )


def run_stale(args: argparse.Namespace) -> None:
    project = _project(args.project)
    questions = _store().stale(project)
    print(json.dumps(questions, indent=2) if args.json else describe_stale(project, questions))


def run_checked(args: argparse.Namespace) -> None:
    _store().checked(_project(args.project), args.number)
    print("Marked Q%d checked: it isn't stale again for %d days." % (args.number, STALE_AFTER.days))


def run_withdraw(args: argparse.Namespace) -> None:
    question = _store().withdraw(_project(args.project), args.number, args.note)
    print("Withdrew %s. It is archived; the user can reopen it." % question["label"])


def run_context(args: argparse.Namespace) -> None:
    question = _store().add_context(_project(args.project), args.number, args.body)
    print("Added context to %s." % question["label"])


def run_reword(args: argparse.Namespace) -> None:
    question = _store().reword(
        _project(args.project),
        args.number,
        args.note,
        title=args.title,
        context=args.context,
        options=args.options,
        recommended=args.recommended,
        goal=args.goal,
        start_here=args.start_here,
        clear_start_here=args.no_start_here,
    )
    print("%s is now at version %d." % (question["label"], question["version"]))


def run_goal(args: argparse.Namespace) -> None:
    question = _store().set_goal(
        _project(args.project),
        args.number,
        goal=args.goal,
        start_here=args.start_here,
        clear_start_here=args.no_start_here,
    )
    print("%s %s." % (question["label"], describe_goal(question)))


def run_priority(args: argparse.Namespace) -> None:
    print(PRIORITY_GONE, file=sys.stderr)


def run_archive(args: argparse.Namespace) -> None:
    count = _store().archive_answered(_project(args.project))
    print("Archived %d answered question(s)." % count)


def run_set_next(args: argparse.Namespace) -> None:
    project = _project(args.project)
    _store().set_next(project, args.number)
    print("The next question in %s will be Q%d." % (project, args.number))


def run_inbox(args: argparse.Namespace) -> None:
    if args.all_projects:
        # Taking every project's news would keep it from the sessions it is meant for.
        store = _store()
        text = _describe_inbox(store, store.undelivered())[0]
        if text:
            text += "\n(This is only shown: each project's sessions still receive it.)"
    else:
        text = take_inbox(_project(args.project), session=claude_session())
    print(text or "Nothing new from the user.")


def run_wait(args: argparse.Namespace) -> int:
    if args.all_projects:
        print(WAIT_ALL_GONE, file=sys.stderr)
    named = args.project or setting("PROJECT")
    # Without a name, the folder's project is looked up again on every check, so a
    # project renamed or joined in Settings while the wait runs is followed.
    path = None if named else folder_path(project_folder())
    project = _folder_project(path) if path else named
    text = wait_for_news(project, path, args.timeout, args.interval, session=claude_session())
    if text is not None:
        print(text or "Nothing new from the user.")
    return 0


def wait_for_news(
    project: str | None,
    path: str | None,
    timeout: float,
    interval: float,
    limit: int | None = None,
    session: str | None = None,
) -> str | None:
    """Wait until the user answers or follows up, and return it, marked delivered. Return
    "" after timeout seconds (0: never), and None once the session is gone. With a path,
    the project is that folder's, looked up on every check. With a session, only the news
    meant for that Claude session (see tempo/store/delivery.py)."""
    deadline = time.time() + timeout if timeout else None
    # The session's shell, or Claude Code for a wait a hook started. When it is gone, the
    # wait is an orphan: news it took would reach nobody, and could be meant for a later
    # session in the same project.
    parent = os.getppid()
    # A marker tells the hooks that a wait is running for this project.
    marker = os.path.join(os.path.dirname(_db_path()), "wait-%d.json" % os.getpid())
    # Claude Code stops a hook's wait with SIGTERM on /exit, and a closed terminal sends
    # SIGHUP. Exiting from the signal leaves through the finally below, which removes the
    # marker, and cuts the sleep short.
    before = {stop: signal.signal(stop, _stop_waiting) for stop in (signal.SIGTERM, signal.SIGHUP)}
    try:
        _write_marker(marker, project, session)
        while True:
            current = _folder_project(path) if path else project
            if current != project:
                project = current
                _write_marker(marker, project, session)
            if os.getppid() != parent:
                return None
            text = take_inbox(project, limit, session)
            if text:
                return text
            if deadline and time.time() >= deadline:
                return ""
            time.sleep(interval)
    finally:
        with contextlib.suppress(OSError):
            os.remove(marker)
        for stop, handler in before.items():
            signal.signal(stop, handler)


def _stop_waiting(signum: int, frame: object) -> None:
    """End the wait as a signal's default would, with exit code 128 + signum."""
    raise SystemExit(128 + signum)


def run_answer(args: argparse.Namespace) -> None:
    store, project = _store(), _project(args.project)
    number, coded = args.number
    asked = store.get(project, number)
    letter = slash.option_letter(asked, args.letter) if args.letter else coded
    if not letter:
        raise QuestionError("Give the option's letter, such as %sa" % asked["label"])
    if coded and letter != coded:
        raise QuestionError(
            "%s%s names option (%s), but option (%s) was given too"
            % (asked["label"], coded, coded, letter)
        )
    question = store.answer(project, number, letter, args.note, version=args.version)
    print(
        "Answered %s: %s"
        % (answered_label(question), _describe_answer(question, question["answer"]))
    )


def run_reply(args: argparse.Namespace) -> None:
    question = _store().follow_up(_project(args.project), args.number, args.body)
    print("Added your follow-up to %s." % question["label"])


def run_dismiss(args: argparse.Namespace) -> None:
    question = _store().dismiss(_project(args.project), args.number, args.note)
    print("Dismissed %s. It is archived; Claude will be told." % question["label"])


def run_status(args: argparse.Namespace) -> None:
    """Print "? N" when N questions of the current folder's project wait on the user, else
    nothing. tmux runs this every few seconds, so it reads the file as it is: it never
    creates, migrates or writes the database, and prints nothing (not even an error) when it
    can't read it."""
    if args.all:
        count = open_count(db_path())
    else:
        project = args.project or setting("PROJECT")
        count = open_count(db_path(), project, None if project else folder_path(os.getcwd()))
    if count:
        print("? %d" % count)


def run_config(args: argparse.Namespace) -> None:
    """Print the settings, or change the one named and print it."""
    store = _store()
    if args.name == "install-hint":
        if args.value is not None:
            store.set_install_hint(args.value == "on")
        _print_install_hint(store)
        return
    if args.value is not None:
        store.set_start_page(args.value == "on")
    if store.start_page():
        print("page on: each session starts the page at http://127.0.0.1:%d/" % _port())
    else:
        print(
            "page off: sessions don't start the page; `tempo serve --background` starts it."
            " Claude points you to the terminal (`tempo show`, `tempo answer`)."
        )
    if args.name is None:
        _print_install_hint(store)


def _print_install_hint(store: Store) -> None:
    if store.install_hint():
        print("install-hint on: sessions offer /tempo:install while tempo isn't installed")
    else:
        print("install-hint off: sessions don't offer /tempo:install")


# Where `tempo install` puts its link: a folder many shells already have on PATH.
LOCAL_BIN = "~/.local/bin"


def run_install(args: argparse.Namespace) -> int:
    """Link ~/.local/bin/tempo to the stable bin/tempo, so any shell can run tempo. Never
    replaces something already there. Then print TMUX_LINE for the tmux config, when tmux
    is there and the config doesn't have it yet; with --tmux, turn the sidebar on first.
    It never writes the tmux config: adding the line is the user's own step."""
    folder = os.path.normpath(os.path.expanduser(LOCAL_BIN))
    link, target = os.path.join(folder, "tempo"), stable_tempo()
    if os.path.islink(link) and os.readlink(link) == target:
        print("Already installed: %s links to %s." % (link, target))
    elif os.path.lexists(link):
        hint = " (`tempo uninstall` does)" if _tempo_link(link) else ""
        print(
            "tempo: %s is already there, %s, so it was left as it is. Remove it%s, then run"
            " `tempo install` again." % (link, _what_is(link), hint),
            file=sys.stdout if args.slash else sys.stderr,
        )
        return 0 if args.slash else 1
    else:
        if not os.path.isdir(folder):
            os.makedirs(folder)
            print("Made %s." % folder)
        os.symlink(target, link)
        print("Linked %s to %s." % (link, target))
    path = os.environ.get("PATH", "").split(os.pathsep)
    if not any(os.path.normpath(os.path.expanduser(p)) == folder for p in path if p):
        print(
            "%s is not on your PATH, so your shell won't find tempo yet. Add this line to"
            " your shell's config, such as ~/.zshrc, then open a new terminal:\n\n"
            '    export PATH="$HOME/.local/bin:$PATH"' % folder
        )
    # Done, so sessions stop offering /tempo:install.
    with Store(connect()) as store:
        store.set_install_hint(False)
    conf = tmux_conf()
    if not (shutil.which("tmux") or os.path.lexists(conf)):
        if args.tmux:
            print("tmux isn't installed, so there is nothing to set up for it.")
        return 0
    code = _sidebar_on() if args.tmux else 0
    if _tmux_set_up(conf):
        if args.tmux:
            print("%s already brings the sidebar back when tmux starts." % conf)
    else:
        print(
            "To bring the questions' sidebar back each time tmux starts, add this line to"
            " the end of %s, which tmux reads. Tempo didn't change that file:\n\n    %s"
            % (conf, TMUX_LINE)
        )
    return code


def _sidebar_on() -> int:
    """Turn the sidebar on inside tmux; outside it, save it as on for TMUX_LINE."""
    if os.environ.get("TMUX"):
        on = argparse.Namespace(action="on", side=None, window=None, tidy=False, restore=False)
        return run_sidebar(on)
    _save_sidebar(True)
    print(
        "The sidebar is saved as on: it comes on when tmux next starts, once the tmux config"
        " has Tempo's line. In a tmux that is already running, run `tempo sidebar on` there."
    )
    return 0


# The line for the tmux config that brings the sidebar back when tmux starts. It runs the
# link's full path: tmux's run-shell may not see the PATH the shell sets.
TMUX_LINE = 'run-shell -b "~/.local/bin/tempo sidebar --restore"'
# The marks around TMUX_LINE that `tempo install --tmux` added to the tmux config in 0.13.0,
# so `tempo uninstall` can point them out.
OLD_TMUX_MARKS = ("# tempo: bring the sidebar back when tmux starts", "# end tempo")


def tmux_conf() -> str:
    """The user's tmux config: the first of the places tmux looks that is there, else
    ~/.tmux.conf. Adding ~/.tmux.conf beside a ~/.config/tmux/tmux.conf would hide it."""
    home = os.path.expanduser("~/.tmux.conf")
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    for place in (home, os.path.join(config, "tmux", "tmux.conf")):
        if os.path.lexists(place):
            return place
    return home


def _tmux_lines(conf: str) -> list[str]:
    """The tmux config's lines, read only; none when it is missing or not a readable file."""
    if not os.path.isfile(conf):
        return []
    try:
        with open(conf) as file:
            return file.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return []


def _tmux_set_up(conf: str) -> bool:
    return any("tempo sidebar --restore" in line for line in _tmux_lines(conf))


def run_uninstall(args: argparse.Namespace) -> int:
    """Remove ~/.local/bin/tempo, but only when it is a link to a Tempo bin/tempo. The tmux
    config is never changed: Tempo's lines left in it are printed for the user to remove."""
    _report_tmux_lines()
    link = os.path.join(os.path.expanduser(LOCAL_BIN), "tempo")
    if not os.path.lexists(link):
        print("Nothing to remove: %s isn't there." % link)
        return 0
    target = _tempo_link(link)
    if not target:
        print(
            "tempo: %s is %s, not a link to Tempo's bin/tempo, so it was left as it is."
            % (link, _what_is(link)),
            file=sys.stderr,
        )
        return 1
    os.remove(link)
    print("Removed %s, which linked to %s." % (link, target))
    return 0


def _report_tmux_lines() -> None:
    """Print the lines of the tmux config that restore the sidebar, and 0.13.0's marks
    around them, for the user to remove: once the link is gone, they would fail."""
    conf = tmux_conf()
    found = [
        line
        for line in _tmux_lines(conf)
        if "tempo sidebar --restore" in line or line.strip() in OLD_TMUX_MARKS
    ]
    if found:
        print(
            "%s still has Tempo's lines, and Tempo didn't change it. Remove these lines"
            " yourself:\n\n%s\n" % (conf, "\n".join("    " + line for line in found))
        )


def tempo_linked() -> bool:
    """Whether ~/.local/bin/tempo is a link to a Tempo bin/tempo. Only looks at the file
    system, so the SessionStart hook can ask."""
    return _tempo_link(os.path.join(os.path.expanduser(LOCAL_BIN), "tempo")) is not None


def _tempo_link(link: str) -> str | None:
    """Where link points, when it is a symlink to a Tempo's bin/tempo, or to a bin/tempo
    that is gone, such as a cache copy Claude Code removed; None otherwise."""
    if not os.path.islink(link):
        return None
    target = os.path.normpath(os.path.join(os.path.dirname(link), os.readlink(link)))
    root = os.path.dirname(os.path.dirname(target))
    if not target.endswith(os.sep + os.path.join("bin", "tempo")):
        return None
    if os.path.lexists(target) and not os.path.exists(os.path.join(root, "tempo", "__main__.py")):
        return None
    return target


def _what_is(path: str) -> str:
    if os.path.islink(path):
        return "a link to %s" % os.readlink(path)
    return "a folder" if os.path.isdir(path) else "a file"


def run_tui(args: argparse.Namespace) -> int:
    """The page's questions in the terminal (tempo/tui). It never starts the page."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("tempo: tui needs a terminal", file=sys.stderr)
        return 1
    # Imported here, so the hooks and other commands never load curses.
    from tempo.tui import screen

    return screen.run(_project(args.project), sidebar=args.sidebar, question=args.question)


# The sidebar's width in columns, and the pane option that marks a pane as the sidebar.
SIDEBAR_WIDTH = 40
SIDEBAR_MARK = "@tempo-sidebar"
# The server option that says the sidebar is on, and on which side.
SIDEBAR_SIDE = "@tempo-sidebar-side"
SIDES = ("left", "right")
# The tmux hooks that give each new window and session a sidebar while it is on.
SIDEBAR_HOOKS = ("after-new-window", "after-new-session")
# The tmux hooks that close a window once only sidebars are left in it, ours and workmux's:
# when a pane's program ends, or after kill-pane.
TIDY_HOOKS = ("pane-exited", "after-kill-pane")
# The pane option workmux sets to "sidebar" on its own sidebar.
WORKMUX_ROLE = "@workmux_role"
# What every hook of ours runs, which tells them from the user's own.
OUR_FLAGS = ("--window", "--tidy")
# Where Claude Code keeps plugins, and the marketplace copy of Tempo it keeps up to date.
PLUGINS = "~/.claude/plugins"
MARKETPLACE_TEMPO = "~/.claude/plugins/marketplaces/tempo/bin/tempo"


def stable_tempo() -> str:
    """The bin/tempo to run from outside this process, which still works after an update.
    Sessions run a copy in the plugin cache that has the version in its path, so the
    plugin's code names the marketplace copy instead; a clone names its own."""
    plugins = os.path.realpath(os.path.expanduser(PLUGINS))
    marketplace = os.path.expanduser(MARKETPLACE_TEMPO)
    if os.path.realpath(CODE_ROOT).startswith(plugins + os.sep) and os.path.exists(marketplace):
        return marketplace
    return os.path.join(CODE_ROOT, "bin", "tempo")


def run_sidebar(args: argparse.Namespace) -> int:
    """Turn the sidebar (`tempo tui --sidebar`) on or off in every tmux window, as workmux
    does with its own. On, each window gets a column of its own, the full height, showing
    the project of the window's folder, and tmux's hooks give one to each new window and
    session; the keyboard stays where it is. Off, every sidebar closes and the hooks go.
    toggle flips it, quietly, for a key binding; on and off say what they did, and do
    nothing when it already is so. With --side while on, the sidebars move to that side.
    `q` closes just one, and a window where only sidebars are left closes. Whether it
    is on is saved, so --restore, run from ~/.tmux.conf, brings it back after tmux restarts."""
    try:
        if args.tidy:
            _tidy_sidebars()
            return 0
        if args.window:
            side = _tmux("show-options", "-gqv", SIDEBAR_SIDE).strip()
            if side in SIDES:
                _add_sidebar(args.window, side)
            return 0
        if args.restore:
            # tmux runs this as it reads ~/.tmux.conf, perhaps before any session exists;
            # the hooks then give the first one its sidebar.
            with Store(connect()) as store:
                saved, side = store.tmux_sidebar(), store.tmux_side()
            if saved and not _tmux("show-options", "-gqv", SIDEBAR_SIDE).strip():
                _sidebars_on(side)
            return 0
        if not os.environ.get("TMUX"):
            print(
                "tempo: sidebar works only inside tmux; start tmux, then run it there",
                file=sys.stderr,
            )
            return 1
        with Store(connect()) as store:
            if args.side:
                store.set_tmux_side(args.side)
            side = store.tmux_side()
        on = _tmux("show-options", "-gqv", SIDEBAR_SIDE).strip()
        moving = bool(on) and args.side is not None and args.side != on
        if args.action == "off" or (args.action == "toggle" and on and not moving):
            _sidebars_off()
            _save_sidebar(False)
            if args.action == "off":
                print("Sidebar off." if on else "Sidebar already off.")
            return 0
        _save_sidebar(True)
        if on and not moving:
            print("Sidebar already on, on the %s." % on)
            return 0
        _sidebars_on(side)
        if args.action == "on":
            print("Sidebar moved to the %s." % side if on else "Sidebar on, on the %s." % side)
    except (OSError, subprocess.CalledProcessError) as error:
        print("tempo: tmux failed: %s" % _tmux_error(error), file=sys.stderr)
        return 1
    return 0


def _save_sidebar(on: bool) -> None:
    with Store(connect()) as store:
        store.set_tmux_sidebar(on)


def _sidebars_on(side: str) -> None:
    """Give every window a sidebar on side, and set the switch and the hooks that give new
    windows one and close one left alone; any sidebars already there go first."""
    _sidebars_off()
    _tmux("set-option", "-g", SIDEBAR_SIDE, side)
    ensure = shlex.join(["env", "TEMPO_DB=%s" % db_path(), stable_tempo(), "sidebar"])
    for hook in SIDEBAR_HOOKS:
        command = "run-shell -b %s" % shlex.quote(ensure + " --window #{window_id}")
        _tmux("set-hook", "-ag", hook, command)
    for hook in TIDY_HOOKS:
        _tmux("set-hook", "-ag", hook, "run-shell -b %s" % shlex.quote(ensure + " --tidy"))
    for window in _tmux("list-windows", "-a", "-F", "#{window_id}").split():
        _add_sidebar(window, side)


def _add_sidebar(window: str, side: str) -> None:
    """Give a window a sidebar on side, unless it has one: a full-height column showing
    the project of the folder its largest pane is in. Not the active pane's: that can be
    another tool's strip, such as workmux's, started in some other project's folder."""
    fields = "#{%s}\t#{pane_width}\t#{pane_height}\t#{pane_current_path}" % SIDEBAR_MARK
    panes = [
        line.split("\t", 3) for line in _tmux("list-panes", "-t", window, "-F", fields).splitlines()
    ]
    if any(pane[0] == "1" for pane in panes):
        return
    sizes = [(int(width) * int(height), path) for _, width, height, path in panes]
    path = max(sizes, key=lambda size: size[0])[1] if sizes else ""
    command = [
        stable_tempo(), "tui", "--sidebar",
        "--project", project_name(path or os.getcwd()),
    ]  # fmt: skip
    place = "-hbfd" if side == "left" else "-hfd"
    pane = _tmux(
        "split-window", "-t", window, place, "-l", str(SIDEBAR_WIDTH), "-c", path or os.getcwd(),
        "-e", "TEMPO_DB=%s" % db_path(), "-P", "-F", "#{pane_id}", shlex.join(command),
    ).strip()  # fmt: skip
    _tmux("set-option", "-p", "-t", pane, SIDEBAR_MARK, "1")


def _sidebars_off() -> None:
    """Close every sidebar, and remove Tempo's hooks and switch; the user's own hooks on the
    same events stay. The hooks go first, so closing the sidebars doesn't run them."""
    for hook in SIDEBAR_HOOKS + TIDY_HOOKS:
        # Each line is "after-new-window[2] run-shell ..."; only ours are removed.
        for line in _tmux("show-hooks", "-g", hook).splitlines():
            name, _, command = line.partition(" ")
            if "tempo" in command and any("sidebar " + flag in command for flag in OUR_FLAGS):
                _tmux("set-hook", "-gu", name)
    listing = _tmux("list-panes", "-a", "-F", "#{pane_id}\t#{%s}" % SIDEBAR_MARK)
    for line in listing.splitlines():
        pane, _, mark = line.partition("\t")
        if mark == "1":
            _tmux("kill-pane", "-t", pane)
    _tmux("set-option", "-gu", SIDEBAR_SIDE)


def _tidy_sidebars() -> None:
    """Close each window where only sidebars are left, ours and workmux's, as it would have
    closed without them. A `tempo tui --sidebar` run by hand has no mark, so it stays."""
    listing = _tmux(
        "list-panes", "-a", "-F",
        "#{window_id}\t#{%s}\t#{%s}" % (SIDEBAR_MARK, WORKMUX_ROLE),
    )  # fmt: skip
    windows: dict[str, list[tuple[str, str]]] = {}
    for line in listing.splitlines():
        window, mark, role = line.split("\t")
        windows.setdefault(window, []).append((mark, role))
    for window, panes in windows.items():
        ours = any(mark == "1" for mark, _ in panes)
        if ours and all(mark == "1" or role == "sidebar" for mark, role in panes):
            _tmux("kill-window", "-t", window)


def _tmux(*args: str) -> str:
    """Run a tmux command and give its output; raises when it fails."""
    done = subprocess.run(  # noqa: S603
        ["tmux", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def _tmux_error(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return (error.stderr or "").strip() or "exit %d" % error.returncode
    return str(error)


def open_count(path: str, project: str | None = None, folder: str | None = None) -> int:
    """How many questions are open: in one project, in the project a folder (its full
    path) is filed under, or in all of them. 0 when the file can't be read."""
    if not os.path.isfile(path):
        return 0
    try:
        db = _read_only(path)
        try:
            if folder:
                project = _filed_under(db, folder)
            sql = "SELECT COUNT(*) FROM questions WHERE status = 'open'"
            params = [project] if project else []
            if project:
                sql += " AND project = ?"
            return int(db.execute(sql, params).fetchone()[0])
        finally:
            db.close()
    except sqlite3.Error:
        return 0


def _read_only(path: str) -> sqlite3.Connection:
    """A connection that never writes the database file at path.

    mode=ro: with a write-ahead log (WAL) left by a process that exited without closing,
    a read-write connection would copy the log into the file as it closes, and a
    read-only one can't. But a read-only connection can't open a WAL database that has
    no log file at all, which is how one that no one has open is left. With no log there
    is nothing to copy, so then mode=rw (which never creates the file) is safe, with
    writes turned off."""
    from urllib.parse import quote

    uri = "file:%s?mode=%%s" % quote(path)
    try:
        db = sqlite3.connect(uri % "ro", uri=True, timeout=1)
        try:
            db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        except sqlite3.Error:
            db.close()
            raise
        return db
    except sqlite3.OperationalError:
        wal = path + "-wal"
        if os.path.exists(wal) and os.path.getsize(wal):
            raise
    db = sqlite3.connect(uri % "rw", uri=True, timeout=1)
    db.execute("PRAGMA query_only = ON")
    return db


def _filed_under(db: sqlite3.Connection, path: str) -> str:
    """The project a folder is filed under, read as Store.project_for does but without
    opening a Store, which would create or migrate the database."""
    name = folder_name(path)
    for sql, value in (
        ("SELECT project FROM folders WHERE path = ?", path),
        ("SELECT project FROM folders WHERE folder = ? AND path IS NULL", name),
    ):
        try:
            row = db.execute(sql, (value,)).fetchone()
        except sqlite3.OperationalError:
            # An old database without folders, or without their paths.
            continue
        if row and row[0]:
            return str(row[0])
    return name


def _folder_project(path: str) -> str:
    with Store(connect()) as store:
        return store.project_for(folder_name(path), path)


def _write_marker(marker: str, project: str | None, session: str | None = None) -> None:
    """Write the wait marker whole, so the Stop hook never reads half of one."""
    with open(marker + ".tmp", "w", encoding="utf-8") as file:
        json.dump({"pid": os.getpid(), "project": project, "session": session}, file)
    os.replace(marker + ".tmp", marker)


def wait_running(project: str, session: str | None = None) -> bool:
    """Whether a wait covering the project is running, the hooks' or a `tempo wait`.
    Markers left by waits that were killed are removed, and so are those whose pid has
    since been given to a process that is not a wait.

    With a session, a wait covers it when it waits for that session, or for no session
    in particular (a `tempo wait` in the user's own shell): each Claude session in a
    project has a wait of its own, for its own questions' news. A hook wait of a Tempo
    older than 0.17.2 never covers a session: it runs for a session that started before
    the update, and its news is not this session's. Its marker has no "session" key at all.

    A wait that left no marker here (one from an install older than markers, or one
    whose database, and so its markers, are in another folder) counts for the project it
    names with --project, else for its folder's project, or for every project when its
    folder cannot be found.
    """
    folder = os.path.dirname(_db_path())
    waits = _wait_processes()
    running = False
    marked: set[int] = set()
    for name in os.listdir(folder):
        if not (name.startswith("wait-") and name.endswith(".json")):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as file:
                marker = json.load(file)
            pid = int(marker["pid"])
            alive = _alive(pid) if waits is None else pid in waits
        except (OSError, ValueError, KeyError, TypeError):
            alive = False
        if alive:
            marked.add(pid)
            running = running or (
                marker.get("project") in (None, project)
                and marker.get("session") in (None, session)
                and not (session and _older_hook_wait(marker, (waits or {}).get(pid)))
            )
        else:
            with contextlib.suppress(OSError):
                os.remove(path)
    # The hooks' wait asks before it leaves its own marker, so it must not count itself.
    marked.add(os.getpid())
    unmarked = {pid: command for pid, command in (waits or {}).items() if pid not in marked}
    return running or any(
        _unmarked_project(pid, command) in (None, project) for pid, command in unmarked.items()
    )


def _older_hook_wait(marker: dict[str, Any], command: str | None) -> bool:
    """Whether a wait's marker was left by the hook wait of a Tempo older than 0.17.2.
    Those markers have no "session" key; a `tempo wait` run in a shell has no "hook" in
    its command. When ps cannot be run, the command is unknown and the wait still counts,
    as before."""
    return "session" not in marker and bool(command and HOOK_WAIT_COMMAND.search(command))


def _unmarked_project(pid: int, command: str) -> str | None:
    """The project a wait without a marker serves, or None when that cannot be told."""
    named = re.search(r"--project[= ](\S+)", command)
    if named:
        return named.group(1)
    override = _process_project_setting(pid)
    if override:
        return override
    cwd = _process_cwd(pid)
    return project_name(cwd) if cwd else None


def _process_project_setting(pid: int) -> str | None:
    """TEMPO_PROJECT (or OQ_PROJECT) as another process of this user sees it, or None."""
    try:
        with open("/proc/%d/environ" % pid, "rb") as file:  # Linux
            env = dict(
                item.split("=", 1) for item in file.read().decode().split("\0") if "=" in item
            )
        return env.get("TEMPO_PROJECT") or env.get("OQ_PROJECT")
    except OSError:
        pass
    try:
        # ps -E adds the process's environment after its command (macOS). ps is looked up
        # on PATH on purpose; the only value passed in is a number.
        listing = subprocess.run(  # noqa: S603
            ["ps", "-E", "-o", "command=", "-p", str(pid)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"\s(?:TEMPO|OQ)_PROJECT=(.*?)(?=\s[A-Za-z_][A-Za-z0-9_]*=|$)", listing)
    return found.group(1) if found else None


def _process_cwd(pid: int) -> str | None:
    """The folder a process runs in, or None when it cannot be found."""
    with contextlib.suppress(OSError):
        return os.readlink("/proc/%d/cwd" % pid)  # Linux
    try:
        # lsof is looked up on PATH on purpose; the only value passed in is a number.
        listing = subprocess.run(  # noqa: S603
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return next((line[1:] for line in listing.splitlines() if line.startswith("n/")), None)


# How a Tempo command shows in ps: bin/tempo runs `python3 /…/tempo/__main__.py wait …`
# (older releases ran `python3 -m tempo wait …`), the hooks' wait runs `… hook wait`, and
# start_server runs `python3 -m tempo serve …`.
TEMPO_COMMAND = r"(?:^|\s)(?:-m tempo|\S*/tempo/__main__\.py) %s(?:\s|$)"
WAIT_COMMAND = re.compile(TEMPO_COMMAND % "(?:hook )?wait")
HOOK_WAIT_COMMAND = re.compile(TEMPO_COMMAND % "hook wait")
SERVE_COMMAND = re.compile(TEMPO_COMMAND % "serve")


def _wait_processes() -> dict[int, str] | None:
    """The waits running, from the hooks or `tempo wait`, as their commands by pid, or
    None when ps cannot be run."""
    try:
        # ps is looked up on PATH on purpose; the arguments are fixed and there is no shell.
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=,command="],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    waits = {}
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit() and WAIT_COMMAND.search(command):
            waits[int(pid)] = command
    return waits


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True  # The process exists but belongs to someone else.
    except OSError:
        return False
    return True


def claude_session() -> str | None:
    """The Claude session this command runs in, from the id Claude Code gives every Bash
    command and hook it runs, or None outside a session (the user's own shell, the page)."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def claude_pid() -> int | None:
    """The process of the Claude session this command runs in, or None outside one."""
    pid = os.environ.get("CLAUDE_PID", "")
    return int(pid) if pid.isdigit() else None


# Whether each Claude process was found running, and when, so a wait that checks every
# two seconds runs ps for a process at most this often, in seconds.
CLAUDE_RUNNING_FOR = 30.0
_claude_seen: dict[int, tuple[float, bool]] = {}


def claude_running(pid: int) -> bool:
    """Whether a Claude session's process still runs: the pid is alive and still runs
    Claude, not another program the pid was given to after the session ended. When ps
    cannot tell, a live pid counts. A process found ended stays ended."""
    seen = _claude_seen.get(pid)
    if seen and (not seen[1] or time.time() - seen[0] < CLAUDE_RUNNING_FOR):
        return seen[1]
    found = _claude_runs(pid)
    _claude_seen[pid] = (time.time(), found)
    return found


def _claude_runs(pid: int) -> bool:
    """claude_running without the memory of earlier checks."""
    if not _alive(pid):
        return False
    try:
        # ps is looked up on PATH on purpose; the only value passed in is a number.
        command = subprocess.run(  # noqa: S603
            ["ps", "-o", "command=", "-p", str(pid)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    # The program, or the script node runs, named claude: a folder such as ~/.claude/
    # in a path names no Claude.
    words = command.split()[:2]
    return any(word.rsplit("/", 1)[-1].lower() == "claude" for word in words)


def run_hook(args: argparse.Namespace) -> int:
    # Another tool that runs Claude sessions on the user's behalf sets this, so Tempo's
    # hooks stay quiet in those sessions.
    if os.environ.get("TEMPO_IN_THREAD") == "1":
        log.write("hook", args.event, "-", "quiet: TEMPO_IN_THREAD")
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    cwd = project_folder(payload)
    session = payload.get("session_id")
    session = session if isinstance(session, str) and session else None
    if args.event == "wait":
        return hook_wait(cwd, session)
    if args.event == "stop":
        reason, project, outcome = stop_outcome(payload, cwd)
        log.write("hook", args.event, project, outcome)
        if reason:
            # Not {"decision": "block"}: Claude Code shows a block as "Stop hook error",
            # though nothing failed. Context keeps the turn going and shows as feedback.
            context = {"hookEventName": "Stop", "additionalContext": reason}
            print(json.dumps({"hookSpecificOutput": context}))
        return 0
    # A hook must never block or break the session over a Tempo problem: exit code 2
    # would discard the user's prompt. Errors go to stderr, which Claude Code does not
    # pass to the session when the hook exits 0.
    page = ""
    try:
        if args.event == "session-start" and not page_on():
            page = ", page off"
        elif args.event == "session-start":
            # Only requested: when two sessions start at once, both start a server, and the
            # one that finds the port taken stops at once.
            page = ", page start requested" if start_server(args.port) else ", page left running"
    except Exception as error:
        page = ", page not started"
        print("tempo: the page did not start: %s" % error, file=sys.stderr)
    if args.event == "session-start" and session:
        record_session(session, cwd)
    project = "-"
    note = restart_note(payload.get("session_id"))
    try:
        override = setting("PROJECT")
        project = override or project_name(cwd, record=True)
        if args.event == "session-start":
            note = "\n".join(part for part in (note, older_sessions_note(project)) if part)
        # The restart line goes out with the rest, in the same capped text.
        room = HOOK_TEXT_LIMIT - len(note) - 1 if note else HOOK_TEXT_LIMIT
        if args.event == "session-start":
            text = session_note(project, args.port, limit=room)
            outcome = "note sent" + page
        else:
            text, delivered = deliver_inbox(project, limit=room, session=session)
            outcome = "delivered %d" % delivered if delivered else "nothing new"
    except Exception as error:
        log.write("hook", args.event, project, "error: %s" % error)
        print("tempo: hook skipped: %s" % error, file=sys.stderr)
        # The restart line still goes out when the rest of the hook fails.
        text, outcome = "", ""
    if outcome:
        log.write("hook", args.event, project, outcome)
    text = "\n".join(part for part in (note, text) if part)
    if text:
        event = "SessionStart" if args.event == "session-start" else "UserPromptSubmit"
        print(
            json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})
        )
    return 0


def record_session(session: str, cwd: str) -> None:
    """Remember the folder a session started in (see session_folder). A failure is only
    reported, so the session's note still goes out."""
    try:
        with Store(connect()) as store:
            store.see_session(session, claude_pid(), cwd, alive=_alive)
    except Exception as error:
        print("tempo: session folder not recorded: %s" % error, file=sys.stderr)


def session_folder() -> str | None:
    """The folder the Claude session running this command started in, as its SessionStart
    hook recorded it, or None outside a session or with no record. Claude Code tells Bash
    commands the session's id and process, but not that folder, and their own folder
    follows each `cd`: without this, a question asked after a `cd` into another project
    would be filed there, and the asking session would never get its answer."""
    session, pid = claude_session(), claude_pid()
    if not session and pid is None:
        return None
    with Store(connect()) as store:
        path = store.session_path(session, pid)
    return path if path and os.path.isdir(path) else None


# How long a wait started by a hook runs at most, in seconds: a minute less than its
# timeout in hooks.json (a week), so it ends quietly before Claude Code stops it.
HOOK_WAIT_SECONDS = 7 * 24 * 3600 - 60


def hook_wait(cwd: str, session: str | None = None) -> int:
    """The wait Claude Code runs in the background (asyncRewake) when a session starts and
    when a reply ends, while the project has open questions. Exit code 2 wakes Claude, even
    an idle session, and shows it stderr; exit code 0 ends quietly. So it ends with 2 only
    when the user answered or followed up, and with 0 when another wait already covers the
    session, when the session is gone, or after HOOK_WAIT_SECONDS. It takes only the news
    meant for its session (see tempo/store/delivery.py)."""
    project = "-"
    try:
        named = setting("PROJECT")
        path = None if named else folder_path(cwd)
        found = _folder_project(path) if path else named
        if not found:
            # A folder with no name, such as "/", belongs to no project.
            log.write("hook", "wait", "-", "quiet: no project")
            return 0
        project = found
        with Store(connect()) as store:
            questions = store.list(project, "open")
        if not questions:
            log.write("hook", "wait", project, "quiet: no open questions")
            return 0
        if wait_running(project, session):
            log.write("hook", "wait", project, "quiet: a wait is running")
            return 0
        log.write("hook", "wait", project, "waiting")
        text = wait_for_news(
            project, path, HOOK_WAIT_SECONDS, 2.0, limit=HOOK_TEXT_LIMIT, session=session
        )
    except SystemExit:
        log.write("hook", "wait", project, "ended: stopped")
        raise
    except Exception as error:
        log.write("hook", "wait", project, "error: %s" % error)
        return 0
    if not text:
        log.write("hook", "wait", project, "ended: session gone" if text is None else "ended")
        return 0
    log.write("hook", "wait", project, "woke the session")
    print(text, file=sys.stderr)
    return 2


def session_note(project: str, port: int, limit: int | None = None) -> str:
    """What every session is told at its start, so questions go through Tempo even when
    the skill isn't picked and nothing about Tempo is in CLAUDE.md. With the page turned
    off, questions are pointed to in the terminal instead.

    The open questions are listed while the text stays within limit characters; a last
    line counts the ones left out and says how to see them."""
    with Store(connect()) as store:
        on = store.start_page()
        questions = store.list(project, "open")
        hint = store.install_hint() and not tempo_linked()
        # At most once a week, and only when there is something to name.
        stale = stale_among(questions)[:STALE_NAMED]
        if stale and not store.claim_stale_nudge(project):
            stale = []
    if on:
        where = "at http://127.0.0.1:%d/" % port
    else:
        where = (
            "in the terminal with `tempo show N` and `tempo answer N <letter>`. The page is"
            " turned off, so never give page links"
        )
    lines = [
        "Tempo is installed: the user reads and answers questions %s." % where,
        "- Every choice or decision for the user goes in Tempo with `tempo add` (see the tempo"
        " skill for the format), never only in chat. That includes yes-or-no confirmations,"
        " requests for permission and 'say whether…' items in pending steps.",
        "- Give every question a goal with `--goal`: the piece of work its answer moves"
        " forward, named the same way across questions (e.g. 'Release 0.4')."
        ' Mark one question in a goal `--start-here "unlocks …"` only when its answer'
        " really unlocks or sets the pattern for the others.",
        "- End an update with one short line naming only the questions added, answered or"
        " dismissed since your last update, as in %s Leave the line out when none changed."
        " Don't list the other open questions: the user's Tempo views already show them."
        % (
            "`Added [Q3](http://127.0.0.1:%d/#/shop/3); Q2 answered.`, each added question's"
            " number as a link. Never print a bare link." % port
            if on
            else "`Added Q3; Q2 answered.`"
        ),
    ]
    if hint:
        lines.insert(1, INSTALL_HINT)
    if stale:
        # In the head, so the cap on the list below never cuts it.
        lines.append(STALE_NUDGE % (project, STALE_AFTER.days))
        lines += stale_lines(stale)
        lines.append("- " + STALE_STEPS)
    if questions:
        lines.append("Open questions in %s:" % project)
        listed = []
        for q in questions:
            goal = " [%s%s]" % (q["goal"], ", start here" if q["start_here"] else "")
            listed.append(
                "- %s %s%s %s"
                % (q["label"], q["title"], goal if q["goal"] else "", _pointer(q, on))
            )
        lines = _fitting(lines, listed, limit, MORE_QUESTIONS)[0]
    return "\n".join(lines)


# At most this many stale questions are named when a session starts; /tempo:tidy and
# `tempo stale` list them all.
STALE_NAMED = 5
STALE_NUDGE = (
    "Some open questions in %s had no news for %d days or more. Look at them once in this"
    " session, without holding up the user's request (a subagent can do it):"
)
# What Claude does with each stale question, in the session note and in /tempo:tidy.
STALE_STEPS = (
    "Check each one against the repo (code, branches, pull requests) and its thread"
    ' (`tempo show N`). If it is settled or obsolete, `tempo withdraw N --note "why"`. If it'
    " is still open but out of date, `tempo reword N`. If it is still valid, `tempo checked"
    " N`. If unsure, leave it. Never dismiss a question (that is the user's call) and never"
    " touch another project's questions. Name the ones you withdrew in your update's last"
    " line, as in `Q4 withdrawn.`"
)


# What sessions say while tempo isn't in the user's own shell, until it is or they say no.
INSTALL_HINT = (
    "- Tempo isn't in the user's own terminal yet. Tell them once, in a line of its own: "
    '"To use Tempo in your terminal and tmux, type /tempo:install." If they say they don\'t'
    " want it, run `tempo config install-hint off`, so sessions stop offering it."
)


# What a hook hands Claude at once, in characters. Claude Code caps a hook's
# additionalContext (and its plain output) at 10,000 characters: beyond that, Claude gets
# only a file path and a preview of the first 2,000. The Stop hook's reason has no
# documented cap, so it is held to the same one. The rest is a margin.
HOOK_TEXT_LIMIT = 9000
MORE_QUESTIONS = "- … and %d more open questions: run `tempo list` to see them all."
MORE_NEWS = (
    "%d more answers or follow-ups from the user are waiting: they come with the next"
    " message, or run `tempo inbox` to read them now."
)
CUT_SHORT = " … (cut short: `tempo show` with its number shows it all)"


def _fitting(
    head: list[str], items: list[str], limit: int | None, more: str, keep_first: bool = False
) -> tuple[list[str], int]:
    """The head lines, then the items that fit after them within limit characters, then
    a line made from more that counts the items left out. Returns the lines and how many
    items they hold; with no limit, every item. With keep_first, the first item goes in
    even when it is too long alone, cut short to fit."""
    if limit is None:
        return [*head, *items], len(items)
    lines = list(head)
    used = len("\n".join(head))
    for index, item in enumerate(items):
        # The "N more" line must still fit after this item, unless it is the last one.
        left = len(items) - index - 1
        room = limit - used - 1 - (len(more % left) + 1 if left else 0)
        if len(item) > room:
            if index or not keep_first:
                return [*lines, more % (len(items) - index)], index
            item = item[: max(room - len(CUT_SHORT), 0)] + CUT_SHORT
        lines.append(item)
        used += len(item) + 1
    return lines, len(items)


# How many older sessions the warning names with their folder: finding a process's folder
# can take a moment, and the SessionStart hook has ten seconds in all.
OLDER_NAMED = 3
CACHED_VERSION = re.compile(r"/(\d+\.\d+\.\d+)/tempo/__main__\.py ")


def older_sessions_note(project: str) -> str:
    """A line naming the sessions in the project that still run the hook wait of a Tempo
    older than 0.17.2, which takes every answer in the project, whoever asked. Found from
    the wait markers next to the database (see _older_hook_wait). Any problem means no
    line."""
    try:
        waits = _wait_processes()
        if not waits:
            return ""
        folder = os.path.dirname(_db_path())
        older = []
        for name in sorted(os.listdir(folder)):
            if not (name.startswith("wait-") and name.endswith(".json")):
                continue
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                with open(os.path.join(folder, name), encoding="utf-8") as file:
                    marker = json.load(file)
                pid = int(marker["pid"])
                if marker.get("project") in (None, project) and _older_hook_wait(
                    marker, waits.get(pid)
                ):
                    older.append(pid)
        if not older:
            return ""
        named = []
        for pid in older[:OLDER_NAMED]:
            version = CACHED_VERSION.search(waits[pid])
            details = [
                _process_cwd(pid) or "",
                "Tempo %s" % version.group(1) if version else "",
                "wait process %d" % pid,
            ]
            named.append(", ".join(detail for detail in details if detail))
        if len(older) > OLDER_NAMED:
            named.append("%d more" % (len(older) - OLDER_NAMED))
    except Exception as error:
        print("tempo: older sessions not checked: %s" % error, file=sys.stderr)
        return ""
    one = len(older) == 1
    return (
        "%s in this project (%s) %s a Tempo older than 0.17.2, which takes answers meant for"
        " other sessions, this one included. Tell the user to restart %s: `/exit` in %s,"
        " then `claude --resume`."
        % (
            "A session started earlier" if one else "%d sessions started earlier" % len(older),
            "; ".join(named),
            "runs" if one else "run",
            "it" if one else "them",
            "that session" if one else "each",
        )
    )


def restart_note(session_id: object) -> str:
    """One line asking for a restart when the plugin installed since this session started
    is newer than the code its hooks run. Said once per session, and never by code that
    runs from a git checkout or worktree. Any problem means no line."""
    from tempo import server

    try:
        if not isinstance(session_id, str) or not session_id:
            return ""
        if os.path.exists(os.path.join(CODE_ROOT, ".git")):
            return ""
        ours, installed = server.version(), installed_version()
        if not ours or not installed or not _older(ours, installed):
            return ""
        # The sessions already told, one id per line, next to the database.
        marker = os.path.join(os.path.dirname(_db_path()), "restart-noted")
        told: list[str] = []
        with contextlib.suppress(FileNotFoundError), open(marker, encoding="utf-8") as file:
            told = file.read().split()
        if session_id in told:
            return ""
        # The last hundred sessions are plenty, so the file stays small.
        with open(marker, "w", encoding="utf-8") as file:
            file.write("\n".join([*told[-99:], session_id]) + "\n")
    except Exception as error:
        print("tempo: version check skipped: %s" % error, file=sys.stderr)
        return ""
    return (
        "Tempo in this session is %s but %s is installed: tell the user to restart this"
        " session (`claude --continue`) to use it." % (ours, installed)
    )


def installed_version() -> str | None:
    """The highest version of Tempo that Claude Code lists as installed, or None when the
    list is missing or not in a shape this code knows."""
    try:
        with open(os.path.expanduser(INSTALLED_PLUGINS), encoding="utf-8") as file:
            entries = json.load(file)["plugins"]["tempo@tempo"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return None
    best: str | None = None
    for entry in entries:
        version = entry.get("version") if isinstance(entry, dict) else None
        if isinstance(version, str) and _older(best, version):
            best = version
    return best


def stop_outcome(payload: dict[str, Any], cwd: str) -> tuple[str | None, str, str]:
    """Why the reply that just ended must not stop yet (or None), with the project and
    a short outcome for the log.

    In order: the user's new answers and follow-ups (handed over and marked delivered),
    a question asked only in chat, then follow-ups Claude was given a while ago and has
    not answered. Answers that come later wake the session through the hooks' wait (see
    hook_wait). Blocks at most once per reply (stop_hook_active), and any
    error lets the reply end, so the hook can never trap a session.
    """
    if payload.get("stop_hook_active"):
        return None, "-", "let through: already sent back once"
    project = "-"
    session = payload.get("session_id")
    session = session if isinstance(session, str) and session else None
    try:
        project = setting("PROJECT") or project_name(cwd)
        if not project:
            # A folder with no name, such as "/", belongs to no project.
            return None, "-", "let through: no project"
        inbox, delivered = deliver_inbox(project, limit=HOOK_TEXT_LIMIT, session=session)
        if inbox:
            return inbox, project, "delivered %d" % delivered
        page = page_on()
        unrecorded = unrecorded_options(payload, page, project, question_statuses(project))
        if unrecorded:
            return unrecorded, project, "blocked: unrecorded question"
        with Store(connect()) as store:
            cutoff = datetime.now(timezone.utc) - FOLLOW_UP_GRACE
            unanswered = store.unanswered_follow_ups(
                project,
                cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
                session,
                claude_running,
                claude_pid(),
            )
            if unanswered:
                reason = unanswered_note(store, unanswered, page)
                return reason, project, "blocked: unanswered follow-ups %d" % len(unanswered)
    except Exception as error:
        return None, project, "error: %s" % error
    return None, project, "let through"


def question_statuses(project: str) -> dict[int, str] | None:
    """The project's questions by number, with their status, or None when the database
    can't be read, so the Stop hook's check falls back to any number counting."""
    try:
        with Store(connect()) as store:
            return store.statuses(project)
    except Exception:
        return None


# How long Claude has to answer a follow-up it was given before the Stop hook raises it.
FOLLOW_UP_GRACE = timedelta(minutes=5)


def unanswered_note(store: Store, entries: Entries, page: bool = True) -> str:
    """Sends Claude back to answer follow-ups it was given but left without a reply."""
    lines = ["The user asked for more on these questions and has had no answer yet:"]
    for entry in entries:
        question = store.get(entry["project"], entry["number"])
        # Rewording reopens an answered question, so its reply goes in the thread.
        how = "context %d" if question["status"] == "answered" else "reword %d --context"
        lines.append(
            "- %s %s (%s) asked: %s Answer it with `tempo %s`."
            % (
                entry["project"],
                question["label"],
                question["title"],
                entry["body"],
                how % entry["number"],
            )
        )
    lines.append(
        "Answer each in the question itself, so %s shows it, then end the reply."
        % ("the box the user reads on the page" if page else "`tempo show`")
    )
    return "\n".join(lines)


# Lettered options: "(a) …" and "(b) …" in a sentence, or one per line or list item, as
# "(a) …", "- a) …" or "**A.** …". A "(b)" after "and" lists facts, not a choice.
OPTION = re.compile(
    r"(?:^|(?<!\band)\s)\(([a-e])\)\s"
    r"|^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?\(?([a-eA-E])[).](?:\*\*)?[ \t]",
    re.MULTILINE,
)
# A question's words up to its "?": a dot counts when it isn't ending a sentence, as in
# v0.5.4, README.md or "e.g. ".
QUESTION = r"(?:[^.!?\n]|\.(?=\S)|(?<=e\.g|i\.e)\.)*\?"
# A "?" Claude answers at once ("…? No, …", "…? Because …") is not asked of the user.
UNANSWERED = r"(?![ \t]*(?:yes|no|nope|not|because)\b)"
# One short choice in a request to pick: "A", "**B**", "1", "1a" or "b2", not a word.
CHOICE = r"\*{0,2}(?:[a-z]\d*|\d+[a-z]?)(?![\w'-])\*{0,2}"
# A yes-or-no question, a choice or a request for permission, starting a sentence or a
# list item, a request to say which, or a request to pick from two or more choices, as in
# "tell me A, B or C". "Tell me when it finishes" asks for no choice, so it doesn't count.
ASK = re.compile(
    r"(?:^|[.!?:]\s+|^\s*[-*]\s+)(?:(?:may|can|could|should|shall) (?:i|we)"
    r"|do you (?:want|prefer)|would you (?:like|prefer)|want me to|ok(?:ay)? to"
    r"|is it ok(?:ay)? (?:if|to)|which (?:one |option )?(?:do|would|should) (?:you|i|we))\b"
    + QUESTION
    + UNANSWERED
    + r"|\b(?:go ahead|proceed|ok(?:ay)?)\?"
    r"|\b(?:say|tell me|let me know|confirm) (?:whether|if|which)"
    r" (?:(?:i|we) (?:should|can|may)|you(?:'d)? (?:want|like|prefer)|one|option)\b"
    r"|\byes or no\b|\breply (?:yes|no|ok)\b|\(y(?:es)?/n(?:o)?\)"
    r"|\b(?:pick|choose|tell me|reply(?: with)?|answer(?: with)?)[:,]?"
    r" (?:(?:one of|either|between|from|options?) )*"
    + CHOICE
    + r"(?:, "
    + CHOICE
    + r")*,? or "
    + CHOICE,
    re.IGNORECASE | re.MULTILINE,
)
# What doesn't count as asking: code, quoted lines and quoted phrases.
QUOTED = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`|^\s*>.*$|\"[^\"\n]*\"|“[^”\n]*”", re.S | re.M)
# A list item or table row naming a question and its link, as in the closing list of open
# questions: "- Q3 Title http://127.0.0.1:2204/#/…", "1. **Q3** Title http://…" or
# "| Q3 | Title | http://… |".
LISTED = re.compile(r"^\s*(?:[-*]|\d+\.|\|)\s.*\bQ\d+\b.*127\.0\.0\.1:\d+/#/.*$", re.MULTILINE)
# A link to the page, with the question's project and number when it names one.
TEMPO_LINK = re.compile(r"127\.0\.0\.1:\d+/#/(?:([^/\s)\]>]+)/(\d+))?")
# With the page off there are no links: a question is named by its number, as in "Q3",
# and the closing list is any list item or table row naming one.
LISTED_NUMBER = re.compile(r"^\s*(?:[-*]|\d+\.|\|)\s.*\bQ\d+\b.*$", re.MULTILINE)
TEMPO_NUMBER = re.compile(r"\bQ(\d+)\b")
# A Bash command that runs `tempo add`, `reword` or `context`: first, or after `&&` or
# `;`, with settings or a path before it, as in `cd x && TEMPO_PROJECT=y bin/tempo add`.
TEMPO_RUN = re.compile(
    r"(?:^|&&|\|\||;|\n)\s*(?:\w+=\S*\s+)*(?:\S*/)?(?:tempo|oq) (?:add|reword|context)\b"
)
PARAGRAPH = re.compile(r"\n[ \t]*\n")
LINKED_NUMBER = "its number linked to it, as in [Q5](http://127.0.0.1:%d/#/…)"


def unrecorded_options(
    payload: dict[str, Any],
    page: bool = True,
    project: str | None = None,
    statuses: dict[int, str] | None = None,
) -> str | None:
    """Why the reply that just ended must not stop yet, or None.

    A reply that asks the user something (lettered options, a yes-or-no question, a request
    for permission or a request to pick, as in "tell me A or B") is a question asked only in
    chat, unless the reply ran `tempo add`, `tempo reword` or `tempo context` with the Bash
    tool and it worked, or links a Tempo question next to what it asks: in the same
    paragraph, or for options in the one before (a closing list of open questions doesn't
    count). Code and quoted text never count as asking. Runs once per reply: when Claude was
    already sent back (stop_hook_active), it lets the reply end. Any problem reading the
    transcript lets it end too, so the check can never trap a session. With the page off,
    naming the question's number (Q5) counts as its link.

    A link or number counts only when statuses (the project's questions by number) has
    that question open: a number Claude guessed before running `tempo add`, or a closed
    question's, doesn't link a new ask. Links to another project's questions, and links
    that name no question, aren't checked. Without statuses (the database couldn't be
    read), any link or number counts.
    """
    if payload.get("stop_hook_active"):
        return None
    try:
        text, commands = _last_reply(payload["transcript_path"])
    except (KeyError, OSError, ValueError, TypeError, AttributeError):
        return None
    if any(TEMPO_RUN.search(command) for command in commands):
        return None
    paragraphs = PARAGRAPH.split(QUOTED.sub(" ", text))
    listed = LISTED if page else LISTED_NUMBER
    named = [_named(listed.sub("", p), page, project) for p in paragraphs]
    linked = [_links(numbers, statuses) for numbers in named]
    asking = {i for i, p in enumerate(paragraphs) if ASK.search(p) and not linked[i]}
    found = [_letters(p) for p in paragraphs]
    if {"a", "b"} <= set().union(*found):
        first = next(i for i, letters in enumerate(found) if letters)
        near = range(max(0, first - 1), first + 1)
        if not any(linked[i] for i in near):
            asking.update(near)
    if asking:
        unknown: set[int] = set()
        if statuses is not None:
            # From the whole paragraph: a closing list item doesn't link, but its number
            # may still be a guess.
            unknown = {
                n
                for i in asking
                for n in _named(paragraphs[i], page, project)
                if n is not None and n not in statuses
            }
        return _unknown_note(sorted(unknown)) + (
            "This reply asks the user to decide something (lettered options, a yes-or-no"
            " question, a request for permission or a request to pick), but it is not in"
            " Tempo. Add it with"
            " `tempo add` (see the tempo skill; a yes-or-no question gets the options Yes"
            " and No), then give the question in full with %s. If it is already in"
            " Tempo, give %s in the body of the reply."
            % (
                (LINKED_NUMBER % _port(), "its number as a link")
                if page
                else ("its number", "its number (such as Q5)")
            )
        )
    return None


def _named(paragraph: str, page: bool, project: str | None) -> list[int | None]:
    """The question numbers a paragraph links to, or with the page off names (Q5). A link
    that isn't checked gives None: one to another project's question, or one that names
    no question, as in the example "#/…"."""
    from urllib.parse import unquote

    if not page:
        return [int(number) for number in TEMPO_NUMBER.findall(paragraph)]
    return [
        int(number) if number and unquote(name) == project else None
        for name, number in TEMPO_LINK.findall(paragraph)
    ]


def _links(numbers: list[int | None], statuses: dict[int, str] | None) -> bool:
    """Whether the numbers a paragraph names link it to a question in Tempo: any number
    when there is nothing to check them against, else only an open question's."""
    if statuses is None:
        return bool(numbers)
    return any(number is None or statuses.get(number) == "open" for number in numbers)


def _unknown_note(numbers: list[int]) -> str:
    """The first line of the Stop hook's reason when the reply named numbers that aren't
    questions in Tempo, such as a guess at the next one."""
    if not numbers:
        return ""
    labels = ["Q%d" % number for number in numbers]
    one = len(labels) == 1
    names = labels[0] if one else ", ".join(labels[:-1]) + " and " + labels[-1]
    it = "it" if one else "them"
    return (
        "%s %s in Tempo: add %s with `tempo add` before naming %s, and never guess the"
        " next number. " % (names, "isn't" if one else "aren't", it, it)
    )


def _letters(paragraph: str) -> set[str]:
    return {(inline or listed).lower() for inline, listed in OPTION.findall(paragraph)}


def _last_reply(path: str) -> tuple[str, list[str]]:
    """What Claude wrote since the user's last message, and the Bash commands it ran
    that did not fail."""
    texts: list[str] = []
    commands: dict[str, str] = {}
    failed: set[str] = set()
    with open(path, encoding="utf-8") as transcript:
        for line in transcript:
            entry = json.loads(line)
            content = (entry.get("message") or {}).get("content")
            if entry.get("type") == "user" and not _tool_results(content):
                texts, commands, failed = [], {}, set()
            elif entry.get("type") == "user" and isinstance(content, list):
                failed |= {block.get("tool_use_id") for block in content if block.get("is_error")}
            elif entry.get("type") == "assistant" and isinstance(content, list):
                for block in content:
                    if block.get("type") == "text":
                        texts.append(block.get("text", ""))
                    elif block.get("type") == "tool_use" and block.get("name") == "Bash":
                        command = (block.get("input") or {}).get("command")
                        commands[block.get("id") or str(len(commands))] = str(command)
    return "\n".join(texts), [c for key, c in commands.items() if key not in failed]


def _tool_results(content: Any) -> bool:
    return isinstance(content, list) and all(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    )


def run_serve(args: argparse.Namespace) -> int | None:
    if args.background:
        started = start_server(args.port)
        print(
            "Serving on http://127.0.0.1:%d/%s"
            % (args.port, "" if started else " (already running)")
        )
        return 0
    from tempo.server import serve

    serve(args.port)
    return None


# Shared


def take_inbox(project: str | None, limit: int | None = None, session: str | None = None) -> str:
    """Return the user's undelivered answers and follow-ups as text, marking them seen.
    With a session, only those meant for that Claude session (see tempo/store/delivery.py)."""
    return deliver_inbox(project, limit, session)[0]


def deliver_inbox(
    project: str | None, limit: int | None = None, session: str | None = None
) -> tuple[str, int]:
    """take_inbox, with how many answers and follow-ups it handed over. With a limit, it
    hands over only the entries whose text fits in that many characters (always at least
    one) and leaves the rest undelivered, for the next hook or `tempo inbox`."""
    # The text is built before the entries are marked delivered, so an error while
    # building it leaves them for the next hook instead of losing them.
    store = Store(connect())
    with store, store.delivering(project, session, claude_running, claude_pid()) as entries:
        text, kept = _describe_inbox(store, entries, limit)
        # Only the entries still in the list are marked delivered.
        del entries[kept:]
        return text, kept


def _describe_inbox(store: Store, entries: Entries, limit: int | None = None) -> tuple[str, int]:
    """The text that hands the entries to Claude, and how many of them it holds: all of
    them, or with a limit, those that fit in that many characters. The first one always
    goes in, cut short if it is too long alone, so a long note never blocks the rest."""
    if not entries:
        return "", 0
    # One wording wherever the answer was given: the page, the terminal screen or a command.
    if store.start_page():
        lines = ["New from the user in Tempo (http://127.0.0.1:%d/):" % _port()]
    else:
        lines = ["New from the user in Tempo:"]
    for entry in entries:
        question = store.get(entry["project"], entry["number"])
        version = question["versions"][entry["version"] - 1]
        heading = "%s %s (%s)" % (entry["project"], question["label"], version["title"])
        if entry["kind"] == "answer":
            earlier = [
                e for e in question["entries"] if e["kind"] == "answer" and e["id"] < entry["id"]
            ]
            verb = "changed the answer to" if earlier else "answered"
            line = "- %s %s %s" % (heading, verb, _describe_answer(question, entry))
            if earlier:
                line += "\n  Before: %s" % _describe_answer(question, earlier[-1])
            if "?" in (entry["body"] or ""):
                # Rewording reopens an answered question, so its reply goes in the thread.
                how = (
                    "`tempo context %d`" % entry["number"]
                    if question["status"] == "answered"
                    else "`tempo reword %d --context`" % entry["number"]
                )
                line += "\n  The note asks something: answer it in the question with %s." % how
        elif entry["kind"] == "dismiss":
            line = "- %s dismissed: it no longer matters, so don't wait on it or ask it again." % (
                heading
            )
            if entry["body"]:
                line += "\n  Note: %s" % entry["body"]
        else:
            line = "- %s asks for more: %s" % (heading, entry["body"])
        lines.append(line)
    follow_up = (
        "Answer each follow-up in the question itself with `tempo reword --context`, so"
        " the box the user reads shows it; use a subagent when it needs research."
    )
    # The follow-up line goes last, so the entries' share of the limit leaves room for it.
    room = None if limit is None else limit - len(follow_up) - 1
    lines, kept = _fitting(lines[:1], lines[1:], room, MORE_NEWS, keep_first=True)
    if any(entry["kind"] == "followup" for entry in entries[:kept]):
        lines.append(follow_up)
    return "\n".join(lines), kept


def describe_stale(project: str, questions: Questions) -> str:
    """The stale questions, one line each, under a line that says what stale means."""
    if not questions:
        return "No stale questions in %s." % project
    lines = [
        "Open questions in %s with no news for %d days or more, the oldest first:"
        % (project, STALE_AFTER.days)
    ]
    lines += stale_lines(questions)
    return "\n".join(lines)


def stale_lines(questions: Questions) -> list[str]:
    """One line per stale question: its number, title and how long it has been quiet."""
    return [
        "- %s %s (no news for %d days)" % (q["label"], q["title"], q["quiet_days"])
        for q in questions
    ]


def answered_label(question: Question) -> str:
    """The label of a question just answered, naming the version answered once Claude has
    reworded it: `tempo answer` answers the current wording, which the user may not have
    seen, so the confirmation says which one it was."""
    version = question["answer"]["version"]
    return "%s (version %d)" % (question["label"], version) if version > 1 else question["label"]


def _describe_answer(question: Question, entry: Entry) -> str:
    parts: list[str] = []
    if entry["choice"]:
        version = question["versions"][entry["version"] - 1]
        # An option missing from its version (saved by an older bug) shows just its letter.
        option = next((o for o in version["options"] if o["letter"] == entry["choice"]), None)
        parts.append(
            "(%s) %s" % (entry["choice"], option["text"]) if option else "(%s)" % entry["choice"]
        )
    if entry["body"]:
        parts.append("Note: %s" % entry["body"] if parts else entry["body"])
    return " / ".join(parts)


def describe_goal(question: Question) -> str:
    text = "goal: %s" % question["goal"] if question["goal"] else "no goal"
    if question["start_here"]:
        text += "; start here: %s" % question["start_here"]
    return text


def open_for(created_at: str) -> str:
    """How long a question has been open, in the largest whole unit: "open 3 days"."""
    created = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    minutes = max(1, int((datetime.now(timezone.utc) - created).total_seconds() // 60))
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            amount = minutes // size
            return "open %d %s%s" % (amount, unit, "" if amount == 1 else "s")
    return "open 1 minute"


def closed_label(author: str | None) -> str | None:
    """What a question closed without an answer is called: dismissed by the user, or
    withdrawn by Claude. None while it isn't closed that way."""
    return {"user": "dismissed", "claude": "withdrawn"}.get(author or "")


def format_question(question: Question) -> str:
    dismissed = question["dismissed"]
    status = closed_label(dismissed["author"] if dismissed else None) or question["status"]
    facts = [status, "version %d" % question["version"], describe_goal(question)]
    if question["status"] == "open":
        facts += ["quick"] if question["quick"] else []
        facts.append(open_for(question["created_at"]))
    lines = [
        "%s %s (%s)" % (question["project"], question["label"], ", ".join(facts)),
        question["title"],
        "",
        question["context"],
        "",
    ]
    for option in question["options"]:
        lines.append(
            "(%s) %s%s"
            % (
                option["letter"],
                option["text"],
                "  [recommended]" if option["letter"] == question["recommended"] else "",
            )
        )
    # The thread in time order: the entries, and any dismissal (with its reopening).
    thread: list[tuple[str, str]] = []
    for entry in question["entries"]:
        text = entry["body"]
        if entry["choice"]:
            text = "(%s) %s" % (entry["choice"], text)
        thread.append(
            (
                entry["created_at"],
                "- %s %s %s (v%d): %s"
                % (entry["created_at"], entry["author"], entry["kind"], entry["version"], text),
            )
        )
    for dismissal in question["dismissals"]:
        thread.append(
            (
                dismissal["created_at"],
                "- %s %s %s (v%d): %s"
                % (
                    dismissal["created_at"],
                    dismissal["author"],
                    closed_label(dismissal["author"]),
                    dismissal["version"],
                    dismissal["body"],
                ),
            )
        )
        if dismissal["reopened_at"]:
            thread.append((dismissal["reopened_at"], "- %s reopened" % dismissal["reopened_at"]))
    if thread:
        lines += ["", "Thread:"]
        lines += [line for _, line in sorted(thread, key=lambda item: item[0])]
    return "\n".join(lines)


def start_server(port: int) -> bool:
    """Start the page in the background, replacing a Tempo server that is old or broken.

    A Tempo server of this version or a newer one is left running, whatever folder it runs
    from, and so is one on another database and anything on the port that cannot be shown
    to be Tempo.
    """
    if _listening(port) and not _stop_stale(port):
        return False
    _spawn_server(port)
    # An older session starting at the same moment may have found the port free too and
    # started its older server, which then holds the port. It is replaced, once.
    if _older_on_port(port) and _stop_stale(port):
        _spawn_server(port)
    return True


def _spawn_server(port: int) -> None:
    from tempo.server import ROOT

    # The child gets its own copy of the log file handle, so ours can close. The
    # argument list is fixed and there is no shell, so nothing outside reaches it.
    with os.fdopen(log.open_log(), "a") as server_log:
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "tempo", "serve", "--port", str(port)],
            cwd=ROOT,
            stdout=server_log,
            stderr=server_log,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )


def _older_on_port(port: int) -> bool:
    """Whether, once a server answers on the port (within about two seconds), it is an
    older Tempo on this database."""
    from tempo import server

    # Each try may wait a second for an answer, so the time is bounded too: the
    # SessionStart hook runs this, and Claude Code stops a hook after 10 seconds.
    deadline = time.monotonic() + 2
    for _ in range(20):
        if time.monotonic() > deadline:
            break
        try:
            health = json.loads(_fetch(port, "/health") or b"null")
        except ValueError:
            return False
        if isinstance(health, dict):
            return (
                health.get("app") == "tempo"
                and (health.get("db") or default_db()) == db_path()
                and _older(health.get("version"), server.version())
            )
        time.sleep(0.1)
    return False


def _listening(port: int) -> bool:
    import socket

    with socket.socket() as probe:
        probe.settimeout(0.3)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _stop_stale(port: int) -> bool:
    """Stop the Tempo server on the port if it is old or broken; True once the port is free."""
    from tempo import server

    try:
        health = json.loads(_fetch(port, "/health") or b"null")
    except ValueError:
        health = None
    if isinstance(health, dict) and health.get("app") == "tempo":
        # A Tempo on another database is someone else's page: never replaced, whatever
        # its version. One from before /health named its database (0.5 and older) is
        # taken to be on the real one, so only code on the real one replaces it.
        if (health.get("db") or default_db()) != db_path():
            return False
        if not _older(health.get("version"), server.version()):
            return False
        pid = health.get("pid")
    elif _fetch(port, "/") is not None:
        # The page works: an older Tempo without /health, or another program entirely.
        return False
    else:
        pid = _tempo_pid(port)
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        return False
    # A new server cannot bind the port until the old one has let go of it.
    for _ in range(20):
        if not _listening(port):
            return True
        time.sleep(0.1)
    return False


def _older(theirs: object, ours: str | None) -> bool:
    """Whether a running server's version is older than this code's. A missing or odd
    version counts as older; if this code's own version is unknown, nothing is."""

    def parts(version: object) -> tuple[int, ...] | None:
        try:
            return tuple(int(part) for part in str(version).split("."))
        except ValueError:
            return None

    mine = parts(ours) if ours else None
    if mine is None:
        return False
    running = parts(theirs) if theirs else None
    return running is None or running < mine


def _fetch(port: int, path: str) -> bytes | None:
    """The body of a GET on the local port, or None unless it answers 200 within a second."""
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.read() if response.status == 200 else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _tempo_pid(port: int) -> int | None:
    """The process listening on the port, but only if its command is `tempo serve`."""
    try:
        # lsof and ps are looked up on PATH on purpose. There is no shell, and the only
        # values passed in are the port number and a pid made of digits only.
        pids = subprocess.run(  # noqa: S603
            ["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-t"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout.split()
        if len(pids) != 1 or not pids[0].isdigit():
            return None
        command = subprocess.run(  # noqa: S603
            ["ps", "-o", "command=", "-p", pids[0]],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return int(pids[0]) if SERVE_COMMAND.search(command) else None


def project_folder(payload: dict[str, Any] | None = None) -> str:
    """The folder whose project a session is in: the one Claude Code started it in
    (CLAUDE_PROJECT_DIR, which Claude Code sets for hooks), else the hook input's cwd,
    else the one the session's start recorded (session_folder), else this process's. The
    cwd follows each `cd` Claude runs, so a session that `cd`s into another project would
    otherwise take that project's answers."""
    cwd = (payload or {}).get("cwd")
    return (
        os.environ.get("CLAUDE_PROJECT_DIR")
        or (cwd if isinstance(cwd, str) else "")
        or session_folder()
        or os.getcwd()
    )


def project_name(cwd: str, record: bool = False) -> str:
    """The project a folder is filed under, named after the folder until renamed.

    With record, the folder is remembered, so its project shows in Settings. A folder
    that was renamed or moved is a new one, so it starts its own project.
    """
    path = folder_path(cwd)
    folder = folder_name(path)
    with Store(connect()) as store:
        if record:
            store.see_folder(folder, path)
        return store.project_for(folder, path)


def folder_path(cwd: str) -> str:
    """The full path of the git repo's top folder (the main checkout, not a worktree), or
    of cwd outside git. Symlinks are resolved, so one folder always has one path.

    Letter case is kept as given. On macOS a folder can be entered as Tempo or tempo, but
    Claude Code sends hooks the cwd as the system reports it (getcwd, and `pwd -P` after
    each Bash command), which is always the folder's own case, so it never splits a
    project in two."""
    return repo_path(cwd) or os.path.realpath(cwd)


def repo_path(cwd: str) -> str | None:
    """The full path of the git repo's top folder, or None outside git: the main checkout
    for a worktree, the bare repo itself (such as shop.git) for a worktree of a bare repo,
    and its own folder for a submodule."""
    try:
        common, top = _git(cwd, "rev-parse", "--git-common-dir", "--show-toplevel").splitlines()
        # Git answers relative to cwd (".git") or with a full path; join handles both.
        common = os.path.normpath(os.path.join(os.path.abspath(cwd), common))
        if os.path.basename(common) != ".git":
            # A bare repo, or a submodule's (or another separate) git folder.
            if _git(common, "rev-parse", "--is-bare-repository").strip() != "true":
                return os.path.realpath(top)
            # A hidden bare folder, as in repo/.bare, stands for the folder it is in.
            if not os.path.basename(common).startswith("."):
                return os.path.realpath(common)
        return os.path.realpath(os.path.dirname(common))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _git(cwd: str, *args: str) -> str:
    """What git prints. It is stopped after GIT_TIMEOUT seconds (raising
    subprocess.TimeoutExpired), so a slow repo never holds a hook until Claude Code kills
    it, which would leave the folder unrecorded."""
    # git is looked up on PATH on purpose. There is no shell, and every caller passes
    # fixed arguments.
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=GIT_TIMEOUT,
    ).stdout


# Claude Code stops a hook after 10 seconds, so a slow git gives up well before that.
GIT_TIMEOUT = 3


def folder_name(path: str) -> str:
    """A folder's name, without the .git a bare repo's folder ends with."""
    name = os.path.basename(path)
    return name[: -len(".git")] if name.endswith(".git") and name != ".git" else name


def _project(value: str | None, record: bool = False) -> str:
    """The project a command works on: the one named, else TEMPO_PROJECT, else that of the
    folder the Claude session started in (session_folder), else that of this folder."""
    return value or setting("PROJECT") or project_name(session_folder() or os.getcwd(), record)


def _number(value: str) -> int:
    return int(value.upper().lstrip("Q"))


def _code(value: str) -> int:
    """The question number in a short code such as "12b", the way the user names an answer."""
    return _number(value.rstrip(string.ascii_letters) or value)


def _answer_code(value: str) -> tuple[int, str]:
    """The question number and the option letter, if any, in what `tempo answer` was given:
    12, Q12, 12b or Q12B. The letter comes back in lower case, or empty."""
    match = re.fullmatch(r"q?(\d+)([a-z]?)", value.strip(), re.IGNORECASE)
    if not match:
        raise argparse.ArgumentTypeError(
            "%r: use a number such as 12, or a code such as 12b" % value
        )
    return int(match.group(1)), match.group(2).lower()


def _port() -> int:
    """TEMPO_PORT if set; else, for code on a branch database, a port of its own, so its
    page never takes the place of the real one; else 2204."""
    chosen = setting("PORT")
    if chosen:
        return int(chosen)
    branch = None if setting("DB") else branch_db()
    if branch:
        return BRANCH_PORTS[zlib.crc32(branch.encode()) % len(BRANCH_PORTS)]
    return DEFAULT_PORT


def _db_path() -> str:
    path = db_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    return path


_opened: list[Store] = []


def _store() -> Store:
    """Open the store; main() closes every store opened while running a command."""
    store = Store(connect())
    _opened.append(store)
    return store


def page_on() -> bool:
    """Whether sessions start the page (the user's `tempo config page` setting). Any
    problem reading it counts as off, the setting's default."""
    try:
        with Store(connect()) as store:
            return store.start_page()
    except Exception as error:
        print("tempo: page setting not read: %s" % error, file=sys.stderr)
        return False


def _pointer(question: Question, page: bool | None = None) -> str:
    """Where the user finds a question: its link on the page, or with the page off, the
    commands that show and answer it in the terminal."""
    if page is None:
        page = page_on()
    if page:
        return _url(question)
    return "`tempo show %d`, answer with `tempo answer %d <letter>`" % (
        question["number"],
        question["number"],
    )


def _url(question: Question) -> str:
    from urllib.parse import quote

    return "http://127.0.0.1:%d/#/%s/%d" % (_port(), quote(question["project"]), question["number"])
