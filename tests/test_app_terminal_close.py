"""Closing a desktop-app terminal whose shell is still running (POSIX PTY sessions).

A session's reader thread takes the terminal's output from the PTY master. macOS does not
return from close() on a PTY master while another thread is inside read() on it, and such a
read only ends when every process holding the terminal has let go of it. Closing a session
therefore ends the shell and stops the reader before it closes the master.

Each test bounds close_session() and, when it is still waiting, kills the processes itself,
so a regression fails here instead of hanging the run.
"""
import base64
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
from unittest import TestCase, skipIf
from unittest.mock import patch

import helpers  # noqa: F401  (source paths)

path = str(helpers.ROOT / "packages" / "app")
if path not in sys.path:
    sys.path.insert(0, path)

from harness_app import terminal  # noqa: E402

# Each stand-in for a shell prints its process id (and that of a process it starts) and waits.
WAITS = "import os, time\nprint('pid', os.getpid(), flush=True)\ntime.sleep(600)\n"

# As an interactive shell does, this one ignores SIGTERM; it records the hangup a closing
# terminal sends.
RECORDS_HANGUP = (
    "import os, signal, sys, time\n"
    "def hangup(*_):\n"
    "    with open(sys.argv[1], 'w') as note:\n"
    "        note.write('hangup')\n"
    "    os._exit(0)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "signal.signal(signal.SIGHUP, hangup)\n"
    "print('pid', os.getpid(), flush=True)\n"
    "time.sleep(600)\n")

IGNORES_HANGUP = (
    "import os, signal, time\n"
    "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "print('pid', os.getpid(), flush=True)\n"
    "time.sleep(600)\n")

# The process this one starts leaves the shell's session, so no signal to the shell reaches
# it. It reads the terminal, and records the end of that read: the terminal was hung up.
LEAVES_ONE_BEHIND = (
    "import os, subprocess, sys, time\n"
    "kept = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], start_new_session=True)\n"
    "print('pid', os.getpid(), kept.pid, flush=True)\n"
    "time.sleep(600)\n")
STAYS_ON_THE_TERMINAL = (
    "import os, sys\n"
    "try:\n"
    "    os.read(0, 1)\n"
    "except OSError:\n"
    "    pass\n"
    "with open(sys.argv[1], 'w') as note:\n"
    "    note.write('hung up')\n")

EXITS_WHEN_TOLD = "import os, sys\nprint('pid', os.getpid(), flush=True)\nsys.stdin.readline()\nsys.exit(3)\n"

CLOSE_LIMIT = 15.0  # seconds; closing takes about two at most, when the shell must be killed


def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _until(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@skipIf(os.name == "nt", "POSIX PTY sessions; on Windows a session uses winpty, ConPTY or a pipe")
class TerminalCloseTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.note = self.folder / "note"

    def open(self, script, *arguments):
        """A session running the script, and the process ids the script printed."""
        session = terminal.open_session(self.folder, cmd=[sys.executable, "-c", script, *arguments])
        self.addCleanup(terminal.close_session, session.id)
        proc = session._proc
        if proc is not None:
            self.addCleanup(lambda: _kill(proc.pid) if proc.poll() is None else None)
        seen, cursor, found = "", 0, None
        deadline = time.monotonic() + 30
        while found is None and time.monotonic() < deadline:
            chunks, _, _ = session.read_after(cursor)
            for chunk in chunks:
                cursor = chunk["seq"]
                seen += base64.b64decode(chunk["data"]).decode("utf-8", "replace")
            found = re.search(r"pid((?: \d+)+)\r?\n", seen)
            time.sleep(0.05)
        self.assertIsNotNone(found, f"the session printed no process id: {seen!r}")
        pids = [int(pid) for pid in found.group(1).split()]
        for pid in pids:
            if proc is None or pid != proc.pid:
                self.addCleanup(_kill, pid)
        time.sleep(0.3)  # the reader thread is waiting for more output again
        return session, pids

    def close(self, session, pids):
        closer = threading.Thread(target=terminal.close_session, args=(session.id,), daemon=True)
        closer.start()
        closer.join(CLOSE_LIMIT)
        if closer.is_alive():
            for pid in pids:  # the read ends with them, and close_session() returns
                _kill(pid)
            closer.join(CLOSE_LIMIT)
            self.fail(f"close_session() was still waiting after {CLOSE_LIMIT:.0f} s")
        self.assertFalse(session.alive)
        self.assertIsNone(session._master_fd)

    def test_close_returns_while_the_reader_waits_for_output(self):
        session, (shell,) = self.open(WAITS)
        self.close(session, [shell])
        self.assertTrue(_until(lambda: _gone(shell)), "the shell outlived its terminal")

    def test_close_hangs_the_shell_up(self):
        session, (shell,) = self.open(RECORDS_HANGUP, str(self.note))
        self.close(session, [shell])
        self.assertTrue(_until(lambda: _gone(shell)), "the shell outlived its terminal")
        self.assertEqual(self.note.read_text() if self.note.exists() else "", "hangup")

    def test_close_kills_a_shell_that_ignores_the_hangup(self):
        session, (shell,) = self.open(IGNORES_HANGUP)
        self.close(session, [shell])
        self.assertTrue(_until(lambda: _gone(shell)), "the shell outlived its terminal")

    def test_close_hangs_up_a_process_the_shell_left_on_the_terminal(self):
        session, (shell, kept) = self.open(LEAVES_ONE_BEHIND, STAYS_ON_THE_TERMINAL, str(self.note))
        self.close(session, [shell, kept])
        self.assertTrue(_until(lambda: self.note.exists() and self.note.read_text() == "hung up"),
                        "the process left behind still has the terminal")

    def test_falls_back_when_select_cannot_represent_the_descriptor(self):
        with patch.object(terminal.select, "select", side_effect=ValueError("fd out of range")):
            session, (shell,) = self.open(EXITS_WHEN_TOLD)
            session.write("\n")
            self.assertTrue(_until(lambda: session.exit_code is not None))
            self.close(session, [shell])

    def test_immediate_close_defers_descriptor_cleanup_if_reader_is_late(self):
        reader_started, release_reader = threading.Event(), threading.Event()
        read_posix = terminal.TerminalSession._read_posix

        def delayed_read(session, *args):
            reader_started.set()
            if release_reader.wait(10):
                read_posix(session, *args)

        with patch.object(terminal.TerminalSession, "_read_posix", delayed_read):
            session = terminal.open_session(self.folder, cmd=[sys.executable, "-c", WAITS])
        self.addCleanup(terminal.close_session, session.id)
        self.addCleanup(release_reader.set)
        self.assertTrue(reader_started.wait(5))
        master, (wake_read, wake_write) = session._master_fd, session._wake_fds
        terminal.close_session(session.id)
        self.assertTrue(session._reader.is_alive())
        for fd in (master, wake_read, wake_write):
            os.fstat(fd)
        release_reader.set()
        session._reader.join(5)
        self.assertFalse(session._reader.is_alive())
        self.assertIsNone(session._master_fd)
        for fd in (master, wake_read, wake_write):
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_pipe_creation_failure_closes_both_pty_descriptors(self):
        import pty

        master, slave = pty.openpty()
        try:
            with patch.object(pty, "openpty", return_value=(master, slave)), \
                    patch.object(terminal.os, "pipe", side_effect=OSError("pipe allocation failed")), \
                    patch.object(terminal.subprocess, "Popen") as spawn:
                with self.assertRaisesRegex(OSError, "pipe allocation failed"):
                    terminal.open_session(self.folder, cmd=[sys.executable, "-c", WAITS])
            # Do not dump subprocess arguments (including its environment) on failure.
            self.assertEqual(spawn.call_count, 0)
            for fd in (master, slave):
                with self.assertRaises(OSError):
                    os.fstat(fd)
        finally:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def test_a_shell_that_exits_by_itself_is_noticed_and_then_closed(self):
        session, (shell,) = self.open(EXITS_WHEN_TOLD)
        session.write("\n")
        self.assertTrue(_until(lambda: session.exit_code is not None), "the shell's exit went unnoticed")
        self.close(session, [shell])
