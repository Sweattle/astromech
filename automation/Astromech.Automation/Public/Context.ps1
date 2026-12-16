# Context.ps1 - where the state lives and how to sign in.
#
# A "context" is a small object every other command takes. It says which
# storage account, which tables and container, and how to authenticate.

function New-AstroContext {
    <#
    .SYNOPSIS
    Describe where Astromech keeps its state, and how to sign in to it.

    .DESCRIPTION
    Three ways to use it:

      In Azure Automation (the real thing):
        New-AstroContext -StorageAccount mystorageacct
      Signs in with the Automation account's managed identity. No secrets.

      On your own machine, against the Azurite emulator:
        New-AstroContext -UseDevelopmentStorage -AllowMutableAudit

      In tests, with no storage at all:
        New-AstroContext -InMemory

    The storage layout is the same as the Astromech CLI (Python), so either
    tool can read the other's runs: one table for the lease, ledger and run
    records, a separate table for approvals, and an append blob per run (or a
    third table) for the audit trail.

    .PARAMETER StorageAccount
    The storage account name. Sign-in uses the managed identity.

    .PARAMETER ClientId
    Client id of a user-assigned managed identity. Leave out to use the
    Automation account's system-assigned identity.

    .PARAMETER UseDevelopmentStorage
    Use the Azurite emulator on this machine (its well-known account and key).

    .PARAMETER ConnectionString
    A storage connection string for an emulator. Only local addresses are
    accepted, so this can never point at a real storage account by mistake.

    .PARAMETER InMemory
    Keep everything in memory. For tests.

    .PARAMETER AuditStore
    'Blob' (default): write-once append blobs. 'Table': a table of its own.

    .PARAMETER AllowMutableAudit
    Write the blob audit even though the container has no immutability
    policy. For an emulator or a trial only.

    .PARAMETER WorkloadIdentity
    A label for "what ran this" in audit records. With a managed identity the
    record names the identity itself too, read from its token, after this
    label: "label (oid ..., app ...)". The label alone is only a claim.

    .PARAMETER PollSeconds
    Seconds between looks at Azure while a stage waits for a slow change it
    started (see Save-AstroOperation and New-AstroStage -Busy).

    .PARAMETER OperationReader
    A script block that asks Azure about a saved operation URL: it is given
    the URL and returns @{ StatusCode; Content }. Leave it out in Azure
    Automation, where the managed identity is used. Tests pass a stand-in.

    .PARAMETER ArmClient
    A script block that sends one request to Azure Resource Manager: it is
    given the method ('GET' or 'PUT'), the URL and the JSON body (or $null),
    and returns @{ StatusCode; Content }. New-AstroRunbookStage uses it to
    start and read Automation jobs. Leave it out in Azure Automation, where
    the managed identity is used. Tests pass a stand-in.
    #>
    [CmdletBinding(DefaultParameterSetName = 'Azure')]
    param(
        [Parameter(ParameterSetName = 'Azure', Mandatory)][string]$StorageAccount,
        [Parameter(ParameterSetName = 'Azure')][string]$ClientId,
        [Parameter(ParameterSetName = 'Azurite', Mandatory)][switch]$UseDevelopmentStorage,
        [Parameter(ParameterSetName = 'ConnectionString', Mandatory)][string]$ConnectionString,
        [Parameter(ParameterSetName = 'Memory', Mandatory)][switch]$InMemory,
        [string]$StateTable = 'astromech',
        [string]$ApprovalsTable = 'astromechapprovals',
        [ValidateSet('Blob', 'Table')][string]$AuditStore = 'Blob',
        [string]$AuditContainer = 'astromech-audit',
        [string]$AuditTable = 'astromechaudit',
        [switch]$AllowMutableAudit,
        [string]$WorkloadIdentity,
        [ValidateRange(1, 600)][int]$PollSeconds = 30,
        [scriptblock]$OperationReader,
        [scriptblock]$ArmClient
    )
    # State, approvals and audit each need a table of their own, because each
    # gets its own access grant.
    $names = @($StateTable.ToLowerInvariant(), $ApprovalsTable.ToLowerInvariant())
    if ($AuditStore -eq 'Table') { $names += $AuditTable.ToLowerInvariant() }
    if (@($names | Select-Object -Unique).Count -ne $names.Count) {
        throw 'state, approvals and audit each need a table of their own: -StateTable, -ApprovalsTable and -AuditTable must all differ'
    }

    $context = @{
        Kind              = 'Rest'
        Auth              = 'ManagedIdentity'
        StateTable        = $StateTable
        ApprovalsTable    = $ApprovalsTable
        AuditStore        = $AuditStore
        AuditContainer    = $AuditContainer
        AuditTable        = $AuditTable
        AllowMutableAudit = [bool]$AllowMutableAudit
        AuditChecked      = $false
        AuditHeads        = @{}          # per-run cache of the end of the audit trail
        Token             = @{ Value = $null; Expires = [datetime]::MinValue }
        WorkloadIdentity  = $WorkloadIdentity
        # $true where runner and approver cannot be kept apart (the in-memory
        # store, an emulator's one account key), so Invoke-AstroRunbook does
        # not check that this identity cannot write approvals.
        SingleIdentity    = $true
        FakeClock         = $null
        PollSeconds       = $PollSeconds          # between looks at a slow Azure change
        OperationReader   = $OperationReader      # how to ask about a saved operation URL ($null: managed identity)
        ArmClient         = $ArmClient            # how to send a Resource Manager request ($null: managed identity)
    }

    switch ($PSCmdlet.ParameterSetName) {
        'Azure' {
            if ($StorageAccount -notmatch '^[a-z0-9]{3,24}$') { throw "not a storage account name: $StorageAccount" }
            $context.TableEndpoint = "https://$StorageAccount.table.core.windows.net"
            $context.BlobEndpoint = "https://$StorageAccount.blob.core.windows.net"
            $context.ClientId = $ClientId
            $context.SingleIdentity = $false
            if (-not $WorkloadIdentity) { $context.WorkloadIdentity = 'automation-managed-identity' }
        }
        'Memory' {
            $context.Kind = 'Memory'
            $context.Memory = [hashtable]::Synchronized(@{ Tables = @{}; Blobs = @{}; ETag = 0; Immutable = $false; FailAudit = $false; ReadOnlyTables = @() })
            $context.FakeClock = [hashtable]::Synchronized(@{ Utc = [datetime]::new(2026, 1, 1, 0, 0, 0, [System.DateTimeKind]::Utc) })
            if (-not $WorkloadIdentity) { $context.WorkloadIdentity = 'in-memory' }
        }
        default {
            if ($UseDevelopmentStorage) {
                # Azurite's well-known development account. Not a secret: it is
                # the same on every machine and only works against the emulator.
                $ConnectionString = 'AccountName=devstoreaccount1;' +
                    'AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;' +
                    'BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;'
            }
            $parts = @{}
            foreach ($pair in $ConnectionString.Split(';', [System.StringSplitOptions]::RemoveEmptyEntries)) {
                $name, $value = $pair.Split('=', 2)
                $parts[$name.Trim()] = $value
            }
            foreach ($need in 'AccountName', 'AccountKey', 'TableEndpoint', 'BlobEndpoint') {
                if (-not $parts[$need]) { throw "the connection string needs $need" }
            }
            # Safety: a connection string (an account key) is for an emulator
            # only. Refuse anything that is not this machine.
            foreach ($endpoint in $parts.TableEndpoint, $parts.BlobEndpoint) {
                if (([uri]$endpoint).Host -notin '127.0.0.1', 'localhost', '::1', '[::1]') {
                    throw "a connection string is for a local emulator only; $endpoint is not on this machine. In Azure use -StorageAccount (managed identity)"
                }
            }
            $context.Auth = 'SharedKey'
            $context.AccountName = $parts.AccountName
            $context.AccountKey = $parts.AccountKey
            $context.TableEndpoint = $parts.TableEndpoint
            $context.BlobEndpoint = $parts.BlobEndpoint
            if (-not $WorkloadIdentity) { $context.WorkloadIdentity = 'emulator' }
        }
    }
    return $context
}

function Initialize-AstroStorage {
    <#
    .SYNOPSIS
    Create the tables and the audit container if they are missing.

    .DESCRIPTION
    Run once when setting up (or freely against an emulator). In Azure this
    needs rights to create tables and containers, which the runbook's own
    identity should not need day to day.

    It does NOT set the audit container's immutability policy. That is a
    one-time setting a person makes in Azure, and it is what makes the audit
    write-once.

    .PARAMETER ApprovalsOnly
    Create only the approvals table (for the approver's identity, which has
    no rights on the state table).
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)]$Context, [switch]$ApprovalsOnly)
    New-AstroTable $Context $Context.ApprovalsTable
    if ($ApprovalsOnly) { return }
    New-AstroTable $Context $Context.StateTable
    if ($Context.AuditStore -eq 'Table') { New-AstroTable $Context $Context.AuditTable } else { New-AstroContainer $Context }
}
