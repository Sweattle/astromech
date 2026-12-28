"""Core vocabulary for Astromech: stages, reversibility, operation states, and
the frozen view of a runbook's stages.

Astromech has no built-in list of steps. Each runbook declares its own ordered
`Stage`s, and every stage carries its own gate policy (`gated`) and its own
`Reversibility` class. The harness enforces the policy a stage declares; it never
needs to know what a stage actually does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum, unique
from types import MappingProxyType
from typing import Callable, Iterator, Literal, Mapping, Protocol, Sequence

_STAGE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


@unique
class Reversibility(Enum):
    """How undoable a stage is, from fully reversible to a point of no return."""

    REVERSIBLE = "reversible"
    READ_ONLY = "read-only"
    SOFT_GATE = "soft-gate"
    IRREVERSIBLE = "irreversible"
    POINT_OF_NO_RETURN = "point-of-no-return"


@unique
class OperationState(Enum):
    """Lifecycle of a single operation in the ledger.

    `INTENDED → IN_PROGRESS → COMPLETED | FAILED`. `COMPENSATED` is reserved for a
    future compensation flow and is not produced by the current ledger.
    """

    INTENDED = "intended"
    IN_PROGRESS = "in-progress"
    COMPLETED = "completed"
    FAILED = "failed"
    COMPENSATED = "compensated"


class UnknownStageError(Exception):
    """Raised when caller input does not name a stage the runbook declares."""


@dataclass(frozen=True)
class Stage:
    """One step a runbook declares.

    `value` is the stage id: lowercase letters, digits and `-`, so it is safe to
    embed in ledger keys (the `|` separator can never appear). `gated` means the
    stage needs upstream approval before it may run. `reversibility` decides whether
    an issued operation may ever be re-issued.

    `light` is for a stage that may be done again, such as a second try: in the panel,
    stages with the same `light` share one, and `light_says` is a few words on it,
    such as "Round 2". Neither changes how the stage runs.
    """

    value: str
    reversibility: Reversibility = Reversibility.REVERSIBLE
    gated: bool = False
    # Only for show, so a stage read back from storage is still the same stage.
    light: str = field(default="", compare=False)
    light_says: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if not _STAGE_ID.match(self.value):
            raise ValueError(
                f"stage id must match {_STAGE_ID.pattern}: {self.value!r}"
            )

    @property
    def irreversible(self) -> bool:
        """True if an issued operation for this stage must NEVER be re-issued."""
        return self.reversibility in (
            Reversibility.IRREVERSIBLE,
            Reversibility.POINT_OF_NO_RETURN,
        )


def reversibility_of(stage: Stage) -> Reversibility:
    """The reversibility class `stage` declares."""
    return stage.reversibility


@dataclass(frozen=True)
class Details:
    """More about a choice, for the panel to show when it is pointed at. Each row is
    one line, with up to three columns."""

    title: str = ""
    maker: str = ""
    rows: tuple[tuple[str, ...], ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Model:
    """A model that an AI has. `newer` is the newest version of it, if this isn't that one."""

    value: str
    name: str
    description: str = ""
    efforts: tuple[str, ...] = ()
    newer: str = ""


@dataclass(frozen=True)
class Box:
    """Something to type about where an AI is reached. What is in a `secret` one is never
    shown: `kept` says that there is something. Left empty, it stays as it was."""

    name: str
    label: str
    value: str = ""
    secret: bool = False
    kept: bool = False
    hint: str = ""


# How unsafe a connection is to use as it is: not at all, somewhat, or very.
Risk = Literal["", "some", "high"]


@dataclass(frozen=True)
class Link:
    """Where an AI's connection has got to, for the panel to draw. It is `on` when the AI can
    be used. `brief` is that in a word or two, and `says` is what to know or do next. Its
    lamp shows the `risk`. `note` is what else is worth knowing, under that.

    `boxes` are what to type about where it is. `models` are those it has there, and `model`
    the one that does the work unless a role is given another."""

    on: bool
    brief: str
    says: str
    boxes: tuple[Box, ...] = ()
    models: tuple[Model, ...] = ()
    model: str = ""
    risk: Risk = ""
    note: str = ""


class Connection(Protocol):
    """How an AI that has to be told where it is reached is connected. The panel knows only
    this much of it. `usual` must be quick. The others can take seconds, and say what went
    wrong in the `Link` they give."""

    def usual(self) -> str:
        """The model that was chosen, or "" if none has been."""
        ...

    def show(self) -> Link: ...

    def connect(self, given: Mapping[str, str]) -> Link:
        """Use what was typed: each box's name and text."""
        ...

    def choose(self, model: str) -> Link:
        """Have this model do the work."""
        ...


@dataclass(frozen=True)
class CrewRole:
    """One role in an AI's team, with the model and effort it usually has. `value` is what
    the parameter called crew calls it, and `reviews` is the role whose work it judges.
    `ai` is the choice whose model it is, in a team that can have more than one AI."""

    value: str
    name: str
    description: str
    model: str
    effort: str
    reviews: str = ""
    ai: str = ""


@dataclass(frozen=True)
class Choice:
    """One of the values a parameter can have. `value` is what a run gets and what is
    typed on the command line. The panel shows `name` and `description` instead, and
    the Droid hold shows `details` too.

    `check` says what stops this choice from being used on this computer and what to do
    about it, or "" if nothing does. The panel calls it now and then, on a thread, and
    holds Run while there is something. If it can't tell it should raise, which holds
    nothing. It should be quick and free.

    `crew` is the team this AI has, and `models` finds out which models it could have. The
    panel then has a picker for them, which fills in a parameter called crew. If `models`
    can't tell it should raise, or give an empty list.

    `connection` is for an AI that has to be told where it is reached. The picker then has a
    place to connect it, and a role in `crew` with no model uses the one chosen there."""

    value: str
    name: str = ""
    description: str = ""
    details: Details = Details()
    # Only for the panel, so a choice with one is still the same choice. So is `models`.
    check: Callable[[], str] | None = field(default=None, compare=False, repr=False)
    crew: tuple[CrewRole, ...] = ()
    models: Callable[[], Sequence[Model]] | None = field(default=None, compare=False, repr=False)
    connection: Connection | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Parameter:
    """One parameter a runbook declares. Names, values and defaults are all text;
    a `default` of None means there is none (an empty string is a default).
    With `choices`, no other value is taken, and the panel has a button for each."""

    name: str
    description: str
    required: bool = False
    default: str | None = None
    choices: tuple[Choice, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError(f"a parameter needs a name, got {self.name!r}")
        if not isinstance(self.description, str):
            raise ValueError(f"parameter {self.name!r}: the description must be text")
        if self.default is not None and not isinstance(self.default, str):
            raise ValueError(f"parameter {self.name!r}: the default must be text")
        values = [choice.value for choice in self.choices]
        if len(set(values)) != len(values) or not all(values):
            raise ValueError(f"parameter {self.name!r}: each choice needs a value of its own")
        if values and self.default is not None and self.default not in values:
            raise ValueError(f"parameter {self.name!r}: the default must be one of its choices")


@dataclass(frozen=True)
class RunbookDefinition:
    """The frozen view of a runbook's declared stages: an id plus its ordered
    `Stage`s, without the handlers.

    Runbooks are declared one way: ``runner.Runbook(runbook_id, [(stage,
    handler), ...])``. `Runbook.definition` returns this view, which is what the
    ledger, approvals and CLI read. Stage ids must be unique within a runbook.
    The definition is immutable once built, so a typo can't add a stage at run
    time.
    """

    runbook_id: str
    stages: tuple[Stage, ...]
    _by_id: Mapping[str, Stage] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _STAGE_ID.match(self.runbook_id):
            raise ValueError(
                f"runbook id must match {_STAGE_ID.pattern}: {self.runbook_id!r}"
            )
        if not self.stages:
            raise ValueError(f"runbook {self.runbook_id!r} declares no stages")
        by_id: dict[str, Stage] = {}
        for stage in self.stages:
            if stage.value in by_id:
                raise ValueError(
                    f"runbook {self.runbook_id!r} declares stage "
                    f"{stage.value!r} twice"
                )
            by_id[stage.value] = stage
        object.__setattr__(self, "stages", tuple(self.stages))
        object.__setattr__(self, "_by_id", MappingProxyType(by_id))

    def __iter__(self) -> Iterator[Stage]:
        return iter(self.stages)

    def stage(self, value: str) -> Stage:
        """Resolve a stage id declared by this runbook.

        Raises:
            UnknownStageError: If this runbook declares no stage with that id.
        """
        try:
            return self._by_id[value]
        except KeyError as exc:
            raise UnknownStageError(
                f"runbook {self.runbook_id!r} has no stage {value!r}"
            ) from exc

    @property
    def gated_stages(self) -> frozenset[Stage]:
        """The stages that need upstream approval before they may run."""
        return frozenset(s for s in self.stages if s.gated)

    @property
    def irreversible_stages(self) -> frozenset[Stage]:
        """The stages whose issued operations must never be re-issued."""
        return frozenset(s for s in self.stages if s.irreversible)
