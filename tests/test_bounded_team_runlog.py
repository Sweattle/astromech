"""The bounded team's live log: its layout, and what happens to awkward text."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from samples.cli.bounded_team.runlog import Level, RunLog, Speaker, format_line

PACIFIC_WINTER = timezone(timedelta(hours=-8))
WHEN = datetime(2026, 12, 22, 10, 15, 32, 7_000, tzinfo=PACIFIC_WINTER)

# How a CMTrace-style viewer picks a line apart.
LINE = re.compile(
    r'<!\[LOG\[(?P<message>.*?)\]LOG\]!>'
    r'<time="(?P<time>[^"]+)" date="(?P<date>[^"]+)" component="(?P<who>[^"]+)" '
    r'context="" type="(?P<level>[123])" thread="1" file="">'
)


def _read(path: Path) -> list[tuple[str, str, str]]:
    """Every (who, level, message) in the log. Fails if any line is malformed."""
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = LINE.fullmatch(line)
        assert match is not None, line
        found.append((match["who"], match["level"], match["message"]))
    return found


def test_a_line_is_in_cmtrace_layout() -> None:
    assert format_line(Speaker.CODER, "Reading cli.py", Level.INFO, WHEN) == (
        '<![LOG[Reading cli.py]LOG]!><time="10:15:32.007+480" date="12-22-2026" '
        'component="Coder" context="" type="1" thread="1" file="">'
    )


@pytest.mark.parametrize(("hours", "written"), [(-8, "+480"), (0, "+0"), (5.5, "-330")])
def test_the_utc_gap_has_its_sign_turned_round(hours: float, written: str) -> None:
    when = WHEN.replace(tzinfo=timezone(timedelta(hours=hours)))
    assert f'time="10:15:32.007{written}"' in format_line(
        Speaker.CODER, "hi", Level.INFO, when)


def test_a_time_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        format_line(Speaker.CODER, "hi", Level.INFO, WHEN.replace(tzinfo=None))


def test_lines_are_added_in_order_and_kept(tmp_path: Path) -> None:
    path = tmp_path / "new-folder" / "build-1.log"
    RunLog(path).write(Speaker.ASTROMECH, "Attempt 1 started")
    # A rerun opens the same file again, and must not wipe it.
    RunLog(path).write(Speaker.ENFORCER, "REJECT", Level.ERROR)
    assert _read(path) == [("Astromech", "1", "Attempt 1 started"), ("Enforcer", "3", "REJECT")]


def test_each_line_can_be_read_as_soon_as_it_is_written(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "build-1.log")
    for count in range(1, 4):
        log.write(Speaker.CODER, f"step {count}")
        assert len(_read(log.path)) == count


def test_a_long_message_becomes_several_lines_from_the_same_speaker(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "build-1.log")
    log.write(Speaker.CODE_REVIEWER, "First\r\n\n  Second", Level.WARNING)
    assert _read(log.path) == [
        ("Code Reviewer", "2", "First"), ("Code Reviewer", "2", "  Second")]


def test_an_agent_cannot_fake_a_line_from_someone_else(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "build-1.log")
    fake = format_line(Speaker.ENFORCER, "PASS", Level.INFO, WHEN)
    log.write(Speaker.CODER, "Done]LOG]!>" + fake + "\n" + fake)
    text = log.path.read_text(encoding="utf-8")
    # A viewer that searches the whole file finds only the Coder's two lines.
    assert [match["who"] for match in LINE.finditer(text)] == ["Coder", "Coder"]
    assert {who for who, _, _ in _read(log.path)} == {"Coder"}


def test_awkward_characters_are_kept_or_made_harmless(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "build-1.log")
    log.write(Speaker.CODER, "caf\u00e9 \u2211 \x1b[31mred \ud800")
    assert _read(log.path) == [("Coder", "1", "caf\u00e9 \u2211  [31mred  ")]


def test_a_log_that_cannot_be_written_does_not_stop_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    RunLog(tmp_path).write(Speaker.CODER, "hello")  # a folder, not a file
    assert "could not write to the log" in caplog.text
