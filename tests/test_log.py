import multiprocessing
import os
import re
from unittest import mock

from tempo import log
from tests.helpers import DatabaseTest

# A UTC time, then the fields.
LINE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ (.*)$")


def write_at_once(start, number):
    """Wait until every writer is ready, then log one line, as a hook or the page would."""
    start.wait()
    log.write("hook", "stop", "acme-shop", "writer %d" % number)


class LogTest(DatabaseTest):
    """The one-line log of change requests and hook runs, in server.log."""

    def lines(self):
        """The log's lines, without their times."""
        with open(os.path.join(self.tmp.name, "server.log"), encoding="utf-8") as file:
            return [LINE.match(line).group(1) for line in file.read().splitlines()]

    def test_writes_one_line_next_to_the_database(self):
        log.write("POST", "/api/questions/demo/1/answer", 200)
        log.write("hook", "stop", "demo", "error: two\nlines")
        self.assertEqual(
            self.lines(),
            ["POST /api/questions/demo/1/answer 200", "hook stop demo error: two lines"],
        )

    def test_a_new_log_is_private(self):
        log.write("hook", "stop", "demo", "let through")
        mode = os.stat(os.path.join(self.tmp.name, "server.log")).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_a_full_log_moves_to_server_log_1(self):
        path = os.path.join(self.tmp.name, "server.log")
        with open(path, "w") as file:
            file.write("old\n" * (log.MAX_BYTES // 4 + 1))
        log.write("hook", "stop", "demo", "let through")
        self.assertEqual(self.lines(), ["hook stop demo let through"])
        self.assertGreater(os.path.getsize(path + ".1"), log.MAX_BYTES)

    def test_a_full_log_stays_when_it_cant_be_locked(self):
        path = os.path.join(self.tmp.name, "server.log")
        with open(path, "w") as file:
            file.write("old\n" * (log.MAX_BYTES // 4 + 1))
        with mock.patch.object(log.fcntl, "flock", side_effect=OSError("no locks")):
            log.write("hook", "stop", "demo", "let through")
        with open(path, encoding="utf-8") as file:
            self.assertTrue(file.read().endswith(" hook stop demo let through\n"))
        self.assertFalse(os.path.exists(path + ".1"))
        self.assertEqual(os.stat(path + ".lock").st_mode & 0o777, 0o600)

    def test_a_log_problem_is_ignored(self):
        with mock.patch.object(log.os, "open", side_effect=OSError("disk full")):
            log.write("hook", "stop", "demo", "let through")
        with mock.patch.object(log, "log_path", side_effect=RuntimeError):
            log.write("hook", "stop", "demo", "let through")

    def test_writers_at_once_keep_the_full_log(self):
        # The page server and the hooks of several sessions can log at the same moment
        # while the log is just past full. Only one of them may move it to server.log.1,
        # or the next one moves the fresh, nearly empty log over the full one.
        context = multiprocessing.get_context("fork")
        old = b"old\n" * (log.MAX_BYTES // 4 + 1)
        writers = 3
        for trial in range(30):
            folder = os.path.join(self.tmp.name, str(trial))
            os.mkdir(folder)
            os.environ["TEMPO_DB"] = os.path.join(folder, "questions.db")
            path = os.path.join(folder, "server.log")
            with open(path, "wb") as file:
                file.write(old)
            start = context.Barrier(writers)
            processes = [
                context.Process(target=write_at_once, args=(start, number))
                for number in range(writers)
            ]
            for process in processes:
                process.start()
            for process in processes:
                process.join()
            with open(path + ".1", "rb") as file:
                self.assertEqual(file.read(), old, "trial %d lost the full log" % trial)
            with open(path, "rb") as file:
                self.assertEqual(file.read().count(b" writer "), writers)
