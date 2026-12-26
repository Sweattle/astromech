# Azurite tests: the same safety rules, against real storage semantics.
#
# The in-memory tests prove the logic. These prove the REST layer: that the
# requests are signed and shaped correctly, that a duplicate insert really
# gets HTTP 409, a stale ETag really gets 412, and a stale append position
# really gets 412. They also check both tools can read each other's rows.
#
# Start Azurite first (tables on 10002, blobs on 10000), for example:
#     azurite --silent --location <folder>
# Every test is skipped when Azurite is not running, so the default test run
# never needs it. Nothing here can reach real Azure: the context only accepts
# local addresses.

BeforeDiscovery {
    # Is anything listening on the Azurite table port?
    $script:AzuriteUp = $false
    try {
        $client = [System.Net.Sockets.TcpClient]::new()
        $script:AzuriteUp = $client.ConnectAsync('127.0.0.1', 10002).Wait(500) -and $client.Connected
        $client.Dispose()
    } catch { }
    # Prefer the repo's own virtual environment (it has the Azure SDK), else python on the PATH.
    $venv = Join-Path $PSScriptRoot '..' '..' '.venv' 'Scripts' 'python.exe'
    if (-not (Test-Path $venv)) { $venv = Join-Path $PSScriptRoot '..' '..' '.venv' 'bin' 'python' }
    $script:Python = if (Test-Path $venv) { (Resolve-Path $venv).Path } else { (Get-Command python -ErrorAction SilentlyContinue).Source }
}

BeforeAll {
    Import-Module (Join-Path $PSScriptRoot '..' 'Astromech.Automation' 'Astromech.Automation.psd1') -Force
    # Prefer the repo's own virtual environment (it has the Azure SDK), else python on the PATH.
    $venv = Join-Path $PSScriptRoot '..' '..' '.venv' 'Scripts' 'python.exe'
    if (-not (Test-Path $venv)) { $venv = Join-Path $PSScriptRoot '..' '..' '.venv' 'bin' 'python' }
    $script:Python = if (Test-Path $venv) { (Resolve-Path $venv).Path } else { (Get-Command python -ErrorAction SilentlyContinue).Source }
    $script:RepoSrc = (Resolve-Path (Join-Path $PSScriptRoot '..' '..' 'src')).Path

    # A context with its own uniquely named tables and container, so test
    # runs never see each other's rows.
    function New-AzuriteContext {
        param([string]$AuditStore = 'Blob')
        $suffix = [guid]::NewGuid().ToString('N').Substring(0, 12)
        $ctx = New-AstroContext -UseDevelopmentStorage -AllowMutableAudit -AuditStore $AuditStore `
            -StateTable "astrostate$suffix" -ApprovalsTable "astroappr$suffix" -AuditTable "astroaudit$suffix" `
            -AuditContainer "astroaudit$suffix"
        Initialize-AstroStorage -Context $ctx
        return $ctx
    }

    function New-GatedRunbook {
        param($World)
        $w = $World
        return New-AstroRunbook -Name 'deploy' -Path '' -Stages @(
            New-AstroStage -Id 'look' -ReadOnly -Act { "tag is $($w.tag)" }.GetNewClosure()
            New-AstroStage -Id 'apply' -Gated -Irreversible -Observe { $w.tag }.GetNewClosure() -Desired 'new' `
                -Act { $w.acts++; $w.tag = 'new' }.GetNewClosure()
        )
    }
}

Describe 'REST layer against Azurite' -Skip:(-not $script:AzuriteUp) {
    BeforeEach { $ctx = New-AzuriteContext }

    It 'gets 409 on a duplicate insert and 412 on a stale ETag' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            # A key full of the characters Table storage forbids, encoded.
            $pk = ConvertTo-AstroKeySegment 'deploy|run/7?x#y'
            $entity = @{ PartitionKey = $pk; RowKey = "it's a key"; token = 1; when = [datetime]::new(2026, 7, 21, 12, 0, 0, [DateTimeKind]::Utc) }
            Add-AstroEntity $ctx $ctx.StateTable $entity | Should -BeTrue
            Add-AstroEntity $ctx $ctx.StateTable $entity | Should -BeFalse          # 409
            $row = Get-AstroEntity $ctx $ctx.StateTable $pk "it's a key"
            $row.Entity.token | Should -Be 1
            $row.Entity.when | Should -Be $entity.when
            $entity.token = 2
            Set-AstroEntity $ctx $ctx.StateTable $entity $row.ETag | Should -BeTrue
            $entity.token = 3
            Set-AstroEntity $ctx $ctx.StateTable $entity $row.ETag | Should -BeFalse # 412: the ETag is stale
            (Get-AstroEntity $ctx $ctx.StateTable $pk "it's a key").Entity.token | Should -Be 2
            Get-AstroEntity $ctx $ctx.StateTable $pk 'missing' | Should -BeNullOrEmpty
            $found = Get-AstroPartition $ctx $ctx.StateTable $pk
            $found.Count | Should -Be 1
            $none = Get-AstroPartition $ctx 'nevermade' $pk
            $none.Count | Should -Be 0          # a missing table reads as empty
        }
    }

    It 'guards the append position of the audit blob' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $name = 'deploy/run%2F7.jsonl'
            Read-AstroBlob $ctx $name | Should -BeNullOrEmpty
            New-AstroAppendBlob $ctx $name
            Add-AstroBlobBlock $ctx $name ([Text.Encoding]::UTF8.GetBytes("one`n")) 0 | Should -BeTrue
            Add-AstroBlobBlock $ctx $name ([Text.Encoding]::UTF8.GetBytes("two`n")) 0 | Should -BeFalse   # stale position
            New-AstroAppendBlob $ctx $name                                                                # must not reset the trail
            [Text.Encoding]::UTF8.GetString((Read-AstroBlob $ctx $name)) | Should -Be "one`n"
            Test-AstroContainerImmutable $ctx | Should -BeFalse   # Azurite has no immutability policies
        }
    }

    It 'holds the lease against a second job, and a released lease cannot renew' {
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $lease = Lock-AstroResource $ctx '/subs/1/rg/demo' ([timespan]::FromMinutes(5))
            { Lock-AstroResource $ctx '/subs/1/rg/demo' ([timespan]::FromMinutes(5)) } | Should -Throw '*another job holds the lease*'
            $keeper = New-AstroKeeper $lease ([timespan]::FromMinutes(5))
            Invoke-AstroBeat $ctx $keeper -MinimumTtl ([timespan]::FromMinutes(30)) | Should -BeTrue
            Stop-AstroKeeper $ctx $keeper
            (Lock-AstroResource $ctx '/subs/1/rg/demo' ([timespan]::FromMinutes(5))).Token | Should -Be 2
        }
    }
}

Describe 'A gated run against Azurite' -Skip:(-not $script:AzuriteUp) {
    It 'stops at the gate, resumes after approval, with an intact <store> audit' -ForEach @(
        @{ store = 'Blob' }, @{ store = 'Table' }
    ) {
        $ctx = New-AzuriteContext -AuditStore $store
        $world = @{ tag = 'old'; acts = 0 }
        $book = New-GatedRunbook $world
        $run = { Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run/7' -ResourceId '/subs/1/rg/demo' -Parameters @{ value = 'new' } -StartedBy 'pipeline 42' -PassThru }

        (& $run).outcome | Should -Be 'waiting-for-approval'
        [void](Approve-AstroStage -Context $ctx -Runbook $book -RunId 'run/7' -StageId 'apply' -By 'alice' -Evidence 'https://example/approval/1')
        $last = & $run
        $last.outcome | Should -Be 'succeeded'
        (& $run).outcome | Should -Be 'succeeded'
        $world.acts | Should -Be 1

        $report = Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run/7'
        $report.Problems | Should -BeNullOrEmpty
        $report.Ok | Should -BeTrue
        $status = Get-AstroRunStatus -Context $ctx -Runbook $book -RunId 'run/7'
        $status.State | Should -Be 'succeeded'
        $status.Busy | Should -BeFalse
        ($status.Stages | Where-Object StageId -eq 'apply').ApprovedBy | Should -Be 'alice'
    }

    It 'refuses to write the blob audit without an immutability policy unless told it is a trial' {
        $loose = New-AzuriteContext
        $strict = New-AstroContext -UseDevelopmentStorage -StateTable $loose.StateTable -ApprovalsTable $loose.ApprovalsTable -AuditContainer $loose.AuditContainer
        $world = @{ tag = 'old'; acts = 0 }
        $result = Invoke-AstroRunbook -Context $strict -Runbook (New-GatedRunbook $world) -RunId 'r' -ResourceId '/res' -PassThru
        $result.outcome | Should -Be 'indeterminate'
        $result.message | Should -BeLike '*no immutability policy*'
    }

    It 'keeps the lease alive in the background during a slow stage' {
        # A 12-second lease with a 1-second heartbeat, held until after the
        # lease would have run out: only the heartbeat keeps it. The heartbeat
        # needs a few seconds to start on a busy machine, so the lease is not
        # made shorter.
        $ctx = New-AzuriteContext
        InModuleScope Astromech.Automation -Parameters @{ ctx = $ctx } {
            $lease = Lock-AstroResource $ctx '/res' ([timespan]::FromSeconds(12))
            $keeper = New-AstroKeeper $lease ([timespan]::FromSeconds(12))
            Start-AstroHeartbeat $ctx $keeper 1
            try {
                while ((Get-AstroNow $ctx) -le $lease.ExpiresAt.AddSeconds(1)) { Start-Sleep -Milliseconds 200 }
                { Assert-AstroLease $ctx $keeper } | Should -Not -Throw
                { Lock-AstroResource $ctx '/res' ([timespan]::FromSeconds(3)) } | Should -Throw '*another job holds the lease*'
            } finally { Stop-AstroKeeper $ctx $keeper }
        }
    }
}

Describe 'Shared storage layout with the Python CLI, against Azurite' -Skip:(-not ($script:AzuriteUp -and $script:Python)) {
    BeforeAll {
        # The Python side needs the Azure SDK packages the CLI already uses.
        $saved = $env:PYTHONPATH; $env:PYTHONPATH = $script:RepoSrc
        try { & $script:Python -c 'import azure.data.tables, azure.storage.blob, astromech.tablestore' 2>$null; $script:PythonSdk = $LASTEXITCODE -eq 0 }
        finally { $env:PYTHONPATH = $saved }

        $script:Conn = 'DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;' +
            'AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;' +
            'BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;'

        function Invoke-Python {
            param([string]$Code, [string[]]$Arguments)
            $file = Join-Path $TestDrive "script-$([guid]::NewGuid().ToString('N')).py"
            [IO.File]::WriteAllText($file, $Code)
            $saved = $env:PYTHONPATH; $env:PYTHONPATH = $script:RepoSrc
            try { $out = & $script:Python $file @Arguments 2>&1 } finally { $env:PYTHONPATH = $saved }
            if ($LASTEXITCODE -ne 0) { throw "python failed: $($out -join "`n")" }
            return ($out -join "`n")
        }
    }

    It 'lets the Python CLI read a run this module wrote (run, ledger, approvals, lease, audit)' {
        if (-not $script:PythonSdk) { Set-ItResult -Skipped -Because 'the Azure SDK for Python is not installed'; return }
        $ctx = New-AzuriteContext
        $world = @{ tag = 'old'; acts = 0 }
        $book = New-GatedRunbook $world
        [void](Approve-AstroStage -Context $ctx -RunbookId 'deploy' -RunId 'run/7' -StageId 'apply' -By 'alice' -Evidence 'ev')
        (Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run/7' -ResourceId '/subs/1/rg/demo' -Parameters @{ value = 'new' } -PassThru).outcome | Should -Be 'succeeded'

        $code = @'
import sys
from azure.data.tables import TableClient
from azure.storage.blob import ContainerClient
from astromech.audit import verify_chain
from astromech.blobaudit import AppendBlobAuditSink, AzureAppendBlobBackend
from astromech.models import Reversibility, Stage
from astromech.tablestore import (AzureDataTablesBackend, AzureTableApprovalStore,
                                  AzureTableLedgerStore, AzureTableLockStore, AzureTableRunStore)
conn, state, appr, container = sys.argv[1:5]
backend = AzureDataTablesBackend(TableClient.from_connection_string(conn, table_name=state))
run = AzureTableRunStore(backend).get("deploy|run/7")
stage = Stage("apply", Reversibility.IRREVERSIBLE, True)
led = AzureTableLedgerStore(backend).get("deploy|run/7|apply|/subs/1/rg/demo")
approvals = AzureTableApprovalStore(AzureDataTablesBackend(
    TableClient.from_connection_string(conn, table_name=appr))).list("deploy", "run/7")
token, expires = AzureTableLockStore(backend).read("/subs/1/rg/demo")
sink = AppendBlobAuditSink(AzureAppendBlobBackend(
    ContainerClient.from_connection_string(conn, container_name=container)), require_immutable=False)
report = verify_chain(sink.read_run("deploy", "run/7"), runbook_id="deploy", run_id="run/7")
print(run.state.value, run.resource_id, dict(run.parameters), run.started_by, run.fencing_token)
print(led.state.value, led.stage == stage, led.post_condition, led.expected_post_condition)
print(approvals[0].stage_id, approvals[0].approved_by, approvals[0].reference)
print(token, expires.tzinfo is not None)
print("audit-ok" if report.ok else "audit-BROKEN " + "; ".join(report.problems), report.count)
'@
        $out = (Invoke-Python $code @($script:Conn, $ctx.StateTable, $ctx.ApprovalsTable, $ctx.AuditContainer)).Split("`n") | ForEach-Object { $_.Trim() }
        $out[0] | Should -Be "succeeded /subs/1/rg/demo {'value': 'new'} automation 1"
        $out[1] | Should -Be 'completed True new new'
        $out[2] | Should -Be 'apply alice ev'
        $out[3] | Should -Be '1 True'
        $out[4] | Should -BeLike 'audit-ok *'
    }

    It 'reads a run the Python CLI wrote, and respects a lease Python holds' {
        if (-not $script:PythonSdk) { Set-ItResult -Skipped -Because 'the Azure SDK for Python is not installed'; return }
        $ctx = New-AzuriteContext
        $code = @'
import sys
from datetime import datetime, timedelta, timezone
from azure.data.tables import TableClient
from azure.storage.blob import ContainerClient
from astromech.approvals import Approval, ApprovalLog
from astromech.audit import AuditEmitter
from astromech.blobaudit import AppendBlobAuditSink, AzureAppendBlobBackend
from astromech.ledger import OperationLedger
from astromech.locking import FencedLock
from astromech.models import Reversibility, Stage
from astromech.runs import RunLog
from astromech.tablestore import (AzureDataTablesBackend, AzureTableApprovalStore,
                                  AzureTableLedgerStore, AzureTableLockStore, AzureTableRunStore)
class Clock:
    def now(self):
        return datetime.now(timezone.utc)
conn, state, appr, container = sys.argv[1:5]
clock = Clock()
backend = AzureDataTablesBackend(TableClient.from_connection_string(conn, table_name=state))
lease = FencedLock(AzureTableLockStore(backend), clock).acquire("/res/py", timedelta(minutes=5))
RunLog(AzureTableRunStore(backend), clock).open(
    runbook_id="pybook", run_id="run/9", resource_id="/res/py", parameters={"a": "b"},
    started_by="python", runbook_version="a" * 64, runbook_label="1.0", runbook_sources={})
stage = Stage("apply", Reversibility.IRREVERSIBLE, True)
ledger = OperationLedger(AzureTableLedgerStore(backend), clock)
rec = ledger.record_intent(runbook_id="pybook", run_id="run/9", stage=stage, resource_id="/res/py",
                           intent="x", fencing_token=lease.token, observed_pre_state="old",
                           expected_post_condition="new")
rec = ledger.begin(rec, fencing_token=lease.token)
ledger.complete(rec, fencing_token=lease.token, observed_post_state="new")
AzureTableApprovalStore(AzureDataTablesBackend(
    TableClient.from_connection_string(conn, table_name=appr))).insert(
        "pybook", "run/9", Approval("apply", "bob", "ticket-1", clock.now()))
sink = AppendBlobAuditSink(AzureAppendBlobBackend(
    ContainerClient.from_connection_string(conn, container_name=container)), require_immutable=False)
for action in ("run-started", "stage-completed"):
    AuditEmitter(sink, clock).emit(
        runbook_id="pybook", run_id="run/9", stage=stage, action=action, request_claims="{}",
        human_identity="bob", workload_identity="mi", approval_ref="", fencing_token=lease.token,
        before_state=None, after_state=None, rpo_snapshot=None, artifact_digests=(),
        native_exit_codes=(), ledger_ref="k")
'@
        [void](Invoke-Python $code @($script:Conn, $ctx.StateTable, $ctx.ApprovalsTable, $ctx.AuditContainer))

        $status = Get-AstroRunStatus -Context $ctx -RunbookId 'pybook' -RunId 'run/9'
        $status.State | Should -Be 'running'
        $status.Parameters['a'] | Should -Be 'b'
        $status.RunbookLabel | Should -Be '1.0'
        $status.Busy | Should -BeTrue                      # Python still holds the lease
        $status.Stages[0].State | Should -Be 'completed'
        $status.Stages[0].Reversibility | Should -Be 'irreversible'
        $status.Stages[0].ApprovedBy | Should -Be 'bob'
        (Test-AstroAudit -Context $ctx -RunbookId 'pybook' -RunId 'run/9').Ok | Should -BeTrue

        # A PowerShell job on the same resource must report busy.
        $book = New-AstroRunbook -Name 'other' -Path '' -Stages @(New-AstroStage -Id 'a' -Act { })
        (Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'r' -ResourceId '/res/py' -NoHeartbeat -PassThru).outcome | Should -Be 'busy'
    }
}
