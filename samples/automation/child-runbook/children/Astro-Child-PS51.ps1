# Astro-Child-PS51.ps1 - the PowerShell 5.1 child runbook of the
# child-runbook samples.
#
# Publish it in your Automation account as a PowerShell runbook with runtime
# version 5.1, named Astro-Child-PS51. The parent
# (samples/automation/child-runbook/Child-Runbook.ps1, or the CLI's
# samples/cli/child_runbook) starts it as its own job with a Message
# parameter and waits for it to end.
#
# It only writes output, so it is safe to run as often as you like. A real
# child would make its change here. A terminating error ends the job Failed,
# and the parent's stage fails with it.

param(
    # Sent by the parent, worked out from the run's "message" parameter.
    [Parameter(Mandatory = $true)][string]$Message
)

# Stop on the first error, so a failure ends the job Failed instead of
# carrying on and ending Completed.
$ErrorActionPreference = 'Stop'

Write-Output "Astro-Child-PS51 running on PowerShell $($PSVersionTable.PSVersion)"
Write-Output "message: $Message"
Write-Output 'done'
