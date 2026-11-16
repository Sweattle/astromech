@{
    # Module manifest for Astromech.Automation.
    # Zip this folder and upload it to an Azure Automation Runtime Environment
    # (PowerShell 7.4 or later). It needs no other module: storage is reached
    # over REST, and sign-in uses the Automation managed identity endpoint.
    RootModule           = 'Astromech.Automation.psm1'
    ModuleVersion        = '0.1.0'
    GUID                 = '6f3f2a6e-6b0b-4a55-9a43-1d1c0a7b5e21'
    Author               = 'Travis Sweat'
    Description          = 'Safety layer for Azure Automation runbooks: approval gates, a resume ledger, a resource lease, runbook version pinning and a hash-chained, write-once audit.'
    PowerShellVersion    = '7.4'
    CompatiblePSEditions = @('Core')
    FunctionsToExport    = @(
        'New-AstroContext'
        'Initialize-AstroStorage'
        'New-AstroStage'
        'New-AstroRunbookStage'
        'New-AstroScriptStage'
        'New-AstroRunbook'
        'Invoke-AstroRunbook'
        'Stop-AstroStage'
        'Save-AstroOperation'
        'Approve-AstroStage'
        'Approve-AstroRepin'
        'Reset-AstroStage'
        'Get-AstroRunStatus'
        'Get-AstroAudit'
        'Test-AstroAudit'
    )
    CmdletsToExport      = @()
    VariablesToExport    = @()
    AliasesToExport      = @()
}
