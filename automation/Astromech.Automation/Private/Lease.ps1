# Lease.ps1 - "only one job at a time on this resource".
#
# Azure Automation has no such lock, so two jobs could act on the same
# resource at once. The lease is one row per resource in the state table:
#
#   PartitionKey = 'lock'   RowKey = <encoded resource id>
#   token        = a number that only ever goes up (the "fencing token")
#   expires_at   = when the lease runs out if nobody renews it
#
# The fencing token is what makes a lease safe and not just polite. A job that
# stalls, loses its lease and wakes up later still *thinks* it holds it. But a
# newer job now holds a higher token, and the ledger refuses writes from a
# lower one. So the stale job cannot do damage.
#
# Every change is a compare-and-swap on the exact row we read (token AND
# expiry), so two jobs can never both win.

$script:AstroLockPartition = 'lock'

function Read-AstroLock {
    # The stored lease for a resource: @{ Token; ExpiresAt; ETag }, or $null.
    param($Context, [string]$Key)
    $row = Get-AstroEntity $Context $Context.StateTable $script:AstroLockPartition (ConvertTo-AstroKeySegment $Key)
    if ($null -eq $row) { return $null }
    return @{ Token = [int]$row.Entity.token; ExpiresAt = [datetime]$row.Entity.expires_at; ETag = $row.ETag }
}

function Set-AstroLock {
    # Replace the lease row, only if it still holds the snapshot we expect.
    # Returns $false on any change by someone else.
    param($Context, [string]$Key, [int]$Token, [datetime]$ExpiresAt, [int]$ExpectedToken, [datetime]$ExpectedExpiresAt)
    $current = Read-AstroLock $Context $Key
    if ($null -eq $current) { return $false }
    if ($current.Token -ne $ExpectedToken -or $current.ExpiresAt.Ticks -ne $ExpectedExpiresAt.Ticks) { return $false }
    $entity = @{
        PartitionKey = $script:AstroLockPartition
        RowKey       = ConvertTo-AstroKeySegment $Key
        token        = $Token
        expires_at   = $ExpiresAt
    }
    return Set-AstroEntity $Context $Context.StateTable $entity $current.ETag
}

function Lock-AstroResource {
    # Take the lease for a resource. Throws a 'LockConflict' error if another
    # job holds a live lease.
    param($Context, [string]$Key, [timespan]$Ttl)
    $now = Get-AstroNow $Context
    $expires = $now + $Ttl
    # 1. Nobody has ever locked this resource: the first insert wins token 1.
    $entity = @{
        PartitionKey = $script:AstroLockPartition
        RowKey       = ConvertTo-AstroKeySegment $Key
        token        = 1
        expires_at   = $expires
    }
    if (Add-AstroEntity $Context $Context.StateTable $entity) {
        return @{ Key = $Key; Token = 1; ExpiresAt = $expires }
    }
    # 2. A row exists. Take over only if its lease has run out.
    $current = Read-AstroLock $Context $Key
    if ($null -eq $current) { throw (New-AstroException 'LockConflict' "lock '$Key' contended") }
    if ($current.ExpiresAt -gt $now) {
        throw (New-AstroException 'LockConflict' "another job holds the lease on '$Key' until $(Format-AstroIsoTime $current.ExpiresAt)")
    }
    # 3. Expired: raise the token, guarded on the exact row we just read, so a
    #    second taker (or a late renewal) cannot also succeed.
    if (Set-AstroLock $Context $Key ($current.Token + 1) $expires $current.Token $current.ExpiresAt) {
        return @{ Key = $Key; Token = $current.Token + 1; ExpiresAt = $expires }
    }
    throw (New-AstroException 'LockConflict' "lock '$Key' was taken over by another job")
}

function Test-AstroLockHeld {
    # True only if the store still shows this exact lease, and it is in date.
    param($Context, $Lease)
    $current = Read-AstroLock $Context $Lease.Key
    if ($null -eq $current) { return $false }
    if ($current.Token -ne $Lease.Token -or $current.ExpiresAt.Ticks -ne $Lease.ExpiresAt.Ticks) { return $false }
    return $Lease.ExpiresAt -gt (Get-AstroNow $Context)
}

# --------------------------------------------------------------------------- #
# The keeper: holds one lease for the life of a job
# --------------------------------------------------------------------------- #

function New-AstroKeeper {
    # Wrap a lease in a shared, thread-safe object. The background heartbeat
    # and the main job both read and write it.
    param($Lease, [timespan]$Ttl)
    return [hashtable]::Synchronized(@{ Lease = $Lease; Ttl = $Ttl; Lost = $null; Stop = $false; Heartbeat = $null })
}

function Invoke-AstroBeat {
    # Renew the lease once. Returns $false if the lease is lost.
    # $true does not mean it was renewed: a failed write is tolerated. A caller
    # that needs a certain expiry asks Test-AstroLeaseCovers afterwards.
    # -MinimumTtl stretches the lease to cover a long stage. A beat never
    # shortens the lease: it only ever moves the expiry later.
    param($Context, $Keeper, [timespan]$MinimumTtl = [timespan]::Zero)
    [System.Threading.Monitor]::Enter($Keeper.SyncRoot)
    try {
        if ($Keeper.Lost) { return $false }
        $lease = $Keeper.Lease
        $ttl = if ($MinimumTtl -gt $Keeper.Ttl) { $MinimumTtl } else { $Keeper.Ttl }
        $expires = (Get-AstroNow $Context) + $ttl
        if ($expires -le $lease.ExpiresAt) { return $true }   # already covered
        try {
            $ok = Set-AstroLock $Context $lease.Key $lease.Token $expires $lease.Token $lease.ExpiresAt
        } catch {
            # A network blip: tolerate it. If renewals keep failing, the lease
            # simply runs out and Assert-AstroLease starts refusing.
            Write-Warning "lease renewal failed (will retry): $(Get-AstroErrorText $_)"
            return $true
        }
        if (-not $ok) {
            # Refused: someone else changed the row. The lease is gone for good.
            $Keeper.Lost = 'lease renewal refused: another job took over'
            return $false
        }
        $Keeper.Lease = @{ Key = $lease.Key; Token = $lease.Token; ExpiresAt = $expires }
        return $true
    } finally { [System.Threading.Monitor]::Exit($Keeper.SyncRoot) }
}

function Test-AstroLeaseCovers {
    # True if the lease runs for at least this much longer.
    param($Context, $Keeper, [timespan]$Time)
    [System.Threading.Monitor]::Enter($Keeper.SyncRoot)
    try { return $Keeper.Lease.ExpiresAt -ge (Get-AstroNow $Context) + $Time }
    finally { [System.Threading.Monitor]::Exit($Keeper.SyncRoot) }
}

function Assert-AstroLease {
    # The "is it still mine?" check, made right before every side effect.
    # Throws a 'LeaseLost' error if the lease has gone, or a 'LeaseCheck' error
    # if the store could not be asked. Neither is a reason to act.
    param($Context, $Keeper)
    [System.Threading.Monitor]::Enter($Keeper.SyncRoot)
    try {
        if (-not $Keeper.Lost) {
            if ($Keeper.Lease.ExpiresAt -le (Get-AstroNow $Context)) {
                $Keeper.Lost = 'lease expired before it could be renewed'
            } else {
                try { $held = Test-AstroLockHeld $Context $Keeper.Lease }
                catch {
                    # The read may have taken a while to fail: look at the clock
                    # again before calling the lease merely unchecked.
                    if ($Keeper.Lease.ExpiresAt -gt (Get-AstroNow $Context)) {
                        throw (New-AstroException 'LeaseCheck' "lease '$($Keeper.Lease.Key)': could not check it is still held: $(Get-AstroErrorText $_)")
                    }
                    $held = $true   # the clock has already decided
                    $Keeper.Lost = 'lease expired before it could be renewed'
                }
                if (-not $held) { $Keeper.Lost = 'the store no longer shows this lease as the holder' }
            }
        }
        if ($Keeper.Lost) { throw (New-AstroException 'LeaseLost' "lease '$($Keeper.Lease.Key)': $($Keeper.Lost)") }
    } finally { [System.Threading.Monitor]::Exit($Keeper.SyncRoot) }
}

function Assert-AstroLeaseNotLost {
    # Assert-AstroLease, but a store that cannot be read is only a warning. For
    # looking, and for work that is already under way, where stopping because of
    # one failed read would do harm. If reads and renewals keep failing, the
    # lease runs out and this throws.
    param($Context, $Keeper)
    try { Assert-AstroLease $Context $Keeper }
    catch {
        if ((Get-AstroErrorKind $_) -ne 'LeaseCheck') { throw }
        Write-Warning $_.Exception.Message
    }
}

# The longest one look at the lease may hold up a running script.
$script:AstroWatchSeconds = 5

function Watch-AstroLease {
    # Assert-AstroLeaseNotLost for a loop that must not be held up: it also keeps
    # a script's time limit and shows its output. A slow store counts as one that
    # cannot be read. While the heartbeat is renewing the lease, only the clock is
    # looked at.
    param($Context, $Keeper)
    if (-not [System.Threading.Monitor]::TryEnter($Keeper.SyncRoot)) {
        if ($Keeper.Lease.ExpiresAt -gt (Get-AstroNow $Context)) { return }
        throw (New-AstroException 'LeaseLost' "lease '$($Keeper.Lease.Key)': lease expired before it could be renewed")
    }
    try {
        $hurried = $Context.Clone()
        $hurried.RequestDeadline = [datetime]::UtcNow.AddSeconds($script:AstroWatchSeconds)
        Assert-AstroLeaseNotLost $hurried $Keeper
    } finally { [System.Threading.Monitor]::Exit($Keeper.SyncRoot) }
}

function Start-AstroHeartbeat {
    # Renew the lease in the background while a stage runs.
    #
    # This is one of the open spike questions: nobody has yet proved that a
    # background thread keeps running inside the Automation sandbox. So the
    # heartbeat is a bonus, never the only protection. The runner also
    # stretches the lease to cover each stage's declared time before the stage
    # starts. If the heartbeat cannot start, we warn and carry on.
    param($Context, $Keeper, [double]$EverySeconds)
    try {
        $manifest = Join-Path (Split-Path $PSScriptRoot -Parent) 'Astromech.Automation.psd1'
        $ps = [powershell]::Create()
        [void]$ps.AddScript({
            param($manifest, $context, $keeper, $seconds)
            # A new runspace starts empty: load the module, then borrow its
            # private renew function.
            $module = Import-Module $manifest -PassThru
            while (-not $keeper.Stop) {
                $waited = 0.0
                while (-not $keeper.Stop -and $waited -lt $seconds) { Start-Sleep -Milliseconds 100; $waited += 0.1 }
                if ($keeper.Stop) { return }
                $alive = & $module { param($c, $k) Invoke-AstroBeat $c $k } $context $keeper
                if (-not $alive) { return }
            }
        }).AddArgument($manifest).AddArgument($Context).AddArgument($Keeper).AddArgument($EverySeconds)
        $Keeper.Heartbeat = @{ PowerShell = $ps; Handle = $ps.BeginInvoke() }
    } catch {
        Write-Warning "could not start the lease heartbeat; the lease is stretched per stage instead: $(Get-AstroErrorText $_)"
    }
}

function Stop-AstroKeeper {
    # Stop the heartbeat, then release the lease if it is still ours.
    # Releasing sets the expiry to "now" and keeps the token, so the next
    # holder still gets a higher token.
    param($Context, $Keeper)
    $Keeper.Stop = $true
    if ($Keeper.Heartbeat) {
        try {
            [void]$Keeper.Heartbeat.Handle.AsyncWaitHandle.WaitOne(5000)
            $Keeper.Heartbeat.PowerShell.Dispose()
        } catch { Write-Warning "lease heartbeat did not stop cleanly: $(Get-AstroErrorText $_)" }
        $Keeper.Heartbeat = $null
    }
    [System.Threading.Monitor]::Enter($Keeper.SyncRoot)
    try {
        if ($Keeper.Lost) { return }
        $lease = $Keeper.Lease
        try {
            [void](Set-AstroLock $Context $lease.Key $lease.Token (Get-AstroNow $Context) $lease.Token $lease.ExpiresAt)
        } catch {
            # Never hide the run's own outcome behind a failed release.
            Write-Warning "lease release failed (it will expire by itself): $(Get-AstroErrorText $_)"
        }
        $Keeper.Lost = 'released'
    } finally { [System.Threading.Monitor]::Exit($Keeper.SyncRoot) }
}
