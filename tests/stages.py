"""A sample runbook declared for the tests. Astromech has no built-in stages."""

from __future__ import annotations

from astromech.models import Reversibility, RunbookDefinition, Stage

PREP = Stage("prep")
CHECK = Stage("check", Reversibility.READ_ONLY)
APPLY = Stage("apply", Reversibility.IRREVERSIBLE, gated=True)
MIGRATE = Stage("migrate", Reversibility.IRREVERSIBLE, gated=True)
DRAIN = Stage("drain", Reversibility.IRREVERSIBLE, gated=True)
RESTORE = Stage("restore", Reversibility.IRREVERSIBLE, gated=True)
CUTOVER = Stage("cutover", Reversibility.POINT_OF_NO_RETURN, gated=True)
CLEANUP = Stage("cleanup")

SAMPLE_RUNBOOK = RunbookDefinition(
    "sample",
    (PREP, CHECK, APPLY, MIGRATE, DRAIN, RESTORE, CUTOVER, CLEANUP),
)
