"""The runbook fingerprint: what goes into it, and what does not change it."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from astromech.models import Reversibility, Stage
from astromech.runner import Runbook
from astromech.versioning import (
    DECLARATION,
    RunbookVersion,
    changed_sources,
    describe_change,
    describe_version,
    runbook_version,
)

HANDLERS = '''\
from astromech.runner import StageContext
from .helpers import VALUE


class Step:
    def observe(self, ctx: StageContext) -> str:
        return "unset"

    def desired(self, ctx: StageContext) -> str | None:
        return VALUE

    def act(self, ctx: StageContext) -> None:
        return None
'''

BOOK = '''\
from astromech.models import Stage
from astromech.runner import Runbook
from .handlers import Step

runbook = Runbook("pinned", [(Stage("one"), Step()), (Stage("two"), Step())])
'''


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A small runbook package on disk: pinpkg/{book,handlers,helpers}.py."""
    root = tmp_path / "pinpkg"
    (root / "sub").mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    (root / "handlers.py").write_text(HANDLERS, encoding="utf-8")
    (root / "helpers.py").write_text('VALUE = "done"\n', encoding="utf-8")
    (root / "book.py").write_text(BOOK, encoding="utf-8")
    (root / "sub" / "__init__.py").write_text("", encoding="utf-8")
    (root / "sub" / "deep.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    yield root
    _forget()


def _forget() -> None:
    for name in [n for n in sys.modules if n == "pinpkg" or n.startswith("pinpkg.")]:
        del sys.modules[name]
    importlib.invalidate_caches()


def _load() -> RunbookVersion:
    """Import the package afresh (as a new process would) and fingerprint it."""
    _forget()
    module: ModuleType = importlib.import_module("pinpkg.book")
    runbook: Runbook = module.runbook
    return runbook.version


def test_the_same_code_gives_the_same_fingerprint(package: Path) -> None:
    first, second = _load(), _load()
    assert first.fingerprint == second.fingerprint
    assert len(first.fingerprint) == 64 and first.short == first.fingerprint[:12]
    assert set(first.sources) == {
        DECLARATION, "pinpkg/__init__.py", "pinpkg/book.py", "pinpkg/handlers.py",
        "pinpkg/helpers.py", "pinpkg/sub/__init__.py", "pinpkg/sub/deep.py",
    }


def test_line_endings_do_not_change_it(package: Path) -> None:
    before = _load()
    for path in package.rglob("*.py"):
        # On Windows the fixture's write_text already wrote CRLF. Go back to LF
        # first, so the file ends up with plain CRLF and never "\r\r\n".
        unix = path.read_bytes().replace(b"\r\n", b"\n")
        path.write_bytes(unix.replace(b"\n", b"\r\n"))
    assert _load().fingerprint == before.fingerprint


@pytest.mark.parametrize("name", ["handlers.py", "helpers.py", "book.py", "sub/deep.py"])
def test_editing_any_file_in_the_package_changes_it(package: Path, name: str) -> None:
    before = _load()
    path = package / name
    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    after = _load()
    assert after.fingerprint != before.fingerprint
    assert changed_sources(before.manifest(), after) == [f"pinpkg/{name} changed"]


def test_added_and_removed_files_are_named(package: Path) -> None:
    before = _load()
    (package / "extra.py").write_text("Y = 2\n", encoding="utf-8")
    (package / "sub" / "deep.py").rename(package / "sub" / "moved.py")
    after = _load()
    assert changed_sources(before.manifest(), after) == [
        "pinpkg/extra.py added", "pinpkg/sub/deep.py removed",
        "pinpkg/sub/moved.py added",
    ]


def test_caches_and_hidden_folders_are_not_hashed(package: Path) -> None:
    before = _load()
    for folder in ("__pycache__", ".venv", "node_modules"):
        (package / folder).mkdir()
        (package / folder / "junk.py").write_text("Z = 3\n", encoding="utf-8")
    (package / "notes.txt").write_text("not code\n", encoding="utf-8")
    assert _load().fingerprint == before.fingerprint


def test_the_stage_declaration_is_part_of_it(package: Path) -> None:
    before = _load()
    book = package / "book.py"
    # Same bytes hashed for every other file; only the declaration differs, so
    # check the declaration entry on its own.
    book.write_text(BOOK.replace('Stage("two")', 'Stage("two", gated=True)'),
                    encoding="utf-8")
    after = _load()
    assert after.sources[DECLARATION] != before.sources[DECLARATION]
    assert "the stage declaration changed" in changed_sources(before.manifest(), after)


class _A:
    def observe(self, ctx: object) -> str:
        return ""

    def desired(self, ctx: object) -> str | None:
        return None

    def act(self, ctx: object) -> None:
        return None


class _B(_A):
    pass


def _declared(runbook: Runbook) -> str:
    return runbook.version.sources[DECLARATION]


def test_declaration_covers_order_policy_and_handler_class() -> None:
    one, two = Stage("one"), Stage("two")
    base = _declared(Runbook("r", [(one, _A()), (two, _A())]))
    assert _declared(Runbook("r", [(one, _A()), (two, _A())])) == base
    assert _declared(Runbook("r", [(two, _A()), (one, _A())])) != base
    assert _declared(Runbook("r", [(one, _A()), (two, _B())])) != base
    assert _declared(Runbook("other", [(one, _A()), (two, _A())])) != base
    assert _declared(Runbook("r", [
        (one, _A()), (Stage("two", Reversibility.IRREVERSIBLE), _A()),
    ])) != base


def test_the_label_is_shown_and_hashed_in() -> None:
    steps = [(Stage("one"), _A())]
    plain, v1, v2 = (Runbook("r", steps), Runbook("r", steps, version=" 1.0 "),
                     Runbook("r", steps, version="2.0"))
    assert plain.version.label is None and v1.version.label == "1.0"
    assert len({plain.version.fingerprint, v1.version.fingerprint,
                v2.version.fingerprint}) == 3
    assert describe_version(v1.version.fingerprint, "1.0") == f"1.0 ({v1.version.short})"
    assert describe_version(plain.version.fingerprint, None) == plain.version.short
    with pytest.raises(ValueError):
        Runbook("r", steps, version="  ")


def test_a_runbook_pins_the_module_it_was_built_in() -> None:
    version = Runbook("r", [(Stage("one"), _A())]).version
    assert "tests/test_versioning.py" in version.sources
    assert not any(name.startswith("astromech/") for name in version.sources)


def test_extra_sources_are_pinned(tmp_path: Path) -> None:
    script = tmp_path / "apply.ps1"
    script.write_text("Write-Host hi\n", encoding="utf-8")
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "a.json").write_text("{}\n", encoding="utf-8")
    steps = [(Stage("one"), _A())]

    def version() -> RunbookVersion:
        return Runbook("r", steps, sources=[script, str(templates)]).version

    before = version()
    assert {"apply.ps1", "templates/a.json"} <= set(before.sources)
    script.write_text("Write-Host changed\n", encoding="utf-8")
    after = version()
    assert changed_sources(before.manifest(), after) == ["apply.ps1 changed"]
    (templates / "a.json").write_text('{"k": 1}\n', encoding="utf-8")
    assert version().fingerprint != after.fingerprint


def test_add_sources_only_before_the_version_is_used(tmp_path: Path) -> None:
    extra = tmp_path / "x.txt"
    extra.write_text("x\n", encoding="utf-8")
    runbook = Runbook("r", [(Stage("one"), _A())])
    runbook.add_sources(extra)
    assert "x.txt" in runbook.version.sources
    with pytest.raises(RuntimeError):
        runbook.add_sources(extra)


def test_a_missing_source_is_an_error(tmp_path: Path) -> None:
    runbook = Runbook("r", [(Stage("one"), _A())], sources=[tmp_path / "nope.ps1"])
    with pytest.raises(FileNotFoundError):
        runbook.version


def test_two_sources_with_one_name_are_refused(tmp_path: Path) -> None:
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "same.txt").write_text(folder, encoding="utf-8")
    runbook = Runbook("r", [(Stage("one"), _A())],
                      sources=[tmp_path / "a" / "same.txt", tmp_path / "b" / "same.txt"])
    with pytest.raises(ValueError, match="same.txt"):
        runbook.version


def test_stdlib_and_unimported_modules_are_left_out() -> None:
    version = runbook_version(
        runbook_id="r", label=None, declaration=[("one", "reversible", False, "x.Y")],
        modules=["json", "types", "builtins", "no.such.module", "astromech.runner"],
    )
    assert set(version.sources) == {DECLARATION}


def test_a_huge_manifest_is_dropped_but_the_fingerprint_stands() -> None:
    sources = {f"pkg/file{i:05d}.py": "a" * 64 for i in range(2000)}
    version = RunbookVersion("f" * 64, None, sources)
    assert version.manifest() == {}
    assert changed_sources({}, version) == []
    small = RunbookVersion("f" * 64, None, {"a.py": "b" * 64})
    assert small.manifest() == {"a.py": "b" * 16}


def test_describe_change_says_what_and_what_to_do() -> None:
    old = RunbookVersion("a" * 64, "1.0", {"a.py": "1" * 64, DECLARATION: "2" * 64})
    new = RunbookVersion("b" * 64, "1.1", {"a.py": "3" * 64, DECLARATION: "2" * 64})
    text = describe_change(
        runbook_id="deploy", run_id="7", pinned_fingerprint=old.fingerprint,
        pinned_label=old.label, pinned_sources=old.manifest(), current=new,
    )
    assert "1.0 (aaaaaaaaaaaa)" in text and "1.1 (bbbbbbbbbbbb)" in text
    assert "a.py changed" in text and "Nothing was done" in text
    assert "astromech repin --run-id 7" in text
    many = RunbookVersion("c" * 64, None, {f"f{i}.py": "4" * 64 for i in range(10)})
    assert "and 4 more" in describe_change(
        runbook_id="deploy", run_id="7", pinned_fingerprint=old.fingerprint,
        pinned_label=None, pinned_sources={f"f{i}.py": "0" * 16 for i in range(10)},
        current=many,
    )
