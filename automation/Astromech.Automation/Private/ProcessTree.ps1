# ProcessTree.ps1 - stop a script together with everything it started.
#
# A script is rarely one process: Bash runs az, "dotnet run" builds and then
# runs a program. A script that Astromech says it has stopped must really have
# stopped, because the lease is released next and another job may start.
#
# Process.Kill($true) is not enough. It follows the links from parent to child,
# so it misses a program whose own parent has already ended. So:
#
#   * On Windows the script is put in a job object, which every process it
#     starts joins by itself, and the whole job is ended.
#   * On Linux the script gets an environment variable with a name of its own.
#     Every process it starts inherits it, and is found by it in /proc.
#   * Elsewhere there is only Process.Kill($true).
#
# Out of reach: a program that runs as another user (sudo), or, on Linux, one
# that was started with an emptied environment (env -i) or that writes over its
# own. On Windows there is also an instant between starting the script and
# putting it in the job (see Start below), in which a program could get away.
#
# When the script ends by itself, whatever it left running (a build server, say)
# is left alone.
#
# The Python CLI's processtree.py is the twin.

# How long to wait for the processes to be gone once they are killed.
$script:AstroKillSeconds = 10

$script:AstroJobSource = @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading;

namespace Astromech
{
    // A Windows job object. Closing it leaves its processes running.
    public sealed class ProcessJob : IDisposable
    {
        [StructLayout(LayoutKind.Sequential)]
        private struct Accounting
        {
            public long TotalUserTime, TotalKernelTime, ThisPeriodTotalUserTime, ThisPeriodTotalKernelTime;
            public uint TotalPageFaultCount, TotalProcesses, ActiveProcesses, TotalTerminatedProcesses;
        }

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern IntPtr CreateJobObjectW(IntPtr attributes, string name);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool TerminateJobObject(IntPtr job, uint exitCode);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool QueryInformationJobObject(IntPtr job, int kind, out Accounting told, int size, IntPtr used);
        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);

        private IntPtr job;

        public ProcessJob()
        {
            job = CreateJobObjectW(IntPtr.Zero, null);
            Check(job != IntPtr.Zero);
            // The first call of a function takes milliseconds to look it up. Get
            // that over with (nothing to add, so it fails): Start is in a hurry.
            AssignProcessToJobObject(job, IntPtr.Zero);
        }

        // Start a process and put it in the job at once. What it starts before it
        // is in the job stays outside, and a launcher (the python.exe of a virtual
        // environment) starts the real program straight away. .NET cannot start a
        // process asleep, so do it here, with nothing in between, and not from
        // PowerShell, which takes milliseconds. "joined" is false if it could not
        // be put in the job.
        public Process Start(ProcessStartInfo info, out bool joined)
        {
            Thread self = Thread.CurrentThread;
            ThreadPriority usual = self.Priority;
            self.Priority = ThreadPriority.Highest;   // do not be put aside half way
            try
            {
                Process process = Process.Start(info);
                joined = AssignProcessToJobObject(job, process.Handle) || process.HasExited;
                return process;
            }
            finally { self.Priority = usual; }
        }

        public void Kill() { Check(TerminateJobObject(job, 1)); }

        public int Count()
        {
            Accounting told;
            Check(QueryInformationJobObject(job, 1, out told, Marshal.SizeOf<Accounting>(), IntPtr.Zero));
            return (int)told.ActiveProcesses;
        }

        public void Dispose() { if (job != IntPtr.Zero) { CloseHandle(job); job = IntPtr.Zero; } }

        private static void Check(bool worked) { if (!worked) throw new Win32Exception(Marshal.GetLastWin32Error()); }
    }
}
'@

function New-AstroProcessTree {
    # Get ready to follow the process that $Info describes. Start it with
    # Start-AstroProcessTree, and call Close-AstroProcessTree in the end.
    param([System.Diagnostics.ProcessStartInfo]$Info)
    $tree = @{ Job = $null; Mark = $null }
    if ($IsWindows) {
        try {
            if (-not ('Astromech.ProcessJob' -as [type])) { Add-Type -TypeDefinition $script:AstroJobSource }
            $tree.Job = [Astromech.ProcessJob]::new()
        } catch { Write-Warning "programs the script starts may outlive it: $(Get-AstroErrorText $_)" -WarningAction Continue }
    } elseif ($IsLinux) {
        # A name of its own, not a value: a script may run a job that does the same.
        $tree.Mark = "ASTROMECH_TREE_$([guid]::NewGuid().ToString('N'))"
        $Info.Environment[$tree.Mark] = '1'
    }
    return $tree
}

function Start-AstroProcessTree {
    # Start the process and begin to follow it. Throws if it cannot be started.
    param([hashtable]$Tree, [System.Diagnostics.ProcessStartInfo]$Info)
    if (-not $Tree.Job) { return [System.Diagnostics.Process]::Start($Info) }
    $joined = $false
    $process = $Tree.Job.Start($Info, [ref]$joined)
    if (-not $joined) { Write-Warning 'programs the script starts may outlive it: it could not be put in a job object' -WarningAction Continue }
    return $process
}

function Get-AstroMarkedProcess {
    # The ids of the running processes that carry a mark (Linux). One that has
    # ended has no environment, so it is not among them.
    param([string]$Mark)
    foreach ($folder in [System.IO.Directory]::EnumerateDirectories('/proc')) {
        $id = [System.IO.Path]::GetFileName($folder)
        if ($id -notmatch '^\d+$') { continue }
        try { $variables = [System.IO.File]::ReadAllText("$folder/environ") } catch { continue }   # gone, or not ours
        if ($variables.Contains("$Mark=")) { [int]$id }
    }
}

function Stop-AstroProcessTree {
    # End the script and everything it started, and wait for them to be gone.
    param([hashtable]$Tree, [System.Diagnostics.Process]$Process)
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    try { $Process.Kill($true) } catch { Write-Verbose "killing the script: $(Get-AstroErrorText $_)" }   # it has ended, or see below
    try {
        if ($Tree.Job) { $Tree.Job.Kill() }
        $emptyLooks = 0
        while ($true) {
            $left = @(if ($Tree.Job) { @('') * $Tree.Job.Count() } elseif ($Tree.Mark) { Get-AstroMarkedProcess $Tree.Mark } elseif (-not $Process.HasExited) { $Process.Id })
            if ($left.Count -eq 0) {
                # On Linux a process that is just turning into another program
                # (exec) shows no environment for a moment. Look a few times.
                $emptyLooks++
                if (-not $Tree.Mark -or $emptyLooks -ge 5) { return }
                Start-Sleep -Milliseconds 20
                continue
            }
            $emptyLooks = 0
            if ($clock.Elapsed.TotalSeconds -gt $script:AstroKillSeconds) { throw "$($left.Count) still running" }
            # One may have started another in between, so kill whatever is there now.
            if ($Tree.Mark) { foreach ($id in $left) { try { [System.Diagnostics.Process]::GetProcessById($id).Kill() } catch { continue } } }
            Start-Sleep -Milliseconds 20
        }
    } catch {
        Write-Warning "could not end everything the script started: $(Get-AstroErrorText $_)" -WarningAction Continue
    }
}

function Close-AstroProcessTree {
    param([hashtable]$Tree)
    if ($Tree.Job) { $Tree.Job.Dispose() }
}
