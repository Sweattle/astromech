# Interop tests: can the Python CLI and this module read each other's audit?
#
# The two tools share one storage layout. The part most likely to drift is
# the audit hash chain, because it depends on the exact JSON text. These
# tests run the real Python code from this repo (src/astromech/audit.py):
#
#   1. Python writes a trail  -> PowerShell must find the chain intact.
#   2. PowerShell writes one  -> Python's verify_chain must find it intact.
#
# And for child runbook stages (New-AstroRunbookStage and the CLI's
# AutomationRunbookStage): both tools must read an Automation job's answer
# the same way, and save its URL under the same ledger prefix.
#
# They need only Python's standard library. No Azure, no emulator. They are
# skipped if Python is not installed.

BeforeDiscovery {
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

    # Run a small Python script with the repo's own package on the path.
    function Invoke-Python {
        param([string]$Code, [string[]]$Arguments)
        $file = Join-Path $TestDrive "script-$([guid]::NewGuid().ToString('N')).py"
        [IO.File]::WriteAllText($file, $Code)
        $saved = $env:PYTHONPATH
        $env:PYTHONPATH = $script:RepoSrc
        try { $out = & $script:Python $file @Arguments 2>&1 } finally { $env:PYTHONPATH = $saved }
        if ($LASTEXITCODE -ne 0) { throw "python failed: $($out -join "`n")" }
        return ($out -join "`n")
    }
}

Describe 'Audit trail shared with the Python CLI' -Skip:(-not $script:Python) {
    It 'verifies a trail the Python CLI wrote' {
        $path = Join-Path $TestDrive 'python-trail.jsonl'
        $code = @'
import sys
from datetime import datetime, timezone
from astromech.audit import AuditEmitter, JsonLinesAuditSink
from astromech.models import Reversibility, Stage

class Clock:
    def now(self):
        return datetime(2026, 11, 13, 12, 0, 0, 123456, tzinfo=timezone.utc)

emitter = AuditEmitter(JsonLinesAuditSink(sys.argv[1]), Clock())
stage = Stage("apply", Reversibility.IRREVERSIBLE, True)
for action, who, st in (("run-started", "pipeline", None),
                        ("approval-recorded", "alice é \"quoted\"", stage),
                        ("stage-completed", "alice", stage)):
    emitter.emit(runbook_id="deploy", run_id="run/7", stage=st, action=action,
                 request_claims='{"parameters": {}}', human_identity=who,
                 workload_identity="mi", approval_ref="", fencing_token=1,
                 before_state=None, after_state="line1\nline2\ttab",
                 rpo_snapshot=None, artifact_digests=("abc",),
                 native_exit_codes=(0,), ledger_ref="k")
'@
        [void](Invoke-Python $code @($path))
        InModuleScope Astromech.Automation -Parameters @{ path = $path } {
            $rows = ConvertFrom-AstroAuditLines ([IO.File]::ReadAllText($path))
            $rows.Count | Should -Be 3
            $report = Test-AstroAuditChain $rows 'deploy' 'run/7'
            $report.Problems | Should -BeNullOrEmpty
            $report.Ok | Should -BeTrue
        }
    }

    It 'writes a trail the Python CLI verifies' {
        # Make a real trail with a gated run in memory...
        $ctx = New-AstroContext -InMemory -AllowMutableAudit
        Initialize-AstroStorage -Context $ctx
        $book = New-AstroRunbook -Name 'deploy' -Path '' -Stages @(
            New-AstroStage -Id 'look' -ReadOnly -Act { "caf$([char]0xE9) `"quoted`" output" }
            New-AstroStage -Id 'apply' -Gated -Irreversible -Act { }
        )
        [void](Approve-AstroStage -Context $ctx -RunbookId 'deploy' -RunId 'run/7' -StageId 'apply' -By 'alice' -Evidence 'https://example/approval/1')
        $result = Invoke-AstroRunbook -Context $ctx -Runbook $book -RunId 'run/7' -ResourceId '/subs/1/rg/x' -Parameters @{ value = 'v' } -NoHeartbeat -PassThru
        $result.outcome | Should -Be 'succeeded'

        # ...save the blob exactly as stored, and have Python check it.
        $path = Join-Path $TestDrive 'pwsh-trail.jsonl'
        [IO.File]::WriteAllBytes($path, $ctx.Memory.Blobs['deploy/run%2F7.jsonl'].ToArray())
        $code = @'
import sys
from astromech.audit import parse_audit_lines, verify_chain
rows = parse_audit_lines(open(sys.argv[1], encoding="utf-8").read())
report = verify_chain(rows, runbook_id="deploy", run_id="run/7")
records = [r.record for r in rows]   # every record must parse as an AuditRecord
approved = [r for r in records if r.action == "stage-completed" and r.stage and r.stage.value == "apply"]
print("ok" if report.ok else "BROKEN: " + "; ".join(report.problems))
print(report.count, report.head_hash)
print(approved[0].human_identity, approved[0].stage.irreversible, approved[0].stage.gated)
'@
        $out = (Invoke-Python $code @($path)).Split("`n")
        $out[0].Trim() | Should -Be 'ok'
        $out[1].Trim() | Should -Be "$((Test-AstroAudit -Context $ctx -Runbook $book -RunId 'run/7').Count) $($result.audit_head)"
        $out[2].Trim() | Should -Be 'alice True True'
    }
}

Describe 'Child runbook jobs read the same way as the Python CLI' -Skip:(-not $script:Python) {
    It 'maps every job answer to the same outcome as automation_job_status' {
        # The same answers, read by both tools. A stage started by one tool is
        # resumed by the other through the job URL saved in the ledger, so
        # the two must agree on what each answer means.
        $cases = @(
            @(200, '{"properties":{"status":"Completed"}}'), @(200, '{"properties":{"status":"Failed","exception":"boom"}}'),
            @(200, '{"properties":{"status":"Stopped"}}'), @(200, '{"properties":{"status":"Suspended"}}'), @(200, '{"properties":{"status":"Failed, waiting for resources"}}'),
            @(200, '{"properties":{"status":"Blocked"}}'), @(200, '{"properties":{"status":"Disconnected"}}'),
            @(200, '{"properties":{"status":"Running"}}'), @(200, '{"properties":{"status":"New"}}'),
            @(200, '{"Properties":{"Status":"completed"}}'), @(200, '{"properties":{}}'), @(200, 'not json'),
            @(404, ''), @(500, '')
        )
        $file = Join-Path $TestDrive 'cases.json'
        [IO.File]::WriteAllText($file, (ConvertTo-Json -InputObject $cases -Depth 3 -Compress))
        $code = @'
import json, sys
from astromech.operations import automation_job_status
cases = json.load(open(sys.argv[1], encoding="utf-8"))
print(json.dumps([automation_job_status(code, body).progress.value for code, body in cases]))
'@
        $python = (Invoke-Python $code @($file)) | ConvertFrom-Json
        $ours = InModuleScope Astromech.Automation -Parameters @{ cases = $cases } {
            param($cases)
            foreach ($case in $cases) { (Get-AstroJobState $case[0] $case[1]).State }
        }
        @($ours) | Should -Be @($python)
    }

    It 'saves the job URL under the same ledger prefix as the Python CLI' {
        $code = @'
from astromech.operations import ARM_OPERATION, is_automation_job_url
url = ("https://management.azure.com/subscriptions/1/resourceGroups/g/providers/"
       "Microsoft.Automation/automationAccounts/a/jobs/0b1c?api-version=2024-10-23")
print(ARM_OPERATION + "|" + str(is_automation_job_url(url)))
'@
        $python = Invoke-Python $code
        InModuleScope Astromech.Automation -Parameters @{ python = $python } {
            param($python)
            $url = 'https://management.azure.com/subscriptions/1/resourceGroups/g/providers/Microsoft.Automation/automationAccounts/a/jobs/0b1c?api-version=2024-10-23'
            "$script:AstroArmOperation|$(if (Test-AstroJobUrl $url) { 'True' } else { 'False' })" | Should -BeExactly $python.Trim()
        }
    }
}
