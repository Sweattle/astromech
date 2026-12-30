"""Run another Azure Automation runbook, of any type, as a stage.

`AutomationRunbookStage` is a ready-made stage handler that starts a runbook
in an Azure Automation account as its own job and waits for that job to end:

    from astromech.automation_jobs import AutomationRunbookStage

    runbook = Runbook("rotate-key", [
        (Stage("rotate", Reversibility.IRREVERSIBLE, gated=True),
         AutomationRunbookStage(
             "Rotate-Key-Py", account_id=ACCOUNT,
             parameters={"vault": from_parameter("vault")})),
    ])

Why: the child can be any runbook type Automation runs (PowerShell 7.x or
5.1, Python 3, PowerShell Workflow, graphical), in Azure or on a Hybrid
Runbook Worker group (`run_on`). Every type can be started as a separate job
with the Job - Create REST call, and that call lets the caller choose the
job's name. That choice is what makes the stage resumable:

1. `act` picks a new job name (a GUID) and saves the job's URL in the ledger
   (`ctx.save_operation`) BEFORE asking Azure to create the job.
2. `act` creates the job (PUT) and returns straight away.
3. The Runner waits for the job as it waits for any saved operation:
   `operation_status` reads the job's status until it ends, or until the
   Runner's `operation_wait` is used up, when the run ends PAUSED and the
   child job carries on. Running the same run_id again finds the saved name
   and waits again, so a child job can run for longer than one run. (The
   child has its own limits: Azure stops a cloud sandbox job at three hours,
   which fails the stage as "Stopped". A child on a Hybrid Worker group has
   no such limit.)
4. When the job has Completed, `check` (if given) has the last word, as for
   every stage. Failed or Stopped fails the stage. Suspended, Blocked or
   Disconnected stops the run for a person: resume or stop the job, then run
   the same run_id again.

Nothing here creates a second job for the same attempt: a stage that is
tried again reuses the saved name (`ctx.saved_operation`). Only a person
reopening the ledger record clears it.

What the identity needs: it must be able to create and read jobs in the
Automation account (the built-in Automation Job Operator role covers both).
The child runbook's own code lives in the Automation account and is not
part of the runbook's version pin; this runbook's file, which names the
child and its parameters, is.

Astromech.Automation's New-AstroRunbookStage is the PowerShell twin. The
two save the job's URL under the same ledger prefix and read a job's status
the same way (automation/tests/Interop.Tests.ps1 checks both).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping

from azure.core.credentials import TokenCredential

from .identity import managed_identity_credential
from .leasekeeper import LeaseCheckError, LeaseLostError
from .operations import (
    OperationStatus,
    PreIssuanceFailure,
    Progress,
    ProviderTerminalFailure,
    arm_operation_status,
    automation_job_status,
    is_automation_job_url,
)
from .runner import StageContext, StageOutput

# The Automation REST API version used for jobs: the current version in the
# Job - Create reference.
JOB_API_VERSION = "2024-10-23"

# The only hosts a request may go to: Azure Resource Manager in the public
# cloud and the two sovereign clouds. The request carries the identity's
# token, so it must never be sent anywhere else.
ARM_HOSTS = ("management.azure.com", "management.usgovcloudapi.net",
             "management.chinacloudapi.cn")

# Where the account comes from when `account_id` is not given.
ACCOUNT_VARIABLE = "ASTROMECH_AUTOMATION_ACCOUNT_ID"

# Said by `observe` when the stage has no check.
UNCHECKED = "unchecked"

_ACCOUNT_ID = re.compile(
    r"^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Automation/"
    r"automationAccounts/[^/]+$", re.IGNORECASE)
# Automation's own rule for runbook names: a letter first, then letters,
# digits, '-' and '_', at most 63 characters.
_RUNBOOK_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,62}$")
_GROUP_NAME = re.compile(r"^[^/\\?#]{1,128}$")

# One request to Resource Manager: (method, url, JSON body or None) ->
# (HTTP status, response text). Tests pass their own.
Send = Callable[[str, str, str | None], tuple[int, str]]
ParameterValue = str | int | float | bool | Callable[[StageContext], str]


class AutomationRunbookStage:
    """A stage handler that runs an Automation runbook as a child job.
    See the module docstring.

    Args:
        runbook: The child runbook's name in the Automation account.
        account_id: The Automation account's Azure resource id
            (``/subscriptions/.../providers/Microsoft.Automation/automationAccounts/<name>``).
            Defaults to the ``ASTROMECH_AUTOMATION_ACCOUNT_ID`` environment
            variable, read when the stage runs if it is not set yet.
        parameters: The child runbook's parameters. Each value is text (or a
            number or bool, sent as text), or a function of the stage context
            such as `scripts.from_parameter("region")`.
        run_on: A Hybrid Runbook Worker group to run the job on; None runs it
            in Azure.
        check: A function of the stage context that reports the state of the
            world once the job has ended. Give it with `want`.
        want: The state `check` should report once the stage is done: text,
            or a function of the stage context.
        credential: The Azure sign-in to use (a `TokenCredential`, or a
            function returning one). Defaults to the managed identity.
        arm_host: Azure Resource Manager's host. Change it only for a
            sovereign cloud.
        send: For tests: sends one request instead of the real HTTP call.
    """

    # Tells the Runner that `act` returning only means "the job was created":
    # the stage is settled by the job's own status.
    act_only_starts = True

    def __init__(
        self,
        runbook: str,
        *,
        account_id: str | None = None,
        parameters: Mapping[str, ParameterValue] | None = None,
        run_on: str | None = None,
        check: Callable[[StageContext], str] | None = None,
        want: str | Callable[[StageContext], str] | None = None,
        credential: TokenCredential | Callable[[], TokenCredential] | None = None,
        arm_host: str = "management.azure.com",
        send: Send | None = None,
    ) -> None:
        # Check everything now, while the runbook's author can see the
        # mistake, not in the middle of a run.
        # With neither account_id nor the variable, the account is looked
        # up again when the stage runs, so a runbook can be imported (for
        # `astromech plan`, say) on a machine that does not have it set.
        given = account_id or os.environ.get(ACCOUNT_VARIABLE)
        account = _account(given) if given else None
        if not _RUNBOOK_NAME.match(runbook):
            raise ValueError(f"not a runbook name: {runbook!r}")
        if run_on is not None and not _GROUP_NAME.match(run_on):
            raise ValueError(f"not a Hybrid Worker group name: {run_on!r}")
        if (check is None) != (want is None):
            raise ValueError("give both check and want, or neither")
        if arm_host not in ARM_HOSTS:
            raise ValueError(f"arm_host must be one of {', '.join(ARM_HOSTS)}: {arm_host!r}")
        params = dict(parameters or {})
        for name, value in params.items():
            if not (callable(value) or isinstance(value, (str, int, float, bool))):
                raise ValueError(
                    f"parameter {name!r} must be text, a number, a bool or a function")
        self.runbook = runbook
        self._account_id = account
        self.parameters = params
        self.run_on = run_on
        self.check = check
        self.want = want
        self.arm_host = arm_host
        self._credential = credential
        self._resolved: TokenCredential | None = None
        self._send = send

    def __repr__(self) -> str:
        return f"AutomationRunbookStage({self.runbook!r})"

    @property
    def account_id(self) -> str:
        """The Automation account's resource id.

        Raises:
            ValueError: If it was not given and ASTROMECH_AUTOMATION_ACCOUNT_ID
                is not set (or is not an Automation account's id).
        """
        if self._account_id is None:
            given = os.environ.get(ACCOUNT_VARIABLE)
            if not given:
                raise ValueError(
                    f"say which Automation account holds {self.runbook!r}: pass "
                    f"account_id, or set {ACCOUNT_VARIABLE}")
            self._account_id = _account(given)
        return self._account_id

    # -- the handler ------------------------------------------------------ #

    def observe(self, ctx: StageContext) -> str:
        return UNCHECKED if self.check is None else self.check(ctx)

    def desired(self, ctx: StageContext) -> str | None:
        if self.want is None or isinstance(self.want, str):
            return self.want
        return self.want(ctx)

    def act(self, ctx: StageContext) -> None:
        """Create the child job, or reconnect to the one already asked for."""
        # 0. Which account? Nothing has been asked of Azure yet, so a missing
        #    account is "nothing started": safe to run again once it is set.
        try:
            account = self.account_id
        except ValueError as exc:
            raise PreIssuanceFailure(str(exc)) from None

        # 1. Which job? A stage tried again (the earlier try could not be
        #    read) finds the job's name already saved: use that one.
        url = ctx.saved_operation()
        if url is not None and not is_automation_job_url(url):
            url = None
        fresh = url is None
        if url is None:
            # A new name, saved BEFORE the job exists. If this run dies
            # between the save and the create, the next run finds the name,
            # asks Azure about it, and learns whether the create landed.
            url = (f"https://{self.arm_host}{account}/jobs/{uuid.uuid4()}"
                   f"?api-version={JOB_API_VERSION}")
            ctx.save_operation(url)
        name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]

        # 2. Reconnecting: if the job exists, there is nothing to start.
        if not fresh:
            ctx.ensure_lease()
            code, _ = self._request("GET", url, None)
            if code == 200:
                self._report(ctx, f"child job {name} of runbook {self.runbook!r} is "
                                  "already there; waiting for it")
                return None
            if code not in (404, 410):
                raise RuntimeError(
                    f"could not read child job {name} (HTTP {code}); it was not "
                    "created again")

        # 3. Create it. Parameters given as functions are worked out now,
        #    from the run's own parameters. Every value goes as text.
        values: dict[str, str] = {}
        for key, value in sorted(self.parameters.items()):
            try:
                values[key] = value(ctx) if callable(value) else str(value)
            except (LeaseLostError, PreIssuanceFailure, ProviderTerminalFailure):
                raise
            except Exception as exc:
                # No job has been asked for yet: safe to run again.
                raise PreIssuanceFailure(
                    f"parameter {key!r} could not be worked out: "
                    f"{type(exc).__name__}: {exc}") from exc
        body = json.dumps({"properties": {
            "runbook": {"name": self.runbook},
            "parameters": values,
            "runOn": self.run_on or "",
        }}, sort_keys=True, separators=(",", ":"))
        # The "still mine?" check right before the side effect. If it could not
        # be made, no job has been asked for: safe to run again.
        try:
            ctx.ensure_lease()
        except LeaseCheckError as exc:
            raise PreIssuanceFailure(str(exc)) from exc
        code, text = self._request("PUT", url, body)
        where = (f"on Hybrid Worker group {self.run_on!r}" if self.run_on
                 else "in Azure")
        if code in (200, 201):
            self._report(ctx, f"started child job {name} of runbook "
                              f"{self.runbook!r} {where}")
            return None
        reason = _error_text(text)
        if code in (400, 401, 403, 404):
            # Azure refused the create (no such runbook, a bad parameter, no
            # permission): no job exists, so the stage is safe to try again
            # once the cause is fixed.
            raise PreIssuanceFailure(
                f"Azure refused to create the child job for runbook "
                f"{self.runbook!r} (HTTP {code}){reason}")
        # Anything else (a conflict, a server error) leaves it unknown whether
        # the job exists. The name stays saved, so the next run asks Azure.
        raise RuntimeError(
            f"creating child job {name} got HTTP {code}{reason}; whether it "
            "exists is not known yet")

    def operation_status(self, ctx: StageContext, url: str) -> OperationStatus:
        """Ask Azure how the child job (or any saved operation) is going."""
        try:
            code, text = self._request("GET", url, None)
        except Exception as exc:  # noqa: BLE001 - any failure to ask is "do not know"
            return OperationStatus(Progress.UNKNOWN, f"{type(exc).__name__}: {exc}")
        if is_automation_job_url(url):
            return automation_job_status(code, text)
        return arm_operation_status(code, text)

    # -- talking to Azure ------------------------------------------------- #

    def _request(self, method: str, url: str, body: str | None) -> tuple[int, str]:
        if self._send is not None:
            return self._send(method, url, body)
        return _send_arm(self._token_credential(), method, url, body)

    def _token_credential(self) -> TokenCredential:
        # Worked out once, on first use, so building the runbook never signs in.
        if self._resolved is None:
            given = self._credential
            if given is None:
                self._resolved = managed_identity_credential()
            elif callable(given):
                self._resolved = given()
            else:
                self._resolved = given
        return self._resolved

    def _report(self, ctx: StageContext, text: str) -> None:
        # Into the log as it happens, and onto the stage's audit record.
        try:
            sys.stdout.write(f"[{ctx.stage.value}] {text}\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            pass  # a closed console must not stop the stage
        ctx.record_output(StageOutput(text=text))


def _account(text: str) -> str:
    """`text` as an Automation account's resource id, or ValueError."""
    account = text.strip().rstrip("/")
    if not _ACCOUNT_ID.match(account):
        raise ValueError(
            "account_id must be an Automation account's resource id "
            "(/subscriptions/.../providers/Microsoft.Automation/automationAccounts/"
            f"<name>): {text!r}")
    return account


def _send_arm(credential: TokenCredential, method: str, url: str,
              body: str | None) -> tuple[int, str]:
    """One request to Resource Manager, signed with `credential`. Returns the
    HTTP status and the answer's text; never raises on an HTTP status."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ARM_HOSTS:
        raise ValueError(f"not an Azure Resource Manager address ({parts.hostname})")
    token = credential.get_token(f"https://{parts.hostname}/.default").token
    data = body.encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=100) as response:  # noqa: S310 (host checked above)
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _error_text(text: str) -> str:
    """': <code>: <message>' from a Resource Manager error answer, or ''."""
    try:
        parsed = json.loads(text) if text and text.strip() else None
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    error = {str(k).lower(): v for k, v in parsed.items()}.get("error")
    if not isinstance(error, dict):
        return ""
    lowered = {str(k).lower(): v for k, v in error.items()}
    joined = ": ".join(str(lowered[k]) for k in ("code", "message") if lowered.get(k))
    if len(joined) > 300:
        joined = joined[:300] + " ...[cut]"
    return f": {joined}" if joined else ""


__all__ = [
    "ACCOUNT_VARIABLE",
    "ARM_HOSTS",
    "JOB_API_VERSION",
    "UNCHECKED",
    "AutomationRunbookStage",
]
