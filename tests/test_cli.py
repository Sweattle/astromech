"""The `astromech` command line, over in-memory stores."""

from __future__ import annotations

import argparse
import io
import json
import os
import shlex
from collections.abc import Iterator, Mapping
from datetime import timedelta
from pathlib import Path

import pytest

from astromech.approvals import ApprovalLog
from astromech.audit import AuditEmitter, JsonLinesAuditSink
from astromech.cli import EXIT_USAGE, Services, _for_powershell, main
from astromech.ledger import OperationLedger
from astromech.locking import FencedLock
from astromech.models import OperationState, Reversibility, Stage
from astromech.operations import PreIssuanceFailure, ProviderTerminalFailure
from astromech.runs import RunLog, RunState
from tests import cli_runbook
from tests.doubles import (
    FakeClock,
    InMemoryApprovalStore,
    InMemoryAuditSink,
    InMemoryLedgerStore,
    InMemoryLockStore,
    InMemoryRunStore,
)

RB = "tests.cli_runbook:deploy"
RB2 = "tests.cli_runbook:deploy_v2"  # the same runbook after a code change
APPLY = Stage("apply", Reversibility.IRREVERSIBLE, gated=True)


class Env:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.lock_store = InMemoryLockStore()
        self.ledger = OperationLedger(InMemoryLedgerStore(), self.clock)
        self.runs = RunLog(InMemoryRunStore(), self.clock)
        self.approvals = ApprovalLog(InMemoryApprovalStore(), self.clock)
        self.sink = InMemoryAuditSink()
        self.factory_calls = 0
        self.runner_can_approve = False  # what the approvals-write probe finds

    def factory(self, args: argparse.Namespace, environ: Mapping[str, str]) -> Services:
        self.factory_calls += 1
        return Services(
            lock_store=self.lock_store, ledger=self.ledger, runs=self.runs,
            approvals=self.approvals, audit=AuditEmitter(self.sink, self.clock), clock=self.clock,
            workload_identity="test-pipeline",
            runner_can_approve=lambda: self.runner_can_approve,
        )

    def cli(
        self, *argv: str, environ: Mapping[str, str] | None = None
    ) -> tuple[int, str]:
        out = io.StringIO()
        code = main(list(argv), services_factory=self.factory,
                    environ=environ or {}, stdout=out)
        return code, out.getvalue()


@pytest.fixture(autouse=True)
def _fresh_runbook() -> Iterator[None]:
    cli_runbook.reset()
    yield
    cli_runbook.reset()


def _run(env: Env, *extra: str, environ: Mapping[str, str] | None = None) -> tuple[int, str]:
    return env.cli("run", "--runbook", RB, "--run-id", "7", "--resource", "/res/db",
                   *extra, environ=environ)


def test_plan_lists_stages_without_touching_any_store() -> None:
    env = Env()
    code, text = env.cli("plan", "--runbook", RB)
    assert code == 0
    assert "1. prep (reversible)" in text
    assert "2. apply (irreversible, needs approval)" in text
    assert "stops before apply" in text
    assert env.factory_calls == 0


def test_run_stops_at_the_gate_then_approve_and_run_finish_it() -> None:
    env = Env()
    code, text = _run(env)
    assert code == 2
    assert "waiting for approval at stage apply" in text
    assert cli_runbook.ACTS == {"prep": 1}

    code, text = env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                         "--by", "alice", "--reference", "CHG-1")
    assert code == 0 and "approved by alice" in text
    assert "approval-recorded" in [r.action for r in env.sink.records]

    code, text = _run(env)
    assert code == 0 and "is done" in text
    assert cli_runbook.ACTS == {"prep": 1, "apply": 1, "cleanup": 1}

    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 0
    assert "apply (irreversible, needs approval): done, approved by alice" in text


def test_only_a_run_that_is_going_can_be_paused() -> None:
    env = Env()
    pause = ("pause", "--runbook", RB, "--run-id", "7", "--by", "ann")
    assert env.cli(*pause)[0] == EXIT_USAGE  # no such run
    _run(env)
    code, text = env.cli(*pause)
    assert code == EXIT_USAGE and "nothing to pause" in text

    rb = cli_runbook.deploy.runbook_id
    env.runs.set_state(rb, "7", fencing_token=9, state=RunState.RUNNING,
                       current_stage="prep", last_error=None)
    FencedLock(env.lock_store, env.clock).acquire("/res/db", timedelta(minutes=5))
    code, text = env.cli(*pause)
    run = env.runs.get(rb, "7")
    assert code == 0 and "will pause before its next stage" in text
    assert run is not None and run.pause_asked_by == "ann"
    assert env.cli(*pause, "--cancel")[0] == 0
    run = env.runs.get(rb, "7")
    assert run is not None and run.pause_asked_by is None

    env.runs.ask_pause(rb, "7", "ann")
    env.runs.set_state(rb, "7", fencing_token=9, state=RunState.PAUSED,
                       current_stage="prep", last_error=None)
    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 6 and "ann asked for a pause; run it again to carry on" in text


def test_wait_ok_exits_zero_but_still_says_waiting() -> None:
    env = Env()
    code, text = _run(env, "--wait-ok", "--log-format", "azure-devops")
    assert code == 0
    assert "##vso[task.setvariable variable=outcome;isOutput=true]waiting-for-approval" in text
    assert "##vso[task.setvariable variable=exitCode;isOutput=true]0" in text
    assert "##vso[task.logissue type=warning]" in text


def test_azure_devops_output_turns_on_by_itself_in_a_pipeline() -> None:
    env = Env()
    code, text = _run(env, environ={"TF_BUILD": "True"})
    assert code == 2
    assert "##[group]Run 7 of deploy: waiting-for-approval" in text
    assert "##[endgroup]" in text
    assert "##vso[task.setvariable variable=stage;isOutput=true]apply" in text
    code, text = _run(env)
    assert "##vso" not in text


def test_pipeline_variables_fill_in_run_id_and_who_started_it() -> None:
    env = Env()
    code, _ = env.cli("run", "--runbook", RB, "--resource", "/res/db",
                      environ={"BUILD_BUILDID": "991", "BUILD_REQUESTEDFOR": "Pat"})
    assert code == 2
    run = env.runs.get("deploy", "991")
    assert run is not None and run.started_by == "Pat"


def test_a_failed_step_reports_failed_with_its_reason(tmp_path: Path) -> None:
    env = Env()
    result_file = tmp_path / "result.json"
    code, text = _run(env, "--parameter", "prep=ready")
    assert code == 2
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    cli_runbook.ERRORS["apply"] = ProviderTerminalFailure("quota exceeded")
    code, text = _run(env, "--parameter", "prep=ready", "--result-file", str(result_file))
    assert code == 1
    assert "failed at stage apply" in text and "quota exceeded" in text
    payload = json.loads(result_file.read_text())
    assert payload["outcome"] == "failed" and payload["exit_code"] == 1
    apply_row = next(s for s in payload["stages"] if s["id"] == "apply")
    assert apply_row["state"] == "failed"
    assert "quota exceeded" in apply_row["post_condition"]

    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 1 and "quota exceeded" in text


def test_a_stage_that_failed_says_to_reopen_it_and_that_works() -> None:
    env = Env()
    cli_runbook.ERRORS["prep"] = ProviderTerminalFailure("quota exceeded")
    reopen = f"astromech reopen --runbook={RB} --run-id=7 --stage prep --by <your name>"
    code, text = _run(env)
    assert code == 1 and reopen in text and "--confirm-irreversible" not in text

    cli_runbook.ERRORS.clear()
    code, text = _run(env)  # the cause is fixed, but the failure is saved
    assert code == 1 and cli_runbook.ACTS == {"prep": 1} and reopen in text
    assert reopen in env.cli("status", "--runbook", RB, "--run-id", "7")[1]

    assert env.cli("reopen", "--runbook", RB, "--run-id", "7", "--stage", "prep",
                   "--by", "op", "--reason", "quota raised")[0] == 0
    assert _run(env)[0] == 2 and cli_runbook.ACTS == {"prep": 2}


def test_a_failed_stage_that_cant_be_undone_says_to_check_first() -> None:
    env = Env()
    _run(env)
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    cli_runbook.ERRORS["apply"] = ProviderTerminalFailure("quota exceeded")
    code, text = _run(env)
    assert code == 1 and "--stage apply" in text
    assert "can't be undone, so reopening it also needs --confirm-irreversible" in text


def test_a_stage_that_stopped_before_it_was_recorded_says_to_run_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_signed_in(*_: object) -> str:
        raise PreIssuanceFailure("not signed in")

    env = Env()
    with monkeypatch.context() as broken:
        broken.setattr(cli_runbook.Step, "observe", not_signed_in)
        code, text = _run(env)
    assert code == 1 and "prep (reversible): not started" in text
    assert "Fix the cause, then run the same run id again." in text and "reopen" not in text
    assert _run(env)[0] == 2


@pytest.mark.parametrize(("word", "typed"), [
    ("--sqlite-path=C:\\Users\\ann\\state.db", "--sqlite-path=C:\\Users\\ann\\state.db"),
    ("--reason=<why>", '"--reason=<why>"'),
    ("--run-id=7; calc", '"--run-id=7; calc"'),
    ("--set=C:\\Users\\O'Brien\\set.json", '"--set=C:\\Users\\O\'Brien\\set.json"'),
    ("--set=it's $HOME", "'--set=it''s $HOME'"),
    ('--run-id=a"b', "'--run-id=a\"b'"),
])
def test_a_command_to_paste_into_powershell_is_quoted(word: str, typed: str) -> None:
    assert _for_powershell(word) == typed


def test_the_reopen_command_quotes_a_run_id_with_a_space() -> None:
    env = Env()
    cli_runbook.ERRORS["prep"] = ProviderTerminalFailure("quota exceeded")
    text = env.cli("run", "--runbook", RB, "--run-id", "a b", "--resource", "demo")[1]
    quoted = '"--run-id=a b"' if os.name == "nt" else shlex.quote("--run-id=a b")
    assert f"{quoted} --stage prep" in text


def test_a_stage_that_never_started_says_to_run_again_and_that_works() -> None:
    env = Env()
    cli_runbook.ERRORS["prep"] = PreIssuanceFailure("not signed in")
    code, text = _run(env)
    assert code == 1 and "Fix the cause, then run the same run id again." in text
    assert "reopen" not in text
    cli_runbook.ERRORS.clear()
    assert _run(env)[0] == 2


def test_an_unknown_outcome_reports_needs_a_look_with_its_reason() -> None:
    env = Env()
    _run(env)
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    cli_runbook.ERRORS["apply"] = TimeoutError("socket timed out")
    code, text = _run(env, "--json")
    assert code == 3
    payload = json.loads(text)
    assert payload["outcome"] == "indeterminate"
    assert "socket timed out" in payload["message"]
    apply_row = next(s for s in payload["stages"] if s["id"] == "apply")
    assert apply_row["state"] == "in-progress"
    assert "socket timed out" in apply_row["last_error"]

    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 3 and "socket timed out" in text


def test_status_of_a_run_whose_worker_died_says_needs_a_look() -> None:
    env = Env()
    env.runs.open(runbook_id="deploy", run_id="7", resource_id="/res/db",
                  parameters={}, started_by="p")
    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 3 and "worker probably stopped" in text

    FencedLock(env.lock_store, env.clock).acquire("/res/db", timedelta(minutes=5))
    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 4 and "running it now" in text


def test_busy_resource_exits_4_and_does_nothing() -> None:
    env = Env()
    FencedLock(env.lock_store, env.clock).acquire("/res/db", timedelta(minutes=5))
    code, text = _run(env)
    assert code == 4
    assert cli_runbook.ACTS == {}


def test_reopen_needs_confirmation_for_an_irreversible_stage_then_lets_it_rerun() -> None:
    env = Env()
    _run(env)
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    cli_runbook.ERRORS["apply"] = TimeoutError("socket timed out")
    assert _run(env)[0] == 3
    del cli_runbook.ERRORS["apply"]
    assert _run(env)[0] == 3  # still stuck: never re-issued blindly
    assert cli_runbook.ACTS["apply"] == 1

    code, text = env.cli("reopen", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                         "--reason", "checked: nothing changed", "--by", "op")
    assert code == EXIT_USAGE and "--confirm-irreversible" in text

    code, text = env.cli("reopen", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                         "--reason", "checked: nothing changed", "--by", "op",
                         "--confirm-irreversible")
    assert code == 0 and "reopened" in text
    rec = env.ledger.lookup("deploy", "7", APPLY, "/res/db")
    assert rec is not None and rec.state is OperationState.INTENDED
    run = env.runs.get("deploy", "7")
    assert run is not None and run.state is RunState.INDETERMINATE
    assert "stage-reopened" in [r.action for r in env.sink.records]

    code, _ = _run(env)
    assert code == 0
    assert cli_runbook.ACTS["apply"] == 2


def test_reopen_refuses_a_stage_that_is_not_stuck() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("reopen", "--runbook", RB, "--run-id", "7", "--stage", "prep",
                         "--reason", "x", "--by", "op")
    assert code == EXIT_USAGE and "completed" in text


@pytest.mark.parametrize("argv, needle", [
    (["status", "--runbook", RB, "--run-id", "nope"], "no run 'nope'"),
    (["run", "--runbook", RB, "--run-id", "1"], "--resource"),
    (["run", "--runbook", "nomodule_xyz:thing", "--run-id", "1", "--resource", "r"],
     "cannot import"),
    (["plan", "--runbook", "tests.cli_runbook:not_a_runbook"], "not an astromech Runbook"),
    (["plan", "--runbook", "tests.cli_runbook"], "package.module:name"),
    (["plan"], "say which runbook"),
    (["approve", "--runbook", RB, "--run-id", "7", "--stage", "nope", "--by", "a"],
     "nope"),
    (["run", "--runbook", RB, "--run-id", "1", "--resource", "r", "--parameter", "bad"],
     "key=value"),
])
def test_bad_requests_exit_64_with_a_plain_reason(argv: list[str], needle: str) -> None:
    env = Env()
    _run(env)
    code, text = env.cli(*argv)
    assert code == EXIT_USAGE
    assert needle in text


@pytest.mark.parametrize(("old", "new"), [
    ("--input", "--parameter"), ("--inputs-file", "--parameters-file")])
def test_an_option_under_its_old_name_says_the_new_one(
    old: str, new: str, capsys: pytest.CaptureFixture[str],
) -> None:
    for given in ([old, "a=1"], [f"{old}=a=1"]):
        assert _run(Env(), *given)[0] == EXIT_USAGE
        assert f"{old} is now {new}" in capsys.readouterr().err


def test_approving_an_ungated_stage_is_a_bad_request() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "prep",
                         "--by", "a")
    assert code == EXIT_USAGE and "not gated" in text


def test_reusing_a_run_id_with_other_parameters_is_a_bad_request() -> None:
    env = Env()
    _run(env, "--parameter", "prep=a")
    code, text = _run(env, "--parameter", "prep=b")
    assert code == EXIT_USAGE and "different parameters" in text


def test_parameters_file_is_read_and_flags_override_it(tmp_path: Path) -> None:
    env = Env()
    f = tmp_path / "parameters.json"
    f.write_text(json.dumps({"prep": "from-file", "other": "x"}))
    _run(env, "--parameters-file", str(f), "--parameter", "prep=from-flag")
    run = env.runs.get("deploy", "7")
    assert run is not None and dict(run.parameters) == {"prep": "from-flag", "other": "x"}
    assert cli_runbook.STATE["prep"] == "from-flag"


def test_a_runbook_factory_function_is_accepted() -> None:
    env = Env()
    code, _ = env.cli("plan", "--runbook", "tests.cli_runbook:make_deploy")
    assert code == 0


def test_plan_with_a_run_id_shows_where_the_run_is() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("plan", "--runbook", RB, "--run-id", "7", "--json")
    assert code == 0
    payload = json.loads(text)
    assert payload["stage"] == "apply"
    assert [s["state"] for s in payload["stages"]] == ["completed", "not-started", "not-started"]


def test_an_unexpected_error_exits_3_not_a_traceback() -> None:
    def broken(args: argparse.Namespace, environ: Mapping[str, str]) -> Services:
        raise ConnectionError("table endpoint unreachable")

    out = io.StringIO()
    code = main(["run", "--runbook", RB, "--run-id", "1", "--resource", "r"],
                services_factory=broken, environ={}, stdout=out)
    assert code == 3
    assert "ConnectionError: table endpoint unreachable" in out.getvalue()


def test_logging_command_values_are_escaped() -> None:
    env = Env()
    cli_runbook.ERRORS["prep"] = TimeoutError("line one\nline two; 100%]")
    code, text = _run(env, "--log-format", "azure-devops")
    assert code == 3
    issue = next(line for line in text.splitlines() if "logissue type=error" in line)
    assert "line one%0Aline two; 100%AZP25]" in issue


def test_table_services_needs_somewhere_to_keep_state() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1"], environ={}, stdout=out)
    assert code == EXIT_USAGE and "--table-endpoint" in out.getvalue()


def test_pipeline_credential_names_what_is_missing() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-endpoint", "https://acct.table.core.windows.net",
                 "--credential", "azure-pipelines"],
                environ={"AZURESUBSCRIPTION_TENANT_ID": "t"}, stdout=out)
    assert code == EXIT_USAGE
    assert "SYSTEM_ACCESSTOKEN" in out.getvalue()
    assert "AZURESUBSCRIPTION_CLIENT_ID" in out.getvalue()


def test_github_credential_names_what_is_missing() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-endpoint", "https://acct.table.core.windows.net",
                 "--credential", "github-actions"],
                environ={"AZURE_TENANT_ID": "t"}, stdout=out)
    assert code == EXIT_USAGE
    assert "AZURE_CLIENT_ID" in out.getvalue()
    assert "ACTIONS_ID_TOKEN_REQUEST_TOKEN" in out.getvalue()


def test_json_lines_audit_sink_continues_sequences(tmp_path: Path) -> None:
    path = str(tmp_path / "audit.jsonl")
    clock = FakeClock()
    first = AuditEmitter(JsonLinesAuditSink(path), clock)
    kwargs = dict(
        runbook_id="deploy", run_id="7", stage=None, action="run-started",
        request_claims="{}", human_identity="p", workload_identity="w",
        approval_ref="", fencing_token=1, before_state=None, after_state=None,
        rpo_snapshot=None, artifact_digests=(), native_exit_codes=(), ledger_ref="k",
    )
    assert first.emit(**kwargs).sequence == 1  # type: ignore[arg-type]
    assert first.emit(**kwargs).sequence == 2  # type: ignore[arg-type]
    again = AuditEmitter(JsonLinesAuditSink(path), clock)
    assert again.emit(**kwargs).sequence == 3  # type: ignore[arg-type]
    rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
    assert [r["sequence"] for r in rows] == [1, 2, 3]
    assert rows[0]["action"] == "run-started" and rows[0]["stage"] is None


class FileAuditEnv(Env):
    """Env whose audit trail is a real (hash-chained) JSON-lines file."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.file_sink = JsonLinesAuditSink(str(path))

    def factory(self, args: argparse.Namespace, environ: Mapping[str, str]) -> Services:
        svc = super().factory(args, environ)
        svc.audit = AuditEmitter(self.file_sink, self.clock)
        svc.audit_reader = self.file_sink
        return svc


def test_audit_command_prints_the_trail_and_checks_the_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    env = FileAuditEnv(path)
    _run(env)
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply",
            "--by", "alice", "--reference", "CHG-1")
    _run(env)
    code, text = env.cli("audit", "--runbook", RB, "--run-id", "7",
                         "--log-format", "azure-devops")
    assert code == 0, text
    assert "approval-recorded [apply] by alice" in text
    assert "Hash chain intact" in text
    assert "##vso[task.setvariable variable=auditHeadHash;isOutput=true]" in text

    lines = path.read_text().splitlines()
    approval = next(i for i, ln in enumerate(lines) if "approval-recorded" in ln)
    lines[approval] = lines[approval].replace('"alice"', '"mallory"')
    path.write_text("\n".join(lines) + "\n")
    env.file_sink = JsonLinesAuditSink(str(path))
    code, text = env.cli("audit", "--runbook", RB, "--run-id", "7", "--json")
    assert code == 1
    payload = json.loads(text)
    assert payload["outcome"] == "broken"
    assert any("was changed" in p for p in payload["problems"])


def test_audit_command_with_no_records_exits_1(tmp_path: Path) -> None:
    env = FileAuditEnv(tmp_path / "audit.jsonl")
    code, text = env.cli("audit", "--runbook", RB, "--run-id", "nope")
    assert code == 1 and "No audit records" in text


def test_audit_store_defaults_to_write_once_blobs() -> None:
    from astromech.cli import build_parser

    args = build_parser({}).parse_args(["status", "--runbook", RB])
    assert (args.audit_store, args.audit_container) == ("blob", "astromech-audit")
    assert args.audit_table == "astromechaudit"  # used with --audit-store table
    args = build_parser({"ASTROMECH_AUDIT_STORE": "file"}).parse_args(
        ["status", "--runbook", RB])
    assert args.audit_store == "file"


@pytest.mark.parametrize("value", ["blobs", "Blob", "TABLE", ""])
def test_an_unknown_audit_store_in_the_environment_is_refused(value: str) -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-connection-string", "UseDevelopmentStorage=true"],
                environ={"ASTROMECH_AUDIT_STORE": value}, stdout=out)
    assert code == EXIT_USAGE, out.getvalue()
    assert "ASTROMECH_AUDIT_STORE must be blob, table or file" in out.getvalue()


_ENDPOINT = "https://acct.table.core.windows.net"
_EMULATOR = "UseDevelopmentStorage=true"


@pytest.mark.parametrize(("flags", "environ"), [
    (("--table-endpoint", _ENDPOINT, "--table-connection-string", _EMULATOR), {}),
    (("--table-endpoint", _ENDPOINT),
     {"ASTROMECH_TABLE_CONNECTION_STRING": _EMULATOR}),
    (("--table-connection-string", _EMULATOR),
     {"ASTROMECH_TABLE_ENDPOINT": _ENDPOINT}),
    ((), {"ASTROMECH_TABLE_ENDPOINT": _ENDPOINT,
          "ASTROMECH_TABLE_CONNECTION_STRING": _EMULATOR}),
])
def test_an_endpoint_and_a_connection_string_together_are_refused(
    flags: tuple[str, ...], environ: dict[str, str]
) -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1", *flags],
                environ=environ, stdout=out)
    assert code == EXIT_USAGE, out.getvalue()
    assert "say where the state lives only once" in out.getvalue()


def test_audit_table_must_differ_from_the_state_table() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-connection-string",
                 "DefaultEndpointsProtocol=http;AccountName=a;AccountKey=a2V5;"
                 "TableEndpoint=http://127.0.0.1:1/a;",
                 "--table-name", "astro", "--audit-store", "table",
                 "--audit-table", "ASTRO"],
                environ={}, stdout=out)
    assert code == EXIT_USAGE and "table of their own" in out.getvalue()


def test_approvals_table_must_differ_from_the_others() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-connection-string",
                 "DefaultEndpointsProtocol=http;AccountName=a;AccountKey=a2V5;"
                 "TableEndpoint=http://127.0.0.1:1/a;BlobEndpoint=http://127.0.0.1:2/a;",
                 "--table-name", "astro", "--approvals-table", "Astro"],
                environ={}, stdout=out)
    assert code == EXIT_USAGE and "--approvals-table" in out.getvalue()


def test_approve_needs_a_name_and_ignores_who_queued_the_build() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                         environ={"BUILD_REQUESTEDFOR": "whoever queued it"})
    assert code == EXIT_USAGE and "--by" in text
    assert env.approvals.find("deploy", "7", "apply") is None


def test_approve_records_evidence_and_the_first_approval_stands() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                         "--by", "alice", "--evidence", "https://ado.example/approvals/9",
                         "--json")
    payload = json.loads(text)
    assert code == 0 and payload["outcome"] == "approved"
    assert payload["evidence"] == "https://ado.example/approvals/9"
    code, text = env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                         "--by", "mallory")
    assert code == 0 and "already approved by alice" in text
    assert [r.human_identity for r in env.sink.records
            if r.action == "approval-recorded"] == ["alice"]
    approved = [r for r in env.sink.records if r.action == "approval-recorded"][0]
    assert approved.approval_ref == "https://ado.example/approvals/9"


def test_approving_an_unknown_run_is_a_bad_request() -> None:
    env = Env()
    code, text = env.cli("approve", "--runbook", RB, "--run-id", "404", "--stage", "apply",
                         "--by", "alice")
    assert code == EXIT_USAGE and "no run" in text


@pytest.mark.io
def test_blob_audit_store_needs_a_blob_endpoint() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-endpoint", "https://tables.example.test",
                 "--audit-store", "blob"], environ={}, stdout=out)
    assert code == EXIT_USAGE and "--blob-endpoint" in out.getvalue()


def test_allow_mutable_comes_from_the_environment() -> None:
    from astromech.cli import build_parser

    args = build_parser({"ASTROMECH_AUDIT_ALLOW_MUTABLE": "true"}).parse_args(
        ["status", "--runbook", RB])
    assert args.audit_allow_mutable is True
    assert build_parser({}).parse_args(["status", "--runbook", RB]).audit_allow_mutable is False


# --------------------------------------------------------------------------- #
# The runbook version pin
# --------------------------------------------------------------------------- #


def _run2(env: Env, *extra: str, environ: Mapping[str, str] | None = None) -> tuple[int, str]:
    return env.cli("run", "--runbook", RB2, "--run-id", "7", "--resource", "/res/db",
                   *extra, environ=environ)


def _repin(env: Env, *extra: str) -> tuple[int, str]:
    return env.cli("repin", "--runbook", RB2, "--run-id", "7", *extra)


def test_run_exits_5_and_does_nothing_when_the_runbook_changed() -> None:
    env = Env()
    assert _run(env)[0] == 2
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    code, text = _run2(env, "--json")
    payload = json.loads(text)
    assert code == 5 and payload["exit_code"] == 5
    assert payload["outcome"] == "runbook-changed"
    assert "astromech repin --run-id 7" in payload["message"]
    assert payload["runbook_version"]["state"] == "changed"
    assert payload["runbook_version"]["pinned"] == cli_runbook.deploy.version.fingerprint
    assert payload["runbook_version"]["current"] == cli_runbook.deploy_v2.version.fingerprint
    assert payload["runbook_version"]["current_label"] == "2"
    assert payload["run"]["state"] == "waiting-for-approval"  # untouched
    assert cli_runbook.ACTS == {"prep": 1}
    assert "runbook-version-changed" in [r.action for r in env.sink.records]
    # The old code still resumes it.
    assert _run(env)[0] == 0


def test_a_failed_run_whose_runbook_changed_says_to_repin_before_it_can_be_reopened() -> None:
    env = Env()
    cli_runbook.ERRORS["prep"] = ProviderTerminalFailure("quota exceeded")
    _run(env)
    status = ("status", "--runbook", RB2, "--run-id", "7")
    text = env.cli(*status)[1]
    assert "astromech repin" in text and "astromech reopen" not in text
    assert _repin(env, "--by", "alice", "--reason", "fix")[0] == 0
    assert "astromech reopen" in env.cli(*status)[1]


def test_a_changed_runbook_shows_as_an_error_and_an_output_in_a_pipeline() -> None:
    env = Env()
    _run(env)
    code, text = _run2(env, environ={"TF_BUILD": "True"})
    assert code == 5
    assert "##vso[task.logissue type=error]Run 7 did nothing: runbook 'deploy' is not" in text
    assert "##vso[task.setvariable variable=outcome;isOutput=true]runbook-changed" in text
    assert "##vso[task.setvariable variable=exitCode;isOutput=true]5" in text


def test_approve_and_reopen_refuse_a_changed_runbook() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("approve", "--runbook", RB2, "--run-id", "7", "--stage", "apply",
                         "--by", "alice", "--json")
    assert code == 5 and json.loads(text)["outcome"] == "runbook-changed"
    assert env.approvals.find("deploy", "7", "apply") is None
    assert "approval-recorded" not in [r.action for r in env.sink.records]

    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    cli_runbook.ERRORS["apply"] = TimeoutError("socket timed out")
    assert _run(env)[0] == 3
    code, text = env.cli("reopen", "--runbook", RB2, "--run-id", "7", "--stage", "apply",
                         "--reason", "checked", "--by", "op", "--confirm-irreversible")
    assert code == 5 and "is not the code run 7 began with" in text
    rec = env.ledger.lookup("deploy", "7", APPLY, "/res/db")
    assert rec is not None and rec.state is OperationState.IN_PROGRESS  # not reopened


def test_status_and_plan_still_work_and_warn() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("status", "--runbook", RB2, "--run-id", "7")
    assert code == 2  # the run's own state, not 5
    assert "WARNING: runbook 'deploy' is not the code run 7 began with" in text
    assert "Nothing was done" not in text
    code, text = env.cli("plan", "--runbook", RB2, "--run-id", "7", "--json")
    assert code == 0 and json.loads(text)["runbook_version"]["state"] == "changed"
    # No warning when nothing changed.
    code, text = env.cli("status", "--runbook", RB, "--run-id", "7")
    assert code == 2 and "WARNING" not in text.replace("WARNING: Run 7", "")
    assert "is not the code" not in text


def test_plan_without_a_run_shows_the_version() -> None:
    env = Env()
    code, text = env.cli("plan", "--runbook", RB2)
    assert code == 0
    assert f"Runbook version: 2 ({cli_runbook.deploy_v2.version.short})" in text
    assert env.factory_calls == 0


def test_repin_lets_the_next_run_continue() -> None:
    env = Env()
    _run(env)
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    assert _run2(env)[0] == 5

    code, text = _repin(env, "--by", "alice", "--reason", "fix cleanup", "--json")
    payload = json.loads(text)
    assert code == 0 and payload["outcome"] == "repinned"
    assert payload["approved_by"] == "alice" and payload["reason"] == "fix cleanup"
    assert payload["changes"] == ["the version label added"]
    assert payload["runbook_version"]["state"] == "accepted"
    recorded = [r for r in env.sink.records if r.action == "runbook-repin-recorded"]
    assert len(recorded) == 1 and recorded[0].human_identity == "alice"
    assert recorded[0].approval_ref == "fix cleanup"
    assert recorded[0].before_state == cli_runbook.deploy.version.fingerprint
    assert recorded[0].after_state == cli_runbook.deploy_v2.version.fingerprint
    # The pin has not moved yet: repin writes approvals and audit only.
    run = env.runs.get("deploy", "7")
    assert run is not None and run.runbook_version == cli_runbook.deploy.version.fingerprint

    code, text = env.cli("status", "--runbook", RB2, "--run-id", "7")
    assert "alice accepted the change (fix cleanup)" in text and "WARNING: runbook" not in text
    # Approving on the new code is allowed once the change is accepted.
    assert _run2(env)[0] == 0
    assert cli_runbook.ACTS == {"prep": 1, "apply": 1, "cleanup": 1}
    actions = [r.action for r in env.sink.records]
    assert actions.count("runbook-repin-recorded") == 1  # not written twice
    assert actions.count("runbook-repinned") == 1
    run = env.runs.get("deploy", "7")
    assert run is not None and run.runbook_version == cli_runbook.deploy_v2.version.fingerprint


def test_repin_needs_a_name_and_a_reason() -> None:
    env = Env()
    _run(env)
    code, text = _repin(env, "--reason", "why")
    assert code == EXIT_USAGE and "--by" in text
    code, text = _repin(env, "--by", "alice")
    assert code == EXIT_USAGE and "--reason" in text
    assert env.approvals.repins("deploy", "7") == ()


def test_repin_is_insert_only_and_says_when_there_is_nothing_to_accept() -> None:
    env = Env()
    _run(env)
    code, text = env.cli("repin", "--runbook", RB, "--run-id", "7",
                         "--by", "alice", "--reason", "why")
    assert code == 0 and "nothing to accept" in text
    assert _repin(env, "--by", "alice", "--reason", "first")[0] == 0
    code, text = _repin(env, "--by", "mallory", "--reason", "second")
    assert code == 0 and "already accepted" in text and "by alice" in text
    assert [r.approved_by for r in env.approvals.repins("deploy", "7")] == ["alice"]

    code, text = env.cli("repin", "--runbook", RB2, "--run-id", "404",
                         "--by", "alice", "--reason", "why")
    assert code == EXIT_USAGE and "no run" in text


def test_repin_refuses_a_finished_run_and_a_run_with_no_pin() -> None:
    env = Env()
    env.runs.open(runbook_id="deploy", run_id="7", resource_id="/res/db",
                  parameters={}, started_by="p")  # a run from before pins
    code, text = _repin(env, "--by", "alice", "--reason", "why")
    assert code == EXIT_USAGE and "no runbook version yet" in text

    env = Env()
    _run(env)
    env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply", "--by", "a")
    assert _run(env)[0] == 0
    code, text = _repin(env, "--by", "alice", "--reason", "why")
    assert code == EXIT_USAGE and "finished" in text
    # ... and a finished run is not flagged by status either.
    code, text = env.cli("status", "--runbook", RB2, "--run-id", "7")
    assert code == 0 and "is not the code" not in text


BOOK_ON_DISK = '''\
from astromech.models import Stage
from astromech.runner import Runbook, StageContext

LOG = []


class Step:
    def __init__(self, key):
        self.key = key

    def observe(self, ctx):
        return "done" if self.key in LOG else "unset"

    def desired(self, ctx):
        return "done"

    def act(self, ctx):
        LOG.append(self.key)
        return None


runbook = Runbook("ondisk", [
    (Stage("one"), Step("one")),
    (Stage("two", gated=True), Step("two")),
])
'''


def test_editing_the_runbook_file_between_runs_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole thing over a real file: run to the gate, edit the file, resume."""
    import importlib
    import sys

    book = tmp_path / "ondisk_book.py"
    book.write_text(BOOK_ON_DISK, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)

    def fresh_process(*argv: str) -> tuple[int, str]:
        sys.modules.pop("ondisk_book", None)
        importlib.invalidate_caches()
        return env.cli(*argv, "--runbook", "ondisk_book:runbook", "--run-id", "1")

    env = Env()
    try:
        assert fresh_process("run", "--resource", "/r")[0] == 2
        # A new process with the same file: same fingerprint, so approve works.
        assert fresh_process("approve", "--stage", "two", "--by", "alice")[0] == 0

        book.write_text(BOOK_ON_DISK.replace('LOG.append(self.key)',
                                             'LOG.append(self.key + "!")'),
                        encoding="utf-8")
        code, text = fresh_process("run", "--resource", "/r")
        assert code == 5 and "ondisk_book.py changed" in text
        assert "the stage declaration" not in text

        # Windows line endings on the original file are not a change.
        book.write_bytes(BOOK_ON_DISK.replace("\n", "\r\n").encode("utf-8"))
        assert fresh_process("run", "--resource", "/r")[0] == 0
    finally:
        sys.modules.pop("ondisk_book", None)


def test_a_runbook_whose_pinned_source_is_missing_is_a_bad_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    (tmp_path / "broken_book.py").write_text(
        "from astromech.models import Stage\n"
        "from astromech.runner import Runbook\n"
        "class S:\n"
        "    def observe(self, ctx): return ''\n"
        "    def desired(self, ctx): return None\n"
        "    def act(self, ctx): return None\n"
        "runbook = Runbook('b', [(Stage('one'), S())], sources=['missing.ps1'])\n",
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    try:
        code, text = Env().cli("plan", "--runbook", "broken_book:runbook")
        assert code == EXIT_USAGE and "missing.ps1" in text
    finally:
        sys.modules.pop("broken_book", None)


# --------------------------------------------------------------------------- #
# A run cannot approve its own gates
# --------------------------------------------------------------------------- #


def test_run_refuses_when_its_identity_can_write_approvals() -> None:
    env = Env()
    env.runner_can_approve = True
    code, text = _run(env)
    assert code == EXIT_USAGE
    assert "can write to the approvals table 'astromechapprovals'" in text
    assert "Storage Table Data Reader" in text
    assert cli_runbook.ACTS == {}
    assert env.runs.get("deploy", "7") is None


def test_allow_self_approval_runs_anyway_with_a_warning() -> None:
    env = Env()
    env.runner_can_approve = True
    code, text = _run(env, "--allow-self-approval")
    assert code == 2
    assert "Running anyway (--allow-self-approval)" in text
    assert cli_runbook.ACTS == {"prep": 1}


def test_allow_self_approval_can_come_from_the_environment() -> None:
    env = Env()
    env.runner_can_approve = True
    code, text = _run(env, environ={"ASTROMECH_ALLOW_SELF_APPROVAL": "true"})
    assert code == 2
    assert "Running anyway" in text


def test_a_runner_that_cannot_write_approvals_runs_with_no_warning() -> None:
    env = Env()
    code, text = _run(env)
    assert code == 2
    assert "approvals table" not in text


@pytest.mark.parametrize("conn, local", [
    ("UseDevelopmentStorage=true", True),
    ("DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=k;"
     "TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;", True),
    ("AccountName=a;AccountKey=k;TableEndpoint=http://localhost:10002/a", True),
    ("DefaultEndpointsProtocol=https;AccountName=prod;AccountKey=k;"
     "EndpointSuffix=core.windows.net", False),
    ("AccountName=a;AccountKey=k;TableEndpoint=https://a.table.core.windows.net", False),
    ("AccountName=a;AccountKey=k;TableEndpoint=https://127.0.0.1.evil.example/a", False),
])
def test_only_a_local_emulator_skips_the_approvals_write_check(
    conn: str, local: bool
) -> None:
    from astromech.cli import is_local_emulator

    assert is_local_emulator(conn) is local


@pytest.mark.parametrize("conn, blob", [
    ("UseDevelopmentStorage=true", True),
    ("AccountName=a;AccountKey=k;TableEndpoint=http://127.0.0.1:10002/a;"
     "BlobEndpoint=http://127.0.0.1:10000/a", True),
    ("AccountName=a;AccountKey=k;TableEndpoint=http://localhost:10002/a", False),
    ("AccountName=a;AccountKey=k;TableEndpoint=http://[::1]:10002/a;"
     "BlobEndpoint=http://[::1]:10000/a", True),
])
def test_a_local_connection_string_is_allowed(conn: str, blob: bool) -> None:
    from astromech.cli import check_local_connection_string

    check_local_connection_string(conn, blob=blob)


@pytest.mark.parametrize("conn, blob, says", [
    # The account's own Azure endpoints, worked out from its name.
    ("DefaultEndpointsProtocol=https;AccountName=prod;AccountKey=k;"
     "EndpointSuffix=core.windows.net", False, "TableEndpoint"),
    ("AccountName=a;AccountKey=k;TableEndpoint=https://a.table.core.windows.net",
     False, "a.table.core.windows.net is not on this machine"),
    ("AccountName=a;AccountKey=k;TableEndpoint=https://127.0.0.1.evil.example/a",
     False, "evil.example/a is not on this machine"),
    # A local table, but the audit blobs would go to Azure.
    ("AccountName=a;AccountKey=k;TableEndpoint=http://127.0.0.1:10002/a", True,
     "BlobEndpoint"),
    ("AccountName=a;AccountKey=k;TableEndpoint=http://127.0.0.1:10002/a;"
     "BlobEndpoint=https://a.blob.core.windows.net", True,
     "a.blob.core.windows.net is not on this machine"),
    # Any endpoint it names counts, even one Astromech does not use.
    ("AccountName=a;AccountKey=k;TableEndpoint=http://127.0.0.1:10002/a;"
     "QueueEndpoint=https://a.queue.core.windows.net", False,
     "a.queue.core.windows.net is not on this machine"),
])
def test_a_connection_string_that_leaves_this_machine_is_refused(
        conn: str, blob: bool, says: str) -> None:
    from astromech.cli import UsageError, check_local_connection_string

    with pytest.raises(UsageError, match="local emulator only") as caught:
        check_local_connection_string(conn, blob=blob)
    assert says in str(caught.value)


def test_the_cli_refuses_an_azure_connection_string_before_connecting() -> None:
    out = io.StringIO()
    code = main(["status", "--runbook", RB, "--run-id", "1",
                 "--table-connection-string",
                 "DefaultEndpointsProtocol=https;AccountName=prod;AccountKey=a2V5;"
                 "EndpointSuffix=core.windows.net"],
                environ={}, stdout=out)
    assert code == EXIT_USAGE
    assert "local emulator only" in out.getvalue()
    assert "a2V5" not in out.getvalue()


# --------------------------------------------------------------------------- #
# Four eyes: --require-distinct-approver
# --------------------------------------------------------------------------- #


def _approve(env: Env, by: str, *extra: str,
             environ: Mapping[str, str] | None = None) -> tuple[int, str]:
    return env.cli("approve", "--runbook", RB, "--run-id", "7", "--stage", "apply",
                   "--by", by, *extra, environ=environ)


def test_four_eyes_refuses_the_person_who_started_the_run() -> None:
    env = Env()
    assert _run(env, "--started-by", "Alice")[0] == 2
    code, text = _approve(env, "alice", "--require-distinct-approver")
    assert code == EXIT_USAGE
    assert "started this run and cannot also approve it" in text
    assert env.approvals.find("deploy", "7", "apply") is None


def test_four_eyes_accepts_someone_else() -> None:
    env = Env()
    _run(env, "--started-by", "alice")
    code, _ = _approve(env, "bob", "--require-distinct-approver")
    assert code == 0
    assert _run(env, "--started-by", "alice")[0] == 0


def test_four_eyes_accepts_a_list_with_someone_else_in_it() -> None:
    env = Env()
    _run(env, "--started-by", "alice")
    code, _ = _approve(env, "alice, bob", "--require-distinct-approver")
    assert code == 0


def test_four_eyes_can_come_from_the_environment() -> None:
    env = Env()
    _run(env, "--started-by", "alice")
    code, _ = _approve(env, "alice",
                       environ={"ASTROMECH_REQUIRE_DISTINCT_APPROVER": "true"})
    assert code == EXIT_USAGE


def test_without_four_eyes_the_starter_may_approve() -> None:
    env = Env()
    _run(env, "--started-by", "alice")
    code, _ = _approve(env, "alice")
    assert code == 0


# --------------------------------------------------------------------------- #
# An audit trail that can be edited is said to be one
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("store, where", [("table", "an Azure Table"),
                                          ("file", "a local file")])
def test_run_warns_when_the_audit_trail_can_be_edited(store: str, where: str) -> None:
    env = Env()
    code, text = _run(env, "--audit-store", store)
    assert code == 2
    assert f"the audit trail goes to {where} (--audit-store {store})" in text
    assert "this run's identity included" in text


def test_run_with_the_default_blob_store_gives_no_audit_warning() -> None:
    env = Env()
    code, text = _run(env)
    assert code == 2
    assert "the audit trail goes to" not in text


# --------------------------------------------------------------------------- #
# Declared parameters
# --------------------------------------------------------------------------- #

_BOOK = "tests.cli_runbook:"
_GIVEN = ("--parameter", "region=eu", "--parameter", "owner=pat")
_SAVED = {"region": "eu", "owner": "pat", "size": "small", "colour": ""}


def _on(env: Env, book: str, *extra: str) -> tuple[int, str]:
    return env.cli("run", "--runbook", _BOOK + book, "--run-id", "7",
                   "--resource", "/res/db", *extra)


def _approve_declared(env: Env) -> None:
    code, text = env.cli("approve", "--runbook", _BOOK + "declared", "--run-id", "7",
                         "--stage", "apply", "--by", "a")
    assert code == 0, text


def _accept(env: Env, book: str) -> None:
    code, text = env.cli("repin", "--runbook", _BOOK + book, "--run-id", "7",
                         "--by", "a", "--reason", "reviewed")
    assert code == 0, text


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("from_file", [False, True])
def test_a_refusal_names_every_missing_and_unknown_parameter_at_once(
    tmp_path: Path, as_json: bool, from_file: bool
) -> None:
    env = Env()
    if from_file:
        path = tmp_path / "parameters.json"
        path.write_text(json.dumps({"wrong": "1"}))
        argv = ["--parameters-file", str(path), "--parameter", "other=2"]
    else:
        argv = ["--parameter", "wrong=1", "--parameter", "other=2"]
    if as_json:
        argv.append("--json")
    code, text = _on(env, "declared", *argv)
    assert code == EXIT_USAGE
    if as_json:
        payload = json.loads(text)
        assert payload["outcome"] == "bad-request"
        text = payload["message"]
    assert "missing required parameter(s): region, owner" in text
    assert "unknown parameter(s): wrong, other" in text


def test_refused_parameters_leave_nothing_behind(tmp_path: Path) -> None:
    calls: list[str] = []

    class Watching(Env):
        def factory(
            self, args: argparse.Namespace, environ: Mapping[str, str]
        ) -> Services:
            svc = super().factory(args, environ)
            svc.ensure_storage = lambda **_: calls.append("ensure_storage")

            def probe() -> bool:
                calls.append("runner_can_approve")
                return False

            svc.runner_can_approve = probe
            return svc

    env = Watching()
    result = tmp_path / "result.json"
    code, _ = _on(env, "declared", "--result-file", str(result))
    assert code == EXIT_USAGE
    assert json.loads(result.read_text())["outcome"] == "bad-request"
    assert calls == []
    assert env.runs.get("deploy", "7") is None
    assert env.sink.records == []
    assert cli_runbook.ACTS == {}


def test_defaults_are_filled_in_seen_by_stages_and_saved() -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    run = env.runs.get("deploy", "7")
    assert run is not None and dict(run.parameters) == _SAVED
    assert cli_runbook.SEEN == _SAVED


def test_an_empty_value_on_a_new_run_is_not_replaced_by_the_default() -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN, "--parameter", "size=")[0] == 2
    assert cli_runbook.SEEN["size"] == ""


def test_the_same_command_carries_on_and_a_finished_run_does_nothing() -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    _approve_declared(env)
    assert _on(env, "declared", *_GIVEN)[0] == 0
    assert _on(env, "declared", *_GIVEN)[0] == 0
    assert _on(env, "declared")[0] == 0
    assert cli_runbook.ACTS == {"prep": 1, "apply": 1, "cleanup": 1}


@pytest.mark.parametrize("book", ["declared", "new_default", "no_default"])
def test_parameters_left_off_on_a_rerun_keep_the_saved_value(book: str) -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    _approve_declared(env)
    if book != "declared":
        _accept(env, book)
    code, text = _on(env, book)
    assert code == 0, text
    assert cli_runbook.SEEN == _SAVED
    assert cli_runbook.ACTS == {"prep": 1, "apply": 1, "cleanup": 1}


@pytest.mark.parametrize("case", ["same code", "accepted change", "finished"])
@pytest.mark.parametrize(("given", "name"), [
    ("region=us", "region"), ("size=large", "size"), ("note=x", "note"), ("size=", "size"),
])
def test_a_different_value_on_a_rerun_is_refused(
    case: str, given: str, name: str
) -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    _approve_declared(env)
    book = "declared"
    if case == "accepted change":
        book = "new_default"  # its default for size is "large"
        _accept(env, book)
    if case == "finished":
        assert _on(env, book)[0] == 0
    before = env.runs.get("deploy", "7")
    acts = dict(cli_runbook.ACTS)
    code, text = _on(env, book, "--parameter", given)
    assert code == EXIT_USAGE, text
    assert f"parameter(s) {name} differ" in text
    assert env.runs.get("deploy", "7") == before
    assert cli_runbook.ACTS == acts


@pytest.mark.parametrize("finished", [False, True])
def test_an_unknown_parameter_on_a_rerun_is_refused(finished: bool) -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    _approve_declared(env)
    if finished:
        assert _on(env, "declared")[0] == 0
    before = env.runs.get("deploy", "7")
    acts = dict(cli_runbook.ACTS)
    code, text = _on(env, "declared", "--parameter", "wrong=1")
    assert code == EXIT_USAGE, text
    assert "unknown parameter(s): wrong" in text
    assert env.runs.get("deploy", "7") == before
    assert cli_runbook.ACTS == acts


@pytest.mark.parametrize("source", ["flags", "file", "within the file"])
def test_two_values_for_one_parameter_are_refused(tmp_path: Path, source: str) -> None:
    env = Env()
    path = tmp_path / "parameters.json"
    if source == "flags":
        argv = [*_GIVEN, "--parameter", "region=us"]
    elif source == "file":
        path.write_text(json.dumps({"region": "us"}))
        argv = ["--parameters-file", str(path), *_GIVEN]
    else:
        path.write_text('{"region": "us", "region": "eu", "owner": "pat"}')
        argv = ["--parameters-file", str(path)]
    code, text = _on(env, "declared", *argv)
    assert code == EXIT_USAGE
    assert "parameter(s) region given two different values" in text
    assert env.runs.get("deploy", "7") is None


@pytest.mark.parametrize(("book", "name"), [
    ("adds_required", "team"), ("removes_one", "owner"), ("renames_one", "owner"),
])
def test_a_half_finished_run_cannot_take_on_changed_parameters(book: str, name: str) -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    _approve_declared(env)
    assert _on(env, book)[0] == 5  # the pin comes first
    _accept(env, book)
    before = env.runs.get("deploy", "7")
    code, text = _on(env, book)
    assert code == EXIT_USAGE, text
    assert f"parameter(s) {name}" in text
    assert "use a new run id or put the old code back" in text
    if book == "adds_required":
        assert _on(env, book, "--parameter", "team=a")[0] == EXIT_USAGE
    assert env.runs.get("deploy", "7") == before
    assert cli_runbook.ACTS == {"prep": 1}


def test_an_added_default_is_seen_by_stages_but_not_saved() -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN)[0] == 2
    _approve_declared(env)
    _accept(env, "adds_defaulted")
    code, text = _on(env, "adds_defaulted")
    assert code == 0, text
    assert cli_runbook.SEEN == {**_SAVED, "tier": "basic", "zone": "1"}
    run = env.runs.get("deploy", "7")
    assert run is not None and dict(run.parameters) == _SAVED


@pytest.mark.parametrize("with_run", [False, True])
def test_plan_lists_the_declared_parameters(with_run: bool) -> None:
    env = Env()
    extra: list[str] = []
    if with_run:
        _on(env, "declared", *_GIVEN)
        extra = ["--run-id", "7"]
    calls = env.factory_calls
    code, text = env.cli("plan", "--runbook", _BOOK + "declared", *extra)
    assert code == 0
    assert (
        "Parameters:\n"
        "  region (required): Where to deploy.\n"
        "  owner (required): Who owns it.\n"
        '  size (required, default "small"): How big.\n'
        '  colour (optional, default ""): What colour.\n'
        "  note (optional): Anything else.\n"
    ) in text
    if not with_run:
        assert env.factory_calls == calls == 0

    code, text = env.cli("plan", "--runbook", _BOOK + "declared", "--json", *extra)
    assert json.loads(text)["parameters"] == [
        {"name": "region", "description": "Where to deploy.", "required": True,
         "default": None},
        {"name": "owner", "description": "Who owns it.", "required": True,
         "default": None},
        {"name": "size", "description": "How big.", "required": True,
         "default": "small"},
        {"name": "colour", "description": "What colour.", "required": False,
         "default": ""},
        {"name": "note", "description": "Anything else.", "required": False,
         "default": None},
    ]


def test_models_picks_one_of_the_choices() -> None:
    env = Env()
    code, text = _on(env, "choosing", "--models", "codex")
    assert code == EXIT_USAGE
    assert "models must be ClaudeCode or Codex, not 'codex'" in text
    assert env.runs.get("deploy", "7") is None
    code, text = _on(env, "choosing", "--models", "Codex", "--parameter", "models=ClaudeCode")
    assert code == EXIT_USAGE, text
    assert _on(env, "choosing", "--models", "Codex")[0] == 2
    run = env.runs.get("deploy", "7")
    assert run is not None and dict(run.parameters) == {"models": "Codex"}


def test_models_is_refused_by_a_runbook_that_does_not_have_it() -> None:
    env = Env()
    assert _on(env, "declared", *_GIVEN, "--models", "Codex")[0] == EXIT_USAGE
    assert env.runs.get("deploy", "7") is None


def test_plan_lists_the_choices() -> None:
    env = Env()
    text = env.cli("plan", "--runbook", _BOOK + "choosing")[1]
    assert ('  models (optional, default "ClaudeCode"): Which AI.\n'
            "    ClaudeCode: The first.\n    Codex: The other.\n") in text
    text = env.cli("plan", "--runbook", _BOOK + "choosing", "--json")[1]
    assert json.loads(text)["parameters"][0]["choices"] == ["ClaudeCode", "Codex"]


@pytest.mark.parametrize("with_run", [False, True])
def test_plan_says_none_when_a_runbook_declares_no_parameters(with_run: bool) -> None:
    env = Env()
    extra: list[str] = []
    if with_run:
        _on(env, "declares_none")
        extra = ["--run-id", "7"]
    code, text = env.cli("plan", "--runbook", _BOOK + "declares_none", *extra)
    assert code == 0
    assert "\nParameters: none\n" in text
    code, text = env.cli("plan", "--runbook", _BOOK + "declares_none", "--json", *extra)
    assert json.loads(text)["parameters"] == []


def test_plan_of_a_runbook_without_parameters_is_unchanged() -> None:
    env = Env()
    version = cli_runbook.deploy.version
    code, text = env.cli("plan", "--runbook", RB)
    assert code == 0
    assert text == (
        "Runbook deploy: 3 stage(s), in order:\n"
        "  1. prep (reversible)\n"
        "  2. apply (irreversible, needs approval)\n"
        "  3. cleanup (reversible)\n"
        "A run stops before apply until it is approved.\n"
        f"Runbook version: {version.short}\n"
    )
    stages = [
        {"id": "prep", "reversibility": "reversible", "gated": False},
        {"id": "apply", "reversibility": "irreversible", "gated": True},
        {"id": "cleanup", "reversibility": "reversible", "gated": False},
    ]
    code, text = env.cli("plan", "--runbook", RB, "--json")
    assert text == json.dumps({
        "command": "plan", "runbook_id": "deploy", "outcome": "plan", "exit_code": 0,
        "stages": stages,
        "runbook_version": {"current": version.fingerprint, "current_label": None},
    }, indent=2, sort_keys=True) + "\n"


def test_plan_of_a_run_without_parameters_is_unchanged() -> None:
    env = Env()
    version = cli_runbook.deploy.version
    _run(env)
    code, text = env.cli("plan", "--runbook", RB, "--run-id", "7")
    assert code == 0
    assert text == (
        "Runbook deploy, run 7 on /res/db:\n"
        "  1. prep (reversible): done\n"
        "  2. apply (irreversible, needs approval): not started\n"
        "  3. cleanup (reversible): not started\n"
    )
    blank = {"last_error": None, "approved_by": None, "approval_reference": None}
    code, text = env.cli("plan", "--runbook", RB, "--run-id", "7", "--json")
    assert text == json.dumps({
        "command": "plan", "runbook_id": "deploy", "outcome": "plan", "exit_code": 0,
        "run_id": "7", "stage": "apply",
        "run": {
            "runbook_id": "deploy", "run_id": "7", "resource_id": "/res/db",
            "started_by": "astromech-cli", "state": "waiting-for-approval",
            "current_stage": "apply", "last_error": None, "parameters": {},
            "runbook_version": version.fingerprint, "runbook_label": None,
            "approvals": {}, "pause_asked_by": None,
            "updated_at": "2026-07-21T12:00:00+00:00",
        },
        "stages": [
            {"id": "prep", "reversibility": "reversible", "gated": False,
             "state": "completed", "post_condition": "done", **blank},
            {"id": "apply", "reversibility": "irreversible", "gated": True,
             "state": "not-started", "post_condition": None, **blank},
            {"id": "cleanup", "reversibility": "reversible", "gated": False,
             "state": "not-started", "post_condition": None, **blank},
        ],
        "runbook_version": {
            "state": "ok", "pinned": version.fingerprint, "pinned_label": None,
            "current": version.fingerprint, "current_label": None,
        },
    }, indent=2, sort_keys=True) + "\n"
