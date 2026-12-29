"""The region failover sample. The runbook itself is in runbook.py, next to this file."""

# Re-exported so the command line can name it `samples.cli.region_failover:runbook`.
from .runbook import runbook

__all__ = ["runbook"]
