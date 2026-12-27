"""The az account guard: work accounts are refused before any az script runs.

Real az is never called. The autouse `az_account` fixture in conftest.py
stands in for `az account show`; these tests change what it reports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from astromech.azguard import (
    MICROSOFT_CORP_TENANT,
    AzAccount,
    AzAccountRefused,
    AzGuardPolicy,
    check_az_account,
    main,
)
from astromech.models import Reversibility, Stage
from astromech.runner import RunOutcome, Runbook
from astromech.scripts import ScriptStage
from tests.conftest import PERSONAL_TENANT
from tests.test_runner import Env

OTHER_TENANT = "99999999-8888-7777-6666-555555555555"


def _account(tenant: str = PERSONAL_TENANT, user: str = "me@outlook.com") -> AzAccount:
    return AzAccount(tenant_id=tenant, user_name=user, user_type="user",
                     subscription="sub")


# --------------------------------------------------------------------------- #
# The policy on its own
# --------------------------------------------------------------------------- #


def test_a_personal_account_is_allowed() -> None:
    assert AzGuardPolicy.from_env({}).refusal(_account()) is None


@pytest.mark.parametrize("tenant", [MICROSOFT_CORP_TENANT, MICROSOFT_CORP_TENANT.upper()])
def test_the_microsoft_tenant_is_refused_in_any_case(tenant: str) -> None:
    # Even with a personal-looking user name (a guest account, say).
    reason = AzGuardPolicy.from_env({}).refusal(_account(tenant, "me@outlook.com"))
    assert reason is not None and "Microsoft corporate tenant" in reason


@pytest.mark.parametrize("user", ["v-someone@microsoft.com", "Someone@MICROSOFT.COM"])
def test_a_microsoft_com_user_is_refused_in_any_tenant(user: str) -> None:
    reason = AzGuardPolicy.from_env({}).refusal(_account(user=user))
    assert reason is not None and "work account" in reason


def test_a_lookalike_domain_is_not_mistaken_for_microsoft_com() -> None:
    # Only the domain after "@" counts, so these are not microsoft.com users.
    policy = AzGuardPolicy.from_env({})
    assert policy.refusal(_account(user="me@notmicrosoft.com")) is None
    assert policy.refusal(_account(user="microsoft.com@outlook.com")) is None


def test_an_empty_tenant_is_refused() -> None:
    assert AzGuardPolicy.from_env({}).refusal(_account(tenant="")) is not None


def test_the_block_lists_can_be_extended_from_the_environment() -> None:
    policy = AzGuardPolicy.from_env({
        "ASTROMECH_AZ_BLOCK_TENANTS": f"{OTHER_TENANT.upper()}; ",
        "ASTROMECH_AZ_BLOCK_DOMAINS": "@contoso.com, fabrikam.com",
    })
    assert policy.refusal(_account(tenant=OTHER_TENANT)) is not None
    assert policy.refusal(_account(user="a@contoso.com")) is not None
    assert policy.refusal(_account(user="a@fabrikam.com")) is not None
    assert policy.refusal(_account()) is None


def test_with_an_allow_list_only_listed_tenants_pass() -> None:
    policy = AzGuardPolicy.from_env({"ASTROMECH_AZ_ALLOW_TENANTS": PERSONAL_TENANT})
    assert policy.refusal(_account()) is None
    reason = policy.refusal(_account(tenant=OTHER_TENANT))
    assert reason is not None and "allow list" in reason


def test_the_allow_list_cannot_let_the_microsoft_tenant_through() -> None:
    # The block list wins: allowing the corp tenant by mistake changes nothing.
    policy = AzGuardPolicy.from_env({"ASTROMECH_AZ_ALLOW_TENANTS": MICROSOFT_CORP_TENANT})
    assert policy.refusal(_account(tenant=MICROSOFT_CORP_TENANT)) is not None


# --------------------------------------------------------------------------- #
# Reading `az account show`
# --------------------------------------------------------------------------- #


def test_check_reads_the_account_az_reports(az_account: dict[str, Any]) -> None:
    account = check_az_account(environ={})
    assert account.tenant_id == PERSONAL_TENANT
    assert account.user_name == "someone@outlook.com"


def test_a_work_account_is_refused_with_what_to_do(az_account: dict[str, Any]) -> None:
    az_account["account"] = {"tenantId": MICROSOFT_CORP_TENANT, "name": "corp",
                             "user": {"name": "v-someone@microsoft.com", "type": "user"}}
    with pytest.raises(AzAccountRefused) as caught:
        check_az_account(environ={})
    assert "az login --tenant" in str(caught.value)


def test_not_signed_in_is_refused(az_account: dict[str, Any]) -> None:
    az_account["fail"] = "Please run 'az login' to setup account."
    with pytest.raises(AzAccountRefused, match="account is unknown"):
        check_az_account(environ={})


@pytest.mark.parametrize("printed", ["not json", "[]", "{}"])
def test_unreadable_output_is_refused(printed: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: Any, environ: Any) -> tuple[int, str, str]:
        return 0, printed, ""

    with pytest.raises(AzAccountRefused):
        check_az_account(environ={}, run=run)


def test_az_not_installed_is_refused() -> None:
    def run(args: Any, environ: Any) -> tuple[int, str, str]:
        raise OSError("az was not found on PATH")

    with pytest.raises(AzAccountRefused, match="could not run az"):
        check_az_account(environ={}, run=run)


def test_the_command_line_check(az_account: dict[str, Any],
                                capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "allowed" in capsys.readouterr().out
    az_account["account"] = {"tenantId": MICROSOFT_CORP_TENANT,
                             "user": {"name": "x@microsoft.com"}}
    assert main([]) == 1
    assert "REFUSED" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# Through ScriptStage and the Runner
# --------------------------------------------------------------------------- #


def _marker_runbook(tmp_path: Path, *, needs_az: bool) -> tuple[Runbook, Path]:
    # A script that leaves a file behind, so a test can tell if it ran.
    marker = tmp_path / "ran.txt"
    script = tmp_path / "touch.py"
    script.write_text(f"open({str(marker)!r}, 'w').write('ran')\n", encoding="utf-8")
    stage = ScriptStage(script, shell="python", base=tmp_path, needs_az=needs_az)
    return Runbook("az-guarded", [(Stage("go", Reversibility.REVERSIBLE), stage)]), marker


def test_a_work_account_stops_the_stage_before_the_script_runs(
    tmp_path: Path, az_account: dict[str, Any],
) -> None:
    az_account["account"] = {"tenantId": MICROSOFT_CORP_TENANT,
                             "user": {"name": "v-someone@microsoft.com"}}
    rb, marker = _marker_runbook(tmp_path, needs_az=True)
    env = Env()

    result = env.runner().run(rb, run_id="1", resource_id="r", started_by="t", parameters={})
    # Refused before anything started: FAILED and "safe to re-run", never
    # INDETERMINATE, and the script never ran.
    assert result.outcome is RunOutcome.FAILED
    assert result.message is not None and "safe to re-run" in result.message
    assert "Microsoft corporate tenant" in result.message
    assert not marker.exists()


@pytest.mark.io
def test_a_personal_account_lets_the_stage_run(
    tmp_path: Path, az_account: dict[str, Any],
) -> None:
    rb, marker = _marker_runbook(tmp_path, needs_az=True)
    result = Env().runner().run(rb, run_id="1", resource_id="r", started_by="t", parameters={})
    assert result.outcome is RunOutcome.SUCCEEDED, result.message
    assert marker.read_text() == "ran"
    assert az_account["calls"] == 1


@pytest.mark.io
def test_a_stage_without_needs_az_does_not_check(
    tmp_path: Path, az_account: dict[str, Any],
) -> None:
    rb, _ = _marker_runbook(tmp_path, needs_az=False)
    result = Env().runner().run(rb, run_id="1", resource_id="r", started_by="t", parameters={})
    assert result.outcome is RunOutcome.SUCCEEDED, result.message
    assert az_account["calls"] == 0


@pytest.mark.parametrize("module", [
    "samples.cli.script_bash_az",
    "samples.cli.cosmos_failover_bash_az",
    "samples.cli.cosmos_failover_pwsh",
    "samples.cli.cosmos_failover_python",
])
def test_every_az_sample_stage_is_guarded(module: str) -> None:
    # Every stage of an az sample must have the guard on, so a new stage
    # added without it fails here.
    import importlib

    runbook = importlib.import_module(module).runbook
    for stage in runbook.definition.stages:
        handler = runbook.handler(stage)
        assert isinstance(handler, ScriptStage), stage
        assert handler.needs_az, f"{module} stage {stage.value} has no az guard"
