# Astromech core components

Astromech is a harness: it knows nothing about what a runbook *does*. A runbook
declares its stages and, for each, a handler (`observe` / `desired` / `act`). The
harness makes running them safe to retry, safe to run from more than one worker,
and auditable.

## 0. Runner — `runner.py` (start here)

A runbook is declared one way: `Runbook(runbook_id, [(Stage(...), handler), ...])`,
each declared stage bound to the `StageHandler` (`observe` / `desired` / `act`)
that runs it. `runbook.definition` is the frozen view of its stages
(`RunbookDefinition`, §1) that the ledger, approvals and CLI read. See
`samples/cli/hello/runbook.py`.

`Runner.run(runbook, run_id=..., resource_id=..., started_by=..., parameters=...)`
owns the whole loop, so no author has to wire the parts below:

1. open or reload the **run record** (`runs.py`),
2. acquire the **lease** on the resource and keep it alive with a heartbeat
   (`leasekeeper.py`, renews every TTL/3),
3. walk the stages in order: skip `COMPLETED`, stop on `FAILED`, stop at a gated
   stage with no approval, and refuse a stage whose stored policy (reversibility,
   gate) no longer matches the declaration,
4. record intent, then run the stage through the irreversible-op contract
   (`operations.py`), checking "is the lease still mine?" right before each
   observe and right before `act`,
5. audit every outcome, keep the run record's state / current stage / last
   error current, and release the lease.

### When an audit write fails

The ledger is written before the audit record that describes it, and the two
can't be written together, so a stage can finish and then fail to be audited.
The Runner never leaves that silent. It stops with `INDETERMINATE` ("audit write
failed", exit 3), and the run record says so. On the next run of the same
`run_id`, before skipping a stage the ledger shows as finished, it reads the
trail (`audit_reader`) and writes any missing `stage-completed` /
`stage-failed`, `stage-intent-recorded`, `approval-recorded` or final `run-*`
record, with `after_state` marked "recorded late". Nothing is acted on again to
do it. If the trail can't be written when a run starts, nothing is done.

`act` returns `None` for a plain step, or a poller for a long-running operation
(then the handler also implements `resume`). The Runner persists a handle for
plain steps too, so a crash after `act` returned is reconciled, never re-run.

`RunResult.outcome.exit_code` is what a CLI should exit with: 0 succeeded,
1 failed, 2 waiting for approval, 3 indeterminate / lease lost, 4 busy,
5 the runbook changed since the run began, 6 paused (Azure is still working on
a step; run the same run id again to keep waiting). The CLI adds 64 for a bad
request.

### Gates and approvals — `approvals.py`

A gated stage runs only once the **approvals store** holds an `Approval` for it
(who, when, evidence). Approvals are kept apart from the run record, in their
own insert-only table (`AzureTableApprovalStore`, default `astromechapprovals`):
the first approval for a stage stands, and nothing updates or deletes one.

The point of the separate table is the separate grant. The Runner only reads
approvals, so the identity that runs runbooks gets **Storage Table Data Reader**
on the approvals table, and only the approving identity gets **Contributor**.
Scope each grant to the single table, not to the account, and create the tables
once at setup. With that, a changed pipeline that tries `astromech approve`
under the runner's identity is refused by storage.

Astromech doesn't decide who approved: `approve --by` is the caller's word and
`--evidence` points at the caller's record. In Azure DevOps: the pipeline calls
`run`, which stops at the gate with exit 2. The next stage waits on an
environment Approvals check, looks up the approver from the build's approval
record, and calls `approve` with an approver service connection that has the
same Approvals check on it (so no job can use it before a person approves).
Then it calls `run` again with the runner connection. The approval lives in
Astromech's store and audit, with a link to ADO's record.

### The runbook version pin — `versioning.py`

A run can sit at a gate for days, and its runbook is ordinary code that can be
edited meanwhile. Without a pin, the resume would run new code under an old
approval. So:

- When a run is first opened it is pinned to `Runbook.version`, a SHA-256 over
  the stage declaration (ids, order, reversibility, gates, handler classes), the
  source of the module the runbook was built in and of each handler's module,
  every `.py` file in those modules' package folders, and whatever the author
  lists in `sources=`. Line endings are normalised, so Windows and Linux agents
  agree. The pin, the author's label and shortened per-file hashes live on the
  run record.
- Every `run` compares the pin with the runbook as it is now, under the lease
  and before it looks at any stage. On a mismatch it writes one audit record
  (`runbook-version-changed`, with both fingerprints and the files that
  differ) and returns `RUNBOOK_CHANGED`, exit 5. It does not change the run
  record at all, so restoring the old code resumes the run.
- `approve` and `reopen` refuse the same way: an approval is for the code the
  approver saw. `status` and `plan` still work and warn.
- The way out is a **repin**: an approver accepts one change (from the pinned
  fingerprint to the current one) for one run, with a name and a reason. It is
  stored insert-only in the approvals table, so the runner identity, which can
  only read that table, cannot accept its own change. The next `run` audits it
  (`runbook-repinned`), moves the pin with a fenced write, and carries on. The
  audit record is written first: if that fails, the pin has not moved.
- A repin does not relax anything else. The stage-policy drift check still
  refuses a recorded stage whose reversibility or gate changed. Approvals given
  before the repin stay in force.

The pin guards the normal paths: an edit, a merge, a different checkout. It is
not a defence against the runner identity itself, which writes the run record
and could overwrite the pin there, as it could any other state it owns.

Not covered: third-party packages, the standard library, Astromech itself
(its version is written into every audit record instead), and files a handler
reads that were not listed in `sources`. A finished run is never checked.

## 0b. Run record — `runs.py`

One row per run, keyed `runbook_id | run_id`: runbook, resource, parameters, who
started it, state (`RUNNING`, `WAITING_FOR_APPROVAL`, `SUCCEEDED`, `FAILED`,
`INDETERMINATE`, `PAUSED`), current stage, last error, who asked for a pause. Re-using a `run_id` with a
different resource or parameters is refused. State writes are fenced by the lease
token, so a worker that lost its lease cannot overwrite the new holder's status.

## 1. Vocabulary — `models.py`

- `Stage(value, reversibility=REVERSIBLE, gated=False)` — one declared step. The
  id is lowercase letters, digits and `-`, so it is always safe inside a ledger key.
  `stage.irreversible` is true for `IRREVERSIBLE` and `POINT_OF_NO_RETURN`.
- `Reversibility` — `REVERSIBLE`, `READ_ONLY`, `SOFT_GATE`, `IRREVERSIBLE`,
  `POINT_OF_NO_RETURN`.
- `OperationState` — `INTENDED → IN_PROGRESS → COMPLETED | FAILED`
  (`COMPENSATED` is reserved).
- `RunbookDefinition(runbook_id, stages)` — the frozen view of a runbook's
  declared stages, which `Runbook.definition` returns (declare runbooks with
  `Runbook`, §0). An immutable, ordered set of stages with unique ids.
  `stage(id)` resolves input (or raises `UnknownStageError`);
  `gated_stages` and `irreversible_stages` are derived from what the stages declare.

There is no built-in stage list. Each runbook brings its own.

## 2. Time — `clock.py`

`Clock` / `SystemClock` and `Sleeper` / `AsyncSleeper` are injectable so every
time-dependent rule is deterministic in tests.

## 3. Fenced lease — `locking.py`

`FencedLock.acquire(key, ttl)` returns a `Lease` with a monotonically increasing
fencing token. `renew` and `release` are compare-and-set against the exact row
snapshot the holder observed, so a released or expired lease can never bring itself
back to life. Every ledger write carries the token, so a stale worker is fenced out.
`is_held(lease)` is the "still mine?" check. `LeaseKeeper` renews in the
background and turns a lost lease into `LeaseLostError` at the next check. A store
that can't be read is a different error, `LeaseCheckError`: nothing new starts, but
work already under way is not stopped for it.

## 4. Operation ledger — `ledger.py`

Each operation is keyed `runbook_id | run_id | stage | resource_id`, so two
runbooks that share a `run_id` and a stage name never collide. The caller records intent
before acting, then drives the record through `begin` / `complete` / `fail` with
its fencing token. `resume` and `rebind_intent` let a newer lease adopt work a dead
worker left behind; `reopen` is the audited way to retry a `FAILED` or torn record.
`COMPLETED` is never reopened.

## 5. Irreversible-operation contract — `operations.py`

`run_operation` reconciles toward a declared desired state, issues a mutation at
most once, persists the long-running-operation continuation token, and on a crash
re-attaches to that token instead of issuing again. For a stage whose
`irreversible` flag is set, a torn record with no token is never re-invoked
automatically. Only `PreIssuanceFailure` (provably nothing started) is safe to
retry on its own.

When an operation is left in progress because something went wrong (a timeout,
an error while waiting on it, an unclassified error starting it), the reason is
saved on the ledger record as `last_error`. Nothing is swallowed: the run reports
"needs a look" (exit 3) with that reason, rather than a bare "in progress".

## 6. Audit — `audit.py`

`AuditEmitter.emit(...)` builds an immutable `AuditRecord` (who, what, under which
approval and token, before/after state, artifact digests, exit codes, ledger ref)
and appends it to an `AuditSink`, which assigns the sequence number. Stores keep
each record as canonical JSON with a SHA-256 hash chain: each record carries the
hash of the one before it. `verify_chain` recomputes the chain and reports records
that were changed, removed, reordered or misplaced; `detect_gaps` reports missing
sequence numbers.

All three stores below are `ChainedAuditSink`s: the head cache, the next
sequence, the hash link and the retry when another writer appended first are
written once in `audit.py`, and each store supplies only its storage (read the
trail, try one write).

The durable store is `AzureTableAuditSink` (in `tablestore.py`), in a table of its
own. It only ever inserts rows; two writers can never take one sequence number
(the second gets 409 and moves on). `JsonLinesAuditSink` is the local-file option.
Azure Table cannot refuse an update or delete from someone with write rights, so
the chain makes tampering visible rather than impossible.

For a trail that storage refuses to change, `AppendBlobAuditSink` (`blobaudit.py`)
writes each run's records as one append blob, `<runbook_id>/<run_id>.jsonl`, with
the same hash-chained lines. Every record is one Append Block guarded by the
append-position condition, so concurrent writers cannot interleave. In a container
with a time-based retention policy that allows protected append writes, blocks
can be added but nothing written can be changed or deleted until the retention
period ends; once the policy is locked, not even an account owner can shorten or
remove it. The sink checks the container has an immutability policy (or legal
hold) and refuses to write otherwise, unless `require_immutable=False`.

### Write-once audit container

Astromech cannot set the policy itself; it is an Azure Resource Manager setting.
Once per storage account (Azure CLI; `--period` is in days):

```
az storage container create --account-name <account> --name astromech-audit --auth-mode login
az storage container immutability-policy create --resource-group <rg> \
    --account-name <account> --container-name astromech-audit \
    --period 365 --allow-protected-append-writes true
# Try it out, then lock it. Locking cannot be undone.
etag=$(az storage container immutability-policy show --resource-group <rg> \
    --account-name <account> --container-name astromech-audit --query etag -o tsv)
az storage container immutability-policy lock --resource-group <rg> \
    --account-name <account> --container-name astromech-audit --if-match "$etag"
```

Give the pipeline's identity "Storage Blob Data Contributor" on that container.
Astromech can tell that a policy exists but not whether it is locked, so check
that in the portal. Until it is locked, someone with management rights on the
account can delete the policy.

## 7. Durable storage — `tablestore.py`, `tablekeys.py`

`AzureTableLockStore`, `AzureTableLedgerStore` and `AzureTableRunStore` implement
the lock, ledger and run store seams on Azure Table Storage, using Insert (409 on conflict) and If-Match
replace (412 on a stale ETag). Each ledger row stores the stage id together with
its declared reversibility and gate flag, so a reloaded record still knows whether
it is irreversible. `tablekeys` percent-escapes characters Azure Tables forbid, so
any resource id is a legal, collision-free key.

## 8. Native edge — `nativeedge.py`

External scripts and tools are named by a closed `NativeCommand` enum and pinned
in `SCRIPT_CATALOG` (absolute path, SHA-256, absolute interpreter). `invoke`
verifies the digest, refuses secrets on argv, redacts logs, runs with no shell, and
turns a nonzero exit into `NativeCommandError`. The catalog ships with two
placeholders (`sample-script`, `sample-tool`); replace them with your own tools.

### Script stages — `scripts.py`

`ScriptStage` runs a Python, PowerShell 7, Bash or single-file C# script as a
stage. It is an ordinary handler, so gates, reversibility and the ledger apply
as for any stage. The script and its optional check script are pinned with the
runbook and hashed again right before they run. Exit 0 is success; any other
code fails the stage with the code and the end of stderr. Output streams to the
log (masked), and the exit code, digests and the end of the output go on the
stage's audit record. See `samples/cli/script_*/runbook.py`.

## 9. Identity — `identity.py`

`managed_identity_credential` is managed-identity only, and
`azure_pipelines_credential` is an Azure DevOps service connection's identity by
workload identity federation; neither is `DefaultAzureCredential`, and neither uses a
secret.

## 10. Command line — `cli.py`

`astromech plan | run | status | approve | reopen | audit` drives the Runner from a pipeline
or a terminal, with the Runner's exit codes and Azure DevOps logging commands. See
the README for a sample pipeline.

## Threats the design covers

| Threat | Control |
|---|---|
| Two workers act on one resource | Fenced lease; every write checks the token |
| A long step outlives the lease | Heartbeat renews at TTL/3; lease checked right before every side effect |
| A gated stage runs without approval | Runner stops until an `Approval` is in the approvals store |
| A run approves its own gate | Approvals in their own table; the runner identity can only read it, and every run refuses to start if it can write there |
| The person who started a run approves it | Opt-in four eyes: `approve --require-distinct-approver` / `-RequireDistinctApprover` |
| An edited runbook resumes under old rules | Runner compares stored vs declared stage policy and fails |
| A crash repeats an irreversible step | Ledger intent + persisted continuation token; no blind re-issue |
| Lost updates under contention | Version compare-and-set, ETag If-Match |
| Typo'd or injected stage / command names | Closed runbook stage sets and closed `NativeCommand` enum |
| Tampered external script | SHA-256 digest pinning, absolute paths only |
| Secrets in logs or process lists | `Secret` wrapper, refused on argv, log redaction |
| Credential fallback to secrets on disk | Managed identity only |
| Silent audit loss | Sink-assigned sequence numbers and `detect_gaps`; a failed write stops the run, and the next run writes the missing record |
| Audit edited after the fact | Write-once append blobs under a locked immutability policy (`--audit-store blob`); otherwise insert-only table plus hash chain and `astromech audit`; head hash kept in the pipeline log |
