"""ScriptStage: scripts as stages, end to end through the Runner.

The sample runbooks in samples/ are run for real (each skips if its
interpreter is not installed). The rest use small Python scripts written into
a temporary folder, so they run anywhere.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from astromech import processtree
from astromech.approvals import Approval
from astromech.locking import FencedLock, Lease
from astromech.models import Reversibility, Stage
from astromech.processtree import ProcessTree, StopSignals
from astromech.runner import (
    RunOutcome,
    Runbook,
    RunResult,
    StageContext,
    stage_busy,
)
from astromech.scripts import (
    CheckFailed,
    ScriptPinError,
    ScriptStage,
    find_interpreter,
    WITHHELD_VARIABLES,
    from_parameter,
    inherited_environment,
    parameter_variable,
)
from tests.test_runner import TTL, Env

pytestmark = pytest.mark.io

RESOURCE = "demo"


def _run(env: Env, rb: Runbook, run_id: str = "1", **parameters: str) -> RunResult:
    return env.runner().run(rb, run_id=run_id, resource_id=RESOURCE,
                            started_by="pipeline", parameters=parameters)


def _approve(env: Env, rb: Runbook, stage: str, run_id: str = "1") -> None:
    env.approvals.record(rb.definition, run_id,
                         Approval(stage, approved_by="alice", reference="CHG-1"))


def _record(env: Env, action: str, stage: str) -> object:
    found = [r for r in env.sink.records
             if r.action == action and r.stage is not None and r.stage.value == stage]
    assert found, f"no {action} record for {stage}: {env.actions()}"
    return found[-1]


def _has(shell: str) -> bool:
    try:
        find_interpreter(shell)
    except Exception:
        return False
    return True


def _write(folder: Path, name: str, body: str) -> Path:
    path = folder / name
    path.write_text(body, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# The sample runbooks
# --------------------------------------------------------------------------- #


def _sample(module: str) -> Runbook:
    import importlib

    loaded = importlib.import_module(module)
    runbook: Runbook = loaded.runbook
    return runbook


@pytest.mark.parametrize("module,shell", [
    ("samples.cli.script_python", "python"),
    ("samples.cli.script_pwsh", "pwsh"),
    ("samples.cli.script_csharp", "dotnet"),
])
def test_sample_runbook_waits_at_the_gate_then_finishes(
    module: str, shell: str, tmp_path: Path,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    rb = _sample(module)
    env = Env()
    data = tmp_path / "demo.json"
    parameters = {"path": str(data), "value": "on"}

    first = _run(env, rb, **parameters)
    assert first.outcome is RunOutcome.WAITING_FOR_APPROVAL
    assert first.stage == "apply"
    assert json.loads(data.read_text(encoding="utf-8")) == {"prepared": "yes"}

    _approve(env, rb, "apply")
    second = _run(env, rb, **parameters)
    assert second.outcome is RunOutcome.SUCCEEDED, second.message
    assert json.loads(data.read_text(encoding="utf-8")) == {
        "prepared": "yes", "setting": "on"}

    done = _record(env, "stage-completed", "apply")
    assert done.native_exit_codes == (0,)  # type: ignore[attr-defined]
    assert done.after_state.startswith("on\n")  # type: ignore[attr-defined]
    assert "exited 0" in done.after_state  # type: ignore[attr-defined]
    names = [d.split("@")[0] for d in done.artifact_digests]  # type: ignore[attr-defined]
    assert names[1:] == ["stdout", "stderr"]
    assert names[0] in ("set_key.py", "Set-Key.ps1", "SetKey.cs")


def test_the_pwsh_sample_scripts_run_under_windows_powershell(tmp_path: Path) -> None:
    # shell="powershell" is Windows PowerShell 5.1: the same scripts as the
    # pwsh sample, run by the other interpreter. Astromech.Automation's
    # ScriptStage.Tests.ps1 runs the same case.
    if not _has("powershell"):
        pytest.skip("Windows PowerShell is not installed")
    scripts = Path(__file__).resolve().parent.parent / "samples" / "cli" / "script_pwsh" / "scripts"
    rb = Runbook("script-powershell", [
        (Stage("apply", Reversibility.IRREVERSIBLE),
         ScriptStage(scripts / "Set-Key.ps1", shell="powershell", args=["setting"],
                     check=scripts / "Get-Key.ps1", want=from_parameter("value"))),
    ])
    data = tmp_path / "demo.json"
    result = _run(Env(), rb, path=str(data), value="on")
    assert result.outcome is RunOutcome.SUCCEEDED, result.message
    assert json.loads(data.read_text(encoding="utf-8-sig"))["setting"] == "on"


def test_sample_scripts_are_pinned_with_the_runbook() -> None:
    for module, scripts in [
        ("samples.cli.script_python", {"set_key.py", "get_key.py"}),
        ("samples.cli.script_pwsh", {"Set-Key.ps1", "Get-Key.ps1"}),
        ("samples.cli.script_csharp", {"SetKey.cs", "GetKey.cs"}),
        ("samples.cli.script_bash_az", {"show_group.sh", "get_tag.sh", "set_tag.sh"}),
    ]:
        assert scripts <= set(_sample(module).version.sources), module


@pytest.mark.skipif(not _has("bash"), reason="bash is not installed")
def test_bash_az_sample_with_a_stand_in_az(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real sample scripts, with a fake `az` that keeps the tag in a file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tag = tmp_path / "tag.txt"
    fake = _write(bin_dir, "az", f"""#!/usr/bin/env bash
tag='{tag.as_posix()}'
case "$1 $2" in
  "group show")
    if [[ "$*" == *"tags.astromech"* ]]; then cat "$tag" 2>/dev/null || true
    elif [[ "$*" == *"--query id"* ]]; then echo "/subscriptions/0/resourceGroups/rg"
    else echo "Name  Location"; echo "rg    westus"; fi ;;
  "tag update")
    for a in "$@"; do case "$a" in astromech=*) printf '%s' "${{a#astromech=}}" > "$tag";; esac; done ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac
""")
    fake.chmod(0o755)
    path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{path}")
    rb = _sample("samples.cli.script_bash_az")
    env = Env()

    first = _run(env, rb, group="rg", value="blue")
    assert first.outcome is RunOutcome.WAITING_FOR_APPROVAL, first.message
    assert "westus" in _record(env, "stage-completed", "show").after_state  # type: ignore[attr-defined]
    _approve(env, rb, "tag")
    second = _run(env, rb, group="rg", value="blue")
    assert second.outcome is RunOutcome.SUCCEEDED, second.message
    assert tag.read_text(encoding="utf-8") == "blue"


# --------------------------------------------------------------------------- #
# Exit codes, output, checks
# --------------------------------------------------------------------------- #


def _book(stage: Stage, handler: ScriptStage) -> Runbook:
    return Runbook("scripted", [(stage, handler)])


def test_a_nonzero_exit_fails_the_stage_with_its_code_and_stderr(tmp_path: Path) -> None:
    _write(tmp_path, "bad.py", "import sys\nprint('working')\n"
           "print('disk full', file=sys.stderr)\nsys.exit(3)\n")
    rb = _book(Stage("go"), ScriptStage("bad.py", shell="python", base=tmp_path))
    env = Env()

    result = _run(env, rb)
    assert result.outcome is RunOutcome.FAILED
    assert result.message is not None
    assert "exited 3: disk full" in result.message
    failed = _record(env, "stage-failed", "go")
    assert failed.native_exit_codes == (3,)  # type: ignore[attr-defined]
    assert "working" in failed.after_state  # type: ignore[attr-defined]
    # A failed stage stays failed: the script is not run again.
    assert _run(env, rb).outcome is RunOutcome.FAILED


def test_parameters_and_run_details_reach_the_script(tmp_path: Path) -> None:
    out = tmp_path / "env.json"
    _write(tmp_path, "dump.py", "import json, os, sys\n"
           "keys = [k for k in os.environ if k.startswith('ASTROMECH_')]\n"
           "json.dump({k: os.environ[k] for k in keys}, open(sys.argv[1], 'w'))\n")
    rb = _book(Stage("go"), ScriptStage("dump.py", shell="python", base=tmp_path,
                                        args=[str(out)]))
    assert _run(Env(), rb, **{"target-db": "prod 1", "value": "x"}).outcome \
        is RunOutcome.SUCCEEDED
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert seen[parameter_variable("target-db")] == "prod 1"
    assert parameter_variable("target-db") == "ASTROMECH_PARAMETER_TARGET_DB"
    assert seen["ASTROMECH_PARAMETER_VALUE"] == "x"
    assert seen["ASTROMECH_RUN_ID"] == "1"
    assert seen["ASTROMECH_STAGE"] == "go"
    assert seen["ASTROMECH_RESOURCE_ID"] == RESOURCE
    assert seen["ASTROMECH_RUNBOOK_ID"] == "scripted"


def test_pipeline_tokens_are_not_passed_to_the_script(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "env.json"
    _write(tmp_path, "dump.py", "import json, os, sys\n"
           "json.dump(dict(os.environ), open(sys.argv[1], 'w'))\n")
    monkeypatch.setenv("SYSTEM_ACCESSTOKEN", "ado-secret")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "gh-secret")
    monkeypatch.setenv("ASTROMECH_TABLE_CONNECTION_STRING", "AccountKey=key-secret")
    monkeypatch.setenv("ASTROMECH_TEST_KEEP", "kept")
    rb = _book(Stage("go"), ScriptStage("dump.py", shell="python", base=tmp_path,
                                        args=[str(out)]))
    assert _run(Env(), rb).outcome is RunOutcome.SUCCEEDED
    seen = {k.upper(): v for k, v in
            json.loads(out.read_text(encoding="utf-8")).items()}
    assert not WITHHELD_VARIABLES & seen.keys()
    assert seen["ASTROMECH_TEST_KEEP"] == "kept"
    assert "PATH" in seen
    # The log names what was withheld, never the values.
    shown = capsys.readouterr().out
    assert "not passed to the script:" in shown
    assert "SYSTEM_ACCESSTOKEN" in shown and "ACTIONS_ID_TOKEN_REQUEST_TOKEN" in shown
    assert "ado-secret" not in shown and "gh-secret" not in shown
    assert "key-secret" not in shown


def test_a_token_named_in_env_is_passed_on(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "env.json"
    _write(tmp_path, "dump.py", "import json, os, sys\n"
           "json.dump(dict(os.environ), open(sys.argv[1], 'w'))\n")
    monkeypatch.setenv("SYSTEM_ACCESSTOKEN", "ado-secret")
    rb = _book(Stage("go"), ScriptStage(
        "dump.py", shell="python", base=tmp_path, args=[str(out)],
        env={"SYSTEM_ACCESSTOKEN": "on purpose"}))
    assert _run(Env(), rb).outcome is RunOutcome.SUCCEEDED
    seen = {k.upper(): v for k, v in
            json.loads(out.read_text(encoding="utf-8")).items()}
    assert seen["SYSTEM_ACCESSTOKEN"] == "on purpose"
    # Nothing was withheld, so nothing is said.
    assert "not passed to the script" not in capsys.readouterr().out


def test_withheld_names_are_matched_without_case() -> None:
    kept, withheld = inherited_environment({
        "System_AccessToken": "x", "github_token": "y",
        "IDENTITY_ENDPOINT": "http://localhost", "IDENTITY_HEADER": "h", "PATH": "p"})
    assert withheld == ["System_AccessToken", "github_token"]
    # Managed identity variables stay, so `az login --identity` works.
    assert kept == {"IDENTITY_ENDPOINT": "http://localhost",
                    "IDENTITY_HEADER": "h", "PATH": "p"}


def test_the_withheld_list_matches_the_powershell_module() -> None:
    module = (Path(__file__).parent.parent / "automation" / "Astromech.Automation"
              / "Public" / "ScriptStage.ps1").read_text(encoding="utf-8")
    block = module.split("$script:AstroWithheldVariables = @(", 1)[1].split("\n)", 1)[0]
    names = set(re.findall(r"'([A-Z_]+)'", block))
    assert names == WITHHELD_VARIABLES


def test_secrets_in_output_are_masked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, "leak.py", "print('conn AccountKey=abc123;rest password=hunter2')\n")
    rb = _book(Stage("go"), ScriptStage("leak.py", shell="python", base=tmp_path))
    env = Env()
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    text = _record(env, "stage-completed", "go").after_state  # type: ignore[attr-defined]
    assert "hunter2" not in text and "abc123" not in text
    assert "***REDACTED***" in text
    shown = capsys.readouterr().out
    assert "[go] conn" in shown and "hunter2" not in shown


def _counter(folder: Path) -> Path:
    """A script that counts its runs in runs.txt and sets state.txt to its arg."""
    _write(folder, "set.py", "import sys, pathlib\n"
           "d = pathlib.Path(sys.argv[0]).parent\n"
           "c = d / 'runs.txt'\n"
           "c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1))\n"
           "(d / 'state.txt').write_text(sys.argv[1])\n")
    _write(folder, "get.py", "import pathlib, sys\n"
           "s = pathlib.Path(sys.argv[0]).parent / 'state.txt'\n"
           "print('noise line')\n"
           "print(s.read_text() if s.exists() else 'unset')\n")
    return folder / "runs.txt"


def test_a_check_that_already_shows_the_wanted_state_skips_the_script(tmp_path: Path) -> None:
    runs = _counter(tmp_path)
    (tmp_path / "state.txt").write_text("on")
    rb = _book(Stage("go", Reversibility.IRREVERSIBLE),
               ScriptStage("set.py", shell="python", args=["on"], check="get.py",
                           want="on", base=tmp_path))
    assert _run(Env(), rb).outcome is RunOutcome.SUCCEEDED
    assert not runs.exists()


def test_a_script_that_exits_0_but_misses_the_wanted_state_fails(tmp_path: Path) -> None:
    _counter(tmp_path)
    rb = _book(Stage("go"), ScriptStage("set.py", shell="python", args=["off"],
                                        check="get.py", want="on", base=tmp_path))
    result = _run(Env(), rb)
    assert result.outcome is RunOutcome.FAILED
    assert "post-condition" in (result.message or "")


def test_want_can_come_from_a_run_parameter(tmp_path: Path) -> None:
    _counter(tmp_path)
    rb = _book(Stage("go"), ScriptStage("set.py", shell="python", args=["blue"],
                                        check="get.py", want=from_parameter("colour"),
                                        base=tmp_path))
    assert _run(Env(), rb, colour="blue").outcome is RunOutcome.SUCCEEDED
    assert _run(Env(), rb, run_id="2", colour="red").outcome is RunOutcome.FAILED


def test_check_and_want_go_together(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ScriptStage("x.py", shell="python", check="y.py", base=tmp_path)
    with pytest.raises(ValueError):
        ScriptStage("x.py", shell="python", want="on", base=tmp_path)
    with pytest.raises(ValueError):
        ScriptStage("x.py", shell="cmd", base=tmp_path)


# --------------------------------------------------------------------------- #
# Reversibility: a script whose outcome is unknown
# --------------------------------------------------------------------------- #


# Longer than any of these tests takes. The tests below move the clock instead of
# waiting, so none depends on how fast this computer starts a program.
_LONG = 600.0


def _time_is_up_once(monkeypatch: pytest.MonkeyPatch, reached: Callable[[], int]) -> None:
    """For ScriptStage, let `_LONG` seconds go by each time `reached()` goes up:
    a script then runs past its timeout only once it is known to be at work."""
    real = time.monotonic
    clock = SimpleNamespace(monotonic=lambda: real() + reached() * (_LONG + 1))
    monkeypatch.setattr("astromech.scripts.time", clock)


def _wait_until(ready: Callable[[], bool]) -> None:
    until = time.monotonic() + 60
    while not ready():
        assert time.monotonic() < until, "it never happened"
        time.sleep(0.02)


def test_a_script_is_stopped_when_its_seconds_are_up(tmp_path: Path) -> None:
    # The real clock, and nothing that depends on how far the script got.
    _write(tmp_path, "slow.py", "import time\ntime.sleep(300)\n")
    rb = _book(Stage("go"), ScriptStage("slow.py", shell="python", timeout=1, base=tmp_path))
    result = _run(Env(), rb)
    assert result.outcome is RunOutcome.INDETERMINATE
    assert "ran past its 1s timeout and was stopped" in (result.message or "")


def _sleeper(folder: Path) -> Path:
    _write(folder, "slow.py", "import pathlib, sys, time\n"
           "c = pathlib.Path(sys.argv[0]).parent / 'runs.txt'\n"
           "c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1))\n"
           "time.sleep(300)\n")
    return folder / "runs.txt"


def _count(runs: Path) -> int:
    try:
        return int(runs.read_text())
    except (OSError, ValueError):  # not there yet, or being written
        return 0


def test_an_irreversible_script_that_times_out_is_never_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = _sleeper(tmp_path)
    _time_is_up_once(monkeypatch, lambda: _count(runs))
    rb = _book(Stage("go", Reversibility.IRREVERSIBLE),
               ScriptStage("slow.py", shell="python", timeout=_LONG, base=tmp_path))
    env = Env()
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE
    assert "timeout" in (first.message or "")
    again = _run(env, rb)
    assert again.outcome is RunOutcome.INDETERMINATE
    assert runs.read_text() == "1"


def test_a_reversible_script_that_times_out_is_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = _sleeper(tmp_path)
    _time_is_up_once(monkeypatch, lambda: _count(runs))
    rb = _book(Stage("go"), ScriptStage("slow.py", shell="python", timeout=_LONG,
                                        base=tmp_path))
    env = Env()
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    assert runs.read_text() == "2"


class _BlinkingLock(FencedLock):
    """A lock that cannot be read while `down()` is true."""

    def __init__(self, env: Env, down: Callable[[], bool]) -> None:
        super().__init__(env.lock_store, env.clock)
        self.down = down
        self.failed = 0

    def is_held(self, lease: Lease) -> bool:
        if self.down():
            self.failed += 1
            raise ConnectionError("network blip")
        return super().is_held(lease)


def test_an_unreadable_lease_does_not_kill_a_running_script(tmp_path: Path) -> None:
    _write(tmp_path, "work.py", "import pathlib, sys, time\n"
           "here = pathlib.Path(sys.argv[0]).parent\n"
           "(here / 'started').touch()\n"
           "give_up = time.monotonic() + 120\n"
           "while not (here / 'seen').exists():\n"
           "    if time.monotonic() > give_up: sys.exit('the lease was never read')\n"
           "    time.sleep(0.02)\n")
    env = Env()

    def down() -> bool:
        # The script ends only once two reads in a row have failed.
        if not (tmp_path / "started").exists() or (tmp_path / "seen").exists():
            return False
        if lock.failed:
            (tmp_path / "seen").touch()
        return True

    env.lock = lock = _BlinkingLock(env, down)
    rb = _book(Stage("go", Reversibility.IRREVERSIBLE),
               ScriptStage("work.py", shell="python", base=tmp_path))
    result = _run(env, rb)
    assert result.outcome is RunOutcome.SUCCEEDED, result.message
    assert lock.failed == 2  # the read really did fail while it ran


def test_a_script_is_stopped_on_time_while_the_store_hangs(tmp_path: Path) -> None:
    _write(tmp_path, "work.py", "import time\ntime.sleep(300)\n")
    env = Env()
    stopped = threading.Event()
    waited: list[bool] = []

    class Hangs(FencedLock):
        def is_held(self, lease: Lease) -> bool:
            if threading.current_thread().name == "script-lease-watch":
                env.clock.advance(TTL)  # the lease runs out while this hangs
                # It hangs until the script has been stopped, so a stop that
                # waits for this read never comes.
                waited.append(stopped.wait(60))
            return super().is_held(lease)

    class Tells(ScriptStage):
        def act(self, ctx: StageContext) -> None:
            try:
                super().act(ctx)
            finally:
                stopped.set()

    env.lock = Hangs(env.lock_store, env.clock)
    rb = _book(Stage("go"), Tells("work.py", shell="python", base=tmp_path))
    assert _run(env, rb).outcome is RunOutcome.LEASE_LOST
    _wait_until(lambda: bool(waited))
    assert waited == [True]


# A program that a script starts. It listens on a port, which it writes down, so
# whether it is alive is a yes or a no: the system answers for it even when this
# computer is too busy to let it run. It ends when told "stop", or by itself in
# the end, so a test that fails leaves nothing behind.
_CHILD = """\
import os, pathlib, socket, sys
port = pathlib.Path(sys.argv[1])
with socket.create_server(("127.0.0.1", 0)) as server:
    server.settimeout(300)
    new = port.with_suffix(".new")
    new.write_text(str(server.getsockname()[1]))
    os.replace(new, port)
    said = b""
    while said != b"stop":
        caller, _ = server.accept()
        with caller:
            said = caller.recv(16)
"""


def _parent(folder: Path) -> Path:
    """Write `parent.py`, which runs the child and waits for it. Returns the file
    that the child's port will be in."""
    _write(folder, "child.py", _CHILD)
    _write(folder, "parent.py", "import pathlib, subprocess, sys\n"
           "here = pathlib.Path(sys.argv[0]).parent\n"
           "subprocess.run([sys.executable, str(here / 'child.py'),\n"
           "                str(here / 'port')])\n")
    return folder / "port"


def _is_alive(port: Path, say: bytes = b"") -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port.read_text())), timeout=30) as call:
            call.sendall(say)
        return True
    except ConnectionError:
        return False


def _assert_stopped(port: Path) -> None:
    assert port.exists(), "it never ran, so this proves nothing"
    # Windows ends a job's programs a moment after it is asked to. One that was
    # missed would go on for minutes.
    until = time.monotonic() + 20
    while _is_alive(port):
        assert time.monotonic() < until, "it is still running"
        time.sleep(0.05)


def test_a_timeout_also_stops_what_the_script_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _parent(tmp_path)
    _time_is_up_once(monkeypatch, port.exists)
    rb = _book(Stage("go"), ScriptStage("parent.py", shell="python", timeout=_LONG,
                                        base=tmp_path))
    result = _run(Env(), rb)
    assert result.outcome is RunOutcome.INDETERMINATE
    assert "was stopped" in (result.message or "")
    _assert_stopped(port)


def test_a_bash_timeout_also_stops_what_the_script_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _has("bash"):
        pytest.skip("bash is not installed")
    port = _parent(tmp_path)
    _time_is_up_once(monkeypatch, port.exists)
    _write(tmp_path, "run.sh", '"$1" "$2" "$3"\necho never\n')
    rb = _book(Stage("go"), ScriptStage(
        "run.sh", shell="bash", timeout=_LONG, base=tmp_path,
        args=(sys.executable, str(tmp_path / "child.py"), str(port))))
    assert _run(Env(), rb).outcome is RunOutcome.INDETERMINATE
    _assert_stopped(port)


def test_a_program_left_behind_by_a_finished_script_is_left_alone(tmp_path: Path) -> None:
    port = tmp_path / "port"
    _write(tmp_path, "child.py", _CHILD)
    _write(tmp_path, "parent.py", "import pathlib, subprocess, sys, time\n"
           "here = pathlib.Path(sys.argv[0]).parent\n"
           "null = subprocess.DEVNULL\n"
           "subprocess.Popen([sys.executable, str(here / 'child.py'),\n"
           "                  str(here / 'port')], stdout=null, stderr=null)\n"
           "while not (here / 'port').exists(): time.sleep(0.05)\n")
    rb = _book(Stage("go"), ScriptStage("parent.py", shell="python", base=tmp_path))
    assert _run(Env(), rb).outcome is RunOutcome.SUCCEEDED
    assert _is_alive(port, b"stop")


@pytest.mark.skipif(os.name == "nt", reason="process groups are a POSIX thing")
@pytest.mark.parametrize("line", ['timeout 300 "$1" "$2" "$3"', 'set -m; "$1" "$2" "$3"'])
def test_a_program_in_a_group_of_its_own_is_stopped_too(
    line: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _parent(tmp_path)
    _time_is_up_once(monkeypatch, port.exists)
    _write(tmp_path, "run.sh", f"{line}\necho never\n")
    rb = _book(Stage("go"), ScriptStage(
        "run.sh", shell="bash", timeout=_LONG, base=tmp_path,
        args=(sys.executable, str(tmp_path / "child.py"), str(port))))
    assert _run(Env(), rb).outcome is RunOutcome.INDETERMINATE
    _assert_stopped(port)


@pytest.mark.skipif(os.name != "nt", reason="job objects are a Windows thing")
def test_nothing_starts_before_the_program_is_in_its_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _parent(tmp_path)
    early: list[bool] = []

    class Slow(processtree._Others):
        """Puts the program in its job late. One that is already running would
        use the time to start its child, outside the job."""

        def __init__(self, process: subprocess.Popen[bytes]) -> None:
            until = time.monotonic() + 3
            while not port.exists() and time.monotonic() < until:
                time.sleep(0.02)
            early.append(port.exists())
            super().__init__(process)

    monkeypatch.setattr(processtree, "_Others", Slow)
    tree = ProcessTree(["cmd", "/c", sys.executable, str(tmp_path / "child.py"),
                        str(port)], cwd=None, env=os.environ)
    try:
        _wait_until(port.exists)
    finally:
        tree.kill()
    assert early == [False]
    _assert_stopped(port)


def test_a_script_is_stopped_when_a_helper_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _parent(tmp_path)

    def no_thread(ctx: StageContext) -> None:
        _wait_until(port.exists)
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr("astromech.scripts._LeaseWatch", no_thread)
    rb = _book(Stage("go"), ScriptStage("parent.py", shell="python", base=tmp_path))
    result = _run(Env(), rb)
    assert result.outcome is RunOutcome.INDETERMINATE
    assert "can't start new thread" in (result.message or "")
    _assert_stopped(port)


@pytest.mark.skipif(os.name != "nt", reason="job objects are a Windows thing")
def test_killing_a_job_waits_until_it_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted = [2, 1, 0]
    monkeypatch.setattr(processtree._Others, "_count", lambda self: counted.pop(0))
    tree = ProcessTree([sys.executable, "-c", ""], cwd=None, env=os.environ)
    tree.kill()
    assert counted == []


def test_nothing_is_left_when_a_kill_is_over(tmp_path: Path) -> None:
    port = _parent(tmp_path)
    tree = ProcessTree([sys.executable, str(tmp_path / "parent.py")], cwd=None,
                       env=os.environ)
    others = tree._others
    # mypy sees only one of the two systems' versions.
    count = getattr(others, "_count", None) or (lambda: len(getattr(others, "_members")()))
    try:
        _wait_until(port.exists)
        assert count() >= 2
    finally:
        tree.kill()
    assert count() == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
class TestStopSignals:
    def test_a_signal_is_held_until_it_is_asked_about(self) -> None:
        with StopSignals() as signals:
            signal.raise_signal(signal.SIGTERM)
            with pytest.raises(SystemExit) as told:
                signals.check()
            assert told.value.code == 128 + signal.SIGTERM
            # On the way out now: nothing more disturbs that.
            signal.raise_signal(signal.SIGTERM)
            signals.check()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL

    def test_one_nobody_asked_about_is_raised_at_the_end(self) -> None:
        reached = False
        with pytest.raises(KeyboardInterrupt):
            with StopSignals():
                signal.raise_signal(signal.SIGINT)
                reached = True
        assert reached
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler

    def test_an_ignored_signal_stays_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        hangup = getattr(signal, "SIGHUP")
        before = signal.signal(hangup, signal.SIG_IGN)  # as nohup does
        try:
            with StopSignals() as signals:
                signal.raise_signal(hangup)
                signals.check()
            assert signal.getsignal(hangup) is signal.SIG_IGN
        finally:
            signal.signal(hangup, before)

    def test_one_that_comes_during_a_kill_does_not_cut_it_short(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        port = _parent(tmp_path)
        _time_is_up_once(monkeypatch, port.exists)
        kill = processtree._Others.kill

        def interrupted(others: processtree._Others) -> None:
            signal.raise_signal(signal.SIGTERM)
            kill(others)

        monkeypatch.setattr(processtree._Others, "kill", interrupted)
        rb = _book(Stage("go"), ScriptStage("parent.py", shell="python",
                                            timeout=_LONG, base=tmp_path))
        with pytest.raises(SystemExit):
            _run(Env(), rb)
        _assert_stopped(port)


def _start_astromech(folder: Path) -> subprocess.Popen[bytes]:
    """`parent.py` as a stage, in an Astromech of its own, once it is at work."""
    _write(folder, "main.py", "import sys\n"
           "from pathlib import Path\n"
           "from astromech.models import Stage\n"
           "from astromech.runner import Runbook\n"
           "from astromech.scripts import ScriptStage\n"
           "from astromech import processtree\n"
           "from tests.test_runner import Env\n"
           "processtree._TIDY_SECONDS = 60\n"
           "here = Path(sys.argv[0]).parent\n"
           "rb = Runbook('b', [(Stage('go'), ScriptStage(here / 'parent.py',\n"
           "                                             shell='python'))])\n"
           "Env().runner().run(rb, run_id='1', resource_id='r', started_by='t')\n")
    root = Path(__file__).parent.parent
    main = subprocess.Popen(
        [sys.executable, str(folder / "main.py")],
        env={**os.environ, "PYTHONPATH": f"{root / 'src'}{os.pathsep}{root}"},
        # A group of its own, with pytest outside it: the system throws Ctrl+Z
        # away for a group that nobody could wake again.
        process_group=0)
    try:
        _wait_until((folder / "port").exists)
    except BaseException:
        main.kill()
        raise
    return main


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGQUIT", "SIGINT"])
def test_ending_astromech_ends_the_script_and_what_it_started(
    name: str, tmp_path: Path,
) -> None:
    port = _parent(tmp_path)
    main = _start_astromech(tmp_path)
    try:
        main.send_signal(getattr(signal, name))
        assert main.wait(timeout=60) != 0
    finally:
        main.kill()
    _assert_stopped(port)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_a_script_may_tidy_up_when_astromech_is_told_to_stop(tmp_path: Path) -> None:
    _write(tmp_path, "parent.py", "import pathlib, signal, sys, time\n"
           "here = pathlib.Path(sys.argv[0]).parent\n"
           "def tidy(*_):\n"
           "    (here / 'tidied').touch()\n"
           "    sys.exit(1)\n"
           "signal.signal(signal.SIGTERM, tidy)\n"
           "(here / 'port').touch()\n"
           "time.sleep(300)\n")
    main = _start_astromech(tmp_path)
    try:
        main.terminate()
        assert main.wait(timeout=60) == 128 + signal.SIGTERM
    finally:
        main.kill()
    assert (tmp_path / "tidied").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_a_tool_run_by_a_plain_bash_script_may_tidy_up_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("astromech.processtree._TIDY_SECONDS", 60)
    # Bash without a trap ends at once; the tool it was running needs a second.
    _write(tmp_path, "tool.py", "import pathlib, signal, sys, time\n"
           "here = pathlib.Path(sys.argv[0]).parent\n"
           "def tidy(*_):\n"
           "    time.sleep(1)\n"
           "    (here / 'tidied').touch()\n"
           "    sys.exit(1)\n"
           "signal.signal(signal.SIGTERM, tidy)\n"
           "(here / 'ready').touch()\n"
           "time.sleep(300)\n")
    _write(tmp_path, "run.sh", '"$1" "$2"\necho never\n')
    tree = ProcessTree(["bash", str(tmp_path / "run.sh"), sys.executable,
                        str(tmp_path / "tool.py")], cwd=None, env=os.environ)
    try:
        _wait_until((tmp_path / "ready").exists)
    finally:
        tree.stop()
    assert (tmp_path / "tidied").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_a_tool_that_will_not_end_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("astromech.processtree._TIDY_SECONDS", 0.2)
    port = tmp_path / "port"
    _write(tmp_path, "child.py", "import signal\n"
           "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + _CHILD)
    tree = ProcessTree([sys.executable, str(tmp_path / "child.py"), str(port)],
                       cwd=None, env=os.environ)
    try:
        _wait_until(port.exists)
    finally:
        tree.stop()
    _assert_stopped(port)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_suspending_astromech_does_not_leave_the_script_unwatched(tmp_path: Path) -> None:
    _parent(tmp_path)
    main = _start_astromech(tmp_path)
    try:
        main.send_signal(getattr(signal, "SIGTSTP"))
        time.sleep(0.5)
        look = getattr(os, "WNOHANG") | getattr(os, "WUNTRACED")
        assert os.waitpid(main.pid, look) == (0, 0)  # not suspended
        main.terminate()
        main.wait(timeout=60)
    finally:
        main.kill()


# --------------------------------------------------------------------------- #
# The version pin, and scripts that never start
# --------------------------------------------------------------------------- #


def test_editing_a_script_after_a_run_began_stops_the_run(tmp_path: Path) -> None:
    _write(tmp_path, "step.py", "print('v1')\n")
    stage = Stage("go", gated=True)
    env = Env()
    first = _book(stage, ScriptStage("step.py", shell="python", base=tmp_path))
    assert _run(env, first).outcome is RunOutcome.WAITING_FOR_APPROVAL

    _write(tmp_path, "step.py", "print('v2')\n")
    _approve(env, first, "go")
    second = _book(stage, ScriptStage("step.py", shell="python", base=tmp_path))
    result = _run(env, second)
    assert result.outcome is RunOutcome.RUNBOOK_CHANGED
    assert "step.py changed" in (result.message or "")


def test_a_script_changed_after_pinning_is_refused_before_it_runs(tmp_path: Path) -> None:
    script = _write(tmp_path, "step.py", "print('v1')\n")
    rb = _book(Stage("go"), ScriptStage("step.py", shell="python", base=tmp_path))
    rb.version  # pinned now, as the Runner does when the run opens
    script.write_text("raise SystemExit('swapped in')\n", encoding="utf-8")
    result = _run(Env(), rb)
    assert result.outcome is RunOutcome.FAILED
    assert "changed after the runbook was pinned" in (result.message or "")
    assert "safe to re-run" in (result.message or "")


def test_a_missing_interpreter_is_safe_to_re_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "step.sh", "echo hi\n")
    monkeypatch.setenv("ASTROMECH_SHELL_BASH", str(tmp_path / "no-such-bash"))
    rb = _book(Stage("go", Reversibility.IRREVERSIBLE),
               ScriptStage("step.sh", shell="bash", base=tmp_path))
    env = Env()
    result = _run(env, rb)
    assert result.outcome is RunOutcome.FAILED
    assert "safe to re-run" in (result.message or "")


def test_a_missing_script_is_reported_when_the_runbook_is_pinned(tmp_path: Path) -> None:
    rb = _book(Stage("go"), ScriptStage("nope.py", shell="python", base=tmp_path))
    with pytest.raises(FileNotFoundError):
        rb.version


def test_relative_paths_are_taken_from_the_declaring_module() -> None:
    stage = ScriptStage("scripts/python/get_key.py", shell="python")
    assert stage.script == (Path(__file__).parent / "scripts/python/get_key.py").resolve()


def test_python_scripts_run_on_the_same_python() -> None:
    assert find_interpreter("python") == sys.executable


@pytest.mark.skipif(os.name != "nt" or shutil.which("git") is None,
                    reason="Windows with Git for Windows only")
def test_bash_on_windows_is_git_bash_not_wsl() -> None:
    assert "system32" not in find_interpreter("bash").lower()


# --------------------------------------------------------------------------- #
# The busy check ("is the resource in the middle of a change?")
# --------------------------------------------------------------------------- #


def _busy_stage(folder: Path, body: str) -> tuple[ScriptStage, StageContext]:
    """A stage whose busy check is a script with `body`, pinned as the Runner
    would pin it, plus a stage context to call it with."""
    _write(folder, "go.py", "print('go')\n")
    _write(folder, "busy.py", body)
    stage = Stage("go", Reversibility.IRREVERSIBLE)
    handler = ScriptStage("go.py", shell="python", busy_check="busy.py", base=folder)
    # Working out the version pins the scripts, as a real run does first.
    _book(stage, handler).version
    ctx = StageContext(runbook_id="scripts", run_id="1", resource_id=RESOURCE,
                       stage=stage, parameters={}, fencing_token=1, _guard=lambda: None)
    return handler, ctx


@pytest.mark.parametrize("printed,expected", [
    ("busy", True), ("idle", False),
    # Only the last non-empty line counts, in any case.
    ("looking at the account\\nBUSY\\n", True), ("Idle\\n\\n", False),
])
def test_a_busy_check_answers_busy_or_idle(
    tmp_path: Path, printed: str, expected: bool,
) -> None:
    handler, ctx = _busy_stage(tmp_path, f"print('{printed}')\n")
    assert handler.busy(ctx) is expected
    # stage_busy is what the Runner calls: same answer.
    assert stage_busy(handler, ctx) is expected


def test_a_stage_with_no_busy_check_cannot_tell(tmp_path: Path) -> None:
    _write(tmp_path, "go.py", "print('go')\n")
    handler = ScriptStage("go.py", shell="python", base=tmp_path)
    stage = Stage("go")
    _book(stage, handler).version
    ctx = StageContext(runbook_id="scripts", run_id="1", resource_id=RESOURCE,
                       stage=stage, parameters={}, fencing_token=1, _guard=lambda: None)
    assert handler.busy(ctx) is None  # not "idle": it simply does not know


def test_a_busy_check_that_says_something_else_is_an_error(tmp_path: Path) -> None:
    handler, ctx = _busy_stage(tmp_path, "print('Updating')\n")
    with pytest.raises(CheckFailed, match="must print busy or idle"):
        handler.busy(ctx)


def test_a_busy_check_that_fails_is_an_error(tmp_path: Path) -> None:
    handler, ctx = _busy_stage(
        tmp_path, "import sys\nsys.exit('cannot read the account')\n")
    with pytest.raises(CheckFailed, match="cannot read the account"):
        handler.busy(ctx)


def test_the_busy_check_is_pinned_with_the_runbook(tmp_path: Path) -> None:
    handler, ctx = _busy_stage(tmp_path, "print('idle')\n")
    assert tmp_path / "busy.py" in handler.pinned_sources()
    # Edited after pinning: refused before it runs, like any other script.
    handler.pinned_sources()
    (tmp_path / "busy.py").write_text("print('busy')\n", encoding="utf-8")
    with pytest.raises(ScriptPinError):
        handler.busy(ctx)
