"""AutomationRunbookStage: another runbook, of any type, as a stage.

Nothing here touches Azure. `FakeAccount` stands in for Azure Resource
Manager: a small fake Automation account that keeps its jobs in a dict. Each
test says what a job's status is when it is read, and counts how many jobs
were created, because the promise under test is "never a second child job
for the same attempt". The cases are the same as Astromech.Automation's
automation/tests/ChildRunbook.Tests.ps1.
"""

from __future__ import annotations

import json
import urllib.parse
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from astromech.approvals import Approval
from astromech.automation_jobs import AutomationRunbookStage
from astromech.models import OperationState, Reversibility, Stage
from astromech.operations import (
    Progress,
    ProviderTerminalFailure,
    automation_job_status,
    is_automation_job_url,
)
from astromech.runner import RunOutcome, Runbook, RunResult, StageContext
from astromech.scripts import from_parameter
from tests.test_runner import Env, _UnreadableLock, _waiting_runner

ACCOUNT = ("/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/ops/"
           "providers/Microsoft.Automation/automationAccounts/ops-aa")
RESOURCE = "/subs/1/rg/demo"
CHILD = Stage("child")


class FakeAccount:
    """A fake Automation account behind the stage's `send` seam."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.creates = 0
        # Given the job and how many times it has been read; returns a status.
        self.status: Callable[[dict[str, Any], int], str] = lambda job, reads: "Completed"
        self.exception: str | None = None
        self.create_answer = 201
        self.create_lands = False  # does a create that fails still make the job?
        self.read_answer: int | None = None

    def send(self, method: str, url: str, body: str | None) -> tuple[int, str]:
        parts = urllib.parse.urlsplit(url)
        assert parts.hostname == "management.azure.com"
        assert "api-version=" in parts.query
        assert parts.path.startswith(f"{ACCOUNT}/jobs/")
        name = parts.path.rsplit("/", 1)[-1]
        if method == "PUT":
            self.creates += 1
            assert body is not None
            if self.create_answer in (200, 201) or self.create_lands:
                self.jobs[name] = {"body": json.loads(body), "reads": 0}
            if self.create_answer in (200, 201):
                return self.create_answer, '{"properties":{"status":"New"}}'
            return self.create_answer, (
                '{"error":{"code":"Refused","message":"no such runbook"}}')
        assert method == "GET"
        if self.read_answer is not None:
            return self.read_answer, ""
        job = self.jobs.get(name)
        if job is None:
            return 404, '{"error":{"code":"NotFound"}}'
        job["reads"] += 1
        props: dict[str, Any] = {"status": self.status(job, job["reads"]), "jobId": name}
        if self.exception is not None:
            props["exception"] = self.exception
        return 200, json.dumps({"name": name, "properties": props})


def _stage(azure: FakeAccount, **kwargs: Any) -> AutomationRunbookStage:
    kwargs.setdefault("account_id", ACCOUNT)
    return AutomationRunbookStage("Child", send=azure.send, **kwargs)


def _run(env: Env, rb: Runbook, minutes: float = 2) -> RunResult:
    return _waiting_runner(env, minutes).run(
        rb, run_id="1", resource_id=RESOURCE, started_by="pipeline",
        parameters={"region": "westeurope"})


def _record(env: Env, rb: Runbook, stage: Stage = CHILD) -> Any:
    return env.ledger.lookup(rb.runbook_id, "1", stage, RESOURCE)


# --------------------------------------------------------------------------- #
# Declaring it
# --------------------------------------------------------------------------- #


def test_needs_an_automation_account_before_it_starts_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The runbook can be imported without the account (for `astromech plan`),
    # but the stage starts nothing until it knows where.
    monkeypatch.delenv("ASTROMECH_AUTOMATION_ACCOUNT_ID", raising=False)
    env, azure = Env(), FakeAccount()
    stage = AutomationRunbookStage("Child", send=azure.send)
    with pytest.raises(ValueError, match="Automation account"):
        stage.account_id  # noqa: B018 - reading it is the test
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE), stage)])
    result = _run(env, rb)
    assert result.outcome is RunOutcome.FAILED
    assert "ASTROMECH_AUTOMATION_ACCOUNT_ID" in (result.message or "")
    assert _record(env, rb).state is OperationState.INTENDED
    assert azure.creates == 0

    # Once it is set, the same run id goes ahead.
    monkeypatch.setenv("ASTROMECH_AUTOMATION_ACCOUNT_ID", ACCOUNT)
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1


@pytest.mark.parametrize("code", [404, 410])
def test_a_job_azure_does_not_have_is_gone(code: int) -> None:
    assert automation_job_status(code, "").progress is Progress.GONE


def test_no_single_unreadable_lease_strands_a_job_that_was_never_created() -> None:
    child = Stage("child", Reversibility.IRREVERSIBLE)
    looks = 1
    while True:
        env, azure = Env(), FakeAccount()
        env.lock = lock = _UnreadableLock(env, looks)
        rb = Runbook("parent", [(child, _stage(azure))])
        first = _run(env, rb)
        if lock.looks < looks:
            break  # every look has had its turn
        if first.outcome is not RunOutcome.SUCCEEDED:
            assert "safe to re-run" in (first.message or ""), f"look {looks}"
            assert azure.creates == 0
        assert _run(env, rb).outcome is RunOutcome.SUCCEEDED, f"look {looks} failed"
        assert azure.creates == 1
        looks += 1
    assert looks > 5


def test_a_parameter_that_cannot_be_worked_out_starts_no_job() -> None:
    env, azure = Env(), FakeAccount()
    answers = iter([KeyError("region"), "westeurope"])

    def region(ctx: StageContext) -> str:
        answer = next(answers)
        if isinstance(answer, KeyError):
            raise answer
        return str(answer)

    child = Stage("child", Reversibility.IRREVERSIBLE)
    rb = Runbook("parent", [(child, _stage(azure, parameters={"region": region}))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.FAILED
    assert "safe to re-run" in (first.message or "")
    assert "parameter 'region' could not be worked out: KeyError" in (first.message or "")
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1


def test_a_parameter_may_refuse_the_work_for_good() -> None:
    def region(ctx: StageContext) -> str:
        raise ProviderTerminalFailure("region is closed")

    env, azure = Env(), FakeAccount()
    rb = Runbook("parent", [(CHILD, _stage(azure, parameters={"region": region}))])
    result = _run(env, rb)
    assert result.outcome is RunOutcome.FAILED
    assert "region is closed" in (result.message or "")
    assert "safe to re-run" not in (result.message or "")
    assert _record(env, rb).state is OperationState.FAILED


def test_an_unreadable_lease_right_before_the_create_starts_no_job() -> None:
    env, azure = Env(), FakeAccount()
    env.lock = lock = _UnreadableLock(env)

    def region(ctx: StageContext) -> str:
        # Worked out right before the lease is checked and the job created.
        if not azure.creates and not lock.fail_on:
            lock.fail_on = {lock.looks + 1}
        return "westeurope"

    rb = Runbook("parent", [(CHILD, _stage(azure, parameters={"region": region}))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.FAILED
    assert "safe to re-run" in (first.message or "")
    assert azure.creates == 0
    assert _record(env, rb).state is OperationState.INTENDED

    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1


def test_takes_the_account_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTROMECH_AUTOMATION_ACCOUNT_ID", ACCOUNT)
    assert AutomationRunbookStage("Child").account_id == ACCOUNT


@pytest.mark.parametrize("kwargs, message", [
    ({"account_id": "/subscriptions/1/resourceGroups/x/providers/Microsoft.Storage/"
                    "storageAccounts/y"}, "resource id"),
    ({"account_id": ACCOUNT, "run_on": "a/b"}, "Hybrid Worker group"),
    ({"account_id": ACCOUNT, "parameters": {"x": [1, 2]}}, "parameter 'x'"),
    ({"account_id": ACCOUNT, "check": lambda ctx: "x"}, "both check and want"),
    ({"account_id": ACCOUNT, "arm_host": "evil.example"}, "arm_host"),
])
def test_refuses_a_bad_declaration(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AutomationRunbookStage("Child", **kwargs)


def test_refuses_a_runbook_name_automation_would_not_accept() -> None:
    with pytest.raises(ValueError, match="not a runbook name"):
        AutomationRunbookStage("9-bad name", account_id=ACCOUNT)


# --------------------------------------------------------------------------- #
# Running a child job
# --------------------------------------------------------------------------- #


def test_creates_one_job_with_the_parameters_and_waits_for_it() -> None:
    env, azure = Env(), FakeAccount()
    azure.status = lambda job, reads: "Running" if reads < 3 else "Completed"
    rb = Runbook("parent", [(CHILD, _stage(
        azure, run_on="linux-workers",
        parameters={"region": from_parameter("region"), "count": 3, "dry": False}))])
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1
    (name, job), = azure.jobs.items()
    props = job["body"]["properties"]
    assert props["runbook"] == {"name": "Child"}
    assert props["runOn"] == "linux-workers"
    # Every value goes as text, written the way the PowerShell twin writes it.
    assert props["parameters"] == {"region": "westeurope", "count": "3", "dry": "False"}
    uuid.UUID(name)  # the job's name is a GUID
    assert name in _record(env, rb).lro_token


def test_runs_the_child_in_azure_when_run_on_is_left_out() -> None:
    env, azure = Env(), FakeAccount()
    rb = Runbook("parent", [(CHILD, _stage(azure))])
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    (job,) = azure.jobs.values()
    assert job["body"]["properties"]["runOn"] == ""


def test_pauses_while_the_job_runs_then_reconnects_to_the_same_job() -> None:
    env, azure = Env(), FakeAccount()
    azure.status = lambda job, reads: "Running"
    gated = Stage("child", Reversibility.IRREVERSIBLE, gated=True)
    after_ran: list[bool] = []

    class After:
        def observe(self, ctx: Any) -> str:
            return "x"

        def desired(self, ctx: Any) -> str | None:
            return None

        def act(self, ctx: Any) -> None:
            after_ran.append(True)

    rb = Runbook("parent", [(gated, _stage(azure)), (Stage("after"), After())])
    env.approvals.record(rb.definition, "1",
                         Approval("child", approved_by="alice", reference="CHG-1"))
    first = _run(env, rb)
    assert first.outcome is RunOutcome.PAUSED
    assert "child job is Running" in (first.message or "")
    assert after_ran == []

    # The child finishes while nobody is watching it.
    azure.status = lambda job, reads: "Completed"
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1
    assert after_ran == [True]


def test_fails_the_stage_when_the_job_fails() -> None:
    env, azure = Env(), FakeAccount()
    azure.status = lambda job, reads: "Failed"
    azure.exception = "KeyError: region"
    rb = Runbook("parent", [(CHILD, _stage(azure))])
    result = _run(env, rb)
    assert result.outcome is RunOutcome.FAILED
    assert "child job Failed: KeyError: region" in (result.message or "")
    # Failed is final: running again does not start another job.
    assert _run(env, rb).outcome is RunOutcome.FAILED
    assert azure.creates == 1


def test_fails_the_stage_when_the_job_is_stopped() -> None:
    env, azure = Env(), FakeAccount()
    azure.status = lambda job, reads: "Stopped"
    rb = Runbook("parent", [(CHILD, _stage(azure))])
    assert "child job was Stopped" in (_run(env, rb).message or "")


def test_stops_for_a_person_when_the_job_is_suspended() -> None:
    env, azure = Env(), FakeAccount()
    azure.status = lambda job, reads: "Suspended"
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE), _stage(azure))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE
    assert "Suspended" in (first.message or "")
    assert "Resume or stop it" in (first.message or "")
    assert _record(env, rb).state is OperationState.IN_PROGRESS

    # A person resumes the job and it completes.
    azure.status = lambda job, reads: "Completed"
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1


def test_lets_the_check_have_the_last_word() -> None:
    env, azure = Env(), FakeAccount()
    rb = Runbook("parent", [(CHILD, _stage(azure, check=lambda ctx: "old", want="new"))])
    result = _run(env, rb)
    assert result.outcome is RunOutcome.FAILED
    assert "post-condition" in (result.message or "")


def test_starts_no_job_when_already_as_desired() -> None:
    env, azure = Env(), FakeAccount()
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE),
                             _stage(azure, check=lambda ctx: "new", want="new"))])
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 0


def test_waits_for_the_job_to_end_even_when_the_check_already_passes() -> None:
    # The job changes the world early, then keeps working. The next stage
    # must not start until the job has ended.
    env, azure = Env(), FakeAccount()
    world = {"value": "old"}

    def status(job: dict[str, Any], reads: int) -> str:
        world["value"] = "new"
        return "Running" if reads < 2 else "Completed"

    azure.status = status
    rb = Runbook("parent", [(CHILD, _stage(
        azure, check=lambda ctx: world["value"], want="new"))])
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    (job,) = azure.jobs.values()
    assert job["reads"] == 2


# --------------------------------------------------------------------------- #
# When creating the job goes wrong
# --------------------------------------------------------------------------- #


def test_a_refused_create_is_safe_to_run_again_once_fixed() -> None:
    env, azure = Env(), FakeAccount()
    azure.create_answer = 404
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE), _stage(azure))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.FAILED
    assert "refused to create the child job" in (first.message or "")
    assert "no such runbook" in (first.message or "")
    assert _record(env, rb).state is OperationState.INTENDED

    azure.create_answer = 201
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert len(azure.jobs) == 1


def test_never_creates_a_second_job_for_an_irreversible_stage() -> None:
    env, azure = Env(), FakeAccount()
    azure.create_answer = 500
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE), _stage(azure))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE
    assert "whether it exists is not known" in (first.message or "")

    # Azure has no such job, and still nothing is created again.
    azure.create_answer = 201
    second = _run(env, rb)
    assert second.outcome is RunOutcome.INDETERMINATE
    assert "no such Automation job" in (second.message or "")
    assert azure.creates == 1


def test_reconnects_to_a_job_whose_create_did_land() -> None:
    env, azure = Env(), FakeAccount()
    azure.create_answer, azure.create_lands = 500, True
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE), _stage(azure))])
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1


def test_a_reversible_stage_tried_again_uses_the_saved_name() -> None:
    env, azure = Env(), FakeAccount()
    azure.create_answer = 500
    rb = Runbook("parent", [(CHILD, _stage(azure))])
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    saved = _record(env, rb).lro_token

    azure.create_answer = 201
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    (name,) = azure.jobs
    assert name in saved


def test_stops_without_creating_again_when_the_job_cannot_be_read() -> None:
    env, azure = Env(), FakeAccount()
    azure.read_answer = 403
    rb = Runbook("parent", [(CHILD, _stage(azure))])
    first = _run(env, rb)
    assert first.outcome is RunOutcome.INDETERMINATE
    assert "could not be read" in (first.message or "")
    assert "HTTP 403" in (first.message or "")
    assert _run(env, rb).outcome is RunOutcome.INDETERMINATE
    assert azure.creates == 1

    azure.read_answer = None
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert azure.creates == 1


def test_starts_a_new_job_after_a_person_reopens_the_stage() -> None:
    env, azure = Env(), FakeAccount()
    azure.status = lambda job, reads: "Failed"
    rb = Runbook("parent", [(Stage("child", Reversibility.IRREVERSIBLE), _stage(azure))])
    assert _run(env, rb).outcome is RunOutcome.FAILED
    record = _record(env, rb, Stage("child", Reversibility.IRREVERSIBLE))
    env.ledger.reopen(record, fencing_token=record.fencing_token,
                      reason="fixed the parameter")
    azure.status = lambda job, reads: "Completed"
    assert _run(env, rb).outcome is RunOutcome.SUCCEEDED
    assert len(azure.jobs) == 2


# --------------------------------------------------------------------------- #
# Reading a job's status
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("status, progress", [
    ("Completed", Progress.SUCCEEDED),
    ("Failed", Progress.FAILED), ("Stopped", Progress.FAILED),
    ("Failed, waiting for resources", Progress.FAILED),
    ("Suspended", Progress.STUCK), ("Blocked", Progress.STUCK),
    ("Disconnected", Progress.STUCK),
    ("New", Progress.RUNNING), ("Activating", Progress.RUNNING),
    ("Running", Progress.RUNNING), ("Resuming", Progress.RUNNING),
    ("Suspending", Progress.RUNNING), ("Stopping", Progress.RUNNING),
    ("Removing", Progress.RUNNING),
])
def test_maps_every_job_status_the_rest_api_lists(status: str, progress: Progress) -> None:
    body = json.dumps({"properties": {"status": status}})
    assert automation_job_status(200, body).progress is progress


@pytest.mark.parametrize("code, body", [
    (500, ""), (200, "not json"), (200, '{"properties":{}}'),
])
def test_an_unclear_job_answer_is_unknown(code: int, body: str) -> None:
    assert automation_job_status(code, body).progress is Progress.UNKNOWN


def test_tells_a_job_url_from_an_async_operation_url() -> None:
    assert is_automation_job_url(
        "https://management.azure.com/subscriptions/1/resourceGroups/g/providers/"
        "Microsoft.Automation/automationAccounts/a/jobs/x?api-version=1")
    assert not is_automation_job_url(
        "https://management.azure.com/subscriptions/1/providers/Microsoft.DocumentDB/"
        "locations/x/operationsStatus/y?api-version=1")


def test_never_sends_the_token_anywhere_but_resource_manager() -> None:
    from astromech.automation_jobs import _send_arm
    from tests.doubles import FakeTokenCredential

    with pytest.raises(ValueError, match="not an Azure Resource Manager address"):
        _send_arm(FakeTokenCredential(), "GET", "https://evil.example/x", None)


def test_the_sample_starts_both_children(monkeypatch: pytest.MonkeyPatch) -> None:
    # samples/cli/child_runbook, with the fake account standing in for Azure.
    monkeypatch.setenv("ASTROMECH_AUTOMATION_ACCOUNT_ID", ACCOUNT)
    from samples.cli.child_runbook.runbook import runbook as sample

    env, azure = Env(), FakeAccount()
    for stage in sample.definition:
        sample.handler(stage)._send = azure.send  # type: ignore[attr-defined]
    first = _waiting_runner(env).run(sample, run_id="1", resource_id=RESOURCE,
                                     started_by="pipeline", parameters={"message": "hi"})
    assert first.outcome is RunOutcome.WAITING_FOR_APPROVAL
    assert first.stage == "ps51-child"
    env.approvals.record(sample.definition, "1",
                         Approval("ps51-child", approved_by="alice", reference="CHG-1"))
    second = _waiting_runner(env).run(sample, run_id="1", resource_id=RESOURCE,
                                      started_by="pipeline", parameters={"message": "hi"})
    assert second.outcome is RunOutcome.SUCCEEDED, second.message
    names = sorted(job["body"]["properties"]["runbook"]["name"]
                   for job in azure.jobs.values())
    assert names == ["Astro-Child-PS51", "Astro-Child-Py"]
    (ps51,) = [job for job in azure.jobs.values()
               if job["body"]["properties"]["runbook"]["name"] == "Astro-Child-PS51"]
    assert ps51["body"]["properties"]["parameters"] == {"Message": "hi"}
