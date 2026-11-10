"""The native-command black-box edge.

Turns a *closed-enum* command into a digest-verified, secret-safe,
exit-code-checked external process call. The external `.ps1`/exe tools are
invoked, never rewritten. No live pwsh/Azure here — the real adapter is proven
against a dummy executable; wire your own black boxes into the catalog.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import subprocess
from dataclasses import dataclass
from enum import Enum, unique
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence, runtime_checkable


class NativeEdgeError(Exception):
    """Base for every native-edge failure. All paths fail closed."""


class UnknownCommandError(NativeEdgeError):
    """Caller named a command that is not in the closed NativeCommand set."""


@unique
class NativeCommand(Enum):
    """The ONLY external black boxes these runbooks may invoke."""

    # Placeholders. Replace with the external tools your own runbooks invoke.
    SAMPLE_SCRIPT = "sample-script"
    SAMPLE_TOOL = "sample-tool"


_BY_VALUE = {c.value: c for c in NativeCommand}


def parse_command(value: str) -> NativeCommand:
    """Resolve a caller string to a NativeCommand, or raise before any lookup.

    Strict, closed-set membership only — no fuzzy match, no fallthrough. This is
    the closed-set gate: an unknown value can never reach the catalog or a path.
    """
    try:
        return _BY_VALUE[value]
    except KeyError:
        raise UnknownCommandError(f"unknown native command: {value!r}") from None


@dataclass(frozen=True)
class ScriptEntry:
    """A pinned, trusted external artifact. `sha256` is lowercase hex; the
    provenance of the pinned digest is runtime-deferred.
    `interpreter` is the host for a script (e.g. an absolute pwsh path); None for a
    standalone exe. Both paths MUST be absolute — a PATH-resolved interpreter is an
    injection vector (an attacker-planted `pwsh` earlier on PATH), so it is refused.
    """

    abs_path: str
    sha256: str
    interpreter: str | None

    def __post_init__(self) -> None:
        if not os.path.isabs(self.abs_path):
            raise ValueError(f"artifact path must be absolute: {self.abs_path!r}")
        if self.interpreter is not None and not os.path.isabs(self.interpreter):
            raise ValueError(
                "interpreter must be an absolute path, never PATH-resolved: "
                f"{self.interpreter!r}"
            )


# Pinned constants. Real digests/paths come from your own signed catalog;
# these placeholders are never executed (no black box is wired). The
# interpreter is an ABSOLUTE path (never bare 'pwsh') so it can't be PATH-hijacked.
SCRIPT_CATALOG: Mapping[NativeCommand, ScriptEntry] = MappingProxyType({
    NativeCommand.SAMPLE_SCRIPT: ScriptEntry(
        abs_path="/opt/astromech/artifacts/Sample-Script.ps1", sha256="0" * 64,
        interpreter="/usr/bin/pwsh",
    ),
    NativeCommand.SAMPLE_TOOL: ScriptEntry(
        abs_path="/opt/astromech/artifacts/sample-tool", sha256="0" * 64,
        interpreter=None,
    ),
})

# Not an `assert`: asserts are stripped under `python -O`, which would let a new
# NativeCommand load with no catalog entry — and therefore no pinned interpreter or
# digest — in an optimized runtime.
_missing = set(NativeCommand) - set(SCRIPT_CATALOG)
_extra = set(SCRIPT_CATALOG) - set(NativeCommand)
if _missing or _extra:
    raise RuntimeError(
        "SCRIPT_CATALOG must have an entry for every NativeCommand; "
        f"missing={sorted(c.name for c in _missing)}, "
        f"extra={sorted(c.name for c in _extra)}"
    )
del _missing, _extra


class ArtifactVerificationError(NativeEdgeError):
    """An artifact is missing, outside the trusted root, or digest-mismatched."""


@dataclass(frozen=True)
class VerifiedArtifact:
    """A capability proving one *specific resolved file* passed digest verification.
    It carries the exact `realpath` that was hashed, and is the ONLY accepted input
    to `build_argv` — you cannot compose an argv from an unverified path. Binding the
    resolved path here (rather than re-resolving `abs_path` at exec time) closes the
    verify-then-re-resolve race; the residual on-disk TOCTOU needs OS-level application control.
    """

    resolved_path: str
    interpreter: str | None


class ArtifactVerifier:
    """Confines an artifact to a read-only root and verifies its SHA-256 against
    the pinned catalog digest immediately before execution."""

    def __init__(self, artifact_root: str) -> None:
        self._root = os.path.realpath(artifact_root)

    def verify(self, entry: ScriptEntry) -> VerifiedArtifact:
        resolved = os.path.realpath(entry.abs_path)
        if resolved != self._root and not resolved.startswith(self._root + os.sep):
            raise ArtifactVerificationError(
                f"artifact {entry.abs_path!r} escapes root {self._root!r}"
            )
        if not os.path.isfile(resolved):
            raise ArtifactVerificationError(f"artifact not found: {entry.abs_path!r}")
        hasher = hashlib.sha256()
        with open(resolved, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        if not hmac.compare_digest(hasher.hexdigest(), entry.sha256):
            raise ArtifactVerificationError(f"digest mismatch for {entry.abs_path!r}")
        return VerifiedArtifact(resolved_path=resolved, interpreter=entry.interpreter)


# ---------------------------------------------------------------------------
# secret-safe argv + log redaction
# ---------------------------------------------------------------------------


class SecretOnArgvError(NativeEdgeError):
    """A secret value was about to be placed on a command line."""


class Secret:
    """A sensitive value that must never reach argv or a log. Secrets travel via
    managed identity / env, not a command line. Its repr never reveals the value.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:  # never leak
        return "Secret(***)"

    __str__ = __repr__


_SENSITIVE_PATTERNS = (
    re.compile(r"(?i)\bsig=[^&\s]+"),
    re.compile(r"(?i)\baccountkey=[^&\s;]+"),
    re.compile(r"(?i)\b(sas|token|password|pwd|secret)=[^&\s;]+"),
)
_REDACTED = "***REDACTED***"


def build_argv(verified: VerifiedArtifact, args: Sequence[object]) -> list[str]:
    """Compose the argv list from a *verified* artifact only. Every element is a
    literal string element (never re-parsed by a shell). A `Secret` (or non-str) on
    argv fails closed. Requiring a `VerifiedArtifact` — not a raw path — means an
    unverified file can never reach the process boundary through this function."""
    out: list[str] = []
    if verified.interpreter is not None:
        out.append(verified.interpreter)
    out.append(verified.resolved_path)
    for a in args:
        if isinstance(a, Secret):
            raise SecretOnArgvError("secret value may not be passed on argv")
        if not isinstance(a, str):
            raise SecretOnArgvError(
                f"argv elements must be plain str, got {type(a).__name__}"
            )
        out.append(a)
    return out


def redact_for_log(argv: list[str]) -> list[str]:
    """Mask sensitive substrings at log-creation time. This is the redaction
    primitive for a *log sink* that records a full argv; it is defense-in-depth, not
    the secrecy guarantee for exceptions (those carry only allowlisted safe fields).
    Best-effort by construction — the primary control is keeping secrets off argv
    entirely via `build_argv`/`Secret`."""
    redacted: list[str] = []
    for a in argv:
        masked = a
        for pat in _SENSITIVE_PATTERNS:
            masked = pat.sub(_REDACTED, masked)
        redacted.append(masked)
    return redacted


# ---------------------------------------------------------------------------
# the orchestrator: verified dispatch + exit-code enforcement
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandResult:
    """The captured outcome of one native call."""

    exit_code: int
    stdout: str
    stderr: str


@runtime_checkable
class NativeCommandRunner(Protocol):
    """Seam over the real process boundary. The logic layer depends only on this;
    the live subprocess adapter and the test fake both satisfy it."""

    def run(self, argv: list[str]) -> CommandResult: ...


class _ArtifactVerifierProto(Protocol):
    def verify(self, entry: ScriptEntry) -> VerifiedArtifact: ...


class NativeCommandError(NativeEdgeError):
    """A native call returned a nonzero exit code. Carries only
    *structurally-safe* fields — the command, the exit code, and the pinned catalog
    script path — and NEVER the caller-supplied argv, which could hold a secret. The
    secrecy guarantee is the allowlist of fields, not a best-effort regex scrub."""

    def __init__(self, command: NativeCommand, exit_code: int, script_path: str) -> None:
        self.command = command
        self.exit_code = exit_code
        self.script_path = script_path
        super().__init__(
            f"native command {command.value!r} ({script_path}) "
            f"failed with exit code {exit_code}"
        )


def invoke(
    command: str,
    args: Sequence[object],
    *,
    runner: NativeCommandRunner,
    verifier: _ArtifactVerifierProto,
) -> CommandResult:
    """Run a closed-set native command end to end: resolve → verify artifact →
    compose literal argv from the *verified* path → run → enforce exit code. Every
    failure fails closed BEFORE the process runs, except a nonzero exit which throws
    after capture. The argv is built from the `VerifiedArtifact`, so the file that is
    executed is the exact file that was digest-verified."""
    resolved = parse_command(command)
    entry = SCRIPT_CATALOG[resolved]
    verified = verifier.verify(entry)
    argv = build_argv(verified, args)
    result = runner.run(argv)
    if result.exit_code != 0:
        raise NativeCommandError(resolved, result.exit_code, entry.abs_path)
    return result


# ---------------------------------------------------------------------------
# the one real adapter over the process boundary
# ---------------------------------------------------------------------------


# A hung native tool must never strand a Hybrid Worker mid-recovery, so a call is
# bounded by default (Booker/Architect). Overridable per-runner; None disables it.
DEFAULT_TIMEOUT_SECONDS = 3600.0


class ProcessLaunchError(NativeEdgeError):
    """The external program could not be launched (missing/not executable, or an
    invalid argv). A launch failure is distinct from a nonzero exit and fails closed."""


class ProcessTimeoutError(NativeEdgeError):
    """The native command exceeded its deadline ( — a hung tool must not
    strand the worker). The message carries only the timeout, never the argv."""

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(f"native command exceeded its {timeout_seconds}s timeout")


def _decode(raw: bytes | None) -> str:
    """Decode captured output deterministically, independent of the host locale.
    Undecodable bytes are replaced rather than raising, so a tool's odd output can
    never turn into an unhandled `UnicodeDecodeError` at the edge."""
    if not raw:
        return ""
    return raw.decode("utf-8", errors="replace")


class SubprocessRunner:
    """The single concrete NativeCommandRunner. Launches argv as a literal list
    with NO shell, captures stdout/stderr as bytes then decodes them
    deterministically, bounds the call with a timeout, and returns the exit code
    for the caller to enforce. It never inspects or trusts argv contents —
    verification/redaction happen upstream in `invoke`. EVERY failure mode
    (launch, timeout, invalid argv) surfaces as a sanitized `NativeEdgeError`."""

    def __init__(self, *, timeout_seconds: float | None = DEFAULT_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout_seconds

    def run(self, argv: list[str]) -> CommandResult:
        try:
            completed = subprocess.run(
                argv,
                shell=False,  # literal argv, no shell re-parsing
                capture_output=True,
                timeout=self._timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            # Do NOT chain — TimeoutExpired carries the full command (argv).
            raise ProcessTimeoutError(self._timeout if self._timeout is not None else 0.0) from None
        except ValueError:
            # e.g. an embedded NUL in an argument. Do not echo the offending value.
            raise ProcessLaunchError("invalid argv for native command") from None
        except (FileNotFoundError, PermissionError, OSError) as exc:
            raise ProcessLaunchError(f"failed to launch native command: {exc}") from exc
        return CommandResult(
            exit_code=completed.returncode,
            stdout=_decode(completed.stdout),
            stderr=_decode(completed.stderr),
        )
