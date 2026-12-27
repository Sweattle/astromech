"""Stop a program together with everything it started.

`Popen.kill()` ends one process. A script is rarely one process: Bash runs `az`,
`dotnet run` builds and then runs a program, and those carry on changing things
after their parent is gone. A script that Astromech says it has stopped must
really have stopped, because the lease is released next and another worker may
start.

* On Windows the program is put in a job object before it runs, every process it
  starts joins by itself, and the whole job is ended.
* Elsewhere it leads its own session, and every process in that session is
  killed. (Its process group is not enough: `timeout` and Bash's job control
  make groups of their own.)

Two kinds of process are out of reach there: one that moved itself to another
session (a daemon that calls `setsid`), and one that runs as another user
(`sudo`). The second kind is still seen, and a warning names it.

Only `stop` and `kill` end the others. When the program exits by itself,
whatever it left running (a build server, say) is left alone, unless the caller
then calls `kill`, which still finds them. `ask_program` does.
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import FrameType, TracebackType
from typing import IO, Any

_log = logging.getLogger(__name__)

# How long to wait for killed processes to be gone.
_KILL_SECONDS = 10.0
# How long a program that is asked to stop gets to tidy up.
_TIDY_SECONDS = 5.0
# How often a wait stops to see whether it should go on.
_LOOK_SECONDS = 0.2


class ProcessTree:
    """A running program and everything it starts. See the module docstring.

    Unless the caller says otherwise, its output is piped (`process.stdout`,
    `process.stderr`) and it has no input. `hidden` gives it no window on Windows.
    """

    def __init__(self, argv: Sequence[str], *, cwd: Path | None,
                 env: Mapping[str, str], stdin: int = subprocess.DEVNULL,
                 stdout: int | IO[Any] = subprocess.PIPE,
                 stderr: int | IO[Any] = subprocess.PIPE, hidden: bool = False) -> None:
        """Start `argv`.

        Raises:
            OSError, ValueError: It could not be started.
        """
        self.process = subprocess.Popen(
            argv,
            shell=False,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=env,
            start_new_session=True,  # ignored on Windows
            creationflags=_CREATION_FLAGS | (_NO_WINDOW if hidden else 0),
        )
        self._others = _Others(self.process)

    def stop(self) -> None:
        """Ask them all to end, give them a moment to tidy up, then `kill`.

        Windows has no such request, so there it is the same as `kill`.
        """
        self._others.ask_to_end()
        self.kill()

    def kill(self) -> None:
        """End the program and everything it started, and wait for them to go."""
        self._others.kill()
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=_KILL_SECONDS)
        except subprocess.TimeoutExpired:
            _log.warning("process %s is still there %gs after it was killed",
                         self.process.pid, _KILL_SECONDS)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # Started asleep, so that it is in the job before it can start anything.
    _CREATION_FLAGS = 0x00000004  # CREATE_SUSPENDED
    _NO_WINDOW = subprocess.CREATE_NO_WINDOW

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_SUSPEND_RESUME = 0x0800

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD)
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    # Popen closes the handle of the first thread, so ResumeThread cannot be used.
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.restype = ctypes.c_long

    class _JobAccounting(ctypes.Structure):
        """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

        _fields_ = [
            ("TotalUserTime", wintypes.LARGE_INTEGER),
            ("TotalKernelTime", wintypes.LARGE_INTEGER),
            ("ThisPeriodTotalUserTime", wintypes.LARGE_INTEGER),
            ("ThisPeriodTotalKernelTime", wintypes.LARGE_INTEGER),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    _JOB_ACCOUNTING = 1  # JobObjectBasicAccountingInformation

    class _Others:
        """What the program starts: the members of a job object.

        Closing the job leaves its processes running.
        """

        def __init__(self, process: subprocess.Popen[bytes]) -> None:
            self._job = _kernel32.CreateJobObjectW(None, None)
            handle = _kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _PROCESS_SUSPEND_RESUME,
                False, process.pid)
            if not handle:
                error = ctypes.WinError(ctypes.get_last_error())
                process.kill()
                raise error
            try:
                if not (self._job and _kernel32.AssignProcessToJobObject(self._job, handle)):
                    _log.warning(
                        "process %s could not be put in a job, so programs it "
                        "starts may outlive it: %s", process.pid,
                        ctypes.WinError(ctypes.get_last_error()))
                status = _ntdll.NtResumeProcess(handle)
                if status < 0:
                    process.kill()
                    raise OSError(f"it was created but could not be set going "
                                  f"(status {status & 0xFFFFFFFF:#x})")
            finally:
                _kernel32.CloseHandle(handle)

        def __del__(self) -> None:
            if self._job:
                _kernel32.CloseHandle(self._job)

        def ask_to_end(self) -> None:
            pass

        def kill(self) -> None:
            if not self._job:
                return
            if not _kernel32.TerminateJobObject(self._job, 1):
                _log.warning("could not end what the script started: %s",
                             ctypes.WinError(ctypes.get_last_error()))
                return
            # They are only told to end: wait until they have.
            give_up = time.monotonic() + _KILL_SECONDS
            while running := self._count():
                if time.monotonic() > give_up:
                    _log.warning("%s programs the script started are still there "
                                 "%gs after they were killed", running, _KILL_SECONDS)
                    return
                time.sleep(0.01)

        def _count(self) -> int:
            """How many programs in the job have not ended."""
            told = _JobAccounting()
            if not _kernel32.QueryInformationJobObject(
                    self._job, _JOB_ACCOUNTING, ctypes.byref(told),
                    ctypes.sizeof(told), None):
                _log.warning("could not see whether what the script started has "
                             "ended: %s", ctypes.WinError(ctypes.get_last_error()))
                return 0
            return int(told.ActiveProcesses)

else:
    _CREATION_FLAGS = 0
    _NO_WINDOW = 0

    class _Others:
        """What the program starts: the members of its session."""

        def __init__(self, process: subprocess.Popen[bytes]) -> None:
            self._session = process.pid

        def ask_to_end(self) -> None:
            """Send SIGTERM and wait a while for all of them to go.

            All, not just the program: Bash ends at once, while the tool it was
            running may still be releasing a lock.
            """
            for pid in self._members():
                _send(pid, signal.SIGTERM)
            give_up = time.monotonic() + _TIDY_SECONDS
            while self._members() and time.monotonic() < give_up:
                time.sleep(0.05)

        def kill(self) -> None:
            # Look again after each round: a member may have started another
            # one in between.
            give_up = time.monotonic() + _KILL_SECONDS
            while members := self._members():
                refused = [pid for pid in members if not _send(pid, signal.SIGKILL)]
                if len(refused) == len(members) or time.monotonic() > give_up:
                    _log.warning("could not end what the script started; still "
                                 "running: %s", ", ".join(map(str, members)))
                    return
                time.sleep(0.02)

        def _members(self) -> list[int]:
            return [pid for pid in _running_processes() if _session_of(pid) == self._session]

    def _send(pid: int, number: signal.Signals) -> bool:
        """False if we may not signal it (it runs as another user)."""
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass  # gone already
        except PermissionError:
            return False
        return True

    def _session_of(pid: int) -> int | None:
        try:
            return os.getsid(pid)
        except OSError:
            return None

    def _running_processes() -> list[int]:
        """Every process id, less those that have ended but not been collected."""
        if Path("/proc/self/stat").exists():
            return [int(entry.name) for entry in Path("/proc").iterdir()
                    if entry.name.isdigit() and not _has_ended(entry)]
        listed = subprocess.run(["ps", "-axo", "pid=,stat="], capture_output=True,
                                text=True, check=False).stdout
        rows = [line.split() for line in listed.splitlines()]
        return [int(row[0]) for row in rows if len(row) == 2 and row[1][0] != "Z"]

    def _has_ended(entry: Path) -> bool:
        try:
            # "pid (name) state ...": the name may hold spaces and brackets.
            return (entry / "stat").read_text(errors="replace").rpartition(")")[2].split()[0] in "ZX"
        except (OSError, IndexError):
            return True


class StopSignals:
    """While a script runs, being told to stop is noted instead of ending Python.

    A script in its own session no longer gets the signals that the terminal or
    a cancelled CI job sends to the whole group, so Astromech must pass them on.
    Inside the `with` block:

    * Ctrl+C, SIGTERM, SIGHUP and SIGQUIT are only noted. The caller asks with
      `check`, which raises, at a point where it is ready to stop the script. A
      signal that raised by itself could land while the script is being started
      or killed, and leave it running.
    * Ctrl+Z does nothing. It would suspend Astromech, with its lease and its
      time limit, and leave the script running.

    One that nobody asked about is raised when the block ends. Signals somebody
    else handles, or ignores (`nohup`), are left alone. So is Windows, where the
    console reaches the script either way.
    """

    def __init__(self) -> None:
        self._usual: dict[signal.Signals, object] = {}
        self._noted: signal.Signals | None = None
        self._leaving = False

    def __enter__(self) -> StopSignals:
        if (sys.platform != "win32"
                and threading.current_thread() is threading.main_thread()):
            self._take(signal.SIGINT, signal.default_int_handler, self._note)
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
                self._take(number, signal.SIG_DFL, self._note)
            self._take(signal.SIGTSTP, signal.SIG_DFL, self._ignore)
        return self

    def check(self) -> None:
        """Raise `KeyboardInterrupt` (Ctrl+C) or `SystemExit` if told to stop. Only
        the first time: after that the caller is on its way out."""
        if self._noted is None or self._leaving:
            return
        self._leaving = True
        if self._noted is signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + self._noted)

    def _take(self, number: signal.Signals, usual: object,
              handler: Callable[[int, FrameType | None], None]) -> None:
        if signal.getsignal(number) is usual:
            self._usual[number] = usual
            signal.signal(number, handler)

    def _note(self, number: int, frame: FrameType | None) -> None:
        self._noted = self._noted or signal.Signals(number)

    def _ignore(self, number: int, frame: FrameType | None) -> None:
        pass

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 trace: TracebackType | None) -> None:
        for number, usual in self._usual.items():
            signal.signal(number, usual)  # type: ignore[arg-type]
        self.check()


_asked: set[ProcessTree] = set()  # the programs that haven't answered yet


def ask_program(argv: Sequence[str], *, env: Mapping[str, str], seconds: float,
                cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a program that prints one answer and ends, then end whatever it left running.

    `subprocess.run` with a timeout ends only the first process. On Windows it then
    waits, perhaps for ever, for the others to let go of the output. Here the output
    goes to files, so nobody has to let go of anything.

    Raises:
        OSError, ValueError: It could not be started.
        subprocess.TimeoutExpired: It took too long, and was ended.
    """
    with (tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as said,
          tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as errors,
          StopSignals() as signals):
        tree = ProcessTree(argv, cwd=cwd, env=env, stdout=said, stderr=errors, hidden=True)
        try:
            _asked.add(tree)
            give_up = time.monotonic() + seconds
            while True:
                signals.check()
                try:
                    code = tree.process.wait(timeout=_LOOK_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() > give_up:
                        raise subprocess.TimeoutExpired(argv, seconds) from None
        finally:
            tree.kill()
            _asked.discard(tree)
        said.seek(0)
        errors.seek(0)
        return subprocess.CompletedProcess(argv, code, said.read(), errors.read())


@atexit.register
def _stop_asking() -> None:
    """Python can end while a thread still waits for an answer. Don't leave it behind."""
    for tree in list(_asked):
        tree.kill()


__all__ = ["ProcessTree", "StopSignals", "ask_program"]
