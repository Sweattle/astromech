"""Live progress: what a run says about its stages while it goes.

The Runner tells a progress callback about each stage (started, completed,
skipped, waiting, failed, stopped). The command line turns that into log lines,
and into Azure DevOps groups, sections and task.setprogress in a pipeline. A
script stage that goes quiet gets a "still running" heartbeat line.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from astromech.approvals import Approval
from astromech.audit import AuditEmitter
from astromech.models import Stage
from astromech.operations import ProviderTerminalFailure
from astromech.runner import (
    RunOutcome,
    Runbook,
    Runner,
    StageEvent,
    StageEventKind,
    format_duration,
)
from astromech.scripts import ScriptStage
from tests import cli_runbook
from tests.test_cli import Env as CliEnv
from tests.test_runner import TTL, Env

RB = "tests.cli_runbook:deploy"  # prep, apply (gated), cleanup


@pytest.fixture(autouse=True)
def _fresh_runbook() -> Iterator[None]:
    # cli_runbook keeps its world in module globals; start every test clean.
    cli_runbook.reset()
    yield
    cli_runbook.reset()


def _runner(env: Env, events: list[StageEvent]) -> Runner:
    """The test Env's runner, with a progress callback that keeps every event."""
    return Runner(
        lock=env.lock, ledger=env.ledger, runs=env.runs, approvals=env.approvals,
        audit=AuditEmitter(env.sink, env.clock), audit_reader=env.sink, clock=env.clock,
        workload_identity="test-worker", lease_ttl=TTL, progress=events.append,
    )


def _kinds(events: list[StageEvent]) -> list[tuple[str, str]]:
    """(stage, kind) pairs: the shape of a run's progress, without timings."""
    return [(e.stage.value, e.kind.value) for e in events]


# --------------------------------------------------------------------------- #
# The Runner's events
# --------------------------------------------------------------------------- #


def test_the_runner_reports_each_stage_as_it_goes() -> None:
    env = Env()
    events: list[StageEvent] = []
    rb = cli_runbook.deploy

    # First run: prep runs, then the run stops at the gate on apply.
    result = _runner(env, events).run(rb, run_id="1", resource_id="r",
                                      started_by="t")
    assert result.outcome is RunOutcome.WAITING_FOR_APPROVAL
    assert _kinds(events) == [
        ("prep", "started"), ("prep", "completed"), ("apply", "waiting"),
    ]
    assert [(e.number, e.total) for e in events] == [(1, 3), (1, 3), (2, 3)]
    assert events[1].finished == 1 and events[1].seconds is not None
    assert events[2].seconds is None  # a gate never started, so no timing

    # After approval: prep was done on the first run, so it is skipped.
    env.approvals.record(rb.definition, "1",
                         Approval("apply", approved_by="alice", reference="CHG-1"))
    events.clear()
    result = _runner(env, events).run(rb, run_id="1", resource_id="r",
                                      started_by="t")
    assert result.outcome is RunOutcome.SUCCEEDED
    assert _kinds(events) == [
        ("prep", "skipped"),
        ("apply", "started"), ("apply", "completed"),
        ("cleanup", "started"), ("cleanup", "completed"),
    ]
    assert events[-1].finished == 3


def test_a_failing_stage_is_reported_as_failed_with_its_reason() -> None:
    env = Env()
    events: list[StageEvent] = []
    # A ProviderTerminalFailure from act is a clean failure, not an unknown one.
    cli_runbook.ERRORS["prep"] = ProviderTerminalFailure("disk full")
    result = _runner(env, events).run(cli_runbook.deploy, run_id="1",
                                      resource_id="r", started_by="t")
    assert result.outcome is RunOutcome.FAILED
    assert _kinds(events) == [("prep", "started"), ("prep", "failed")]
    assert events[-1].message is not None and "disk full" in events[-1].message


def test_an_unexpected_error_is_reported_as_stopped() -> None:
    env = Env()
    events: list[StageEvent] = []
    cli_runbook.ERRORS["prep"] = RuntimeError("boom")
    result = _runner(env, events).run(cli_runbook.deploy, run_id="1",
                                      resource_id="r", started_by="t")
    assert result.outcome is RunOutcome.INDETERMINATE
    assert _kinds(events) == [("prep", "started"), ("prep", "stopped")]


def test_a_broken_progress_callback_never_stops_the_run() -> None:
    env = Env()

    def broken(event: StageEvent) -> None:
        raise OSError("console gone")

    runner = Runner(
        lock=env.lock, ledger=env.ledger, runs=env.runs, approvals=env.approvals,
        audit=AuditEmitter(env.sink, env.clock), clock=env.clock, workload_identity="w",
        lease_ttl=TTL, progress=broken,
    )
    result = runner.run(cli_runbook.deploy, run_id="1", resource_id="r",
                        started_by="t")
    assert result.outcome is RunOutcome.WAITING_FOR_APPROVAL


@pytest.mark.parametrize("seconds, text", [
    (4.24, "4.2s"), (59.9, "59.9s"), (185, "3m05s"), (3720, "1h02m"),
])
def test_durations_read_at_a_glance(seconds: float, text: str) -> None:
    assert format_duration(seconds) == text


# --------------------------------------------------------------------------- #
# What the command line prints
# --------------------------------------------------------------------------- #


def _cli_run(env: CliEnv, *extra: str) -> tuple[int, str]:
    return env.cli("run", "--runbook", RB, "--run-id", "7", "--resource", "/res/db",
                   *extra)


def test_azure_devops_gets_groups_sections_and_progress_as_it_goes() -> None:
    code, text = _cli_run(CliEnv(), "--log-format", "azure-devops")
    assert code == 2
    lines = text.splitlines()
    # Stage lines come in order, before the end-of-run summary.
    start = lines.index("##[group]Stage 1 of 3: prep")
    assert lines[start + 1] == "##[endgroup]"
    assert lines[start + 2].startswith("##[section]Stage 1 of 3: prep done in ")
    assert lines[start + 3] == "##vso[task.setprogress value=33;]1 of 3 stages done"
    assert lines[start + 4] == "##[warning]Stage 2 of 3: apply is waiting for approval"
    assert lines.index("##[group]Run 7 of deploy: waiting-for-approval") > start + 4


def test_plain_output_says_the_same_without_logging_commands() -> None:
    code, text = _cli_run(CliEnv(), "--log-format", "plain")
    assert code == 2
    assert "Stage 1 of 3: prep started" in text
    assert "Stage 1 of 3: prep done in " in text
    assert "Stage 2 of 3: apply is waiting for approval" in text
    assert "##" not in text


def test_a_failed_stage_shows_as_an_error_line_at_once() -> None:
    cli_runbook.ERRORS["prep"] = ProviderTerminalFailure("disk full")
    code, text = _cli_run(CliEnv(), "--log-format", "azure-devops")
    assert code == 1
    assert "##[error]Stage 1 of 3: prep failed after " in text
    # The run summary still gets exactly one issue, from the end of the run.
    assert text.count("##vso[task.logissue type=error]") == 1


def test_json_output_has_no_progress_lines() -> None:
    code, text = _cli_run(CliEnv(), "--json")
    assert code == 2
    assert "Stage 1 of 3" not in text
    assert text.lstrip().startswith("{")


# --------------------------------------------------------------------------- #
# The heartbeat of a quiet script
# --------------------------------------------------------------------------- #


def _quiet_script(folder: Path) -> Path:
    """A script that prints one line, then says nothing for a few seconds,
    like `az` waiting on a failover."""
    path = folder / "quiet.py"
    path.write_text("import time\nprint('asking Azure')\ntime.sleep(3.5)\n",
                    encoding="utf-8")
    return path


def _script_run(stage: ScriptStage) -> RunOutcome:
    rb = Runbook("quiet", [(Stage("go"), stage)])
    return Env().runner().run(rb, run_id="1", resource_id="r",
                              started_by="t").outcome


@pytest.mark.io
def test_a_quiet_script_gets_still_running_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _quiet_script(tmp_path)
    stage = ScriptStage("quiet.py", shell="python", base=tmp_path, heartbeat=1)
    assert _script_run(stage) is RunOutcome.SUCCEEDED
    shown = capsys.readouterr().out
    assert "[go] asking Azure" in shown
    assert "[go] still running, " in shown and " elapsed" in shown


@pytest.mark.io
def test_the_heartbeat_can_be_turned_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _quiet_script(tmp_path)
    stage = ScriptStage("quiet.py", shell="python", base=tmp_path, heartbeat=None)
    assert _script_run(stage) is RunOutcome.SUCCEEDED
    assert "still running" not in capsys.readouterr().out


def test_the_heartbeat_must_be_positive(tmp_path: Path) -> None:
    _quiet_script(tmp_path)
    with pytest.raises(ValueError, match="heartbeat"):
        ScriptStage("quiet.py", shell="python", base=tmp_path, heartbeat=0)
