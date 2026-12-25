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
import sys
from pathlib import Path

import pytest

from astromech.approvals import Approval
from astromech.models import Reversibility, Stage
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
from tests.test_runner import Env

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


def _sleeper(folder: Path) -> Path:
    _write(folder, "slow.py", "import pathlib, sys, time\n"
           "c = pathlib.Path(sys.argv[0]).parent / 'runs.txt'\n"
           "c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1))\n"
           "time.sleep(30)\n")
    return folder / "runs.txt"


def test_an_irreversible_script_that_times_out_is_never_run_again(tmp_path: Path) -> None:
    runs = _sleeper(tmp_path)
    rb = _book(Stage("go", Reversibility.IRREVERSIBLE),
               ScriptStage("slow.py", shell="python", timeout=1.5, base=tmp_path))
    env = Env()
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE
    assert "timeout" in (first.message or "")
    again = _run(env, rb)
    assert again.outcome is RunOutcome.INDETERMINATE
    assert runs.read_text() == "1"


def test_a_reversible_script_that_times_out_is_run_again(tmp_path: Path) -> None:
    runs = _sleeper(tmp_path)
    rb = _book(Stage("go"), ScriptStage("slow.py", shell="python", timeout=1.5,
                                        base=tmp_path))
    env = Env()
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    assert runs.read_text() == "2"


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
