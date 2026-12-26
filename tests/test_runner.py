"""End-to-end tests for the Runner over in-memory stores.

Each test builds a "world" (shared stores + clock). A second `Runner` over the
same world plays the part of a re-run, or of another worker.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from astromech.approvals import ApprovalLog
from astromech.audit import AuditEmitter
from astromech.ledger import OperationLedger
from astromech.locking import FencedLock, Lease
from astromech.models import Parameter, OperationState, Reversibility, Stage
from astromech.operations import (
    ARM_OPERATION,
    LongRunningOperation,
    OperationStatus,
    PreIssuanceFailure,
    Progress,
    saved_operation_url,
)
from astromech.versioning import runbook_version
from astromech.runner import (
    ParameterError,
    RunOutcome,
    Runbook,
    Runner,
    RunResult,
    StageContext,
    stage_busy,
)
from astromech.approvals import Approval, Repin
from astromech.runs import RunLog, RunMismatchError, RunState
from tests.doubles import (
    FakeClock,
    FakeLRO,
    FlakyAuditSink,
    InMemoryApprovalStore,
    InMemoryAuditSink,
    InMemoryLedgerStore,
    InMemoryLockStore,
    InMemoryRunStore,
)

PREP = Stage("prep")
APPLY = Stage("apply", Reversibility.IRREVERSIBLE, gated=True)
CLEANUP = Stage("cleanup")
RESOURCE = "/subscriptions/0/things/db"
TTL = timedelta(minutes=5)


class Crash(BaseException):
    """Simulates the worker process dying (not caught by the Runner)."""


@dataclass
class World:
    """Fake target system: a dict of state per stage."""

    state: dict[str, str] = field(default_factory=dict)
    acts: dict[str, int] = field(default_factory=dict)


class SetState:
    """A plain stage: `act` sets the world to `value`."""

    def __init__(self, world: World, key: str, value: str = "done") -> None:
        self.world = world
        self.key = key
        self.value = value
        self.act_error: BaseException | None = None
        self.crash_after_act = False
        self.on_observe: list[object] = []

    def observe(self, ctx: StageContext) -> str:
        if self.on_observe:
            hook = self.on_observe.pop(0)
            if callable(hook):
                hook()
        return self.world.state.get(self.key, "unset")

    def desired(self, ctx: StageContext) -> str | None:
        return self.value

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        self.world.acts[self.key] = self.world.acts.get(self.key, 0) + 1
        if self.act_error is not None:
            raise self.act_error
        self.world.state[self.key] = self.value
        if self.crash_after_act:
            self.crash_after_act = False
            raise Crash()
        return None


class Env:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.lock_store = InMemoryLockStore()
        self.ledger_store = InMemoryLedgerStore()
        self.run_store = InMemoryRunStore()
        self.sink = InMemoryAuditSink()
        self.lock = FencedLock(self.lock_store, self.clock)
        self.ledger = OperationLedger(self.ledger_store, self.clock)
        self.runs = RunLog(self.run_store, self.clock)
        self.approvals = ApprovalLog(InMemoryApprovalStore(), self.clock)

    def runner(self) -> Runner:
        return Runner(
            lock=self.lock,
            ledger=self.ledger,
            runs=self.runs,
            approvals=self.approvals,
            audit=AuditEmitter(self.sink, self.clock),
            audit_reader=self.sink,
            clock=self.clock,
            workload_identity="test-worker",
            lease_ttl=TTL,
        )

    def actions(self) -> list[str]:
        return [r.action for r in self.sink.records]


def test_a_runbook_keeps_its_declared_parameters_in_order() -> None:
    declared = [
        Parameter("name", "Who.", required=True),
        Parameter("greeting", "What.", default=""),
        Parameter("note", "Else."),
    ]
    rb = Runbook("greet", [(PREP, SetState(World(), "prep"))], parameters=declared)
    assert [(i.name, i.description, i.required, i.default) for i in rb.parameters] == [
        ("name", "Who.", True, None),
        ("greeting", "What.", False, ""),
        ("note", "Else.", False, None),
    ]


def test_a_runbook_refuses_an_parameter_declared_twice() -> None:
    with pytest.raises(ValueError, match="twice"):
        Runbook("greet", [(PREP, SetState(World(), "prep"))],
                parameters=[Parameter("a", "A."), Parameter("a", "B.")])


def test_the_runner_refuses_parameters_before_opening_a_run() -> None:
    env = Env()
    rb = Runbook("greet", [(PREP, SetState(World(), "prep"))],
                 parameters=[Parameter("name", "Who.", required=True)])
    with pytest.raises(ParameterError, match="name"):
        env.runner().run(rb, run_id="1", resource_id=RESOURCE, started_by="p")
    assert env.runs.get("greet", "1") is None
    assert env.actions() == []


def test_a_runbook_without_parameters_has_the_same_fingerprint_as_before() -> None:
    rb = Runbook("deploy", [(PREP, SetState(World(), "prep"))])
    before = runbook_version(
        runbook_id="deploy", label=None,
        declaration=[("prep", "reversible", False, f"{__name__}.SetState")],
        modules=[__name__],
    )
    assert rb.version.fingerprint == before.fingerprint


def _runbook(world: World, *, apply_gated: bool = True) -> tuple[Runbook, dict[str, SetState]]:
    handlers = {
        "prep": SetState(world, "prep"),
        "apply": SetState(world, "apply", "applied"),
        "cleanup": SetState(world, "cleanup"),
    }
    apply_stage = APPLY if apply_gated else Stage("apply", Reversibility.IRREVERSIBLE)
    rb = Runbook("deploy", [
        (PREP, handlers["prep"]),
        (apply_stage, handlers["apply"]),
        (CLEANUP, handlers["cleanup"]),
    ])
    return rb, handlers


def _run(env: Env, rb: Runbook, **kw: object) -> "object":
    args: dict[str, object] = dict(run_id="42", resource_id=RESOURCE, started_by="pipeline")
    args.update(kw)
    return env.runner().run(rb, **args)  # type: ignore[arg-type]


def _approve(by: str = "alice") -> Approval:
    return Approval("apply", approved_by=by, reference="ADO-approval-7")


# --------------------------------------------------------------------------- #


def test_runs_every_stage_and_records_success() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world, apply_gated=False)
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="pipeline")

    assert result.outcome is RunOutcome.SUCCEEDED
    assert result.outcome.exit_code == 0
    assert world.state == {"prep": "done", "apply": "applied", "cleanup": "done"}
    assert result.run is not None and result.run.state is RunState.SUCCEEDED
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.state is RunState.SUCCEEDED
    for stage in (PREP, CLEANUP):
        assert env.ledger.stage_state("deploy", "42", stage, RESOURCE) is OperationState.COMPLETED
    # Every outcome is audited, start to finish.
    actions = env.actions()
    assert actions[0] == "run-started"
    assert actions[-1] == "run-succeeded"
    assert actions.count("stage-completed") == 3
    # The lease was released: someone else can take it straight away.
    env.lock.acquire(RESOURCE, TTL)


def test_gate_stops_the_run_until_an_approval_is_recorded() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world)
    runner = env.runner()

    first = runner.run(rb, run_id="42", resource_id=RESOURCE, started_by="pipeline")
    assert first.outcome is RunOutcome.WAITING_FOR_APPROVAL
    assert first.outcome.exit_code == 2
    assert first.stage == "apply"
    assert world.acts == {"prep": 1}  # apply never ran
    assert first.run is not None and first.run.state is RunState.WAITING_FOR_APPROVAL
    assert first.run.current_stage == "apply"

    env.approvals.record(rb.definition, "42", _approve())
    second = runner.run(rb, run_id="42", resource_id=RESOURCE, started_by="pipeline")
    assert second.outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}  # prep not repeated
    apply_done = [
        r for r in env.sink.records
        if r.action == "stage-completed" and r.stage == APPLY
    ]
    assert apply_done[0].human_identity == "alice"
    assert apply_done[0].approval_ref == "ADO-approval-7"
    # Nothing wrote approval-recorded at approval time here, so the runner
    # caught it up from the approvals store, marked as late.
    caught = [r for r in env.sink.records if r.action == "approval-recorded"]
    assert len(caught) == 1 and caught[0].human_identity == "alice"
    assert "recorded late" in (caught[0].after_state or "")


@pytest.mark.parametrize("needed", [False, True, None, "error"])
def test_a_gate_is_passed_over_only_if_its_handler_says_so(needed: object) -> None:
    class Sometimes(SetState):
        def approval_needed(self, ctx: StageContext) -> bool:
            if needed == "error":
                raise OSError("can't tell")
            return needed  # type: ignore[return-value]

    env, world = Env(), World()
    rb = Runbook("deploy", [(APPLY, Sometimes(world, "apply"))])
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="pipeline")
    assert world.acts == {}  # nobody approved it, so it never acts
    if needed is False:
        assert result.outcome is RunOutcome.SUCCEEDED
        assert any("(nothing to do)" in (r.after_state or "") for r in env.sink.records)
    else:
        assert result.outcome is RunOutcome.WAITING_FOR_APPROVAL


def test_a_pause_waits_for_the_stage_to_finish_and_lasts_until_the_next_run() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["prep"].on_observe = [lambda: env.runs.ask_pause("deploy", "42", "ann")]
    first = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert (first.outcome, first.stage) == (RunOutcome.PAUSED, "apply")
    assert first.outcome.exit_code == 6 and "ann asked for a pause" in str(first.message)
    assert world.acts == {"prep": 1}
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.state is RunState.PAUSED
    assert env.actions()[-1] == "run-paused"

    again = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}
    assert again.run is not None and again.run.pause_asked_by is None


def test_a_gate_comes_before_a_pause() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world)
    handlers["prep"].on_observe = [lambda: env.runs.ask_pause("deploy", "42", "ann")]
    first = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert first.outcome is RunOutcome.WAITING_FOR_APPROVAL
    env.approvals.record(rb.definition, "42", _approve())
    again = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.SUCCEEDED


def test_approving_an_ungated_stage_is_refused() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    with pytest.raises(ValueError):
        env.approvals.record(rb.definition, "42", Approval("prep", approved_by="alice"))


def test_the_first_approval_stands() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    first = env.approvals.record(rb.definition, "42", _approve("alice"))
    again = env.approvals.record(rb.definition, "42", _approve("mallory"))
    assert first.created and not again.created
    assert again.approval.approved_by == "alice"
    assert env.approvals.find("deploy", "42", "apply") == first.approval


# --------------------------------------------------------------------------- #
# The audit trail is caught up when a write fails
# --------------------------------------------------------------------------- #


def _flaky_env(*fail_on: str) -> Env:
    env = Env()
    env.sink = FlakyAuditSink(*fail_on)
    return env


def test_a_lost_completion_record_is_written_on_the_next_run() -> None:
    env, world = _flaky_env("stage-completed"), World()
    rb, _ = _runbook(world, apply_gated=False)

    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "audit record could not be written" in (first.message or "")  # type: ignore[attr-defined]
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.state is RunState.INDETERMINATE  # not a stale RUNNING
    assert world.acts == {"prep": 1}

    second = _run(env, rb)
    assert second.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}  # nothing done twice
    done = [r for r in env.sink.records if r.action == "stage-completed"]
    assert [r.stage.value for r in done if r.stage] == ["prep", "apply", "cleanup"]
    assert "recorded late" in (done[0].after_state or "")
    assert "recorded late" not in (done[1].after_state or "")


def test_an_irreversible_stage_is_never_repeated_to_fix_the_audit() -> None:
    env, world = _flaky_env("stage-completed"), World()
    rb = Runbook("deploy", [(Stage("apply", Reversibility.IRREVERSIBLE),
                             SetState(world, "apply", "applied"))])
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"apply": 1}
    assert env.actions().count("stage-completed") == 1


def test_a_lost_final_record_is_written_on_the_next_run() -> None:
    env, world = _flaky_env("run-succeeded"), World()
    rb, _ = _runbook(world, apply_gated=False)
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.state is RunState.INDETERMINATE
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert env.actions()[-1] == "run-succeeded"
    assert env.actions().count("stage-completed") == 3  # no duplicates
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}


def test_a_lost_intent_record_stops_before_acting_and_is_caught_up() -> None:
    env, world = _flaky_env("stage-intent-recorded"), World()
    rb, _ = _runbook(world, apply_gated=False)
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert world.acts == {}  # nothing acted without its intent on record
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    intents = [r for r in env.sink.records if r.action == "stage-intent-recorded"]
    assert [r.stage.value for r in intents if r.stage] == ["prep", "apply", "cleanup"]
    assert "recorded late" in (intents[0].after_state or "")


def test_an_unwritable_trail_at_the_start_does_nothing() -> None:
    env, world = _flaky_env("run-started"), World()
    rb, _ = _runbook(world, apply_gated=False)
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert world.acts == {}
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.state is RunState.INDETERMINATE
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]


def test_a_failed_stage_record_is_caught_up() -> None:
    from astromech.operations import ProviderTerminalFailure

    env, world = _flaky_env("stage-failed"), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["apply"].act_error = ProviderTerminalFailure("quota")
    first = _run(env, rb)
    assert first.outcome is RunOutcome.FAILED  # type: ignore[attr-defined]
    assert "audit record could not be written" in (first.message or "")  # type: ignore[attr-defined]
    assert _run(env, rb).outcome is RunOutcome.FAILED  # type: ignore[attr-defined]
    failed = [r for r in env.sink.records if r.action == "stage-failed"]
    assert len(failed) == 1 and "recorded late" in (failed[0].after_state or "")
    assert world.acts["apply"] == 1


def test_without_a_reader_a_failed_write_still_stops_the_run() -> None:
    env, world = _flaky_env("stage-completed"), World()
    rb, _ = _runbook(world, apply_gated=False)
    runner = Runner(lock=env.lock, ledger=env.ledger, runs=env.runs,
                    approvals=env.approvals, audit=AuditEmitter(env.sink, env.clock),
                    clock=env.clock, workload_identity="w", lease_ttl=TTL)
    result = runner.run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.INDETERMINATE


def test_rerun_of_a_finished_run_does_nothing() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world, apply_gated=False)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    again = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}


def test_crash_after_an_irreversible_act_never_acts_twice() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["apply"].crash_after_act = True

    with pytest.raises(Crash):
        env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    rec = env.ledger.lookup("deploy", "42", APPLY, RESOURCE)
    assert rec is not None and rec.state is OperationState.IN_PROGRESS

    env.clock.advance(TTL * 2)  # the dead worker's lease runs out
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.SUCCEEDED
    assert world.acts["apply"] == 1  # reconciled, not re-issued


def test_irreversible_step_with_unknown_outcome_waits_for_an_operator() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["apply"].act_error = TimeoutError("socket timed out")

    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.INDETERMINATE
    assert result.outcome.exit_code == 3
    assert result.message is not None and "operator" in result.message
    assert result.run is not None and result.run.last_error == result.message

    handlers["apply"].act_error = None
    again = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.INDETERMINATE
    assert world.acts["apply"] == 1  # never re-issued blindly


def test_reversible_step_with_unknown_outcome_is_retried_on_rerun() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["prep"].act_error = TimeoutError("blip")

    first = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert first.outcome is RunOutcome.INDETERMINATE
    assert first.stage == "prep"

    handlers["prep"].act_error = None
    second = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert second.outcome is RunOutcome.SUCCEEDED
    assert world.acts["prep"] == 2


def test_post_condition_failure_fails_the_run_and_stays_failed() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["prep"].value = "done"
    # act writes something other than what desired() asks for
    original_act = handlers["prep"].act

    def bad_act(ctx: StageContext) -> LongRunningOperation | None:
        original_act(ctx)
        world.state["prep"] = "half-done"
        return None

    handlers["prep"].act = bad_act  # type: ignore[method-assign]
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.FAILED
    assert result.outcome.exit_code == 1
    assert result.message is not None and "post-condition" in result.message
    assert "stage-failed" in env.actions()

    again = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.FAILED
    assert world.acts["prep"] == 1


def test_pre_issuance_failure_is_safe_to_rerun() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["apply"].act_error = PreIssuanceFailure("429 throttled")

    first = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert first.outcome is RunOutcome.FAILED
    assert first.message is not None and "safe to re-run" in first.message
    rec = env.ledger.lookup("deploy", "42", APPLY, RESOURCE)
    assert rec is not None and rec.state is OperationState.INTENDED

    handlers["apply"].act_error = None
    second = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert second.outcome is RunOutcome.SUCCEEDED


def test_busy_when_another_worker_holds_the_resource() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.lock.acquire(RESOURCE, TTL)
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.BUSY
    assert result.outcome.exit_code == 4
    assert world.acts == {}


def test_lease_lost_right_before_act_stops_and_hands_over_cleanly() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    other = FencedLock(env.lock_store, env.clock)

    def steal() -> None:
        env.clock.advance(TTL * 2)
        other.acquire(RESOURCE, TTL)

    # prep: 1st observe = pre-state for the intent, 2nd = just before act.
    handlers["prep"].on_observe = [None, steal]
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.LEASE_LOST
    assert world.acts == {}  # never acted without the lease
    rec = env.ledger.lookup("deploy", "42", PREP, RESOURCE)
    assert rec is not None and rec.state is OperationState.INTENDED  # not torn
    assert "lease-lost" in env.actions()

    env.clock.advance(TTL * 2)
    after = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert after.outcome is RunOutcome.SUCCEEDED
    assert world.acts["prep"] == 1


class _UnreadableLock(FencedLock):
    """A lock whose "still mine?" read fails on the looks numbered in `fail_on`."""

    def __init__(self, env: Env, *fail_on: int) -> None:
        super().__init__(env.lock_store, env.clock)
        self.fail_on = set(fail_on)
        self.looks = 0

    def is_held(self, lease: Lease) -> bool:
        self.looks += 1
        if self.looks in self.fail_on:
            raise ConnectionError("network blip")
        return super().is_held(lease)


def test_an_unreadable_lease_right_before_act_starts_nothing_and_strands_nothing() -> None:
    looks_before_act: list[int] = []

    class Counts(SetState):
        def act(self, ctx: StageContext) -> LongRunningOperation | None:
            looks_before_act.append(lock.looks)
            return super().act(ctx)

    # A run where nothing fails shows which look is the last one before act.
    apply = Stage("apply", Reversibility.IRREVERSIBLE)
    env = Env()
    env.lock = lock = _UnreadableLock(env)
    _run(env, Runbook("deploy", [(apply, Counts(World(), "apply"))]))

    env, world = Env(), World()
    env.lock = lock = _UnreadableLock(env, looks_before_act[0])
    rb = Runbook("deploy", [(apply, Counts(world, "apply"))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.FAILED  # type: ignore[attr-defined]
    assert "rejected before anything started (safe to re-run)" in (first.message or "")  # type: ignore[attr-defined]
    assert world.acts == {}
    assert env.ledger.stage_state("deploy", "42", apply, RESOURCE) is OperationState.INTENDED

    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"apply": 1}


def test_stage_policy_drift_is_refused() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")  # stops at gate

    changed = Runbook("deploy", [
        (Stage("prep", Reversibility.IRREVERSIBLE), SetState(world, "prep")),
        (APPLY, SetState(world, "apply")),
        (CLEANUP, SetState(world, "cleanup")),
    ])
    # The version pin sees the change first ...
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.RUNBOOK_CHANGED
    # ... and accepting the change does not let a recorded stage change policy.
    _accept(env, rb, changed)
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.FAILED
    assert result.stage == "prep"
    assert result.message is not None and "policy changed" in result.message


def test_reusing_a_run_id_with_different_parameters_is_refused() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p", parameters={"a": "1"})
    with pytest.raises(RunMismatchError):
        env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p",
                         parameters={"a": "2"})
    with pytest.raises(RunMismatchError):
        env.runner().run(rb, run_id="42", resource_id="/other", started_by="p",
                         parameters={"a": "1"})


class LroStage:
    """A stage whose act returns a poller, and which can resume one."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.acts = 0
        self.resumed: list[str] = []
        self.first_poller = FakeLRO(token="ct-1", timeout=True)

    def observe(self, ctx: StageContext) -> str:
        return self.world.state.get("lro", "unset")

    def desired(self, ctx: StageContext) -> str | None:
        return "done"

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        self.acts += 1
        return self.first_poller

    def resume(self, ctx: StageContext, continuation_token: str) -> LongRunningOperation:
        self.resumed.append(continuation_token)
        self.world.state["lro"] = "done"
        return FakeLRO(token=continuation_token)


def test_long_running_operation_is_reattached_not_reissued() -> None:
    env, world = Env(), World()
    stage = LroStage(world)
    rb = Runbook("lro", [(Stage("move", Reversibility.IRREVERSIBLE), stage)])

    first = env.runner().run(rb, run_id="1", resource_id=RESOURCE, started_by="p")
    assert first.outcome is RunOutcome.INDETERMINATE
    assert first.message is not None and "Re-run" in first.message

    second = env.runner().run(rb, run_id="1", resource_id=RESOURCE, started_by="p")
    assert second.outcome is RunOutcome.SUCCEEDED
    assert stage.acts == 1
    assert stage.resumed == ["ct-1"]


def test_two_runbooks_with_the_same_run_id_do_not_share_state() -> None:
    env, world = Env(), World()
    a = Runbook("deploy", [(PREP, SetState(world, "a"))])
    b = Runbook("rollback", [(PREP, SetState(world, "b"))])
    assert env.runner().run(a, run_id="42", resource_id=RESOURCE, started_by="p").outcome is RunOutcome.SUCCEEDED
    assert env.runner().run(b, run_id="42", resource_id=RESOURCE, started_by="p").outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"a": 1, "b": 1}


def test_runbook_rejects_duplicate_stage_ids() -> None:
    world = World()
    with pytest.raises(ValueError):
        Runbook("x", [(PREP, SetState(world, "a")), (PREP, SetState(world, "b"))])


def test_an_error_while_waiting_is_reported_with_its_reason_not_as_in_progress() -> None:
    env, world = Env(), World()
    stage = LroStage(world)
    stage.first_poller = FakeLRO(token="ct-1", status="gateway reset", fail=True)
    rb = Runbook("lro", [(Stage("move", Reversibility.IRREVERSIBLE), stage)])

    result = env.runner().run(rb, run_id="1", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.INDETERMINATE
    assert result.message is not None and "RuntimeError: gateway reset" in result.message
    assert result.run is not None and result.run.last_error == result.message
    rec = env.ledger.lookup("lro", "1", Stage("move", Reversibility.IRREVERSIBLE), RESOURCE)
    assert rec is not None and rec.last_error is not None
    assert "gateway reset" in rec.last_error
    audited = [r for r in env.sink.records if r.action == "stage-indeterminate"]
    assert audited and "gateway reset" in (audited[0].after_state or "")


def test_a_rerun_of_a_stuck_irreversible_step_still_says_why() -> None:
    env, world = Env(), World()
    rb, handlers = _runbook(world, apply_gated=False)
    handlers["apply"].act_error = TimeoutError("socket timed out")
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")

    handlers["apply"].act_error = None
    again = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.INDETERMINATE
    assert again.message is not None and "socket timed out" in again.message


# --------------------------------------------------------------------------- #
# The runbook version pin
# --------------------------------------------------------------------------- #


def _accept(env: Env, old: Runbook, new: Runbook, run_id: str = "42") -> Repin:
    """Record an approver's repin from `old`'s code to `new`'s."""
    return env.approvals.record_repin(old.runbook_id, run_id, Repin(
        old.version.fingerprint, new.version.fingerprint,
        approved_by="alice", reason="fix for the cleanup step",
    )).repin


def _v2(world: World, label: str = "2") -> tuple[Runbook, dict[str, SetState]]:
    """The same runbook as `_runbook`, as a later version of its code."""
    handlers = {
        "prep": SetState(world, "prep"),
        "apply": SetState(world, "apply", "applied"),
        "cleanup": SetState(world, "cleanup"),
    }
    return Runbook("deploy", [
        (PREP, handlers["prep"]), (APPLY, handlers["apply"]),
        (CLEANUP, handlers["cleanup"]),
    ], version=label), handlers


def test_a_new_run_is_pinned_to_the_runbook_version() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    result = _run(env, rb)
    stored = env.runs.get("deploy", "42")
    assert stored is not None
    assert stored.runbook_version == rb.version.fingerprint
    assert dict(stored.runbook_sources) == rb.version.manifest()
    assert result.run is not None and result.run.runbook_version == rb.version.fingerprint  # type: ignore[attr-defined]
    # Every audit record says which version it ran under.
    assert all(rb.version.fingerprint in r.request_claims for r in env.sink.records)


def test_resume_is_refused_when_the_runbook_changed() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")  # at the gate
    env.approvals.record(rb.definition, "42", _approve())
    before = env.runs.get("deploy", "42")
    assert before is not None

    changed, _ = _v2(world)
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.RUNBOOK_CHANGED
    assert result.outcome.exit_code == 5
    assert world.acts == {"prep": 1}  # apply was approved, but never ran
    assert result.message is not None
    assert "the stage declaration" not in result.message  # only the label differs
    assert rb.version.short in result.message and f"2 ({changed.version.short})" in result.message
    assert "astromech repin --run-id 42" in result.message
    # Nothing about the run moved: same state, same pin, same row version.
    after = env.runs.get("deploy", "42")
    assert after == before and after.state is RunState.WAITING_FOR_APPROVAL
    # It is audited, and the lease was given back.
    refused = [r for r in env.sink.records if r.action == "runbook-version-changed"]
    assert len(refused) == 1 and refused[0].before_state == rb.version.fingerprint
    assert "run-started" not in env.actions()[env.actions().index("runbook-version-changed"):]
    env.lock.release(env.lock.acquire(RESOURCE, TTL))

    # Putting the old code back resumes the run where it was.
    resumed = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert resumed.outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}


def test_a_changed_handler_class_is_a_changed_runbook() -> None:
    class OtherSetState(SetState):
        pass

    env, world = Env(), World()
    rb, _ = _runbook(world)
    _run(env, rb)
    swapped = Runbook("deploy", [
        (PREP, SetState(world, "prep")), (APPLY, OtherSetState(world, "apply")),
        (CLEANUP, SetState(world, "cleanup")),
    ])
    result = env.runner().run(swapped, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.RUNBOOK_CHANGED
    assert result.message is not None and "the stage declaration changed" in result.message


def test_a_repin_lets_the_run_continue_on_the_new_code() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    env.approvals.record(rb.definition, "42", _approve())
    changed, _ = _v2(world)
    assert _run(env, changed).outcome is RunOutcome.RUNBOOK_CHANGED  # type: ignore[attr-defined]

    _accept(env, rb, changed)
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"prep": 1, "apply": 1, "cleanup": 1}  # prep not repeated
    stored = env.runs.get("deploy", "42")
    assert stored is not None
    assert stored.runbook_version == changed.version.fingerprint
    assert stored.runbook_label == "2"
    moved = [r for r in env.sink.records if r.action == "runbook-repinned"]
    assert len(moved) == 1
    assert moved[0].human_identity == "alice"
    assert moved[0].approval_ref == "fix for the cleanup step"
    assert moved[0].before_state == rb.version.fingerprint
    # The repin itself is in the trail too (written late: nobody audited it here).
    assert "runbook-repin-recorded" in env.actions()
    # The old code is now the changed one.
    back = env.runner().run(rb, run_id="43", resource_id=RESOURCE, started_by="p")
    assert back.outcome is RunOutcome.WAITING_FOR_APPROVAL  # a new run: fine
    env2 = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert env2.outcome is RunOutcome.SUCCEEDED  # finished runs are not checked


def test_a_repin_accepts_exactly_one_change() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    v2, _ = _v2(world, "2")
    v3, _ = _v2(world, "3")
    _accept(env, rb, v2)
    # v3 is not what was accepted.
    assert _run(env, v3).outcome is RunOutcome.RUNBOOK_CHANGED  # type: ignore[attr-defined]
    # Nor does a repin for another run count.
    _accept(env, rb, v3, run_id="other")
    assert _run(env, v3).outcome is RunOutcome.RUNBOOK_CHANGED  # type: ignore[attr-defined]
    # v2 is.
    assert _run(env, v2).outcome is RunOutcome.WAITING_FOR_APPROVAL  # type: ignore[attr-defined]
    # Once moved to v2, the old acceptance does not let the original code back in.
    assert _run(env, rb).outcome is RunOutcome.RUNBOOK_CHANGED  # type: ignore[attr-defined]


def test_a_finished_run_is_never_checked() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world, apply_gated=False)
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    changed = Runbook("deploy", [(PREP, SetState(world, "prep"))], version="9")
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.SUCCEEDED
    assert "runbook-version-changed" not in env.actions()


def test_a_run_from_before_pins_takes_one_on_its_next_run() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runs.open(runbook_id="deploy", run_id="42", resource_id=RESOURCE,
                  parameters={}, started_by="p")  # no version: an old run
    result = env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.WAITING_FOR_APPROVAL
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.runbook_version == rb.version.fingerprint
    changed, _ = _v2(world)
    assert _run(env, changed, started_by="p").outcome is RunOutcome.RUNBOOK_CHANGED  # type: ignore[attr-defined]


def test_a_refusal_holds_even_if_it_cannot_be_audited() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    env.sink = FlakyAuditSink("runbook-version-changed")
    changed, _ = _v2(world)
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.RUNBOOK_CHANGED
    assert result.message is not None and "audit record could not be written" in result.message
    assert world.acts == {"prep": 1}


def test_the_pin_does_not_move_until_the_repin_is_audited() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    env.approvals.record(rb.definition, "42", _approve())
    changed, _ = _v2(world)
    _accept(env, rb, changed)
    good = env.sink
    env.sink = FlakyAuditSink("runbook-repinned")
    env.sink.records, env.sink._seq = good.records, good._seq

    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.INDETERMINATE
    assert world.acts == {"prep": 1}
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.runbook_version == rb.version.fingerprint

    again = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert again.outcome is RunOutcome.SUCCEEDED
    assert env.actions().count("runbook-repinned") == 1


def test_a_stale_worker_cannot_move_the_pin() -> None:
    env, world = Env(), World()
    rb, _ = _runbook(world)
    env.runner().run(rb, run_id="42", resource_id=RESOURCE, started_by="p")
    changed, _ = _v2(world)
    _accept(env, rb, changed)
    # A newer lease has already written the run.
    env.runs.set_state("deploy", "42", fencing_token=99, state=RunState.RUNNING,
                       current_stage="apply", last_error=None)
    result = env.runner().run(changed, run_id="42", resource_id=RESOURCE, started_by="p")
    assert result.outcome is RunOutcome.LEASE_LOST
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.runbook_version == rb.version.fingerprint


# --------------------------------------------------------------------------- #
# Saving the Azure operation URL (ctx.save_operation)
# --------------------------------------------------------------------------- #

OPERATION_URL = "https://management.azure.com/subscriptions/0/operations/abc?api-version=2024-11-15"


class StartsSlowly:
    """An irreversible stage shaped like a Cosmos DB failover: Azure accepts
    the request at once (and hands back an operation URL), then takes a long
    time to do the work. `act` saves the URL, then waits."""

    def __init__(self, world: World, *, url: str = OPERATION_URL,
                 die_while_waiting: bool = False) -> None:
        self.world = world
        self.url = url
        self.die_while_waiting = die_while_waiting

    def observe(self, ctx: StageContext) -> str:
        return self.world.state.get("region", "eastus")

    def desired(self, ctx: StageContext) -> str | None:
        return "westus"

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        self.world.acts["failover"] = self.world.acts.get("failover", 0) + 1
        # Azure said "202 Accepted": save where to ask about it, before waiting.
        ctx.save_operation(self.url)
        if self.die_while_waiting:
            # The worker dies during the wait. Azure has not finished, so the
            # world has not changed yet.
            raise Crash()
        self.world.state["region"] = "westus"  # the wait ended: Azure finished
        return None


FAILOVER = Stage("failover", Reversibility.IRREVERSIBLE)


def test_a_saved_operation_url_is_on_the_ledger_when_the_worker_dies() -> None:
    env, world = Env(), World()
    rb = Runbook("deploy", [(FAILOVER, StartsSlowly(world, die_while_waiting=True))])

    with pytest.raises(Crash):
        _run(env, rb)
    rec = env.ledger.lookup("deploy", "42", FAILOVER, RESOURCE)
    # Still IN_PROGRESS (nobody knows the result yet), but no longer empty
    # handed: the URL is there, marked with the shared prefix.
    assert rec is not None and rec.state is OperationState.IN_PROGRESS
    assert rec.lro_token == ARM_OPERATION + OPERATION_URL
    assert saved_operation_url(rec.lro_token) == OPERATION_URL
    # The URL stays in the ledger only: it is not copied into the audit trail.
    assert not any(OPERATION_URL in str(r) for r in env.sink.records)


def test_a_rerun_never_starts_an_accepted_step_again_and_keeps_the_url() -> None:
    env, world = Env(), World()
    rb = Runbook("deploy", [(FAILOVER, StartsSlowly(world, die_while_waiting=True))])
    with pytest.raises(Crash):
        _run(env, rb)
    env.clock.advance(TTL * 2)  # the dead worker's lease runs out

    # Azure is still working, so the check does not show the new region yet.
    again = _run(env, rb)
    assert again.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "accepted by Azure" in (again.message or "")  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}  # not started a second time
    rec = env.ledger.lookup("deploy", "42", FAILOVER, RESOURCE)
    assert rec is not None and saved_operation_url(rec.lro_token) == OPERATION_URL

    # Azure finishes. The next run sees the desired state and completes the
    # stage without acting.
    world.state["region"] = "westus"
    done = _run(env, rb)
    assert done.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_stage_that_saves_a_url_and_finishes_completes_as_usual() -> None:
    env, world = Env(), World()
    rb = Runbook("deploy", [(FAILOVER, StartsSlowly(world))])
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert env.ledger.stage_state("deploy", "42", FAILOVER, RESOURCE) is OperationState.COMPLETED


@pytest.mark.parametrize("bad", ["", "   ", "/subscriptions/0/operations/abc",
                                 "http://management.azure.com/x", "https://a b"])
def test_save_operation_refuses_anything_but_an_https_url(bad: str) -> None:
    env, world = Env(), World()
    rb = Runbook("deploy", [(FAILOVER, StartsSlowly(world, url=bad))])
    # The ValueError is raised inside act, after the stage was started, so the
    # run stops with the outcome unknown and nothing is saved as a handle.
    result = _run(env, rb)
    assert result.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "save_operation needs the https URL" in (result.message or "")  # type: ignore[attr-defined]
    rec = env.ledger.lookup("deploy", "42", FAILOVER, RESOURCE)
    assert rec is not None and rec.lro_token is None


def test_save_operation_outside_the_runner_says_so() -> None:
    ctx = StageContext(runbook_id="deploy", run_id="42", resource_id=RESOURCE,
                       stage=FAILOVER, parameters={}, fencing_token=1,
                       _guard=lambda: None)
    with pytest.raises(RuntimeError, match="only works while the Runner"):
        ctx.save_operation(OPERATION_URL)


# --------------------------------------------------------------------------- #
# The busy check (stage_busy)
# --------------------------------------------------------------------------- #


class WithBusy(SetState):
    """A plain stage that also has a busy check returning `answer`."""

    def __init__(self, world: World, answer: object) -> None:
        super().__init__(world, "apply")
        self.answer = answer

    def busy(self, ctx: StageContext) -> bool | None:
        return self.answer  # type: ignore[return-value]


def _ctx() -> StageContext:
    return StageContext(runbook_id="deploy", run_id="42", resource_id=RESOURCE,
                        stage=FAILOVER, parameters={}, fencing_token=1,
                        _guard=lambda: None)


def test_a_handler_without_a_busy_check_cannot_tell() -> None:
    # None means "cannot tell". It must never be read as "idle".
    assert stage_busy(SetState(World(), "apply"), _ctx()) is None


@pytest.mark.parametrize("answer", [True, False, None])
def test_stage_busy_passes_a_clear_answer_through(answer: bool | None) -> None:
    assert stage_busy(WithBusy(World(), answer), _ctx()) is answer


@pytest.mark.parametrize("answer", ["False", "busy", 0, 1])
def test_stage_busy_refuses_an_answer_that_is_not_a_bool(answer: object) -> None:
    # "False" is truthy in Python: reading it loosely would get it backwards.
    with pytest.raises(TypeError, match="must return True, False or None"):
        stage_busy(WithBusy(World(), answer), _ctx())


# --------------------------------------------------------------------------- #
# A rerun goes back to waiting for Azure (the restart gap)
# --------------------------------------------------------------------------- #

RUNNING = OperationStatus(Progress.RUNNING, "InProgress")
DONE = OperationStatus(Progress.SUCCEEDED)


class Failover:
    """A pretend Cosmos DB failover, with a pretend Azure behind it.

    `act` sends the request. What happens next is set per test:
      die        "before-save": the worker dies after sending, before the URL
                 is saved. "after-save": it dies during the wait.
                 None: `act` returns straight after saving and leaves the
                 waiting to the Runner.
      answers    what Azure says each time the saved URL is asked. When an
                 answer is SUCCEEDED the pretend account moves to westus, as
                 the real one would.
      busy_for   how many looks the account stays "Updating" for the busy
                 check (None: the stage has no busy check to give).
    """

    def __init__(self, world: World, *, die: str | None = "after-save",
                 answers: list[OperationStatus] | None = None,
                 busy_for: int | None = None, lands: bool = True) -> None:
        self.world = world
        self.die = die
        self.answers = list(answers or [])
        self.busy_for = busy_for
        self.lands = lands  # does the change arrive once Azure settles?
        self.polls = 0

    def observe(self, ctx: StageContext) -> str:
        return self.world.state.get("region", "eastus")

    def desired(self, ctx: StageContext) -> str | None:
        return "westus"

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        self.world.acts["failover"] = self.world.acts.get("failover", 0) + 1
        die, self.die = self.die, None  # only the first worker dies
        if die == "before-save":
            raise Crash()
        ctx.save_operation(OPERATION_URL)
        if die == "after-save":
            raise Crash()
        return None  # accepted: the Runner does the waiting

    def operation_status(self, ctx: StageContext, url: str) -> OperationStatus:
        assert url == OPERATION_URL
        self.polls += 1
        answer = self.answers.pop(0) if self.answers else RUNNING
        if answer.progress is Progress.SUCCEEDED:
            self.world.state["region"] = "westus"
        return answer

    def busy(self, ctx: StageContext) -> bool | None:
        if self.busy_for is None:
            return None
        if self.busy_for > 0:
            self.busy_for -= 1
            return True
        if self.lands:
            self.world.state["region"] = "westus"
        return False


def _waiting_runner(env: Env, minutes: float = 2) -> Runner:
    """A Runner that waits up to `minutes` for Azure, looking every 30 seconds.
    Its "sleep" just moves the fake clock on, so tests take no time."""
    return Runner(
        lock=env.lock, ledger=env.ledger, runs=env.runs, approvals=env.approvals,
        audit=AuditEmitter(env.sink, env.clock), audit_reader=env.sink,
        clock=env.clock, workload_identity="test-worker", lease_ttl=TTL,
        operation_wait=timedelta(minutes=minutes),
        operation_poll=timedelta(seconds=30),
        sleep=lambda seconds: env.clock.advance(timedelta(seconds=seconds)),
    )


def _go(env: Env, rb: Runbook, minutes: float = 2) -> "object":
    return _waiting_runner(env, minutes).run(
        rb, run_id="42", resource_id=RESOURCE, started_by="pipeline")


def _dead_worker(env: Env, rb: Runbook) -> None:
    """The first worker dies part way; its lease then runs out."""
    with pytest.raises(Crash):
        _go(env, rb)
    env.clock.advance(TTL * 2)


def test_a_rerun_polls_the_saved_url_and_finishes_when_azure_does() -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=[RUNNING, RUNNING, DONE])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)

    result = _go(env, rb)
    assert result.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}  # the failover was never sent twice
    assert handler.polls == 3             # asked, waited, asked, waited, asked
    assert env.ledger.stage_state("deploy", "42", FAILOVER, RESOURCE) is OperationState.COMPLETED


def test_a_rerun_that_runs_out_of_time_is_paused_not_indeterminate() -> None:
    env, world = Env(), World()
    handler = Failover(world)  # Azure keeps saying "InProgress"
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)

    result = _go(env, rb, minutes=2)
    assert result.outcome is RunOutcome.PAUSED  # type: ignore[attr-defined]
    assert result.outcome.exit_code == 6  # type: ignore[attr-defined]
    assert "still working" in (result.message or "")  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}
    # The run is still RUNNING and the stage still has its URL: nothing is
    # marked as needing a person.
    stored = env.runs.get("deploy", "42")
    assert stored is not None and stored.state is RunState.RUNNING
    rec = env.ledger.lookup("deploy", "42", FAILOVER, RESOURCE)
    assert rec is not None and rec.state is OperationState.IN_PROGRESS
    assert saved_operation_url(rec.lro_token) == OPERATION_URL
    assert "stage-still-running" in env.actions()
    assert env.actions()[-1] == "run-paused"

    # The next run carries on waiting, and Azure finishes this time.
    handler.answers = [RUNNING, DONE]
    again = _go(env, rb)
    assert again.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_rerun_fails_the_stage_when_azure_says_the_operation_failed() -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=[
        RUNNING, OperationStatus(Progress.FAILED, "Failed: Conflict: region offline")])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)

    result = _go(env, rb)
    assert result.outcome is RunOutcome.FAILED  # type: ignore[attr-defined]
    assert "operation-failed" in (result.message or "")  # type: ignore[attr-defined]
    assert "region offline" in (result.message or "")  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_azure_saying_succeeded_is_still_checked_against_the_world() -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=[DONE])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)
    # Azure says done, but the account ends up somewhere unexpected.
    handler.operation_status = (  # type: ignore[method-assign]
        lambda ctx, url: OperationStatus(Progress.SUCCEEDED))
    world.state["region"] = "northeurope"
    result = _go(env, rb)
    assert result.outcome is RunOutcome.FAILED  # type: ignore[attr-defined]
    assert "post-condition-failed" in (result.message or "")  # type: ignore[attr-defined]


def test_with_no_url_a_rerun_waits_while_the_account_is_busy() -> None:
    # The worker died between sending the request and saving the URL.
    env, world = Env(), World()
    handler = Failover(world, die="before-save", busy_for=2)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)
    rec = env.ledger.lookup("deploy", "42", FAILOVER, RESOURCE)
    assert rec is not None and rec.lro_token is None  # nothing was saved

    result = _go(env, rb)
    assert result.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}
    assert handler.polls == 0  # there was no URL to ask


def test_with_no_url_and_an_idle_account_a_person_still_decides() -> None:
    # The one case left for a person: nothing saved, Azure is not working on
    # anything, and the change is not there. "Never arrived" cannot be told
    # from "arrived and was refused", so it is not sent again.
    env, world = Env(), World()
    handler = Failover(world, die="before-save", busy_for=0, lands=False)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)

    result = _go(env, rb)
    assert result.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "Azure is not working on it now" in (result.message or "")  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


@pytest.mark.parametrize("answers", [
    [OperationStatus(Progress.GONE, "Azure no longer has the operation (HTTP 404)")] * 3,
    [OperationStatus(Progress.UNKNOWN, "not allowed to read it (HTTP 403)")] * 9,
], ids=["gone", "never readable"])
def test_an_unreadable_url_falls_back_to_the_busy_check(answers: list[OperationStatus]) -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=answers, busy_for=1)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)
    result = _go(env, rb)
    assert result.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_url_nobody_can_ask_about_still_needs_a_person() -> None:
    # A URL was saved, but the handler cannot poll it and has no busy check.
    env, world = Env(), World()
    rb = Runbook("deploy", [(FAILOVER, StartsSlowly(world, die_while_waiting=True))])
    _dead_worker(env, rb)
    result = _go(env, rb)
    assert result.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "accepted by Azure" in (result.message or "")  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_act_may_return_after_saving_and_leave_the_waiting_to_the_runner() -> None:
    # No crash at all: act sends the request, saves the URL and returns. The
    # Runner waits for Azure in the same run.
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING, RUNNING, DONE])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb)
    assert result.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1} and handler.polls == 3


THROTTLED = OperationStatus(Progress.UNKNOWN, "HTTP 503")
GONE = OperationStatus(Progress.GONE, "Azure no longer has the operation (HTTP 404)")


@pytest.mark.parametrize("answers", [
    [RUNNING, THROTTLED, RUNNING, DONE],
    [RUNNING, THROTTLED, THROTTLED, THROTTLED, THROTTLED, DONE],  # a longer outage
    [THROTTLED, RUNNING, DONE],                                   # the very first look
])
def test_an_unreadable_look_does_not_end_a_wait(answers: list[OperationStatus]) -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=answers)
    looks = len(answers)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb, minutes=10)
    assert result.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1} and handler.polls == looks


class NoGoal(Failover):
    """A failover that cannot say what it should lead to."""

    def desired(self, ctx: StageContext) -> str | None:
        return None


class Idle(Failover):
    """A failover whose busy check says "idle" although Azure is at work, as it
    may just after the request was accepted."""

    def busy(self, ctx: StageContext) -> bool | None:
        return False


class IdleNoGoal(Idle, NoGoal):
    pass


@pytest.mark.parametrize("kind", [Idle, IdleNoGoal])
@pytest.mark.parametrize("answers", [
    [RUNNING, THROTTLED, THROTTLED, THROTTLED, RUNNING, DONE],
    [THROTTLED, RUNNING, DONE],
])
def test_an_idle_resource_does_not_outweigh_a_url_that_could_not_be_asked(
    kind: type[Failover], answers: list[OperationStatus],
) -> None:
    env, world = Env(), World()
    handler = kind(world, die=None, answers=answers)
    looks = len(answers)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb, minutes=10).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert handler.polls == looks


def test_a_reversible_stage_is_not_sent_twice_because_the_resource_looks_idle() -> None:
    env, world = Env(), World()
    handler = Idle(world, answers=[RUNNING, THROTTLED, DONE])
    rb = Runbook("deploy", [(Stage("failover"), handler)])
    _dead_worker(env, rb)
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_reversible_stage_azure_was_working_on_is_not_sent_again_by_the_next_run() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None)  # "InProgress" until time is up
    rb = Runbook("deploy", [(Stage("failover"), handler)])
    assert _go(env, rb).outcome is RunOutcome.PAUSED  # type: ignore[attr-defined]
    handler.answers = [THROTTLED] * 3
    result = _go(env, rb)
    assert result.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "could not be asked how it went: HTTP 503" in (result.message or "")  # type: ignore[attr-defined]
    handler.answers = [DONE]
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


@pytest.mark.parametrize("kind", [Failover, NoGoal])
def test_a_url_that_could_never_be_asked_settles_nothing(kind: type[Failover]) -> None:
    env, world = Env(), World()
    handler = kind(world, die=None, answers=[THROTTLED] * 3)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb).outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert handler.polls == 3
    handler.answers = [DONE]
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]


@pytest.mark.parametrize("kind", [Failover, NoGoal])
def test_an_unreadable_first_look_with_no_time_left_settles_nothing(
    kind: type[Failover],
) -> None:
    env, world = Env(), World()
    handler = kind(world, die=None, answers=[THROTTLED])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb, minutes=0.25)  # less than one interval
    assert result.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "could not be asked how it went: HTTP 503" in (result.message or "")  # type: ignore[attr-defined]
    handler.answers = [DONE]
    assert _go(env, rb, minutes=0.25).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_an_operation_azure_forgets_part_way_is_settled_by_the_check() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING] + [GONE] * 9)
    ask = handler.operation_status

    def status(ctx: StageContext, url: str) -> OperationStatus:
        answer = ask(ctx, url)
        if answer is GONE:
            world.state["region"] = "westus"  # it had landed
        return answer

    handler.operation_status = status  # type: ignore[method-assign]
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb, minutes=60).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert handler.polls == 4  # not the whole hour


def test_a_handler_that_raises_when_asked_is_asked_again() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING, RUNNING, DONE])
    ask = handler.operation_status

    def status(ctx: StageContext, url: str) -> OperationStatus:
        answer = ask(ctx, url)
        if handler.polls == 2:
            raise ConnectionError("reset")
        return answer

    handler.operation_status = status  # type: ignore[method-assign]
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]


def test_a_busy_check_that_fails_with_the_url_does_not_end_the_wait() -> None:
    class BusyFails(Failover):
        def busy(self, ctx: StageContext) -> bool | None:
            raise ConnectionError("throttled")

    env, world = Env(), World()
    handler = BusyFails(world, die=None, answers=[RUNNING, THROTTLED, DONE])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]


@pytest.mark.parametrize("stage", [FAILOVER, Stage("failover")])
@pytest.mark.parametrize("no_goal", [False, True])
def test_a_forgotten_operation_is_not_settled_when_the_busy_check_fails(
    stage: Stage, no_goal: bool,
) -> None:
    class BusyBreaks(Failover):
        looks = 0

        def desired(self, ctx: StageContext) -> str | None:
            return None if no_goal else super().desired(ctx)

        def busy(self, ctx: StageContext) -> bool | None:
            self.looks += 1
            if self.looks == 1:
                return True
            raise PermissionError("HTTP 403 reading the resource")

    env, world = Env(), World()
    handler = BusyBreaks(world, die=None, answers=[RUNNING] + [GONE] * 9)
    rb = Runbook("deploy", [(stage, handler)])
    assert _go(env, rb, minutes=10).outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert _go(env, rb, minutes=10).outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_short_time_limit_does_not_pause_for_ever_on_a_forgotten_operation() -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=[GONE] * 9)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    _dead_worker(env, rb)
    assert _go(env, rb, minutes=0.9).outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]


def test_an_operation_status_that_is_not_one_is_refused() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None)
    handler.operation_status = lambda ctx, url: None  # type: ignore[method-assign, assignment, return-value]
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb)
    assert result.outcome is RunOutcome.INDETERMINATE  # type: ignore[attr-defined]
    assert "must return an OperationStatus" in (result.message or "")  # type: ignore[attr-defined]


def test_a_busy_check_that_stops_answering_does_not_end_the_wait() -> None:
    class Forgetful(Failover):
        looks: list[bool | None] = [True, None, True, False]

        def act(self, ctx: StageContext) -> LongRunningOperation | None:
            return None  # sent; Azure gave no URL

        def busy(self, ctx: StageContext) -> bool | None:
            answer = self.looks.pop(0)
            if answer is False:
                self.world.state["region"] = "westus"
            return answer

    env, world = Env(), World()
    rb = Runbook("deploy", [(FAILOVER, Forgetful(world))])
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]


def test_an_unreadable_lease_does_not_lose_the_url_azure_gave() -> None:
    class Blinks(Failover):
        def act(self, ctx: StageContext) -> LongRunningOperation | None:
            lock.fail_on = {lock.looks + 1}  # the check behind save_operation
            return super().act(ctx)

    env, world = Env(), World()
    env.lock = lock = _UnreadableLock(env)
    rb = Runbook("deploy", [(FAILOVER, Blinks(world, die=None, answers=[RUNNING, DONE]))])
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_an_unverifiable_stage_is_not_called_done_on_an_unreadable_look() -> None:
    env, world = Env(), World()
    handler = NoGoal(world, die=None, answers=[RUNNING, THROTTLED, RUNNING, DONE])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb, minutes=10).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert handler.polls == 4  # waited for Azure's own answer


@pytest.mark.parametrize("answers", [[RUNNING, THROTTLED, DONE], [THROTTLED, DONE]])
def test_a_reversible_stage_is_not_sent_twice_on_an_unreadable_look(
    answers: list[OperationStatus],
) -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=answers)
    rb = Runbook("deploy", [(Stage("failover"), handler)])  # reversible
    _dead_worker(env, rb)
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_wait_that_ends_unreadable_is_paused_and_says_so() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING] + [THROTTLED] * 9)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb)
    assert result.outcome is RunOutcome.PAUSED  # type: ignore[attr-defined]
    assert "could not be asked (HTTP 503)" in (result.message or "")  # type: ignore[attr-defined]
    handler.answers = [DONE]
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_url_that_never_answers_is_believed_after_a_few_looks() -> None:
    # Azure forgot the operation. Nothing said it was running, so the stage is
    # settled by its check, after a few looks and not after the whole hour.
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[GONE] * 9)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb, minutes=60)
    assert result.outcome is RunOutcome.FAILED  # type: ignore[attr-defined]
    assert "post-condition-failed" in (result.message or "")  # type: ignore[attr-defined]
    assert handler.polls == 3


def test_an_unreadable_lease_does_not_end_a_wait() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING, RUNNING, DONE])
    rb = Runbook("deploy", [(FAILOVER, handler)])
    env.lock = lock = _UnreadableLock(env)

    def fail_next_look() -> None:
        lock.fail_on = {lock.looks + 1}

    ask = handler.operation_status

    def status(ctx: StageContext, url: str) -> OperationStatus:
        answer = ask(ctx, url)
        if answer is RUNNING:
            fail_next_look()  # the pause right after this look
        return answer

    handler.operation_status = status  # type: ignore[method-assign]
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1} and handler.polls == 3


class _NoUrl(Failover):
    """Azure accepts the request but gives no URL to ask."""

    def act(self, ctx: StageContext) -> LongRunningOperation | None:
        self.world.acts["failover"] = self.world.acts.get("failover", 0) + 1
        return None


@pytest.mark.parametrize("make", [
    lambda world: Failover(world, die=None, answers=[RUNNING, DONE]),
    lambda world: _NoUrl(world, die=None, busy_for=2),
], ids=["with a URL", "without one"])
def test_no_single_unreadable_lease_strands_a_step(
    make: Callable[[World], Failover],
) -> None:
    look = 1
    while True:
        env, world = Env(), World()
        env.lock = lock = _UnreadableLock(env, look)
        rb = Runbook("deploy", [(FAILOVER, make(world))])
        first = _finish(env, rb)
        if lock.looks < look:
            break  # every look has had its turn
        if first.outcome is not RunOutcome.SUCCEEDED:
            assert "safe to re-run" in (first.message or ""), f"look {look}"
            assert world.acts == {}
            assert _finish(env, rb).outcome is RunOutcome.SUCCEEDED
        assert world.acts == {"failover": 1}, f"look {look}"
        look += 1
    assert look > 5


def _finish(env: Env, rb: Runbook, minutes: float = 2) -> RunResult:
    return _waiting_runner(env, minutes).run(
        rb, run_id="42", resource_id=RESOURCE, started_by="pipeline")


def _busy_says(*answers: bool | None | Exception) -> Any:
    """A busy check that gives these answers in turn, then the last one for good."""
    left = list(answers)

    def busy(ctx: StageContext) -> bool | None:
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return busy


OUT = ConnectionError("HTTP 429")


@pytest.mark.parametrize("die", [None, "before-save"])
def test_a_busy_check_that_fails_in_passing_does_not_end_the_wait(die: str | None) -> None:
    env, world = Env(), World()
    handler = _NoUrl(world, die=None) if die is None else Failover(world, die=die)
    says = _busy_says(True, OUT, OUT, True, OUT, False)

    def busy(ctx: StageContext) -> bool | None:
        answer: bool | None = says(ctx)
        if answer is False:
            world.state["region"] = "westus"
        return answer

    handler.busy = busy  # type: ignore[method-assign]
    rb = Runbook("deploy", [(FAILOVER, handler)])
    if die is not None:
        _dead_worker(env, rb)
    assert _finish(env, rb, minutes=10).outcome is RunOutcome.SUCCEEDED
    assert world.acts == {"failover": 1}


def test_a_busy_check_that_keeps_failing_ends_the_wait_unsettled() -> None:
    env, world = Env(), World()
    handler = _NoUrl(world, die=None)
    handler.busy = _busy_says(True, OUT)  # type: ignore[method-assign]
    result = _finish(env, Runbook("deploy", [(FAILOVER, handler)]), minutes=60)
    assert result.outcome is RunOutcome.INDETERMINATE
    assert "HTTP 429" in (result.message or "")


@pytest.mark.parametrize("looks_with", ["busy", "observe"])
def test_a_look_that_cannot_start_after_act_is_not_called_nothing_started(
    looks_with: str,
) -> None:
    # A check script whose interpreter has gone raises this. Before act it means
    # that nothing was started; after act it says nothing about act.
    cannot = PreIssuanceFailure("bash was not found")

    def fail_once_acted(ctx: StageContext) -> str:
        if world.acts:
            raise cannot
        return "eastus"

    env, world = Env(), World()
    handler = _NoUrl(world, die=None)
    if looks_with == "busy":
        handler.busy = _busy_says(True, cannot)  # type: ignore[method-assign]
    else:
        handler.observe = fail_once_acted  # type: ignore[method-assign]
    result = _finish(env, Runbook("deploy", [(FAILOVER, handler)]), minutes=60)
    assert result.outcome is RunOutcome.INDETERMINATE
    assert "bash was not found" in (result.message or "")
    assert "before anything started" not in (result.message or "")
    assert "stage-pre-issuance-failure" not in env.actions()


def test_a_busy_check_is_forgiven_afresh_once_the_url_has_answered() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[
        RUNNING, THROTTLED, THROTTLED, THROTTLED, RUNNING, GONE, GONE])
    says = _busy_says(True, OUT, OUT, OUT, False)

    def busy(ctx: StageContext) -> bool | None:
        answer: bool | None = says(ctx)
        if answer is False:
            world.state["region"] = "westus"
        return answer

    handler.busy = busy  # type: ignore[method-assign]
    assert _finish(env, Runbook("deploy", [(FAILOVER, handler)]),
                   minutes=60).outcome is RunOutcome.SUCCEEDED


def test_a_wait_the_busy_check_can_no_longer_follow_says_so() -> None:
    env, world = Env(), World()
    handler = _NoUrl(world, die=None)
    handler.busy = _busy_says(True, None)  # type: ignore[method-assign]
    result = _finish(env, Runbook("deploy", [(FAILOVER, handler)]))
    assert result.outcome is RunOutcome.PAUSED
    assert "since then it could not be asked" in (result.message or "")


def test_a_bug_in_a_busy_check_is_not_taken_for_a_wrong_answer() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING, THROTTLED, DONE])
    handler.busy = _busy_says(TypeError("'NoneType' object is not subscriptable"))  # type: ignore[method-assign]
    assert _finish(env, Runbook("deploy", [(FAILOVER, handler)])).outcome is RunOutcome.SUCCEEDED


def test_a_wrong_answer_from_a_busy_check_is_reported_even_while_azure_is_silent() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[RUNNING, THROTTLED, DONE])
    handler.busy = lambda ctx: "False"  # type: ignore[method-assign, assignment, return-value]
    result = _finish(env, Runbook("deploy", [(FAILOVER, handler)]))
    assert result.outcome is RunOutcome.INDETERMINATE
    assert "must return True, False or None" in (result.message or "")


def test_a_silent_url_does_not_end_a_wait_the_busy_check_began() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[THROTTLED] * 6 + [DONE])
    handler.busy = _busy_says(True, None)  # type: ignore[method-assign]
    assert _finish(env, Runbook("deploy", [(FAILOVER, handler)]),
                   minutes=10).outcome is RunOutcome.SUCCEEDED
    assert handler.polls == 7


def test_a_change_that_landed_completes_although_its_url_never_answered() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None, answers=[THROTTLED] * 3)
    ask = handler.operation_status

    def status(ctx: StageContext, url: str) -> OperationStatus:
        if handler.polls == 2:
            world.state["region"] = "westus"
        return ask(ctx, url)

    handler.operation_status = status  # type: ignore[method-assign]
    assert _finish(env, Runbook("deploy", [(FAILOVER, handler)])).outcome is RunOutcome.SUCCEEDED
    assert handler.polls == 3


def test_a_wait_left_to_the_runner_pauses_and_resumes_across_runs() -> None:
    env, world = Env(), World()
    handler = Failover(world, die=None)  # "InProgress" for now
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb).outcome is RunOutcome.PAUSED  # type: ignore[attr-defined]
    assert _go(env, rb).outcome is RunOutcome.PAUSED  # type: ignore[attr-defined]
    handler.answers = [DONE]
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_reversible_stage_in_flight_is_waited_for_not_run_again() -> None:
    env, world = Env(), World()
    handler = Failover(world, answers=[RUNNING, DONE])
    rb = Runbook("deploy", [(Stage("failover"), handler)])  # reversible
    _dead_worker(env, rb)
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_a_stage_that_returns_while_the_resource_is_still_busy_is_waited_for() -> None:
    # Azure accepted the request but gave no operation URL, and act returned.
    # Checking the result at once would fail a change that is still on its
    # way, so the Runner waits for the busy check to clear first.
    class NoUrl(Failover):
        def act(self, ctx: StageContext) -> LongRunningOperation | None:
            self.world.acts["failover"] = self.world.acts.get("failover", 0) + 1
            return None  # sent; nothing saved

    env, world = Env(), World()
    handler = NoUrl(world, die=None, busy_for=3)
    rb = Runbook("deploy", [(FAILOVER, handler)])
    result = _go(env, rb)
    assert result.outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}


def test_that_wait_also_pauses_and_resumes_without_acting_again() -> None:
    class NoUrl(Failover):
        def act(self, ctx: StageContext) -> LongRunningOperation | None:
            self.world.acts["failover"] = self.world.acts.get("failover", 0) + 1
            return None

    env, world = Env(), World()
    handler = NoUrl(world, die=None, busy_for=6)  # longer than one run waits
    rb = Runbook("deploy", [(FAILOVER, handler)])
    assert _go(env, rb).outcome is RunOutcome.PAUSED  # type: ignore[attr-defined]
    assert _go(env, rb).outcome is RunOutcome.SUCCEEDED  # type: ignore[attr-defined]
    assert world.acts == {"failover": 1}
