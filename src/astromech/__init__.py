"""Astromech: a general-purpose runbook-executor harness.

Runbooks declare their own stages and the handler behind each one;
`astromech.runner.Runner` supplies everything around them: the fenced lease and
its heartbeat, the idempotent operation ledger, the run record, gates and audit.
"""

__version__ = "0.0.1"
