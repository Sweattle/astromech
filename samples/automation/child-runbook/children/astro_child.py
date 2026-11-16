"""Astro-Child-Py: the Python 3.10 child runbook of the child-runbook samples.

Publish it in your Automation account as a Python 3.10 runbook named
Astro-Child-Py. The parent (samples/automation/child-runbook/Child-Runbook.ps1,
or the CLI's samples/cli/child_runbook) starts it as its own job and waits
for it to end.

It only prints, so it is safe to run as often as you like. A real child
would make its change here. Exiting with an error (raising, or
sys.exit(1)) ends the job Failed, and the parent's stage fails with it.

Python runbooks get their arguments in sys.argv, not by name. This one
takes none.
"""

import platform
import sys

# Each line goes to the job's output, which you can read in the Automation
# account (Jobs, then this job, then Output).
print(f"Astro-Child-Py running on Python {platform.python_version()}")
print(f"arguments: {sys.argv[1:]}")
print("done")
