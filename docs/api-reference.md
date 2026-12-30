# API Reference — `astromech`

The public interface of the Astromech harness, module by module. For the
plain-English "what is each part and why does it exist" overview, read
[core-spine-components.md](core-spine-components.md) first — this document is the
precise reference that sits on top of it.

> **Conventions used below**
> - **CAS** = compare-and-set (a conditional write that only succeeds if the
>   stored value still matches what the caller expected).
> - "Seam" = a `Protocol` you implement to plug in real infrastructure; the tests
>   ship in-memory doubles for each.
> - All times are timezone-aware UTC `datetime`s, supplied via the `Clock` seam.

## Contents

- [`cli`](#module-cli) — the `astromech` command line (pipelines, operators)
- [`runner`](#module-runner) — **start here**: runs a runbook end to end
- [`runs`](#module-runs) — the per-run record
- [`approvals`](#module-approvals) — approvals and repins, in a store of their own
- [`versioning`](#module-versioning) — the runbook fingerprint a run is pinned to
- [`leasekeeper`](#module-leasekeeper) — lease heartbeat and "still mine?" check
- [`models`](#module-models) — stages, parameters, states, gate policy
- [`clock`](#module-clock) — time seam
- [`locking`](#module-locking) — fenced lease lock
- [`ledger`](#module-ledger) — idempotent operation ledger
- [`audit`](#module-audit) — tamper-evident audit trail
- [`identity`](#module-identity) — credential seam (managed identity, pipeline identity)
- [`tablekeys`](#module-tablekeys) — Azure Table key encoding
- [`tablestore`](#module-tablestore) — Azure Table lock / ledger / run back ends
- [`operations`](#module-operations) — irreversible-op contract
- [`scripts`](#module-scripts) — `ScriptStage`: a script as a stage
- [`nativeedge`](#module-nativeedge) — sealed native-command edge

---

## Module `cli`

The `astromech` command (also `python -m astromech`). Each command loads a runbook
by `--runbook package.module:name` (a `Runbook`, or a no-argument function that
returns one; the current directory is searched first).

| Command | What it does | Exit code |
| --- | --- | --- |
| `plan` | List the stages, their reversibility and gates, and the [parameters](#declared-parameters) the runbook declares (`Parameters: none` if it declares an empty list, no line if it declares nothing). With `--run-id`, also each stage's state and the next stage. Needs no store without `--run-id`. | 0 |
| `run` | `Runner.run` for `--run-id` on `--resource` with `--parameter key=value` / `--parameters-file`. Safe to repeat. `--wait-ok` turns 2 into 0. Refuses (64) before doing anything if its identity can write to the approvals table, unless `--allow-self-approval`; never checked against a local emulator. | the outcome's |
| `status` | Report a run from its run record and ledger. At a gate, `for_approval` has what the stage's handler shows (`text`), or why it can't be shown (`problem`). A run marked running with no live lease reports 3 (the worker stopped part way); with a live lease, 4. | the run's |
| `pause` | Ask a run that is going to stop before its next stage (`RunLog.ask_pause`), as `--by`. The stage that is going finishes; then the run ends `paused` (6) and `run` carries on. A gate that needs an approval comes first. `--cancel` takes it back. Refuses (64) when nothing is running the run. | 0 |
| `approve` | Record that `--by` (required: the caller says who) approved `--stage`, with `--evidence` (alias `--reference`) pointing at the caller's record. Insert-only: if the stage is already approved, that approval stands (outcome `already-approved`). Does not run anything. `--require-distinct-approver` refuses (64) when every approver named is the run's `started_by`. | 0 |
| `repin` | Approver escape: accept that the runbook's code changed since the run began, with `--by` and `--reason` (both required). Writes a `Repin` to the approvals table and a `runbook-repin-recorded` audit record; the next `run` moves the pin. Insert-only (outcome `already-repinned`); `not-needed` if nothing changed. 64 for a finished run or a run with no pin. | 0 |
| `audit` | Print the run's audit trail and `verify_chain` it. Sets output variable `auditHeadHash`. | 0 intact, 1 broken, missing or empty |
| `reopen` | Operator escape: take the resource's lease and `OperationLedger.reopen` a stuck or failed `--stage`, with `--reason` and `--by`. An irreversible stage also needs `--confirm-irreversible`. Marks the run "needs a look" until it is run again. | 0, or 4 if busy |
| `ui` | The panel: serve a page on `127.0.0.1` that runs one `--runbook`, or a runbook set (`--set FILE`, or one picked on the page from `--sets FOLDER`), until Ctrl+C. It starts `run`, `pause` and `approve` as programs of their own, with this command's settings, so a run outlives it. `--resource`, `--parameter` and `--parameters-file` fill in the page and start nothing; `--run-id` opens an existing run. A set can use [variable groups](user-guide.md#variable-groups), kept in `variable-groups.json` beside the SQLite file. `--log-folder` adds the lines of `<run id>.log` in that folder to the page's log, with who said each one. Every request but the page's own files needs the key in the printed address, except the two that sign in a [remembered browser](user-guide.md#open-the-panel). `--forget-browsers` forgets them all and stops without opening the panel. If a panel with the same records is already running on the usual port, `ui` opens that one, or is refused (64) if it was given `--runbook` or `--set`; `--port` skips this. The store defaults to `sqlite`, and any other is refused (64). `--port`, `--no-browser`. | 0 when closed, when a running panel is opened, or when the browsers are forgotten, or 64 |
| `scomp` | Scomp Trace: serve a live log as a web page on `127.0.0.1` until Ctrl+C. Takes a log file, or a folder (its newest `.log`). Needs no runbook or store, and only reads. `--port`, `--no-browser`. | 0, or 64 for no such log or a port in use |
| `groups` | `list`, `show`, `create`, `set`, `remove`, `rename`, `delete` (`--even-if-used`) and `use` (`--set FILE` with `--everything`, `--name RUNBOOK` or `--unused`) the [variable groups](user-guide.md#variable-groups). Needs no runbook or run store; `--store` defaults to `sqlite`. | 0, or 64 |

`plan`, `run`, `status`, `pause`, `approve`, `reopen`, `repin` and `audit` take
`--set FILE` (not with `--runbook`) and `--name RUNBOOK`; `--run-id` then names a
trip, and each runbook's run is `<run id>-<name>`. `run` without `--name` runs
the set in order; `status` without it reports every runbook. `plan` and `run`
also take `--environment`, `--group NAME[=RUNBOOK]` (repeatable) and
`--groups-file` `ASTROMECH_GROUPS_FILE` (as do `groups` and `ui`). Results add
`runbook` and `runbook_run_id`; `run_id` stays the trip's. See
[the user guide](user-guide.md#running-a-set-from-the-command-line).

`run`, `approve` and `reopen` do nothing and exit 5 (outcome `runbook-changed`)
when the runbook's fingerprint is not the one the run is pinned to and no repin
accepts the change. `status` and `plan --run-id` still report, with a warning.
Every result with a run carries `runbook_version` (`state`: `ok`, `unpinned`,
`accepted` or `changed`; `pinned`, `current` and their labels). `plan` without
a run prints the runbook's version.

Exit codes: 0 done, 1 failed, 2 waiting for approval, 3 needs a look, 4 busy,
5 runbook changed since the run began, 6 paused (someone asked, or Azure is still working on a
step; run the same run id again to carry on), 64
bad request (unknown runbook, run or stage; missing settings; a reused run id with
other parameters; parameters that do not fit what the runbook declares). An unexpected error (sign-in, network) reports 3 with the reason, not
a traceback.

Output: plain text on stdout. With `TF_BUILD=True` (or `--log-format azure-devops`)
it adds Azure DevOps logging commands: `task.logissue` for errors and warnings,
`##[group]` around the stage list, and output variables `outcome`, `exitCode`,
`stage`, `runId` (with `--set`, also `runbook` and `runbookRunId`). `--result-file` writes the JSON result; `--json` prints only it.

Settings (flag, then environment variable): `--runbook` `ASTROMECH_RUNBOOK`;
`--run-id` `ASTROMECH_RUN_ID`, then `BUILD_BUILDID`; `--resource`
`ASTROMECH_RESOURCE`; `--table-endpoint` `ASTROMECH_TABLE_ENDPOINT`; `--table-name`
`ASTROMECH_TABLE_NAME` (default `astromech`); `--table-connection-string`
`ASTROMECH_TABLE_CONNECTION_STRING` (for Azurite only: `check_local_connection_string` exits 64 unless every endpoint it names is on this machine, it names `TableEndpoint`, and, with `--audit-store blob`, `BlobEndpoint`; `UseDevelopmentStorage=true` is allowed; giving it and `--table-endpoint` together also exits 64); `--credential`
`ASTROMECH_CREDENTIAL` (`managed-identity` or `azure-pipelines`); `--client-id`
`ASTROMECH_CLIENT_ID`; `--workload-identity` `ASTROMECH_WORKLOAD_IDENTITY` (a label: the audit trail records the identity read from the storage token after it, `label (oid ..., app ...)`, or `(not verified: ...)` if it can't be read, and `(account key: not verified)` with a connection string);
`--audit-store` `ASTROMECH_AUDIT_STORE` (`blob`, the default, `table` or `file`; any other value, an empty one included, exits 64; `run` warns that a `table` or `file` trail can be edited);
`--blob-endpoint` `ASTROMECH_BLOB_ENDPOINT` (with `blob`; defaults to the table
endpoint's account, `.table.` swapped for `.blob.`; with a connection string its
`BlobEndpoint` is used); `--audit-container` `ASTROMECH_AUDIT_CONTAINER` (default
`astromech-audit`); `--audit-allow-mutable` `ASTROMECH_AUDIT_ALLOW_MUTABLE=true`
(write to a container with no immutability policy: emulators and trials only);
`--audit-table` `ASTROMECH_AUDIT_TABLE` (default `astromechaudit`; must differ
from `--table-name`); `--approvals-table` `ASTROMECH_APPROVALS_TABLE` (default
`astromechapprovals`; must differ from the other tables); `--audit-file` `ASTROMECH_AUDIT_FILE` (with
`--audit-store file`, default `astromech-audit.jsonl`);
`--lease-ttl` `ASTROMECH_LEASE_TTL` (seconds, default 300); `--result-file`
`ASTROMECH_RESULT_FILE`; `--started-by` defaults to `BUILD_REQUESTEDFOR`.
`approve --by` has no default: the person who queued a build is not the person
who approved it.

For tests, `main(argv, services_factory=..., environ=..., stdout=...)` takes a
factory that returns a `Services` (lock store, ledger, run log, approval log,
audit emitter, clock, and optionally an `audit_reader` for `audit` and for the
Runner's catch-up) instead of the Azure Table one. `run` and `reopen` create the
state and audit tables (or the audit container) if they are missing, and
`approve` the approvals and audit tables. A 403 on create is ignored: with grants
scoped to single tables, create the tables once at setup; with `--audit-store blob` they stop
with exit 64 before doing anything if the container has no immutability policy.

---

## Module `runner`

The Runner owns the whole run loop: run record, lease + heartbeat, stage order,
gates, policy-drift check, ledger intent, the irreversible-op contract, audit,
and release. A runbook author writes only stage handlers.

### `StageHandler` (Protocol — what an author implements)

| Method | Signature | Description |
| --- | --- | --- |
| `observe` | `observe(ctx: StageContext) -> str` | Read the world; describe the current state. Called before intent, right before acting, and after acting. |
| `desired` | `desired(ctx: StageContext) -> str \| None` | The state `observe` should report when the stage is done. Already there → the stage completes without acting. `None` = unverifiable (runs at most once; its own result is the only evidence). |
| `act` | `act(ctx: StageContext) -> LongRunningOperation \| None` | Make it so. Return `None` when finished, or a poller to wait on. Raise `PreIssuanceFailure` (provably nothing started, safe to retry) or `ProviderTerminalFailure` (definitively rejected → `FAILED`). Any other exception means "outcome unknown". |

`ResumableStage` adds `resume(ctx, continuation_token) -> LongRunningOperation`.
A handler whose `act` returns pollers **must** implement it so a crashed run
re-attaches instead of re-issuing.

Two more optional protocols let the Runner wait for a slow Azure change that a
stage started with a plain REST call (no SDK poller):

| Protocol | Method | Description |
| --- | --- | --- |
| `PollsOperation` | `operation_status(ctx, url) -> OperationStatus` | GET a URL the stage saved with `ctx.save_operation` and say how the operation is getting on. `operations.arm_operation_status(status_code, body)` reads Azure's answer. |
| `BusyCheck` | `busy(ctx) -> bool \| None` | `True` while the resource is mid-change, `False` once settled, `None` if it cannot tell. Read-only. The fallback when no URL was saved or it cannot be read. A non-bool answer raises `TypeError`. |

`stage_busy(handler, ctx)` asks a handler's busy check (`None` if it has none). An answer
other than `True`, `False` or `None` raises `operations.BadBusyAnswer`, a `TypeError`.

A gated stage's handler can have `approval_needed(ctx) -> bool` (`AsksIfNeeded`).
`False` passes the stage over: nobody is asked and `act` isn't called. Anything else,
an error too, asks for approval. It must only read.

### `StageContext` (frozen dataclass)

`runbook_id`, `run_id`, `resource_id`, `stage`, `parameters: Mapping[str, str]`,
`fencing_token`, `ensure_lease()` (raises `LeaseLostError` if the lease is
gone, or `LeaseCheckError` if the store could not be asked; call it between side effects
inside a long `act`), `ensure_lease_in_date()` (looks only at the clock, so it never waits
for the store; use it to stop work that is under way), and
`record_output(StageOutput(exit_codes=(), digests=(), text=None, nothing_to_do=False, sent_back=False))`, which puts
those on the stage's terminal audit record (`native_exit_codes`,
`artifact_digests`, and `text` added to `after_state`). `nothing_to_do=True` says the
stage wasn't needed this time: the panel leaves it dark and says "Skipped". `sent_back=True`
says the stage turned the work down: the panel says "Sent back". The last call wins; it is
kept only for the run in progress.

`recorded(stage: str) -> tuple[str, ...]` gives the `digests` an earlier stage of the same run
recorded, read from the audit trail, so a stage can check that a file is still the one that
stage left. It works in `for_approval` too. It is empty if the stage hasn't completed, gave
none, or there is no trail to read: treat that as a mismatch.

`save_operation(url)` saves the URL Azure gave for a request it accepted (the
`Azure-AsyncOperation` or `Location` header of a 202). Call it inside `act`,
straight after Azure accepts. It is written to the ledger at once, fenced, as
`lro_token = "astromech:arm-op:<url>"` (`operations.ARM_OPERATION`; the same
prefix Astromech.Automation uses). It raises `ValueError` unless `url` is an
https URL. The URL is kept out of the log and the audit trail. After saving,
`act` may wait itself or return and leave the waiting to the Runner.

A handler with a `pinned_sources() -> Sequence[str | Path | ModuleType]` method
(`PinsSources`) has those files pinned with the runbook, as if they were named in
`sources`.

### `Runbook`

`Runbook(runbook_id: str, steps: Sequence[tuple[Stage, StageHandler]], *, version: str | None = None, sources: Sequence[str | Path | ModuleType] = (), parameters: Sequence[Parameter] | None = None)` — **the
one way to declare a runbook**: each declared stage bound to its handler.
`version` is an optional label of the author's; `sources` names extra files,
folders or modules to pin. The `version` property is the `RunbookVersion`
(fingerprint) a run is pinned to, worked out once on first use;
`add_sources(*sources)` adds more before then (the CLI adds the module named in
`--runbook`). Handlers' own `pinned_sources()` are added when the version is
worked out.
`definition` is the frozen `RunbookDefinition` view (ids, reversibility, gates)
that the ledger, approvals and CLI read; `handler(stage)` returns the bound
handler. Duplicate stage ids raise `ValueError`.

#### Declared parameters

`parameters` lists what a run needs, as [`Parameter`](#parameter-frozen-dataclass)s. Two with
the same name raise `ValueError`. The `parameters` property returns them in order as a
tuple, and `declares_parameters` says whether the runbook declared any list at all:

| `parameters=` | `declares_parameters` | What a run accepts |
| --- | --- | --- |
| left out, or `None` | `False` | Any names; nothing is filled in. A re-run must give exactly the same parameters, or `Runner.run` raises `RunMismatchError`. |
| `[]` | `True` | No parameters. |
| `[Parameter(...), ...]` | `True` | The declared names only. |

`check_parameters(runbook, run_id, given, *, runs, approvals) -> dict[str, str]` returns
the parameters to open the run with. It only reads the stores. `Runner.run` calls it
first; the CLI also calls it before it creates any storage. It **raises**
`ParameterError`, with one message naming every problem parameter:

- **New run:** a required parameter with no default is missing, or a name is not
  declared. Defaults are filled in for what was left off, and saved with the run.
- **Existing run:** a value differs from the one the run began with, or a name is
  neither declared nor saved. Parameters may be left off; the saved values are used.
- **Existing run, unfinished, on a changed runbook:** the runbook now requires a
  parameter the run has no value for (and that has no default), or no longer declares
  one it has a value for. A change no `Repin` accepts is not checked for this: it
  is left to the version check (`RUNBOOK_CHANGED`).

A parameter with a default that was declared after the run began reaches the stages in
`StageContext.parameters`, but is not added to the saved parameters. The declared parameters are
not hashed as part of the declaration; they are pinned through the source file that
builds the runbook.

### `Runner`

`Runner(*, lock, ledger, runs, approvals, audit, clock, workload_identity, audit_reader=None, lease_ttl=5 min, renew_every=None, progress=None, operation_wait=1 hour, operation_poll=30 s, sleep=time.sleep)`
(`renew_every` defaults to `lease_ttl / 3`). `operation_wait` is the longest one
run waits for Azure to finish a step that is in flight (then `PAUSED`),
`operation_poll` the time between looks, `sleep` how it waits. `approvals` is an `ApprovalLog` the
Runner only reads. `audit_reader` (the same store as the emitter's sink) lets it
write audit records an earlier run failed to; without it a failed write still
stops the run, but nothing is caught up.

`run(runbook, *, run_id, resource_id, started_by, parameters=None) -> RunResult`

1. Opens the run record (or reloads it; **raises** `RunMismatchError` if the
   `run_id` exists with a different resource or parameters, and `ParameterError` first if
   the parameters do not fit what the runbook [declares](#declared-parameters)). A new run
   is pinned to `runbook.version`.
2. An already `SUCCEEDED` run returns at once (and is never version-checked).
3. Acquires the lease on `resource_id` (`BUSY` if another worker holds it) and
   starts the heartbeat.
3a. Compares the run's pin with `runbook.version`. Same: go on. Different, and
   an approver's `Repin` accepts exactly that change: audit `runbook-repinned`,
   move the pin (fenced), go on. Different otherwise: audit
   `runbook-version-changed` and return `RUNBOOK_CHANGED` without touching the
   run record. A run with no pin (made before pins existed) takes one here.
4. For each stage in order: refuses a recorded stage whose stored policy differs
   from the declared one (`FAILED`, "policy changed"); skips `COMPLETED`; stops on
   `FAILED`; stops at a gated stage with no approval (`WAITING_FOR_APPROVAL`);
   otherwise records intent and runs the stage through `run_operation`, checking
   the lease right before each observe and right before `act`.
5. Writes an audit record for every outcome, updates the run record, releases
   the lease.

If an audit write fails, the run stops `INDETERMINATE` with "audit write failed"
in `message` and on the run record (a stage failure stays `FAILED`, with the
audit failure added to the message). The next run writes the missing record,
with `after_state` marked "recorded late", before going on. If the trail can't be
read or written when the run starts, nothing is done.

### `RunResult` / `RunOutcome`

`RunResult(outcome, run: RunRecord | None, stage: str | None, message: str | None)`.

| `RunOutcome` | `exit_code` | Meaning |
| --- | --- | --- |
| `SUCCEEDED` | 0 | Every stage completed. |
| `FAILED` | 1 | A stage failed (post-condition, provider rejection, pre-issuance rejection, policy drift). A re-run retries a pre-issuance rejection. A stage whose ledger record is `FAILED` stops every re-run until it is `reopen`ed. |
| `WAITING_FOR_APPROVAL` | 2 | Stopped at a gated stage; record an `Approval`, then re-run. |
| `INDETERMINATE` | 3 | A stage's outcome is unknown. `message` says whether a re-run resumes it or an operator must reconcile and `reopen`. |
| `LEASE_LOST` | 3 | This worker lost its lease part way and stopped. The run record is left to the new holder. |
| `BUSY` | 4 | Another worker holds the resource's lease; nothing was done. |
| `RUNBOOK_CHANGED` | 5 | The runbook's code is not what the run began with; nothing was done and the run record is untouched. Restore the code, use a new run id, or have an approver `repin`. |
| `PAUSED` | 6 | Someone asked for a pause: the run is `PAUSED` and stopped before `stage`, which has not started. Or Azure is still working on a step and this run waited `operation_wait`. Nothing is wrong: the run stays `RUNNING`, the stage `IN_PROGRESS` with its handle. Re-run the same run id to keep waiting. |

### Audit actions the Runner emits

`approval-recorded`, `run-started`, `stage-intent-recorded`, `stage-completed`,
`stage-failed`, `stage-waiting-for-approval`, `stage-indeterminate`,
`stage-error`, `stage-still-running`, `stage-pre-issuance-failure`, `stage-policy-drift`, `lease-lost`,
`runbook-version-changed`, `runbook-repinned`, `runbook-repin-recorded` (only
when `repin` failed to write it), and `run-<outcome>` at the end.
`human_identity` is the approver for a gated stage or a repin, otherwise
`started_by`. `request_claims` carries `runbook_version` (the run's pin) and
`astromech_version` on every record.

---

## Module `runs`

One durable record per run, keyed `runbook_id | run_id`.

### `RunRecord` (frozen dataclass)

`runbook_id`, `run_id`, `resource_id`, `started_by`, `state: RunState`,
`parameters: Mapping[str, str]`, `current_stage`, `last_error`, `fencing_token` (highest lease token that wrote it), `version` (the row's compare-and-set counter),
`created_at`, `updated_at`, `runbook_version` (the pinned fingerprint, or None on
a run from before pins), `runbook_label`, `runbook_sources` (shortened per-file
hashes, used only to say what changed), `pause_asked_by`; `key` property.

`RunState`: `RUNNING`, `WAITING_FOR_APPROVAL`, `SUCCEEDED`, `FAILED`, `INDETERMINATE`, `PAUSED`.

### `RunStore` (Protocol — seam)

Same shape as `LedgerStore`: `get(key)`, `put_if_absent(record) -> bool`,
`update(record, *, expected_version) -> bool`.

### `RunLog`

`RunLog(store: RunStore, clock: Clock)`

| Method | Description |
| --- | --- |
| `get(runbook_id, run_id)` | The run record, or None. |
| `open(*, runbook_id, run_id, resource_id, parameters, started_by, runbook_version=None, runbook_label=None, runbook_sources=None)` | Create (pinned to `runbook_version`), or return the existing record with the pin it already has. **Raises** `RunMismatchError` on a different resource or parameters. |
| `pin(runbook_id, run_id, *, fencing_token, runbook_version, runbook_label, runbook_sources)` | Fenced update of the pin only. **Raises** `FenceError`. |
| `set_state(runbook_id, run_id, *, fencing_token, state, current_stage, last_error)` | Fenced + version-CAS update. **Raises** `FenceError` if a higher token already wrote the run, `UnknownRunError`, `RunConflictError`. |
| `ask_pause(runbook_id, run_id, asked_by, *, fencing_token=None)` | Ask the run to stop before its next stage; `None` takes it back. Needs no lease. The Runner looks for it before it starts each stage, and clears it when the run next begins. |

`run_key(runbook_id, run_id)` rejects `|` and empty parts.

---

## Module `approvals`

Approvals, kept apart from the run record so they can have their own access
grant (the runner identity reads, the approver identity writes).

`Approval(stage_id, approved_by, reference="", approved_at=None)`: `reference` is
the caller's evidence (a URL or ticket id); `approved_at` is stamped when recorded.

`ApprovalStore` (Protocol — seam): `insert(runbook_id, run_id, approval) -> bool`
(False, changing nothing, if that stage already has one) and
`list(runbook_id, run_id) -> list[Approval]`.

`ApprovalLog(store, clock)`

| Method | Description |
| --- | --- |
| `record(runbook: RunbookDefinition, run_id, approval) -> RecordedApproval` | Insert-only. Returns the approval that stands and `created` (False if one was already there). **Raises** `ValueError` for an ungated stage or empty approver, `UnknownStageError`. |
| `get(runbook_id, run_id)` | The run's approvals by stage id. |
| `find(runbook_id, run_id, stage_id)` | One stage's approval, or None. |
| `record_repin(runbook_id, run_id, repin) -> RecordedRepin` | Insert-only. **Raises** `ValueError` with no approver, no reason, or two equal fingerprints. |
| `repins(runbook_id, run_id)` | The run's repins, oldest first. |
| `find_repin(runbook_id, run_id, from_version, to_version)` | The repin that accepts exactly that change, or None. |

`Repin(from_version, to_version, approved_by, reason, approved_at=None)`: an
approver's acceptance that one run may continue from one runbook fingerprint on
another. Stored through the same `ApprovalStore` under the reserved stage id
`@repin:<from>:<to>` (no stage id can contain `@`), so it shares the approvals
table and its access grant, and never appears in `get`.

---

## Module `versioning`

The fingerprint a run is pinned to.

`RunbookVersion(fingerprint, label, sources)`: `fingerprint` is 64 hex
characters; `sources` maps each hashed thing to its SHA-256 (`(declaration)`,
`(label)`, and file names such as `pkg/handlers.py`); `short` is the first 12
characters; `manifest()` returns shortened hashes to keep on the run record, or
`{}` if there are too many to store.

`runbook_version(*, runbook_id, label, declaration, modules, sources=()) -> RunbookVersion`
hashes the declaration (per stage: id, reversibility, gated, handler class), the
files of each imported module in `modules` (the module's own file, or every
`.py` under its package folder; `__pycache__`, hidden folders, `node_modules`
and `site-packages` are skipped), and the extra `sources`. Standard-library
modules and Astromech's own are left out. Line endings are normalised to `\n`
before hashing. **Raises** `FileNotFoundError` for a missing source, `ValueError`
if two different files would take one name. `Runbook.version` calls it.

`changed_sources(pinned_manifest, current) -> list[str]` ("pkg/a.py changed",
"the stage declaration changed"), `describe_version(fingerprint, label)` and
`describe_change(...)` build the messages.

---

## Module `leasekeeper`

### `LeaseKeeper`

`LeaseKeeper(lock, lease, ttl, clock, *, renew_every=None)` — context manager.
Entering starts a daemon thread that renews every `renew_every` (default
`ttl / 3`); leaving stops it and releases the lease if still held.

| Member | Description |
| --- | --- |
| `beat() -> bool` | Renew once. A refused renewal (`FencingError`) marks the lease lost for good; other errors are logged and tolerated. |
| `ensure_held()` | **Raises** `LeaseLostError` if a renewal was refused, the lease has expired locally, or the store no longer shows this lease (`FencedLock.is_held`); `LeaseCheckError` if the store could not be read. The check before `act` treats that as "nothing started, safe to re-run". |
| `ensure_in_date()` | **Raises** `LeaseLostError` if the lease is known to be lost or is about to run out. Only looks at the clock, so it answers on time even while a store call hangs. |
| `ensure_not_lost()` | The same, but a failed read is logged and tolerated while the lease is in date. For waiting on work already under way. |
| `lease`, `fencing_token`, `lost` | Current lease, its token, and whether it is lost. |

---

## Module `models`

Runbook-declared stages and parameters, operation states and reversibility. There is no built-in
stage list.

### `Stage` (frozen dataclass)

`Stage(value: str, reversibility: Reversibility = REVERSIBLE, gated: bool = False, light: str = "", light_says: str = "")`

`value` is the stage id and must match `^[a-z0-9][a-z0-9-]{0,62}$` (so `|` can
never appear in a ledger key); anything else raises `ValueError`. `gated` means the
stage needs upstream approval. Stages with the same `light` share one on the panel,
with `light_says` on it; neither is part of what makes two stages equal. `irreversible` (property) is true for
`IRREVERSIBLE` and `POINT_OF_NO_RETURN`.

### `Parameter` (frozen dataclass)

`Parameter(name: str, description: str, required: bool = False, default: str | None = None, choices: tuple[Choice, ...] = ())`

One parameter a runbook declares (see [declared parameters](#declared-parameters)). Names, values
and defaults are all text. `default=None` means there is no default; `""` is a
default. A required parameter with a default may be left off. An empty name, or a
description or default that is not text, raises `ValueError`.

With `choices`, a new run is refused any other value. Each needs a value of its own, and a
default must be one of them, or it raises `ValueError`.

### `Choice` (frozen dataclass)

`Choice(value: str, name: str = "", description: str = "", details: Details = Details(), check: Callable[[], str] | None = None, crew: tuple[CrewRole, ...] = (), models: Callable[[], Sequence[Model]] | None = None, connection: Connection | None = None)`

One value a parameter can have. `value` is what a run gets; the panel shows the others.
`check` returns what stops it from being used here and what to do, or `""`. The panel calls
it in the background and holds **Run** on a problem. It should raise if it can't tell.
`crew` and `models` are for the model picker: the roles, and a function that returns the models
they could have. It should raise or return an empty list if it can't tell.
`connection` is for an AI that has to be told where it is reached. The model picker then has a
place to connect it, and a role in `crew` whose `model` is `""` uses the one chosen there.

### `Connection` (protocol)

What the panel needs of a connection. It draws what the `Link` says, and knows nothing else.

- `usual() -> str` is the model that was chosen, or `""`. It must be quick.
- `show() -> Link` is where the connection has got to.
- `connect(given: Mapping[str, str]) -> Link` uses what was typed: each `Box`'s name and text.
  An empty secret box leaves what was kept.
- `choose(model: str) -> Link` has that model do the work.

The last three can take seconds. They say what went wrong in the `Link`, and don't raise.
`astromech.connections` keeps what was typed, in one file. On Linux and macOS only its owner
can read it. On Windows it has the permissions of the folder it is in, so others who can read
that folder can read it, and keys in it are plain text. It is read and written with
`kept(section)` and `keep({section: values})`. The panel says where that file is, in
`ASTROMECH_DROID_CONNECTIONS`.

### `Link` and `Box` (frozen dataclasses)

`Link(on: bool, brief: str, says: str, boxes: tuple[Box, ...] = (), models: tuple[Model, ...] = (), model: str = "", risk: Risk = "", note: str = "")`

`Box(name: str, label: str, value: str = "", secret: bool = False, kept: bool = False, hint: str = "")`

A `Link` is `on` when the AI can be used. `boxes` are what to type about where it is, and
`models` are those it has there. Never put a secret in a `Box`: `kept` says that there is one.

`Risk` is `Literal["", "some", "high"]`, and `risk` colours the lamp while the AI can still be
used: `""` is green, `"some"` yellow and `"high"` red. `note` is what else is worth knowing,
drawn under `says`.

### `CrewRole` (frozen dataclass)

`CrewRole(value: str, name: str, description: str, model: str, effort: str, reviews: str = "", ai: str = "")`

One role in a choice's `crew`, with its usual model and effort. `value` is what the `crew`
parameter calls it. `reviews` is the role whose work it judges. `ai` is the choice whose model
it is, for a team that can mix them.

### `Model` (frozen dataclass)

`Model(value: str, name: str, description: str = "", efforts: tuple[str, ...] = (), newer: str = "")`

A model an AI has. `newer` is the `value` of the newest version, if this isn't that one.

### `Details` (frozen dataclass)

`Details(title: str = "", maker: str = "", rows: tuple[tuple[str, ...], ...] = (), note: str = "")`

More about a choice, for the Droid hold's hologram. Each row is a line of up to three columns.

### `OperationState` (Enum)

`INTENDED`, `IN_PROGRESS`, `COMPLETED`, `FAILED`, `COMPENSATED` (reserved).

### `Reversibility` (Enum)

`REVERSIBLE`, `READ_ONLY`, `SOFT_GATE`, `IRREVERSIBLE`, `POINT_OF_NO_RETURN`.

### `reversibility_of(stage: Stage) -> Reversibility`

The class `stage` declares.

### `RunbookDefinition` (frozen dataclass)

`RunbookDefinition(runbook_id: str, stages: tuple[Stage, ...])`

The frozen view of a runbook's declared stages, without the handlers. You get
one from `Runbook.definition`; declare runbooks with `runner.Runbook`, not by
building this directly. Ordered and iterable. Rejects an empty stage list, a bad id, or duplicate stage ids.

| Member | Description |
| --- | --- |
| `stage(value) -> Stage` | Resolve a declared stage id. **Raises** `UnknownStageError`. |
| `gated_stages -> frozenset[Stage]` | Stages with `gated=True`. |
| `irreversible_stages -> frozenset[Stage]` | Stages whose issued operations must never be re-issued. |

### `UnknownStageError`

Input does not name a stage the runbook declares.

---

## Module `clock`

### `Clock` (Protocol)

| Member | Signature | Description |
| --- | --- | --- |
| `now` | `now() -> datetime` | Return the current timezone-aware UTC time. |

### `SystemClock`

Production `Clock`. `now()` returns `datetime.now(timezone.utc)`. Tests inject a
fake clock instead.

### `Sleeper` (Protocol)

| Member | Signature | Description |
| --- | --- | --- |
| `sleep` | `async sleep(seconds: float) -> None` | Suspend the caller for `seconds`, yielding to the event loop. |

An injectable async delay seam, kept **separate** from `Clock` (which only reads
`now()`), so cadence-driven loops — e.g. a lease heartbeat — are deterministic in tests. Tests inject a fake
sleeper that parks each `sleep()` on a gate and releases ticks one at a time.

### `AsyncSleeper`

Production `Sleeper` backed by `asyncio.sleep`.

---

## Module `locking`

Single-holder lease lock with monotonic fencing tokens.

### `Lease` (frozen dataclass)

| Field | Type | Description |
| --- | --- | --- |
| `key` | `str` | The lock identifier this lease was granted for. |
| `token` | `int` | Monotonic fencing token; only ever increases per key. |
| `expires_at` | `datetime` | UTC instant after which the lease may be taken over. |

### `LockStore` (Protocol — seam)

Conditional-write seam; `insert` / `replace` are the only mutators.

| Method | Signature | Returns |
| --- | --- | --- |
| `read` | `read(key) -> tuple[int, datetime] \| None` | Current `(token, expires_at)`, or None. |
| `insert` | `insert(key, token, expires_at) -> bool` | True if inserted; False if the key already exists. |
| `replace` | `replace(key, token, expires_at, *, expected_token, expected_expires_at) -> bool` | True if the stored `(token, expires_at)` still matched the expected snapshot and was replaced; False on any concurrent modification (snapshot CAS). |

> **Azure mapping:** `insert` → Insert Entity (409 → False);
> `replace` → optimistic-concurrency replace with `If-Match:<row ETag>`
> (412 → False). Guarding on the full snapshot — not the token alone — is
> load-bearing: it makes `release` terminal and blocks stale-snapshot stomps.

### `FencedLock`

`FencedLock(store: LockStore, clock: Clock)`

| Method | Signature | Description |
| --- | --- | --- |
| `acquire` | `acquire(key: str, ttl: timedelta) -> Lease` | Claim the lease for `key`. New keys get token 1; an existing lease is taken over only when expired, bumping the token under snapshot CAS. **Raises** `LockConflictError` if a live lease is held or the key was claimed/taken over concurrently. |
| `renew` | `renew(lease: Lease, ttl: timedelta) -> Lease` | Extend `lease` by a fresh `ttl`, keeping the same token. **Raises** `FencingError` if the lease's snapshot no longer matches (superseded / taken over / released). |
| `is_held` | `is_held(lease: Lease) -> bool` | True only if the store still shows exactly this lease and it has not expired. The "still mine?" check. |
| `release` | `release(lease: Lease) -> None` | Tombstone `lease` (expiry set to now), keeping the token. Terminal for this handle. **Raises** `FencingError` if the snapshot no longer matches. |

### Exceptions

| Class | Base | Meaning |
| --- | --- | --- |
| `LockError` | `Exception` | Base for all lock failures. |
| `LockConflictError` | `LockError` | A live lease is held, or one was taken concurrently. |
| `FencingError` | `LockError` | Caller presented a stale (superseded) fencing token. |

---

## Module `ledger`

Idempotent operation ledger — the crash-safe logbook.

### `ledger_key(runbook_id, run_id, stage, resource_id) -> str`

Returns the canonical key `f"{runbook_id}|{run_id}|{stage.value}|{resource_id}"`.
The runbook id is part of the key so two runbooks sharing a `run_id` and a stage
name never share a row. The `|` separator is reserved: **raises `ValueError`** if
`runbook_id`, `run_id` or `resource_id` contains `|`.

### `LedgerRecord` (frozen dataclass)

| Field | Type | Description |
| --- | --- | --- |
| `runbook_id` | `str` | Runbook the operation belongs to. |
| `run_id` | `str` | Overall run identifier. |
| `stage` | `Stage` | Stage this operation belongs to. |
| `resource_id` | `str` | Target resource. |
| `intent` | `str` | Human-readable description of the operation. |
| `fencing_token` | `int` | Owning lease token. |
| `state` | `OperationState` | Current lifecycle state. |
| `version` | `int` | Monotonic version, used for the update CAS (default 0). |
| `observed_pre_state` | `str \| None` | State observed before acting. |
| `expected_post_condition` | `str \| None` | State expected after success. |
| `post_condition` | `str \| None` | State recorded on completion/failure. |
| `artifact_digest` | `str \| None` | Digest of any artifact produced. |
| `created_at` / `updated_at` | `datetime \| None` | Timestamps. |
| `lro_token` | `str \| None` | Persisted LRO continuation handle for re-attach (default `None`); set by `record_lro_token`. |
| `last_error` | `str \| None` | Why the operation is stuck, in words (an error while starting or waiting on it, a local timeout). Set by `note_error`; kept by `fail`; cleared by `complete`. |
| `key` (property) | `str` | `ledger_key(runbook_id, run_id, stage, resource_id)`. |

### `LedgerStore` (Protocol — seam)

| Method | Signature | Returns |
| --- | --- | --- |
| `get` | `get(key) -> LedgerRecord \| None` | The stored record, or None. |
| `put_if_absent` | `put_if_absent(record) -> bool` | True if inserted; False if the key already exists. |
| `update` | `update(record, *, expected_version) -> bool` | Version CAS: True if the stored version still equalled `expected_version` and was replaced; False otherwise. |

> **Azure mapping:** `version` → entity ETag; `update` → If-Match merge
> (412 → False).

### `OperationLedger`

`OperationLedger(store: LedgerStore, clock: Clock)`

| Method | Signature | Description |
| --- | --- | --- |
| `record_intent` | `record_intent(*, runbook_id, run_id, stage, resource_id, intent, fencing_token, observed_pre_state, expected_post_condition=None) -> LedgerRecord` | Record a new operation as `INTENDED` (first writer wins). **Raises** `ReplayError` if the key already exists. |
| `begin` | `begin(record, *, fencing_token) -> LedgerRecord` | `INTENDED` → `IN_PROGRESS`. **Raises** `FenceError` (stale token), `ReplayError` (wrong state / version race). |
| `complete` | `complete(record, *, fencing_token, observed_post_state, artifact_digest=None) -> LedgerRecord` | `IN_PROGRESS` → `COMPLETED`, verifying `observed_post_state` against the expected post-condition. **Raises** `FenceError`, `PostConditionError`, `ReplayError`. |
| `fail` | `fail(record, *, fencing_token, post_condition) -> LedgerRecord` | `IN_PROGRESS` → `FAILED`. **Raises** `FenceError`, `ReplayError`. |
| `resume` | `resume(runbook_id, run_id, stage, resource_id, *, fencing_token) -> LedgerRecord \| None` | Re-adopt an abandoned `IN_PROGRESS` record under a valid lease (resuming token must be ≥ the recorded token). Returns None if nothing is `IN_PROGRESS`. **Raises** `FenceError` (strictly-lower token), `ReplayError` (version race). |
| `stage_state` | `stage_state(runbook_id, run_id, stage, resource_id) -> OperationState \| None` | Current state of an operation, or None if unrecorded. |
| `lookup` | `lookup(runbook_id, run_id, stage, resource_id) -> LedgerRecord \| None` | The stored record for one stage of one run, or None. |
| `get` | `get(record) -> LedgerRecord \| None` | Re-read the currently stored record for `record`'s key, or None. |
| `record_lro_token` | `record_lro_token(record, *, fencing_token, lro_token) -> LedgerRecord` | Persist the in-flight LRO continuation token on an `IN_PROGRESS` record (fenced + version-CAS). Stays `IN_PROGRESS` — records the resumable handle, **not** a lifecycle transition. **Raises** `FenceError`, `ReplayError` (not `IN_PROGRESS` / version race). |
| `note_error` | `note_error(record, *, fencing_token, error) -> LedgerRecord` | Store `error` as `last_error` on an `IN_PROGRESS` record (fenced + version-CAS). Stays `IN_PROGRESS`: the outcome is unknown, so it is neither failed nor re-issued, but a status reader sees why. **Raises** `FenceError`, `ReplayError`. |
| `rebind_intent` | `rebind_intent(runbook_id, run_id, stage, resource_id, *, fencing_token) -> LedgerRecord \| None` | Adopt an `INTENDED` record under a **strictly-greater** fencing token so a genuine takeover can then `begin()` it (a crash before `begin()` otherwise strands the record: `begin` needs exact-token equality and `resume` only adopts `IN_PROGRESS`). An **equal** token needs no rebind and returns `None` (current holder already owns it); no `INTENDED` record also returns `None`; a **strictly-lower** token **raises** `FenceError`. |
| `reopen` | `reopen(record, *, fencing_token, reason) -> LedgerRecord` | **Operator-authorised** `IN_PROGRESS`\|`FAILED` → `INTENDED`, clearing `lro_token` and recording `reason` in `post_condition`. Clears a torn record (begun but never issued, so unresumable and permanently `INDETERMINATE`) and a `FAILED` short-circuit so the same `run_id` may attempt the resource again. Uses `resume`'s **≥** fence rule, not `begin`'s equality — a torn record is by definition owned by an earlier, dead lease. **Refuses `COMPLETED` and `INTENDED` with `ReplayError`**: a finished irreversible swap must never be re-attempted, whatever the operator asked for. **Raises** `FenceError` (strictly-lower token), `ReplayError`. |

### Exceptions

| Class | Base | Meaning |
| --- | --- | --- |
| `LedgerError` | `Exception` | Base for all ledger failures. |
| `ReplayError` | `LedgerError` | Operation already recorded, or not in the expected state/version. |
| `FenceError` | `LedgerError` | Caller presented a fencing token that does not hold the record. |
| `PostConditionError` | `LedgerError` | Observed post-state did not match the expected post-condition. |

---

## Module `audit`

Tamper-evident audit trail.

### `AuditRecord` (frozen dataclass)

Fields: `runbook_id`, `run_id`, `stage` (`None` for run-level events), `action`, `request_claims`, `human_identity`,
`workload_identity`, `approval_ref`, `fencing_token`, `before_state`,
`after_state`, `rpo_snapshot`, `artifact_digests: tuple[str, ...]`,
`native_exit_codes: tuple[int, ...]`, `ledger_ref`, `emitted_at`,
`sequence: int` (stamped by the sink; 0 until appended).

### `AuditSink` (Protocol — seam)

| Method | Signature | Returns |
| --- | --- | --- |
| `append` | `append(record) -> int` | Persists the record and returns the authoritative monotonic sequence number per `(runbook_id, run_id)`. |

> The real write-once (WORM) sink assigns the sequence server-side; the client
> never computes it.

### `AuditEmitter`

`AuditEmitter(sink: AuditSink, clock: Clock)`

| Method | Signature | Description |
| --- | --- | --- |
| `emit` | `emit(*, runbook_id, run_id, stage, action, request_claims, human_identity, workload_identity, approval_ref, fencing_token, before_state, after_state, rpo_snapshot, artifact_digests, native_exit_codes, ledger_ref) -> AuditRecord` | Build an `AuditRecord` (emission time from the clock), append it, and return it with `sequence` populated by the sink. |

### Hash chain

Each stored record is kept as `audit_payload(record)` (plain JSON types; the stage
is stored with its reversibility and gate flag) plus `prev_hash` and `hash`, where
`hash = chain_hash(payload, prev_hash)` = SHA-256 of `prev_hash + "\n" +
canonical_json(payload)`. The first record of a run has `prev_hash = GENESIS_HASH`
(64 zeros).

| Name | Description |
| --- | --- |
| `audit_payload(record) -> dict` / `record_from_payload(payload) -> AuditRecord` | To and from the stored form. |
| `canonical_json(payload) -> str` | Sorted keys, no spaces: the text that is hashed. |
| `chain_hash(payload, prev_hash) -> str` | The record's hash. |
| `StoredAuditRecord(payload, prev_hash, record_hash)` | A record as read back; `.sequence`, `.record`. |
| `AuditReader` (Protocol) | `read_run(runbook_id, run_id) -> list[StoredAuditRecord]`, oldest first. |
| `verify_chain(rows, *, runbook_id, run_id) -> ChainReport` | Recompute every hash, check each record links to the one before, sequences start at 1 with no gaps or repeats, and every record belongs to the run. |
| `ChainReport` | `count`, `first_sequence`, `last_sequence`, `head_hash`, `gaps`, `problems`; `.ok`. |
| `AuditWriteError` | An append gave up after its bounded retries. |

> `verify_chain` cannot see records cut off the **end** of a trail, or a whole
> trail rewritten with fresh hashes. Compare `head_hash` with a copy kept
> elsewhere (the pipeline log) for that.

### `ChainedAuditSink` (abstract base)

`ChainedAuditSink(*, max_attempts: int = 5)` — the one implementation of the
chained append that every store shares. It keeps a per-run head cache
(`ChainHead(sequence, record_hash, position)`), picks the next sequence, links the
record to the one before with `chain_hash`, and when another writer got there
first (`AuditAppendConflict`) drops its cached head, re-reads it and tries again,
up to `max_attempts` (then `AuditWriteError`). A store implements only storage:

| Member | Description |
| --- | --- |
| `read_run(runbook_id, run_id)` | Abstract. As `AuditReader`. |
| `_try_write(entry: ChainedEntry, head: ChainHead) -> int` | Abstract. Store one entry right after `head` and return the new write position (the blob's length; 0 where unused), or raise `AuditAppendConflict`. |
| `_read_head(runbook_id, run_id) -> ChainHead` | Optional override; by default the last record of `read_run` (`head_of`). |
| `append(record) -> int` | As `AuditSink`. |

`ChainedEntry(record, sequence, payload, prev_hash, record_hash)` is one record
ready to store; `.line` is its JSON-lines form (sorted keys, ending in a newline),
which `parse_audit_lines` reads back. `JsonLinesAuditSink`,
`AzureTableAuditSink` and `AppendBlobAuditSink` all derive from it.

### `JsonLinesAuditSink`

`JsonLinesAuditSink(path: str)` — a `ChainedAuditSink` that appends one
JSON object per line to a local file (`--audit-store file`). Sequence numbers and
the hash chain continue from the last record already in the file for that
`(runbook_id, run_id)`. Not durable: a fresh pipeline agent starts a fresh file,
and anyone with the file can edit it (the chain shows it, but cannot stop it).

### `detect_gaps(sequences: list[int]) -> list[int]`

Return the sorted missing sequence numbers between `min` and `max` (inclusive) of
the observed values. Empty list when input is empty or fully contiguous.

> The sequence may legitimately skip values, so an empty result means "no gaps in
> the observed range" — **not** "starts at 1 with no gaps".

---

## Module `blobaudit`

The write-once audit store: one append blob per run, in a container under an
immutability policy with protected append writes.

### `AppendBlobAuditSink`

`AppendBlobAuditSink(backend: AppendBlobBackend, *, require_immutable: bool = True,
max_attempts: int = 5)` — a `ChainedAuditSink`. Blob
`audit_blob_name(runbook_id, run_id)` = `<runbook_id>/<run_id>.jsonl` (each part
percent-encoded) holds hash-chained JSON lines (`ChainedEntry.line` /
`parse_audit_lines` in `audit`). Each `append` is one Append Block with the
append-position condition; `AppendPositionConflict` (an `AuditAppendConflict`)
makes the shared retry re-read the blob and try the next sequence, up to
`max_attempts` (then `AuditWriteError`).

| Method | Description |
| --- | --- |
| `check_ready()` | Raise `AuditWriteError` if `require_immutable` and the container has no immutability policy or legal hold. Called before the first append. |
| `ensure_container()` | Create the container if missing (a new container has no policy). |
| `append(record) -> int` | As `AuditSink`. |
| `read_run(runbook_id, run_id)` | As `AuditReader`; `[]` if there is no blob. |

### `AppendBlobBackend` (Protocol — seam) / `AzureAppendBlobBackend`

`container_name`, `container_is_immutable()`, `ensure_container()`,
`create_if_missing(name)` (If-None-Match `*`, so an existing trail is never
reset), `read(name) -> bytes | None`, `append(name, data, *, expected_size)`
(raises `AppendPositionConflict` on HTTP 412). `AzureAppendBlobBackend(container:
ContainerClient)` is the production one.

---

## Module `identity`

Secret-free credential seam.

| Member | Signature | Description |
| --- | --- | --- |
| `CredentialFactory` (Protocol) | `__call__() -> TokenCredential` | A zero-arg callable that returns a credential. |
| `managed_identity_credential` | `managed_identity_credential(*, client_id: str \| None = None) -> TokenCredential` | Return a `ManagedIdentityCredential`. Deliberately **not** `DefaultAzureCredential` — no secret/cert/env/interactive fallbacks. |
| `azure_pipelines_credential` | `azure_pipelines_credential(environ) -> TokenCredential` | An `AzurePipelinesCredential` for an Azure DevOps service connection that uses workload identity federation, built from `AZURESUBSCRIPTION_TENANT_ID`, `AZURESUBSCRIPTION_CLIENT_ID`, `AZURESUBSCRIPTION_SERVICE_CONNECTION_ID` (set by the `AzureCLI@2` task) and `SYSTEM_ACCESSTOKEN` (map it in the step's `env`). **Raises** `ValueError` naming any that are missing. |
| `resolve_credential` | `resolve_credential(factory: CredentialFactory) -> TokenCredential` | Single indirection point so tests and callers inject a fake or real factory. |

---

## Module `tablekeys`

Reversible, bounded encoding of arbitrary strings into Azure Table
`PartitionKey` / `RowKey` segments. Reversibility guarantees **injectivity**: two
distinct inputs can never collide onto one stored row.

| Member | Signature | Description |
| --- | --- | --- |
| `encode_key_segment` | `encode_key_segment(value: str) -> str` | Percent-escape (`%HH`) the Table-illegal characters — `/ \ # ?`, control chars (U+0000–U+001F, U+007F–U+009F), and the `%` escape itself — leaving all else intact. **Raises** `KeyTooLongError` if the encoded form exceeds 1024 chars. |
| `decode_key_segment` | `decode_key_segment(encoded: str) -> str` | Exact inverse of `encode_key_segment`. |
| `KeyEncodingError` | `Exception` | Base for key-encoding failures. |
| `KeyTooLongError` | `KeyEncodingError` | Encoded segment exceeds Azure Table's 1 KiB key limit. |

---

## Module `tablestore`

Azure Table Storage back ends for the lock, ledger and run seams. All three
map onto exactly two Table primitives — atomic Insert (409) and If-Match replace
(412) — exposed through the narrow `TableBackend` port so the production
`TableClient` and an in-memory test fake are interchangeable.

### `TableBackend` (Protocol — seam)

| Method | Signature | Description |
| --- | --- | --- |
| `create_entity` | `create_entity(entity: dict[str, object]) -> None` | Insert. **Raises** `ResourceExistsError` (409) if the row exists. |
| `get_entity` | `get_entity(partition_key: str, row_key: str) -> tuple[dict[str, object], str]` | Return `(properties, etag)`. **Raises** `ResourceNotFoundError` if absent. |
| `replace_entity` | `replace_entity(entity: dict[str, object], *, etag: str) -> None` | Full REPLACE guarded by If-Match on `etag`. **Raises** `ResourceModifiedError` (412) on stale ETag, `ResourceNotFoundError` if the row vanished. |

### `AzureDataTablesBackend`

`AzureDataTablesBackend(table_client: TableClient)` — production `TableBackend`
over `azure.data.tables.TableClient`. Thin, logic-free translation: `get_entity`
reads the ETag from `TableEntity.metadata`; `replace_entity` uses
`UpdateMode.REPLACE` + `MatchConditions.IfNotModified`. The caller supplies a
`TableClient` already bound to the target table and authenticated with a managed
identity.

### `AzureTableLockStore`

`AzureTableLockStore(backend: TableBackend)` — implements `LockStore`. One row per
lock key (`PartitionKey='lock'`, `RowKey=encode_key_segment(key)`) holding
`(token, expires_at)`. `replace` re-reads, verifies the caller's snapshot still
matches, then commits with If-Match — preserving the snapshot-CAS
contract (returns `False` on any concurrent modification).

### `AzureTableLedgerStore`

`AzureTableLedgerStore(backend: TableBackend)` — implements `LedgerStore`. Natural
key `runbook_id | run_id | stage | resource_id` split into
`PartitionKey=encode(runbook_id|run_id)` (a whole run shares a partition; it always
contains `|`, so it can never be the `lock` partition) and
`RowKey=encode(stage|resource_id)`.
`put_if_absent` is an atomic Insert; `update` re-reads, checks the stored version
equals `expected_version`, then commits with If-Match on the ETag — the
server-side version-CAS. Handles full `LedgerRecord ↔ entity` serialization
(enums via `.value`, tz-aware datetimes, and None-optionals omitted then restored
as `None`). The optional `lro_token` is persisted as a string column and
round-trips the same way (absent restores as `None`).

### `AzureTableAuditSink`

`AzureTableAuditSink(backend: AuditTableBackend, *, max_attempts: int = 5)` — a
durable `ChainedAuditSink`. One row per record:
`PartitionKey=encode(runbook_id|run_id)`, `RowKey=<sequence, 10 digits>`, columns
`payload` (canonical JSON), `prev_hash`, `hash`, and for browsing `sequence`,
`action`, `stage`, `emitted_at`. It only Inserts: a second writer that takes the
same sequence gets 409 (raised as `AuditAppendConflict`), and the shared retry
re-reads the head and tries the next one, up to `max_attempts` (then
`AuditWriteError`). Give it a table of its own.

`AuditTableBackend` (Protocol): `create_entity(entity)` (409 on an existing row) and
`query_partition(partition_key) -> list[dict]`. `AzureDataTablesBackend` provides
both.

### `AzureTableRunStore`

`AzureTableRunStore(backend: TableBackend)` — implements `RunStore`. One row per
run: `PartitionKey=encode(runbook_id|run_id)`, `RowKey='run'`; parameters and
`runbook_sources` are JSON strings, and the pin columns are optional so older
rows still load (an `approvals` column left by an older version is ignored). Same re-read +
version check + If-Match update as the ledger store. Lock, ledger and run rows can
share one table without key collisions.

### `AzureTableApprovalStore`

`AzureTableApprovalStore(backend)` — implements `ApprovalStore` over a table of its
own: `PartitionKey=encode(runbook_id|run_id)`, `RowKey=encode(stage_id)`. Insert
only (409 → `insert` returns False). A missing table lists as no approvals.

---

## Module `operations`

The execution layer for the **irreversible-op contract**. It sits *above*
the reversibility-agnostic `OperationLedger` and guarantees a one-way Azure action
(any stage declared irreversible) is **issued at most once**: a crashed
worker re-attaches to the in-flight operation instead of firing it again. No live
Azure here — the Azure long-running operation (LRO) is reached through two seams.

### `LongRunningOperation` (Protocol — seam)

The part of an `azure-mgmt` `LROPoller` this layer needs.

| Member | Signature | Description |
| --- | --- | --- |
| `done` | `done() -> bool` | True once the operation has reached a terminal state. |
| `status` | `status() -> str` | Provider status string (e.g. `'Succeeded'`, `'Failed'`). |
| `result` | `result() -> object` | Block until terminal; **raise on failure**. Returns the operation result. |
| `continuation_token` | `continuation_token() -> str` | An opaque, persistable handle to re-attach to this operation. |

### `PollerFactory` (Protocol — seam)

| Member | Signature | Description |
| --- | --- | --- |
| `resume` | `resume(continuation_token: str) -> LongRunningOperation` | Re-attach to an in-flight operation (SDK `from_continuation_token`). |

> The real adapter wraps an `azure-mgmt` `LROPoller` supplied by the caller; the
> tests ship in-memory fakes for both seams.

### `run_operation(...)`

```
run_operation(
    ledger: OperationLedger,
    record: LedgerRecord,
    *,
    fencing_token: int,
    desired_state: str | None,
    observe: Callable[[], str],
    begin: Callable[[], LongRunningOperation],
    poller_factory: PollerFactory,
    watch: OperationWatch | None = None,
) -> LedgerRecord
```

`watch` is `OperationWatch(poll, busy, pause)`: `poll(url) -> OperationStatus`
asks Azure about a saved operation URL (or `None` if nothing can), `busy()`
is the resource's busy check (`True` / `False` / `None`), and `pause()` waits
one interval and returns `False` when the waiting time is used up.

Execute one operation under the irreversible-op contract. In order:

1. **Idempotent replay.** A `COMPLETED` / `FAILED` record is returned unchanged.
2. **Reconcile-toward-desired.** `observe()` the live state; if it already equals
   `desired_state`, finalise **without** calling `begin` — never blind-toggle a
   declarative target.
3. **One-shot invoke.** Otherwise call `begin()` **exactly once**, immediately persist
   the returned `continuation_token` to the ledger (`record_lro_token` → `lro_token`),
   then await it.
4. **Never re-issue.** An `IN_PROGRESS` record with a saved `lro_token` is finalised by
   re-attaching via `poller_factory.resume(token)` — `begin` is never called again. A
   resumed record reconciles toward its **persisted** objective
   (`expected_post_condition`), ignoring a freshly-derived `desired_state`.
5. **Started, with a saved operation URL or with nothing.** An `IN_PROGRESS` record
   that reached `desired_state` is completed. Otherwise, for an `irreversible` stage
   (or any stage with a saved URL), `watch` is asked what Azure is doing: the saved URL
   first, then the busy check. **Still running** → wait (`pause`), and raise
   `StillRunning` when the time is up (the Runner reports `PAUSED`). **Succeeded** →
   finalise through the post-condition gate. **Failed** → `FAILED`
   (`operation-failed: ...`). **Could not be asked** (`UNKNOWN`: throttled, no
   connection) → asked again. Once the URL has said "running", until it gives a clear
   answer or the time is up. Otherwise three times in a row, then the busy check decides;
   without one the record completes if it shows `desired_state` and is otherwise left
   `IN_PROGRESS`. **Gone** (`GONE`: 404 or 410) → the busy check and `observe` decide.
   **Settled** (busy check says idle) with the change not
   there, or **nothing could be asked** → left **`IN_PROGRESS`** (surfaced
   `INDETERMINATE`) with the reason noted; it is **never** re-invoked and **never**
   marked `FAILED` on a guess. A reversible stage with nothing in flight simply retries.
   The same routine runs when `act` itself returns after saving a URL, and after any
   operation reports finished while the busy check still says mid-change.
6. **Provably pre-issuance failure.** If `begin()` itself raises `PreIssuanceFailure` the
   request never reached the provider, so the just-begun record is rolled back to
   `INTENDED` via `ledger.reopen` before the exception is re-raised. Without this, a
   throttled or auth-rejected `begin` left the record torn (`IN_PROGRESS`, no token) —
   permanently `INDETERMINATE` for a resource nothing had ever been done to. Only the
   adapter may raise it, and only when the failure is *provably* pre-issuance: an
   unclassified exception (e.g. a socket timeout the provider may have accepted) is still
   left torn for an operator, on purpose.
7. **Bounded reload-and-redispatch.** A losing CAS race (`ReplayError` from `begin` /
   `record_intent`) is caught, the record is re-read, and dispatch retries up to
   `_MAX_REDISPATCH` (3) times so the loser adopts the winner's `IN_PROGRESS` record — no
   `ReplayError` / fence conflict escapes, and a second `begin()` never fires.
8. **Errors are recorded, never swallowed.** Whenever the record is left
   `IN_PROGRESS` because something went wrong (a `PollerTimeout`, any other exception
   while waiting on the poller, an unclassified exception from `begin()`, or a torn
   irreversible record found on resume), the reason is stored on the record with
   `note_error` (`last_error`) before returning or re-raising. The `Runner` puts that
   reason in its message, the run record and the audit trail.
9. **Always finalised.** Completion runs through one gate (`_complete_or_fail`) that
   records `COMPLETED`, or `FAILED` if the observed post-state fails the recorded
   post-condition — an issued operation is never left dangling `IN_PROGRESS`.

**`desired_state=None` — unverifiable operations.** Some provider actions leave no
observable that distinguishes "done" from "not done"; for example a
"force" action whose guard only runs when the target is already in its end state, so a
successful run moves nothing a reader can see. Passing `desired_state=None`
declares that: steps 2, 4 and 5 have nothing to reconcile against, so the operation always
invokes and is finalised on the LRO's verdict alone, with `observe()` recorded for the audit
trail but never asserted on. Everything else still applies — recorded intent, a persisted
LRO token, fencing, and **at-most-once issuance**. Callers must pair it with an intent whose
`expected_post_condition` is `None`; pairing it with a record that *has* an objective is a
caller bug (two operations aliased onto one ledger key) and the pre-invoke guard fails it
closed before anything irreversible is issued.

## Module `scripts`

`ScriptStage` is a ready-made stage handler that runs a script, so a stage can be
a Python, PowerShell 7, Bash or single-file C# script instead of a class.

`ScriptStage(script, *, shell, args=(), check=None, want=None, timeout=3600, env=None, cwd=None, base=None)`

| Argument | Meaning |
| --- | --- |
| `script` | The file to run. A relative path is taken from the folder of the module that creates the stage (or from `base`). |
| `shell` | `python` (the Python running Astromech), `pwsh`, `bash` or `dotnet` (`dotnet run --file app.cs`, .NET 10 SDK). |
| `args` | Fixed arguments, passed as they are. No shell is involved. |
| `busy_check` | A read-only script whose last non-empty line is `busy` or `idle` (anything else, or a non-zero exit, raises `CheckFailed`). Pinned with the runbook. `ScriptStage.busy(ctx)` runs it; `None` without one. |
| `check`, `want` | Both or neither. `check` is a script whose **last non-empty line of stdout** is the observed state; `want` is the state wanted, a string or a function of the `StageContext` such as `from_parameter("value", "on")`. Without them `desired` is `None`: the stage runs at most once. |
| `timeout` | Seconds before the script and everything it started are killed (`ScriptTimeout`, outcome unknown). `None` for no limit. |
| `env`, `cwd` | Extra environment variables (not secrets), and the working directory (default: the current one). A name from `WITHHELD_VARIABLES` given in `env` is passed on as given. |

| What happens | Result |
| --- | --- |
| exit 0 | `act` returns: the stage completes (after the check, if any, shows `want`). |
| exit not 0 | `ProviderTerminalFailure("script x exited N: <end of stderr>")` → `FAILED`. |
| interpreter not found, launch fails | `ScriptLaunchError` (a `PreIssuanceFailure`) → `FAILED`, safe to re-run. |
| file no longer matches the pin | `ScriptPinError` (a `PreIssuanceFailure`), checked right before each run of the script or the check. |
| timeout, lease lost mid-script | the script and everything it started are killed; outcome unknown (`INDETERMINATE`; an irreversible stage is never run again). |
| lease can't be read mid-script | the script runs on; it is stopped only if the lease is lost or runs out. |
| Ctrl+C, SIGTERM, SIGHUP or SIGQUIT to Astromech (not Windows) | the script and everything it started get SIGTERM and five seconds to tidy up, then are killed; Astromech exits. Ctrl+Z does nothing while a script runs. |
| check exits not 0 | `CheckFailed`: the state is unknown, the stage stops `INDETERMINATE`. |

Two kinds of program can outlive the script on Linux and macOS: one that moves itself to
another session (`setsid`), and one that runs as another user (`sudo`). The log warns about
the second.

The script gets `ASTROMECH_PARAMETER_<NAME>` for each run parameter (`parameter_variable(name)`
gives the name), and `ASTROMECH_RUNBOOK_ID`, `ASTROMECH_RUN_ID`, `ASTROMECH_STAGE`,
`ASTROMECH_RESOURCE_ID`, `ASTROMECH_FENCING_TOKEN`. It inherits the worker's
environment less `WITHHELD_VARIABLES` (the pipeline's sign-in tokens and
`ASTROMECH_TABLE_CONNECTION_STRING`; `inherited_environment(environ)` returns
what is kept and the names left out, matched without case); the names held back
are logged as `[stage] not passed to the script: ...`. Its output is echoed line by
line, prefixed `[stage]`, with `nativeedge.redact_for_log` masking applied. The
stage's audit record gets, through `StageContext.record_output`, the exit code
(`native_exit_codes`), `name@sha256:...` digests of the script, its stdout and its
stderr (`artifact_digests`), and the last ~3 KB of stdout and ~1 KB of stderr
(added to `after_state`).

`pinned_sources()` returns the script and check, so the Runbook pins them;
`find_interpreter(shell)` resolves an interpreter: `ASTROMECH_SHELL_<SHELL>` (an
absolute path) first, then PATH. On Windows `bash` prefers Git for Windows' bash
over the WSL launcher.

Compared with `nativeedge`: the native edge is a closed, compiled-in catalog of
tools with absolute interpreter paths, for a locked-down deployment. `ScriptStage`
is for runbook authors: the scripts live with the runbook and are pinned by its
fingerprint.

---

## Module `nativeedge`

The **sealed native-command edge**. Turns a *closed-enum* command
into a digest-verified, secret-safe, exit-code-checked external process call. No live
pwsh/Azure — the real adapter is proven against a dummy executable; wire in your own tools.

### `NativeCommand` (Enum)

The closed set of external tools runbooks may invoke. Ships with two placeholders,
`SAMPLE_SCRIPT` (`'sample-script'`) and `SAMPLE_TOOL` (`'sample-tool'`); replace them
with your own.

### `parse_command(value: str) -> NativeCommand`

Resolve a caller string to a `NativeCommand` via strict closed-set membership, or raise
`UnknownCommandError` **before** any catalog lookup. No fuzzy match, no fallthrough.

### `ScriptEntry` (frozen dataclass)

A pinned, trusted external artifact. Both paths **must be absolute** (validated in
`__post_init__`, raising `ValueError`) — a PATH-resolved interpreter is an injection
vector and is refused.

| Field | Type | Description |
| --- | --- | --- |
| `abs_path` | `str` | Absolute path to the artifact. |
| `sha256` | `str` | Lowercase-hex pinned digest. Digest *provenance* comes from your own signed catalog. |
| `interpreter` | `str \| None` | **Absolute** path to the host interpreter (e.g. pwsh); `None` for a standalone exe. |

### `SCRIPT_CATALOG: Mapping[NativeCommand, ScriptEntry]`

Immutable (`MappingProxyType`) catalog with an entry for **every** `NativeCommand`,
guarded by an import-time totality assert. Interpreters are absolute paths (never bare
`pwsh`). The shipped digests/paths are placeholders and are never executed.

### `VerifiedArtifact` (frozen dataclass)

A **capability** proving one specific resolved file passed digest verification. It is the
only accepted input to `build_argv`, so an unverified path cannot reach the process
boundary.

| Field | Type | Description |
| --- | --- | --- |
| `resolved_path` | `str` | The exact `realpath` that was hashed — bound here so the executed file is the verified file (closes the verify-then-re-resolve race). |
| `interpreter` | `str \| None` | Absolute interpreter path, carried through from the entry. |

### `ArtifactVerifier`

`ArtifactVerifier(artifact_root: str)` — confines an artifact to a read-only root and
verifies its SHA-256 against the pinned catalog digest.

| Member | Signature | Description |
| --- | --- | --- |
| `verify` | `verify(entry: ScriptEntry) -> VerifiedArtifact` | Raise `ArtifactVerificationError` if the artifact escapes `artifact_root` (`realpath`-based containment, defeating `..` and symlink escape), is missing, or its (streamed) SHA-256 fails a constant-time (`hmac.compare_digest`) match. On success returns a `VerifiedArtifact` bound to the resolved path. |

### `Secret`

`Secret(value: str)` — a sensitive value that must never reach argv or a log. `repr`
(and `str`) return `Secret(***)`; `reveal() -> str` returns the underlying value.
Slotted (`__slots__`).

### `build_argv(verified: VerifiedArtifact, args: Sequence[object]) -> list[str]`

Compose the literal argv list from a **verified** artifact only —
`[interpreter, resolved_path, *args]`, or `[resolved_path, *args]` when `interpreter` is
`None`. Raises `SecretOnArgvError` if any element is a `Secret` or a non-`str` (
secrets never on a command line).

### `redact_for_log(argv: list[str]) -> list[str]`

Mask SAS `sig=`, `AccountKey=`, and `(sas|token|password|pwd|secret)=` substrings with
`***REDACTED***` at log-creation time. This is the defense-in-depth primitive for a
log sink that records a full argv — **not** the secrecy mechanism for exceptions (those
carry only allowlisted safe fields).

### `CommandResult` (frozen dataclass)

The captured outcome of one native call: `exit_code: int`, `stdout: str`, `stderr: str`.

### `NativeCommandRunner` (Protocol — seam)

| Member | Signature | Description |
| --- | --- | --- |
| `run` | `run(argv: list[str]) -> CommandResult` | Launch argv and capture the result. The live adapter and the test fake both satisfy this. |

### `SubprocessRunner`

`SubprocessRunner(*, timeout_seconds: float \| None = DEFAULT_TIMEOUT_SECONDS)` — the
single concrete `NativeCommandRunner`. Launches argv as a literal list with **no shell**
, captures stdout/stderr as **bytes** then decodes them deterministically
(`utf-8`, `errors="replace"` — locale-independent), bounds the call with a timeout, and
returns the exit code. **Every** failure mode surfaces as a sanitized
`NativeEdgeError`: a missing/not-executable program or invalid argv → `ProcessLaunchError`;
a deadline breach → `ProcessTimeoutError` (message carries only the timeout, never the
argv). `DEFAULT_TIMEOUT_SECONDS = 3600.0`. Proven offline against a dummy executable.

### `invoke(command, args, *, runner, verifier) -> CommandResult`

```
invoke(
    command: str,
    args: Sequence[object],
    *,
    runner: NativeCommandRunner,
    verifier,   # anything with verify(entry) -> VerifiedArtifact
) -> CommandResult
```

Run a closed-set native command end to end: `parse_command` → `SCRIPT_CATALOG` lookup →
`verifier.verify(entry)` → `build_argv(verified, args)` → `runner.run`. The argv is built
from the **`VerifiedArtifact`**, so the executed file is the exact file that was
digest-verified. Raises `NativeCommandError` (carrying `command`, `exit_code`, and the
pinned catalog `script_path` — **never** caller argv) if the exit code is nonzero;
otherwise returns the `CommandResult`. Every failure fails closed **before** the process
runs, except a nonzero exit which throws **after** the code is captured.

### Exceptions

| Exception | Base | Raised when |
| --- | --- | --- |
| `NativeEdgeError` | `Exception` | Base for every native-edge failure. |
| `UnknownCommandError` | `NativeEdgeError` | Command string is not in the closed `NativeCommand` set. |
| `ArtifactVerificationError` | `NativeEdgeError` | Artifact is missing, outside the trusted root, or digest-mismatched. |
| `SecretOnArgvError` | `NativeEdgeError` | A `Secret` or non-`str` was about to be placed on argv. |
| `NativeCommandError` | `NativeEdgeError` | A native call returned a nonzero exit code. |
| `ProcessLaunchError` | `NativeEdgeError` | The external program could not be launched (missing / not executable / invalid argv). |
| `ProcessTimeoutError` | `NativeEdgeError` | The native call exceeded its timeout. |
