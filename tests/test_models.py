from __future__ import annotations

import pytest

from astromech.models import (
    Choice,
    OperationState,
    Parameter,
    Reversibility,
    RunbookDefinition,
    Stage,
    UnknownStageError,
    reversibility_of,
)
from tests.stages import APPLY, CHECK, CLEANUP, CUTOVER, PREP, SAMPLE_RUNBOOK


def test_stage_defaults_are_reversible_and_ungated() -> None:
    s = Stage("prep")
    assert s.reversibility is Reversibility.REVERSIBLE
    assert s.gated is False
    assert s.irreversible is False


@pytest.mark.parametrize("bad", ["", "Has-Caps", "a|b", "-lead", "a b", "x" * 64])
def test_stage_id_must_be_key_safe(bad: str) -> None:
    with pytest.raises(ValueError):
        Stage(bad)


def test_stage_is_immutable() -> None:
    with pytest.raises(AttributeError):
        PREP.gated = True  # type: ignore[misc]


def test_irreversible_covers_point_of_no_return() -> None:
    assert APPLY.irreversible
    assert CUTOVER.irreversible
    assert not CHECK.irreversible
    assert not PREP.irreversible


def test_reversibility_of_reads_the_declared_class() -> None:
    assert reversibility_of(CHECK) is Reversibility.READ_ONLY
    assert reversibility_of(CUTOVER) is Reversibility.POINT_OF_NO_RETURN


def test_states_and_reversibility_exist() -> None:
    assert OperationState.INTENDED.value == "intended"
    assert Reversibility.POINT_OF_NO_RETURN.value == "point-of-no-return"


def test_runbook_preserves_declared_order() -> None:
    assert list(SAMPLE_RUNBOOK)[0] is PREP
    assert list(SAMPLE_RUNBOOK)[-1] is CLEANUP


def test_runbook_resolves_stage_by_id() -> None:
    assert SAMPLE_RUNBOOK.stage("apply") is APPLY
    with pytest.raises(UnknownStageError):
        SAMPLE_RUNBOOK.stage("APPLY")  # ids are exact
    with pytest.raises(UnknownStageError):
        SAMPLE_RUNBOOK.stage("rm -rf /")


def test_runbook_derives_gated_and_irreversible_sets() -> None:
    assert APPLY in SAMPLE_RUNBOOK.gated_stages
    assert PREP not in SAMPLE_RUNBOOK.gated_stages
    assert CUTOVER in SAMPLE_RUNBOOK.irreversible_stages
    assert CHECK not in SAMPLE_RUNBOOK.irreversible_stages


def test_runbook_rejects_duplicate_stage_ids() -> None:
    with pytest.raises(ValueError):
        RunbookDefinition("dup", (Stage("a"), Stage("a", gated=True)))


def test_runbook_rejects_empty_and_bad_id() -> None:
    with pytest.raises(ValueError):
        RunbookDefinition("empty", ())
    with pytest.raises(ValueError):
        RunbookDefinition("Bad Id", (PREP,))


def test_a_parameter_with_choices_needs_them_to_make_sense() -> None:
    one, two = Choice("One"), Choice("Two")
    assert Parameter("size", "How big.", default="Two", choices=(one, two)).default == "Two"
    for wrong in ({"choices": (one, one)}, {"choices": (Choice(""),)}):
        with pytest.raises(ValueError, match="a value of its own"):
            Parameter("size", "How big.", **wrong)
    with pytest.raises(ValueError, match="one of its choices"):
        Parameter("size", "How big.", default="Three", choices=(one, two))
