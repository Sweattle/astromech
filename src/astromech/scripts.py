"""Run a script as a stage: Python, PowerShell 7, Windows PowerShell 5.1, Bash or C#.

`ScriptStage` is a ready-made stage handler, so a runbook can be a list of
scripts instead of Python classes:

    from astromech.scripts import ScriptStage

    runbook = Runbook("tag-group", [
        (Stage("show"), ScriptStage("scripts/show.sh", shell="bash")),
        (Stage("tag", Reversibility.IRREVERSIBLE, gated=True),
         ScriptStage("scripts/tag.sh", shell="bash",
                     check="scripts/get_tag.sh", want="on")),
    ])

What the Runner and the stage do between them:

* **Exit codes.** 0 means the script did its work. Any other code fails the
  stage: the code and the end of stderr are recorded as the reason. If the
  interpreter cannot be started, or the script is not the file that was pinned,
  nothing ran, so the stage fails as "safe to re-run". A script that runs past
  its `timeout` is stopped, with everything it started, and its outcome is
  unknown.
* **Output.** Every line is passed through to the log as it comes, prefixed
  with the stage id. A script that goes quiet for `heartbeat` seconds (30 by
  default) gets a "still running, 4m10s elapsed" line, so a long wait (a
  failover that ``az`` blocks on) does not look like a hung pipeline. The stage's audit record gets the exit code, a SHA-256 of
  the script and of everything it wrote, and the last few KB of its output.
  Strings that look like secrets (``sig=``, ``AccountKey=``, ``password=``...)
  are masked first.
* **Checks.** With `check`, a second script reports the state of the world: the
  last non-empty line it prints is the observed state, and `want` is the state
  the stage should leave. A re-run that finds the world already there does not
  run the script again, and a script that exits 0 without getting there fails
  the stage. Without `check`, the stage cannot be observed, so it runs at most
  once and its exit code is the only evidence.
* **Busy checks.** With `busy_check`, a third script says whether the resource
  is in the middle of a change: its last non-empty line must be ``busy`` or
  ``idle``. It only reads. It is for a stage that was started and never
  reported back: "Azure is still working on it" is then told apart from
  "nothing is happening". (For a Cosmos DB account: ``busy`` while
  provisioningState is anything but Succeeded.)
* **Reversibility.** As for every stage. An irreversible script that started and
  never reported back (the worker died, the lease was lost, the script timed
  out) is never run again: the run needs a look (exit 3). A reversible one is
  simply run again on the next `run`.
* **Version pin.** The script and its check are pinned with the runbook (as if
  named in ``Runbook(..., sources=[...])``), so editing one makes a waiting run
  stop with RUNBOOK_CHANGED. Right before running, each file is hashed again and
  refused if it is no longer the file that was pinned.
* **Azure account guard.** With ``needs_az=True`` (for any script that calls
  ``az``), `astromech.azguard` checks who az is signed in as before the script
  or its check runs, using the environment the script will get. A work account
  (the Microsoft corporate tenant, an @microsoft.com user, or anything on
  ``ASTROMECH_AZ_BLOCK_TENANTS``) is refused, and so is a tenant missing from
  ``ASTROMECH_AZ_ALLOW_TENANTS`` when that is set. A refusal means nothing ran,
  so the stage fails as "safe to re-run".
* **Parameters.** The script gets the run's parameters as environment variables
  ``ASTROMECH_PARAMETER_<NAME>`` (upper case, anything not a letter or digit becomes
  ``_``), plus ``ASTROMECH_RUNBOOK_ID``, ``ASTROMECH_RUN_ID``, ``ASTROMECH_STAGE``,
  ``ASTROMECH_RESOURCE_ID`` and ``ASTROMECH_FENCING_TOKEN``. Arguments are a
  fixed list given in the runbook. Nothing goes through a shell, so no parameter can
  be read as a command.
* **Tokens withheld.** The script inherits the worker's environment, except
  the pipeline's sign-in tokens and Astromech's own storage key
  (`WITHHELD_VARIABLES`: ``SYSTEM_ACCESSTOKEN``, ``ACTIONS_ID_TOKEN_*``,
  ``GITHUB_TOKEN``, ``ASTROMECH_TABLE_CONNECTION_STRING``...). Astromech has
  already used them to sign in; a script, or anything it starts, gets no copy
  to leak or to sign in as the runner with. The names withheld (never the
  values) are written to the log. A stage that really needs one names it in
  ``env``, which always wins. Managed identity variables (``IDENTITY_*``) are
  left alone, so ``az login --identity`` still works.

Interpreters. `shell` is one of ``python`` (the Python running Astromech),
``pwsh`` (PowerShell 7), ``powershell`` (Windows PowerShell 5.1, on Windows
only), ``bash`` and ``dotnet`` (a single-file C# program,
``dotnet run --file app.cs``; needs the .NET 10 SDK). Each is found on PATH,
or, to pin one down, set ``ASTROMECH_SHELL_<NAME>`` (``ASTROMECH_SHELL_BASH``)
to an absolute path. On Windows, ``bash`` prefers Git for Windows' bash over
the WSL launcher. The path used is recorded on the audit record. The
interpreter itself is not part of the version pin.

Relative script paths are taken from the folder of the module that creates the
`ScriptStage`, so a runbook works from any current directory. The script runs
in the current directory unless `cwd` is given.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TextIO

from .azguard import check_az_account
from .leasekeeper import LeaseCheckError
from .nativeedge import redact_for_log
from .operations import PreIssuanceFailure, ProviderTerminalFailure
from .processtree import ProcessTree, StopSignals
from .runner import StageContext, StageOutput, format_duration
from .versioning import file_digest

_log = logging.getLogger(__name__)

SHELLS = ("python", "pwsh", "powershell", "bash", "dotnet")

DEFAULT_TIMEOUT_SECONDS = 3600.0
# After this many seconds with no output, say the script is still running.
DEFAULT_HEARTBEAT_SECONDS = 30.0

# Not passed on from the worker's environment to a script: the pipeline's
# sign-in tokens and Astromech's own storage key. Astromech reads them itself to
# sign in; a script that has them can sign in as the runner (and write the
# ledger, the lease or the audit trail) or leak them. A stage that needs one
# must name it in `env`. Same list as the PowerShell module's
# $AstroWithheldVariables, so a script sees the same under both.
WITHHELD_VARIABLES = frozenset({
    # Azure DevOps: the job's access token, when the pipeline maps it.
    "SYSTEM_ACCESSTOKEN",
    # GitHub Actions: what mints an OIDC token for the workflow, the runner's
    # own service token, and the repository tokens workflows often map.
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_RUNTIME_URL",
    "ACTIONS_RESULTS_URL",
    "ACTIONS_CACHE_URL",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    # Astromech's own storage: a connection string may carry the account key.
    "ASTROMECH_TABLE_CONNECTION_STRING",
})

# What is kept of the output for the audit record (the log gets all of it).
_STDOUT_TAIL_CHARS = 3000
_STDERR_TAIL_CHARS = 1000
# How much of stderr goes into a failure reason.
_REASON_CHARS = 500
# How often a running script's lease and deadline are checked.
_POLL_SECONDS = 1.0
# How long to keep reading output after the script has exited.
_DRAIN_SECONDS = 5.0
# Said by `observe` when the stage has no check.
UNCHECKED = "unchecked"


class ScriptError(Exception):
    """A script stage could not be run as declared."""


class ScriptLaunchError(PreIssuanceFailure, ScriptError):
    """The script never started (no interpreter, or it could not be launched)."""


class ScriptPinError(PreIssuanceFailure, ScriptError):
    """The script on disk is not the file the runbook was pinned with."""


class ScriptTimeout(ScriptError):
    """The script ran past its timeout and was stopped; its outcome is unknown."""


class CheckFailed(ScriptError):
    """The check script did not exit 0, so the state of the world is unknown."""


@dataclass(frozen=True)
class ScriptResult:
    """What one run of a script did."""

    exit_code: int
    stdout_tail: str
    stderr_tail: str
    stdout_sha256: str
    stderr_sha256: str
    seconds: float
    interpreter: str


class ScriptStage:
    """A stage handler that runs a script. See the module docstring.

    Args:
        script: The script to run (a ``.py``, ``.ps1``, ``.sh`` or ``.cs`` file).
        shell: ``python``, ``pwsh``, ``powershell`` (Windows PowerShell 5.1),
            ``bash`` or ``dotnet``.
        args: Fixed arguments, passed as they are.
        check: A script that prints the current state as its last line.
        busy_check: A script that prints ``busy`` or ``idle`` as its last line:
            whether the resource is in the middle of a change. Read-only.
        want: The state `check` should print once the stage is done: a string,
            or a function of the stage context such as `from_parameter("value")`.
        timeout: Seconds before the script is stopped; None for no limit.
        heartbeat: Seconds of silence before a "still running" line is
            written; None for none.
        env: Extra environment variables for the script (not secrets: use the
            environment of the worker for those). A name from
            `WITHHELD_VARIABLES` given here is passed on as given.
        cwd: Where the script runs; the current directory if None.
        base: The folder relative paths are taken from; by default the folder
            of the calling module.
        needs_az: True if the script (or its check) calls the Azure CLI. The
            az account is then checked by `astromech.azguard` before each run,
            and a work account is refused. Set it on every az-using stage.
    """

    def __init__(
        self,
        script: str | Path,
        *,
        shell: str,
        args: Sequence[str] = (),
        check: str | Path | None = None,
        want: str | Callable[[StageContext], str] | None = None,
        busy_check: str | Path | None = None,
        timeout: float | None = DEFAULT_TIMEOUT_SECONDS,
        heartbeat: float | None = DEFAULT_HEARTBEAT_SECONDS,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        base: str | Path | None = None,
        needs_az: bool = False,
    ) -> None:
        if shell not in SHELLS:
            raise ValueError(f"shell must be one of {', '.join(SHELLS)}: {shell!r}")
        if (check is None) != (want is None):
            raise ValueError("give both check and want, or neither")
        if any(not isinstance(a, str) for a in args):
            raise ValueError("script arguments must be strings")
        if base is None:
            caller = sys._getframe(1).f_globals.get("__file__")
            base = Path(caller).parent if isinstance(caller, str) else Path.cwd()
        root = Path(base)
        self.script = _absolute(root, script)
        self.check = _absolute(root, check) if check is not None else None
        self.busy_check = (_absolute(root, busy_check)
                           if busy_check is not None else None)
        self.shell = shell
        self.args = tuple(args)
        self.want = want
        self.timeout = timeout
        if heartbeat is not None and heartbeat <= 0:
            raise ValueError("heartbeat must be a positive number of seconds, or None")
        self.heartbeat = heartbeat
        self.env = dict(env or {})
        self.cwd = Path(cwd) if cwd is not None else None
        self.needs_az = needs_az
        self._pinned: dict[Path, str] = {}

    def __repr__(self) -> str:
        return f"ScriptStage({self.script.name!r}, shell={self.shell!r})"

    # -- pinning --------------------------------------------------------- #

    def pinned_sources(self) -> list[Path]:
        """The script, its check and its busy check; remembers their digests
        to verify later."""
        files = [self.script] + ([self.check] if self.check is not None else [])
        # The busy check is pinned too: its answer decides whether a run keeps
        # waiting, so it must be the file the run started with.
        if self.busy_check is not None:
            files.append(self.busy_check)
        for path in files:
            if not path.is_file():
                raise FileNotFoundError(f"script not found: {path}")
        self._pinned = {path: file_digest(path) for path in files}
        return files

    def _verify(self, path: Path) -> str:
        pinned = self._pinned.get(path)
        if pinned is None:
            raise ScriptPinError(
                f"{path.name} was never pinned: use this stage in a Runbook "
                "and let the Runner run it")
        try:
            now = file_digest(path)
        except OSError as exc:
            raise ScriptPinError(f"{path.name} cannot be read: {exc}") from None
        if now != pinned:
            raise ScriptPinError(
                f"{path.name} changed after the runbook was pinned "
                f"(pinned {pinned[:12]}, now {now[:12]}); nothing was run")
        return now

    # -- the handler ------------------------------------------------------ #

    def observe(self, ctx: StageContext) -> str:
        if self.check is None:
            return UNCHECKED
        self._verify(self.check)
        result = self._run(ctx, self.check, label="check")
        if result.exit_code != 0:
            raise CheckFailed(
                f"check {self.check.name} exited {result.exit_code}"
                f"{_reason(result.stderr_tail)}")
        return _last_line(result.stdout_tail)

    def busy(self, ctx: StageContext) -> bool | None:
        """Run the busy check: True for ``busy``, False for ``idle``, None if
        the stage has no busy check."""
        if self.busy_check is None:
            return None  # cannot tell
        # Same care as the state check: only the pinned file is run.
        self._verify(self.busy_check)
        result = self._run(ctx, self.busy_check, label="busy")
        if result.exit_code != 0:
            raise CheckFailed(
                f"busy check {self.busy_check.name} exited {result.exit_code}"
                f"{_reason(result.stderr_tail)}")
        answer = _last_line(result.stdout_tail).lower()
        if answer == "busy":
            return True
        if answer == "idle":
            return False
        # Anything else is not an answer. Guessing either way would be wrong:
        # "idle" could end a wait too early, "busy" could wait for ever.
        raise CheckFailed(
            f"busy check {self.busy_check.name} must print busy or idle as its "
            f"last line, not {answer!r}")

    def desired(self, ctx: StageContext) -> str | None:
        if self.want is None or isinstance(self.want, str):
            return self.want
        return self.want(ctx)

    def act(self, ctx: StageContext) -> None:
        digest = self._verify(self.script)
        try:
            result = self._run(ctx, self.script, label=None)
        except ScriptTimeout as exc:
            ctx.record_output(StageOutput(
                digests=(f"{self.script.name}@sha256:{digest}",),
                text=f"script {self.script.name}: {exc}"))
            raise
        ctx.record_output(_output(self.script.name, digest, result))
        if result.exit_code != 0:
            raise ProviderTerminalFailure(
                f"script {self.script.name} exited {result.exit_code}"
                f"{_reason(result.stderr_tail)}")
        return None

    # -- running a script -------------------------------------------------- #

    def _run(self, ctx: StageContext, path: Path, *, label: str | None) -> ScriptResult:
        interpreter = find_interpreter(self.shell)
        argv = _argv(self.shell, interpreter, path, self.args)
        prefix = f"[{ctx.stage.value}{' ' + label if label else ''}] "
        # Build the environment once, so the az guard checks exactly the
        # environment (PATH, AZURE_CONFIG_DIR) that the script will run with.
        env, withheld = self._environment(ctx)
        if withheld:
            _say(f"{prefix}not passed to the script: {', '.join(withheld)}")
        if self.needs_az:
            # Raises AzAccountRefused (a PreIssuanceFailure) on a work or
            # unknown account, before the script is started: nothing ran.
            account = check_az_account(environ=env)
            _say(f"{prefix}az account allowed: {account.user_name} in tenant "
                 f"{account.tenant_id}")
        with StopSignals() as signals:
            try:
                tree = ProcessTree(argv, cwd=self.cwd, env=env)
            except (OSError, ValueError) as exc:
                raise ScriptLaunchError(
                    f"could not start {path.name} with {interpreter}: {exc}") from None
            return self._follow(ctx, tree, signals, prefix, interpreter)

    def _follow(self, ctx: StageContext, tree: ProcessTree, signals: StopSignals,
                prefix: str, interpreter: str) -> ScriptResult:
        """See a started script through to its end, or stop it."""
        started = time.monotonic()
        proc = tree.process
        assert proc.stdout is not None and proc.stderr is not None
        pumps: list[_Pump] = []
        try:
            # The script is running, so whatever goes wrong from here must stop it.
            pumps.append(_Pump(proc.stdout, sys.stdout, prefix, _STDOUT_TAIL_CHARS))
            pumps.append(_Pump(proc.stderr, sys.stderr, prefix, _STDERR_TAIL_CHARS))
            with _LeaseWatch(ctx) as lease:
                self._wait(lease, signals, proc, started, prefix, pumps)
        except (KeyboardInterrupt, SystemExit):
            tree.stop()  # asked to leave: let the script tidy up first
            raise
        except BaseException:
            tree.kill()
            raise
        finally:
            # A process the script started can hold the pipes open after the
            # script exits (a build server), so do not wait on them for ever.
            for pump in pumps:
                pump.join(_DRAIN_SECONDS)
        out, err = pumps
        return ScriptResult(
            exit_code=proc.returncode,
            stdout_tail=out.tail(),
            stderr_tail=err.tail(),
            stdout_sha256=out.sha256(),
            stderr_sha256=err.sha256(),
            seconds=time.monotonic() - started,
            interpreter=interpreter,
        )

    def _wait(self, lease: _LeaseWatch, signals: StopSignals,
              proc: subprocess.Popen[bytes], started: float, prefix: str,
              pumps: Sequence[_Pump]) -> None:
        last_beat = started
        while True:
            try:
                proc.wait(timeout=_POLL_SECONDS)
                return
            except subprocess.TimeoutExpired:
                pass
            # Each of these raises if the script must be stopped.
            signals.check()
            lease.check()
            now = time.monotonic()
            if self.heartbeat is not None:
                quiet_since = max([last_beat, *(p.last_output for p in pumps)])
                if now - quiet_since >= self.heartbeat:
                    _say(f"{prefix}still running, "
                         f"{format_duration(now - started)} elapsed")
                    last_beat = now
            if self.timeout is not None and time.monotonic() - started > self.timeout:
                raise ScriptTimeout(
                    f"ran past its {self.timeout:g}s timeout and was stopped; "
                    "its outcome is unknown")

    def _environment(self, ctx: StageContext) -> tuple[dict[str, str], list[str]]:
        """The script's environment, and the names withheld from it."""
        env, withheld = inherited_environment(os.environ)
        env.update(self.env)
        # A token named in `env` was passed on on purpose: not withheld.
        named = {name.upper() for name in self.env}
        withheld = [name for name in withheld if name.upper() not in named]
        env.update({
            "ASTROMECH_RUNBOOK_ID": ctx.runbook_id,
            "ASTROMECH_RUN_ID": ctx.run_id,
            "ASTROMECH_STAGE": ctx.stage.value,
            "ASTROMECH_RESOURCE_ID": ctx.resource_id,
            "ASTROMECH_FENCING_TOKEN": str(ctx.fencing_token),
        })
        for name, value in ctx.parameters.items():
            env[parameter_variable(name)] = value
        if self.shell == "python":
            env.setdefault("PYTHONIOENCODING", "utf-8")
            env["PYTHONUNBUFFERED"] = "1"
        if self.shell == "dotnet":
            env.setdefault("DOTNET_NOLOGO", "1")
            env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
            # No build servers left running, holding the output pipes open.
            env.setdefault("MSBUILDDISABLENODEREUSE", "1")
            env.setdefault("DOTNET_CLI_USE_MSBUILD_SERVER", "0")
            env.setdefault("UseSharedCompilation", "false")
        return env, withheld


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def from_parameter(name: str, default: str | None = None) -> Callable[[StageContext], str]:
    """A `want` that is the run parameter `name` (or `default` if the run has none)."""

    def want(ctx: StageContext) -> str:
        value = ctx.parameters.get(name, default)
        if value is None:
            raise ScriptError(f"the run has no parameter {name!r}")
        return value

    return want


def inherited_environment(
        environ: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """`environ` without `WITHHELD_VARIABLES`, and the names left out (sorted).

    Names are compared without regard to case, as Windows does.
    """
    kept: dict[str, str] = {}
    withheld: list[str] = []
    for name, value in environ.items():
        if name.upper() in WITHHELD_VARIABLES:
            withheld.append(name)
        else:
            kept[name] = value
    return kept, sorted(withheld)


def parameter_variable(name: str) -> str:
    """The environment variable a run parameter reaches a script as."""
    return "ASTROMECH_PARAMETER_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def find_interpreter(shell: str) -> str:
    """The absolute path of the interpreter for `shell`.

    Raises:
        ScriptLaunchError: If it cannot be found.
    """
    override = os.environ.get(f"ASTROMECH_SHELL_{shell.upper()}")
    if override:
        if not os.path.isabs(override) or not os.path.isfile(override):
            raise ScriptLaunchError(
                f"ASTROMECH_SHELL_{shell.upper()} must be the absolute path of a "
                f"file: {override!r}")
        return override
    if shell == "python":
        return sys.executable
    if shell == "bash" and os.name == "nt":
        git_bash = _git_bash()
        if git_bash is not None:
            return git_bash
    found = shutil.which(shell)
    if found is None:
        raise ScriptLaunchError(
            f"{shell} was not found on PATH (or set ASTROMECH_SHELL_{shell.upper()})")
    return os.path.abspath(found)


def _git_bash() -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    root = Path(git).resolve().parent.parent  # <Git>/cmd/git.exe -> <Git>
    for candidate in (root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def _argv(shell: str, interpreter: str, script: Path, args: Sequence[str]) -> list[str]:
    path = str(script)
    if shell == "python":
        return [interpreter, "-u", path, *args]
    if shell in ("pwsh", "powershell"):
        # The same switches work for PowerShell 7 and Windows PowerShell 5.1.
        return [interpreter, "-NoLogo", "-NoProfile", "-NonInteractive",
                "-File", path, *args]
    if shell == "bash":
        return [interpreter, path, *args]
    return [interpreter, "run", "--file", path, "--", *args]  # dotnet


def _absolute(root: Path, path: str | Path) -> Path:
    p = Path(path)
    return (p if p.is_absolute() else root / p).resolve()


def _last_line(text: str) -> str:
    """The last non-empty line of a script's output ('' if there is none)."""
    found = [line.strip() for line in text.splitlines() if line.strip()]
    return found[-1] if found else ""


def _say(text: str) -> None:
    """A line of Astromech's own in the log, among the script's lines."""
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass  # a closed console must not stop the script


def _reason(stderr_tail: str) -> str:
    text = stderr_tail.strip()
    if not text:
        return ""
    if len(text) > _REASON_CHARS:
        text = "..." + text[-_REASON_CHARS:]
    return f": {text}"


def _output(name: str, digest: str, result: ScriptResult) -> StageOutput:
    parts = [f"script {name} ran with {result.interpreter}, exited "
             f"{result.exit_code} after {result.seconds:.1f}s"]
    if result.stdout_tail.strip():
        parts.append("--- stdout (end) ---\n" + result.stdout_tail.rstrip())
    if result.stderr_tail.strip():
        parts.append("--- stderr (end) ---\n" + result.stderr_tail.rstrip())
    return StageOutput(
        exit_codes=(result.exit_code,),
        digests=(
            f"{name}@sha256:{digest}",
            f"stdout@sha256:{result.stdout_sha256}",
            f"stderr@sha256:{result.stderr_sha256}",
        ),
        text="\n".join(parts),
    )


class _LeaseWatch:
    """Watches the lease while a script runs.

    The store is asked on a thread of its own. A read can hang for longer than
    the lease lasts, and the script must be stopped before the lease runs out,
    not when the read comes back. A read that fails is no reason to kill a
    healthy script: it is asked again.
    """

    def __init__(self, ctx: StageContext) -> None:
        self._ctx = ctx
        self._problem: Exception | None = None
        self._closed = threading.Event()
        threading.Thread(target=self._ask, name="script-lease-watch",
                         daemon=True).start()

    def _ask(self) -> None:
        while not self._closed.wait(_POLL_SECONDS):
            try:
                self._ctx.ensure_lease()
            except LeaseCheckError as exc:
                _log.warning("%s", exc)
            except Exception as exc:  # handed to the thread that runs the script
                self._problem = exc
                return

    def check(self) -> None:
        """Raise `LeaseLostError` if the script must be stopped."""
        if self._problem is not None:
            raise self._problem
        self._ctx.ensure_lease_in_date()

    def __enter__(self) -> _LeaseWatch:
        return self

    def __exit__(self, *_: object) -> None:
        """Stop asking. Does not wait for a read that is still under way."""
        self._closed.set()


class _Pump:
    """Reads one pipe on a thread: echoes each line (masked), hashes all of it
    and keeps the end of it."""

    def __init__(self, pipe: IO[bytes], echo: TextIO, prefix: str, keep: int) -> None:
        self._pipe = pipe
        self._echo = echo
        self._prefix = prefix
        self._keep = keep
        self._hash = hashlib.sha256()
        self._lines: deque[str] = deque()
        self._kept = 0
        # When the last line came (time.monotonic), for the heartbeat.
        self.last_output = time.monotonic()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        with self._pipe:
            for raw in iter(self._pipe.readline, b""):
                self.last_output = time.monotonic()
                self._hash.update(raw)
                line = redact_for_log([raw.decode("utf-8", errors="replace")
                                       .rstrip("\r\n")])[0]
                try:
                    self._echo.write(self._prefix + line + "\n")
                    self._echo.flush()
                except (OSError, ValueError):
                    pass  # a closed console must not stop the script being read
                self._lines.append(line)
                self._kept += len(line) + 1
                while self._kept > self._keep and len(self._lines) > 1:
                    self._kept -= len(self._lines.popleft()) + 1

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)

    def tail(self) -> str:
        text = "\n".join(self._lines)
        return text[-self._keep:]

    def sha256(self) -> str:
        return self._hash.hexdigest()


__all__ = [
    "DEFAULT_HEARTBEAT_SECONDS",
    "SHELLS",
    "UNCHECKED",
    "WITHHELD_VARIABLES",
    "CheckFailed",
    "ScriptError",
    "ScriptLaunchError",
    "ScriptPinError",
    "ScriptResult",
    "ScriptStage",
    "ScriptTimeout",
    "find_interpreter",
    "from_parameter",
    "inherited_environment",
    "parameter_variable",
]
