"""The Cosmos DB failover samples, run for real against a stand-in `az`.

Each sample (Python, PowerShell, Bash) is run through the Runner with its own
scripts. `az` is a small Python program that keeps a Cosmos DB account in a
JSON file and answers the few `az cosmosdb` calls the scripts make, so the
tests need no Azure subscription. A sample skips if its interpreter is not
installed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from datetime import timedelta

from astromech.audit import AuditEmitter
from astromech.runner import RunOutcome, Runbook, Runner, RunResult
from tests.test_runner import TTL, Env
from tests.test_scripts import _approve, _has, _record, _run, _sample

pytestmark = pytest.mark.io

SAMPLES = [
    ("samples.cli.cosmos_failover_python", "python"),
    ("samples.cli.cosmos_failover_pwsh", "pwsh"),
    ("samples.cli.cosmos_failover_bash_az", "bash"),
]

# The stand-in `az`. It keeps one Cosmos DB account in a JSON file (its path
# is the first argument) and answers only the calls the sample scripts make:
#   az cosmosdb show ... [--query <one of the queries below>] [--output tsv|json]
#   az cosmosdb failover-priority-change ... --failover-policies "Region=N" ...
# A failover rewrites the priorities, moves the write region to priority 0 and
# counts itself in "failovers", so a test can tell whether one really ran.
# Anything else exits 9, so a script calling az in a new way fails loudly.
FAKE_AZ = r'''
import json, sys

state_path, *args = sys.argv[1:]
with open(state_path, encoding="utf-8") as f:
    state = json.load(f)

def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default

if opt("--resource-group") != state["resourceGroup"] or opt("--name") != state["name"]:
    print("(ResourceNotFound) no such account", file=sys.stderr)
    sys.exit(3)

if args[:2] == ["cosmosdb", "show"]:
    queries = {
        None: lambda: state,
        "writeLocations[0].locationName": lambda: state["writeLocations"][0]["locationName"],
        "sort_by(failoverPolicies, &failoverPriority)[].locationName": lambda: [
            p["locationName"]
            for p in sorted(state["failoverPolicies"], key=lambda p: p["failoverPriority"])],
        "enableMultipleWriteLocations": lambda: state["enableMultipleWriteLocations"],
        "provisioningState": lambda: state["provisioningState"],
    }
    query = opt("--query")
    if query not in queries:
        print(f"unexpected query: {query}", file=sys.stderr)
        sys.exit(9)
    value = queries[query]()
    if opt("--output", "json") == "tsv":
        for item in value if isinstance(value, list) else [value]:
            print(item)
    else:
        print(json.dumps(value, indent=2))
elif args[:2] == ["cosmosdb", "failover-priority-change"]:
    given = []
    for arg in args[args.index("--failover-policies") + 1:]:
        if arg.startswith("--"):
            break
        name, priority = arg.rsplit("=", 1)
        given.append({"locationName": name, "failoverPriority": int(priority)})
    if sorted(p["locationName"] for p in given) != sorted(
            p["locationName"] for p in state["failoverPolicies"]):
        print(f"(BadRequest) every region must be listed: {given}", file=sys.stderr)
        sys.exit(1)
    state["failoverPolicies"] = given
    state["writeLocations"] = [
        {"locationName": next(p["locationName"] for p in given if p["failoverPriority"] == 0)}]
    state["failovers"] += 1
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
else:
    print(f"unexpected: {args}", file=sys.stderr)
    sys.exit(9)
'''


def _account(**changes: Any) -> dict[str, Any]:
    # A healthy, single-write account in three regions, writing in East US.
    # A test passes `changes` to make it unhealthy, multi-write, and so on.
    account: dict[str, Any] = {
        "name": "db",
        "resourceGroup": "rg",
        "provisioningState": "Succeeded",
        "enableMultipleWriteLocations": False,
        "writeLocations": [{"locationName": "East US"}],
        "failoverPolicies": [
            {"locationName": "East US", "failoverPriority": 0},
            {"locationName": "West US", "failoverPriority": 1},
            {"locationName": "North Europe", "failoverPriority": 2},
        ],
        "failovers": 0,
    }
    account.update(changes)
    return account


@pytest.fixture
def fake_az(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Put a stand-in `az` first on PATH. Returns a function that sets it up
    for one shell and an account, and gives back the account's state file."""

    def install(shell: str, **changes: Any) -> Path:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        program = tmp_path / "fake_az.py"
        program.write_text(FAKE_AZ, encoding="utf-8")
        state = tmp_path / "account.json"
        state.write_text(json.dumps(_account(**changes)), encoding="utf-8")
        python = Path(sys.executable)
        # PowerShell and Python on Windows find az.cmd; Bash finds `az`.
        if sys.platform == "win32" and shell != "bash":
            (bin_dir / "az.cmd").write_text(
                f'@"{python}" "{program}" "{state}" %*\r\n', encoding="utf-8")
        else:
            wrapper = bin_dir / "az"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                f'exec "{python.as_posix()}" "{program.as_posix()}" "{state.as_posix()}" "$@"\n',
                encoding="utf-8")
            wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        return state

    return install


def _state(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _priorities(state: dict[str, Any]) -> list[str]:
    return [p["locationName"]
            for p in sorted(state["failoverPolicies"], key=lambda p: p["failoverPriority"])]


PARAMETERS = {"group": "rg", "account": "db"}


@pytest.mark.parametrize("module,shell", SAMPLES)
def test_failover_waits_at_the_gate_then_moves_the_write_region(
    module: str, shell: str, fake_az: Any,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    state = fake_az(shell)
    rb = _sample(module)
    env = Env()

    # First run: preflight passes, then the run stops at the approval gate
    # and nothing has been failed over yet. "West US" (with a space) checks
    # that region names are compared the same way everywhere.
    first = _run(env, rb, **PARAMETERS, region="West US")
    assert first.outcome is RunOutcome.WAITING_FOR_APPROVAL, first.message
    assert first.stage == "failover"
    preflight = _record(env, "stage-completed", "preflight")
    assert "ready to move writes from eastus to westus" in preflight.after_state  # type: ignore[attr-defined]
    assert _state(state)["failovers"] == 0

    # Approve, run again: exactly one failover, West US now first and writing,
    # the other regions kept in their old order, and verify saw the result.
    _approve(env, rb, "failover")
    second = _run(env, rb, **PARAMETERS, region="West US")
    assert second.outcome is RunOutcome.SUCCEEDED, second.message
    after = _state(state)
    assert after["failovers"] == 1
    assert after["writeLocations"] == [{"locationName": "West US"}]
    assert _priorities(after) == ["West US", "East US", "North Europe"]
    done = _record(env, "stage-completed", "failover")
    assert done.after_state.startswith("westus\n")  # type: ignore[attr-defined]
    assert "westus, Succeeded" in _record(env, "stage-completed", "verify").after_state  # type: ignore[attr-defined]


@pytest.mark.parametrize("module,shell", SAMPLES)
@pytest.mark.parametrize("region,changes,reason", [
    ("centralus", {}, "no replica in centralus"),
    ("westus", {"enableMultipleWriteLocations": True}, "writes in several regions"),
    ("westus", {"provisioningState": "Updating"}, "Updating, not Succeeded"),
])
def test_preflight_stops_the_run_before_anything_changes(
    module: str, shell: str, region: str, changes: dict[str, Any], reason: str,
    fake_az: Any,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    state = fake_az(shell, **changes)
    rb = _sample(module)
    env = Env()

    # The run fails at preflight with exit 1 and the reason in its output,
    # before the approval gate, and the account is never touched.
    result = _run(env, rb, **PARAMETERS, region=region)
    assert result.outcome is RunOutcome.FAILED, result.message
    assert result.stage == "preflight"
    failed = _record(env, "stage-failed", "preflight")
    assert failed.native_exit_codes == (1,)  # type: ignore[attr-defined]
    assert reason in failed.after_state  # type: ignore[attr-defined]
    assert _state(state)["failovers"] == 0


@pytest.mark.parametrize("module,shell", SAMPLES)
def test_an_account_already_writing_in_the_region_is_not_failed_over(
    module: str, shell: str, fake_az: Any,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    state = fake_az(shell)
    rb = _sample(module)
    env = Env()

    # The account already writes in East US. The run still stops for approval,
    # but once approved the check sees East US and skips the failover script.
    assert _run(env, rb, **PARAMETERS, region="eastus").outcome is RunOutcome.WAITING_FOR_APPROVAL
    _approve(env, rb, "failover")
    result = _run(env, rb, **PARAMETERS, region="eastus")
    assert result.outcome is RunOutcome.SUCCEEDED, result.message
    assert _state(state)["failovers"] == 0


def test_the_failover_scripts_are_pinned_with_the_runbook() -> None:
    # Every script, checks included, is part of the runbook's version pin, so
    # editing one stops a run that is waiting for approval.
    for module, scripts in [
        ("samples.cli.cosmos_failover_python",
         {"preflight.py", "failover.py", "write_region.py", "busy.py", "verify.py"}),
        ("samples.cli.cosmos_failover_pwsh",
         {"Test-Preflight.ps1", "Invoke-Failover.ps1", "Get-WriteRegion.ps1",
          "Get-Busy.ps1", "Test-WriteRegion.ps1"}),
        ("samples.cli.cosmos_failover_bash_az",
         {"preflight.sh", "failover.sh", "write_region.sh", "busy.sh", "verify.sh"}),
    ]:
        assert scripts <= set(_sample(module).version.sources), module


# --------------------------------------------------------------------------- #
# The restart gap: a worker that died while az was waiting on the failover
# --------------------------------------------------------------------------- #


def _dead_worker_mid_failover(env: Env, rb: Runbook) -> None:
    """Leave the ledger as a worker leaves it when it dies while the failover
    script is still waiting on az: the stage is recorded as started
    (IN_PROGRESS), with nothing saved about how it went."""
    lease = env.lock.acquire("demo", TTL)
    record = env.ledger.record_intent(
        runbook_id=rb.runbook_id, run_id="1", stage=rb.definition.stage("failover"),
        resource_id="demo", intent="run stage failover", fencing_token=lease.token,
        observed_pre_state="eastus", expected_post_condition="westus")
    env.ledger.begin(record, fencing_token=lease.token)
    env.lock.release(lease)


def _rerun(env: Env, rb: Runbook, sleep: Any) -> RunResult:
    """Run again with a Runner that waits up to 2 minutes for Azure, looking
    every 30 seconds. `sleep` stands in for the waiting."""
    runner = Runner(
        lock=env.lock, ledger=env.ledger, runs=env.runs, approvals=env.approvals,
        audit=AuditEmitter(env.sink, env.clock), audit_reader=env.sink,
        clock=env.clock, workload_identity="test-worker", lease_ttl=TTL,
        operation_wait=timedelta(minutes=2), operation_poll=timedelta(seconds=30),
        sleep=sleep,
    )
    return runner.run(rb, run_id="1", resource_id="demo", started_by="pipeline",
                      parameters={**PARAMETERS, "region": "West US"})


@pytest.mark.parametrize("module,shell", SAMPLES)
def test_a_rerun_waits_for_a_failover_azure_is_still_working_on(
    module: str, shell: str, fake_az: Any,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    state = fake_az(shell)
    rb = _sample(module)
    env = Env()
    assert _run(env, rb, **PARAMETERS, region="West US").outcome is RunOutcome.WAITING_FOR_APPROVAL
    _approve(env, rb, "failover")
    _dead_worker_mid_failover(env, rb)
    # Azure took the request before the worker died and is still working on
    # it: the account is "Updating" and the write region has not moved yet.
    account = _state(state)
    account["provisioningState"] = "Updating"
    state.write_text(json.dumps(account), encoding="utf-8")

    waits = []

    def azure_finishes(seconds: float) -> None:
        # While the Runner waits, Azure finishes the failover.
        waits.append(seconds)
        env.clock.advance(timedelta(seconds=seconds))
        done = _state(state)
        done["provisioningState"] = "Succeeded"
        done["writeLocations"] = [{"locationName": "West US"}]
        done["failoverPolicies"] = [
            {"locationName": "West US", "failoverPriority": 0},
            {"locationName": "East US", "failoverPriority": 1},
            {"locationName": "North Europe", "failoverPriority": 2},
        ]
        state.write_text(json.dumps(done), encoding="utf-8")

    result = _rerun(env, rb, azure_finishes)
    assert result.outcome is RunOutcome.SUCCEEDED, result.message
    assert waits == [30.0]  # it saw "busy", waited once, then saw the result
    # "failovers" counts runs of the failover command: the script was NOT run
    # again. The run finished by waiting, not by failing over a second time.
    assert _state(state)["failovers"] == 0


@pytest.mark.parametrize("module,shell", SAMPLES)
def test_a_rerun_pauses_while_azure_is_still_working(
    module: str, shell: str, fake_az: Any,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    state = fake_az(shell, provisioningState="Succeeded")
    rb = _sample(module)
    env = Env()
    assert _run(env, rb, **PARAMETERS, region="West US").outcome is RunOutcome.WAITING_FOR_APPROVAL
    _approve(env, rb, "failover")
    _dead_worker_mid_failover(env, rb)
    account = _state(state)
    account["provisioningState"] = "Updating"  # and it stays that way
    state.write_text(json.dumps(account), encoding="utf-8")

    result = _rerun(env, rb, lambda s: env.clock.advance(timedelta(seconds=s)))
    assert result.outcome is RunOutcome.PAUSED, result.message
    assert result.outcome.exit_code == 6
    assert result.stage == "failover"
    assert _state(state)["failovers"] == 0


@pytest.mark.parametrize("module,shell", SAMPLES)
def test_a_rerun_needs_a_person_when_azure_is_idle_and_nothing_moved(
    module: str, shell: str, fake_az: Any,
) -> None:
    if not _has(shell):
        pytest.skip(f"{shell} is not installed")
    state = fake_az(shell)  # healthy, still writing in East US
    rb = _sample(module)
    env = Env()
    assert _run(env, rb, **PARAMETERS, region="West US").outcome is RunOutcome.WAITING_FOR_APPROVAL
    _approve(env, rb, "failover")
    _dead_worker_mid_failover(env, rb)

    # Nothing is in flight and the region has not moved: the request was
    # refused or never arrived. It is not sent again without a person's say.
    result = _rerun(env, rb, lambda s: env.clock.advance(timedelta(seconds=s)))
    assert result.outcome is RunOutcome.INDETERMINATE, result.message
    assert "Azure is not working on it now" in (result.message or "")
    assert _state(state)["failovers"] == 0
