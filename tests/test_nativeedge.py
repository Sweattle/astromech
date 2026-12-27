from __future__ import annotations
import pytest
from astromech.nativeedge import NativeCommand, UnknownCommandError, parse_command

def test_parse_command_accepts_each_known_value() -> None:
    for cmd in NativeCommand:
        assert parse_command(cmd.value) is cmd

def test_parse_command_rejects_unknown_before_lookup() -> None:
    with pytest.raises(UnknownCommandError):
        parse_command("rm -rf /; Sample-Script.ps1")

def test_parse_command_rejects_empty() -> None:
    with pytest.raises(UnknownCommandError):
        parse_command("")


from astromech.nativeedge import SCRIPT_CATALOG, ScriptEntry

def test_catalog_is_total_over_commands() -> None:
    assert set(SCRIPT_CATALOG) == set(NativeCommand)

def test_catalog_entries_are_wellformed() -> None:
    for cmd, entry in SCRIPT_CATALOG.items():
        assert isinstance(entry, ScriptEntry)
        assert entry.abs_path
        assert len(entry.sha256) == 64
        assert entry.sha256 == entry.sha256.lower()

def test_catalog_interpreters_are_absolute_never_path_resolved() -> None:
    import os
    for entry in SCRIPT_CATALOG.values():
        assert entry.interpreter is None or os.path.isabs(entry.interpreter)

def test_scriptentry_rejects_relative_interpreter() -> None:
    with pytest.raises(ValueError):
        ScriptEntry(abs_path="/a/b.ps1", sha256="0" * 64, interpreter="pwsh")

def test_scriptentry_rejects_relative_abs_path() -> None:
    with pytest.raises(ValueError):
        ScriptEntry(abs_path="b.ps1", sha256="0" * 64, interpreter=None)

def test_catalog_is_immutable() -> None:
    with pytest.raises(TypeError):
        SCRIPT_CATALOG[NativeCommand.SAMPLE_SCRIPT] = ScriptEntry(  # type: ignore[index]
            abs_path="/x", sha256="0" * 64, interpreter=None
        )


import hashlib
from pathlib import Path
from astromech.nativeedge import (
    ArtifactVerificationError, ArtifactVerifier, VerifiedArtifact,
)

def _sha256_of(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()

def _entry_for(p: Path, digest: str) -> ScriptEntry:
    return ScriptEntry(abs_path=str(p), sha256=digest, interpreter=None)

def test_verify_accepts_matching_digest_and_returns_bound_capability(tmp_path: Path) -> None:
    art = tmp_path / "tool.ps1"
    art.write_bytes(b"Write-Output hi\n")
    verifier = ArtifactVerifier(artifact_root=str(tmp_path))
    verified = verifier.verify(_entry_for(art, _sha256_of(art)))
    assert isinstance(verified, VerifiedArtifact)
    import os
    assert verified.resolved_path == os.path.realpath(str(art))

def test_verify_rejects_tampered_bytes(tmp_path: Path) -> None:
    art = tmp_path / "tool.ps1"
    art.write_bytes(b"Write-Output hi\n")
    verifier = ArtifactVerifier(artifact_root=str(tmp_path))
    with pytest.raises(ArtifactVerificationError):
        verifier.verify(_entry_for(art, "0" * 64))

def test_verify_rejects_path_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "root"; root.mkdir()
    outside = tmp_path / "evil.ps1"; outside.write_bytes(b"evil\n")
    verifier = ArtifactVerifier(artifact_root=str(root))
    with pytest.raises(ArtifactVerificationError):
        verifier.verify(_entry_for(outside, _sha256_of(outside)))

def test_verify_rejects_traversal_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"; root.mkdir()
    outside = tmp_path / "evil.ps1"; outside.write_bytes(b"evil\n")
    verifier = ArtifactVerifier(artifact_root=str(root))
    sneaky = ScriptEntry(abs_path=str(root / ".." / "evil.ps1"),
                         sha256=_sha256_of(outside), interpreter=None)
    with pytest.raises(ArtifactVerificationError):
        verifier.verify(sneaky)

def test_verify_rejects_missing_file(tmp_path: Path) -> None:
    verifier = ArtifactVerifier(artifact_root=str(tmp_path))
    entry = ScriptEntry(abs_path=str(tmp_path / "nope.ps1"), sha256="0" * 64,
                        interpreter=None)
    with pytest.raises(ArtifactVerificationError):
        verifier.verify(entry)


# ---------------------------------------------------------------------------
# secret-safe argv + log redaction
# ---------------------------------------------------------------------------
from astromech.nativeedge import Secret, SecretOnArgvError, build_argv, redact_for_log


def test_build_argv_shape_with_interpreter() -> None:
    v = VerifiedArtifact(resolved_path="/a/b.ps1", interpreter="/usr/bin/pwsh")
    assert build_argv(v, ["-Region", "eastus"]) == ["/usr/bin/pwsh", "/a/b.ps1", "-Region", "eastus"]


def test_build_argv_shape_without_interpreter() -> None:
    v = VerifiedArtifact(resolved_path="/a/tool", interpreter=None)
    assert build_argv(v, ["--flag"]) == ["/a/tool", "--flag"]


def test_build_argv_passes_dangerous_looking_args_verbatim() -> None:
    v = VerifiedArtifact(resolved_path="/a/b.ps1", interpreter="/usr/bin/pwsh")
    args = ["; rm -rf /", "--x=a b", "\u00fcni", "-"]
    assert build_argv(v, args)[2:] == args


def test_build_argv_rejects_secret_arg() -> None:
    v = VerifiedArtifact(resolved_path="/a/b.ps1", interpreter="/usr/bin/pwsh")
    with pytest.raises(SecretOnArgvError):
        build_argv(v, ["-Key", Secret("sv-account-key")])


def test_build_argv_rejects_non_str_arg() -> None:
    v = VerifiedArtifact(resolved_path="/a/b.ps1", interpreter="/usr/bin/pwsh")
    with pytest.raises(SecretOnArgvError):
        build_argv(v, [123])


def test_secret_repr_never_leaks() -> None:
    s = Secret("top-secret-value")
    assert "top-secret-value" not in repr(s)
    assert "top-secret-value" not in str(s)
    assert s.reveal() == "top-secret-value"


def test_redact_masks_sas_and_accountkey() -> None:
    argv = ["pwsh", "/a/b.ps1",
            "https://x.blob.core.windows.net/c?sig=ABC123&se=2026",
            "AccountKey=deadbeef==", "-Region", "eastus"]
    out = redact_for_log(argv)
    joined = " ".join(out)
    assert "ABC123" not in joined
    assert "deadbeef" not in joined
    assert "eastus" in out


# ---------------------------------------------------------------------------
# orchestrator: verified dispatch + exit-code enforcement
# ---------------------------------------------------------------------------
from astromech.nativeedge import CommandResult, NativeCommandError, invoke
from tests.doubles import FakeRunner


class _AcceptVerifier:
    """Stand-in verifier that accepts and echoes the entry as a verified capability
    (verify logic is tested separately against ArtifactVerifier)."""
    def verify(self, entry: ScriptEntry) -> VerifiedArtifact:
        return VerifiedArtifact(resolved_path=entry.abs_path, interpreter=entry.interpreter)


def test_invoke_success_returns_result_and_builds_verified_argv() -> None:
    runner = FakeRunner(results=[CommandResult(exit_code=0, stdout="ok", stderr="")])
    result = invoke(
        "sample-script", ["-Region", "eastus"],
        runner=runner, verifier=_AcceptVerifier(),
    )
    assert result.exit_code == 0
    entry = SCRIPT_CATALOG[NativeCommand.SAMPLE_SCRIPT]
    assert runner.last_argv == [entry.interpreter, entry.abs_path, "-Region", "eastus"]


def test_invoke_unknown_command_raises_before_running() -> None:
    runner = FakeRunner(results=[CommandResult(exit_code=0, stdout="", stderr="")])
    with pytest.raises(UnknownCommandError):
        invoke("no-such-command", [], runner=runner, verifier=_AcceptVerifier())
    assert runner.last_argv is None  # never ran


def test_invoke_verify_failure_raises_before_running() -> None:
    class _RejectVerifier:
        def verify(self, entry: ScriptEntry) -> VerifiedArtifact:
            raise ArtifactVerificationError("nope")
    runner = FakeRunner(results=[CommandResult(exit_code=0, stdout="", stderr="")])
    with pytest.raises(ArtifactVerificationError):
        invoke("sample-tool", [], runner=runner, verifier=_RejectVerifier())
    assert runner.last_argv is None  # never ran


def test_invoke_nonzero_exit_raises_native_command_error() -> None:
    runner = FakeRunner(results=[CommandResult(exit_code=3, stdout="", stderr="boom")])
    with pytest.raises(NativeCommandError) as ei:
        invoke("sample-tool", [], runner=runner, verifier=_AcceptVerifier())
    assert ei.value.exit_code == 3
    assert ei.value.command is NativeCommand.SAMPLE_TOOL


def test_invoke_secret_on_argv_raises_before_running() -> None:
    runner = FakeRunner(results=[CommandResult(exit_code=0, stdout="", stderr="")])
    with pytest.raises(SecretOnArgvError):
        invoke("sample-tool", [Secret("k")], runner=runner, verifier=_AcceptVerifier())
    assert runner.last_argv is None


def test_native_command_error_omits_all_caller_args() -> None:
    # The exception is structurally safe: it never echoes any caller-supplied arg,
    # secret-looking or not — the secrecy guarantee is the field allowlist.
    runner = FakeRunner(results=[CommandResult(exit_code=1, stdout="", stderr="")])
    with pytest.raises(NativeCommandError) as ei:
        invoke(
            "sample-tool",
            ["https://x.blob.core.windows.net/c?sig=SECRETSIG&se=1", "-Region", "eastus"],
            runner=runner, verifier=_AcceptVerifier(),
        )
    msg = str(ei.value)
    assert "SECRETSIG" not in msg
    assert "eastus" not in msg
    assert ei.value.command is NativeCommand.SAMPLE_TOOL
    assert ei.value.exit_code == 1


# ---------------------------------------------------------------------------
# the real SubprocessRunner adapter (proven offline, no pwsh/Azure)
# ---------------------------------------------------------------------------
import sys
from astromech.nativeedge import NativeEdgeError, SubprocessRunner


@pytest.mark.io
def test_subprocess_runner_captures_stdout_and_zero_exit() -> None:
    runner = SubprocessRunner()
    argv = [sys.executable, "-c", "import sys; sys.stdout.write('hello-native')"]
    result = runner.run(argv)
    assert result.exit_code == 0
    assert "hello-native" in result.stdout


@pytest.mark.io
def test_subprocess_runner_captures_stderr_and_nonzero_exit() -> None:
    runner = SubprocessRunner()
    argv = [sys.executable, "-c", "import sys; sys.stderr.write('bad'); sys.exit(7)"]
    result = runner.run(argv)
    assert result.exit_code == 7
    assert "bad" in result.stderr


@pytest.mark.io
def test_subprocess_runner_passes_args_as_list_no_shell() -> None:
    # A shell would expand/evaluate this; a literal argv passes it verbatim to
    # the program, proving no shell is interposed.
    payload = "; echo pwned"
    argv = [sys.executable, "-c", "import sys; sys.stdout.write(sys.argv[1])", payload]
    result = SubprocessRunner().run(argv)
    assert result.exit_code == 0
    assert result.stdout == payload


@pytest.mark.io
def test_subprocess_runner_missing_executable_raises() -> None:
    runner = SubprocessRunner()
    with pytest.raises(NativeEdgeError):
        runner.run(["/nonexistent/definitely/not/a/real/binary-xyz", "-x"])


@pytest.mark.io
def test_subprocess_runner_timeout_raises_domain_error_without_argv() -> None:
    from astromech.nativeedge import ProcessTimeoutError
    runner = SubprocessRunner(timeout_seconds=0.5)
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    with pytest.raises(ProcessTimeoutError) as ei:
        runner.run(argv)
    # A timeout must surface as a sanitized NativeEdgeError, never a raw
    # subprocess.TimeoutExpired, and must not leak the argv it was running.
    assert isinstance(ei.value, NativeEdgeError)
    assert "time.sleep" not in str(ei.value)


@pytest.mark.io
def test_subprocess_runner_decodes_invalid_utf8_without_raising() -> None:
    runner = SubprocessRunner()
    argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff\\xfe')"]
    result = runner.run(argv)
    assert result.exit_code == 0  # undecodable bytes are replaced, not fatal
