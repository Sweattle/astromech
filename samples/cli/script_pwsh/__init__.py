"""The script_pwsh sample. The runbook itself is in runbook.py, next to this file."""

# Re-exported so the command line can name it `examples.cli.script_pwsh:runbook`.
from .runbook import runbook

__all__ = ["runbook"]
