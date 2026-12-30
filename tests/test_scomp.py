"""Scomp Trace: reading a live log, and serving it to this computer only."""

from __future__ import annotations

import io
import json
import os
import threading
from collections.abc import Iterator
from http.client import HTTPConnection
from pathlib import Path

import pytest

import astromech
from astromech.cli import EXIT_USAGE, main
from astromech.scomp import ScompServer, find_log, read_news, watch

pytestmark = pytest.mark.io


class RunLog:
    """Writes a log the way a runbook would, in the layout CMTrace uses."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, who: str, text: str, level: int = 1) -> None:
        line = (f'<![LOG[{text}]LOG]!><time="10:15:32.007+480" date="12-22-2026" '
                f'component="{who}" context="" type="{level}" thread="1" file="">\n')
        with self.path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(line)


@pytest.fixture
def log(tmp_path: Path) -> RunLog:
    return RunLog(tmp_path / "build-1.log")


@pytest.fixture
def server(log: RunLog) -> Iterator[ScompServer]:
    with ScompServer(log.path) as running:
        thread = threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield running
        running.shutdown()
        thread.join()


def _ask(
    server: ScompServer, path: str, host: str | None = None, method: str = "GET",
) -> tuple[int, dict[str, str], bytes]:
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        connection.request(method, path, headers={"Host": host} if host else {})
        answer = connection.getresponse()
        return answer.status, dict(answer.getheaders()), answer.read()
    finally:
        connection.close()


# Reading

def test_it_reads_the_cmtrace_layout(log: RunLog) -> None:
    log.write("Code Reviewer", 'REJECT: "caf\u00e9" <b>is</b> wrong', 3)
    [line] = read_news(log.path, 0).lines
    assert (line.who, line.text, line.level) == (
        "Code Reviewer", 'REJECT: "caf\u00e9" <b>is</b> wrong', 3)
    assert (line.time, line.date) == ("10:15:32.007", "12-22-2026")


def test_each_look_brings_only_what_is_new(log: RunLog) -> None:
    log.write("Coder", "one")
    first = read_news(log.path, 0)
    assert read_news(log.path, first.position).lines == []
    log.write("Coder", "two")
    second = read_news(log.path, first.position)
    assert [line.text for line in second.lines] == ["two"]
    assert not second.restarted


def test_a_half_written_line_waits_until_it_is_whole(log: RunLog) -> None:
    log.write("Coder", "caf\u00e9")
    whole = log.path.read_bytes()
    for cut in range(1, len(whole)):  # even in the middle of a character
        log.path.write_bytes(whole[:cut])
        assert read_news(log.path, 0) == read_news(log.path.with_name("missing.log"), 0)
    log.path.write_bytes(whole)
    assert [line.text for line in read_news(log.path, 0).lines] == ["caf\u00e9"]


def test_a_log_that_got_shorter_is_read_again_from_the_start(log: RunLog) -> None:
    log.write("Coder", "a long first line that will go away")
    position = read_news(log.path, 0).position
    log.path.unlink()
    assert read_news(log.path, position).restarted
    log.write("Coder", "new")
    news = read_news(log.path, position)
    assert news.restarted
    assert [line.text for line in news.lines] == ["new"]


def test_a_line_in_another_layout_is_shown_but_not_credited_to_anyone(log: RunLog) -> None:
    log.path.write_bytes(b"plain words\r\n\r\n")
    [line] = read_news(log.path, 0).lines
    assert (line.who, line.text, line.level) == ("Unknown", "plain words", 2)


def test_a_folder_means_its_newest_log(tmp_path: Path) -> None:
    for age, name in enumerate(["new.log", "old.log", "newer-but-not-a-log.txt"]):
        (tmp_path / name).touch()
        os.utime(tmp_path / name, (1000 - age, 1000 - age))
    os.utime(tmp_path / "newer-but-not-a-log.txt", (2000, 2000))
    assert find_log(tmp_path).name == "new.log"
    assert find_log(tmp_path / "old.log").name == "old.log"


# Serving

def test_the_page_and_its_files_are_served(server: ScompServer) -> None:
    for path, kind in [("/", "text/html"), ("/page.css", "text/css"), ("/page.js", "text/javascript")]:
        status, headers, body = _ask(server, path)
        assert (status, headers["Content-Type"].split(";")[0]) == (200, kind)
        assert body
        assert headers["Content-Security-Policy"].startswith("default-src 'self'")


@pytest.mark.parametrize("name", [
    "frame-gunmetal.webp", "key.webp", "nameplate.webp", "plate.webp", "readout.webp", "screen.webp",
])
def test_the_panel_artwork_is_served(server: ScompServer, name: str) -> None:
    parts = Path(astromech.__file__).parent / "panel" / "parts"
    status, headers, body = _ask(server, f"/parts/{name}")
    assert (status, headers["Content-Type"]) == (200, "image/webp")
    assert body == (parts / name).read_bytes()


def test_new_lines_arrive_while_the_run_is_going(server: ScompServer, log: RunLog) -> None:
    position = 0
    for text in ["first", "second"]:
        log.write("Enforcer", text)
        status, _, body = _ask(server, f"/lines?from={position}")
        news = json.loads(body)
        assert (status, news["log"]) == (200, str(log.path))
        assert [(line["who"], line["text"]) for line in news["lines"]] == [("Enforcer", text)]
        position = news["position"]


def test_copilots_stream_is_separate_from_the_runs_log(server: ScompServer, log: RunLog) -> None:
    log.write("Astromech", "Owner's log")
    RunLog(log.path.with_suffix(".copilot.cli")).write("Coder", "Copilot's own output")
    status, _, body = _ask(server, "/cli/copilot?from=0")
    assert status == 200
    assert [line["text"] for line in json.loads(body)["lines"]] == ["Copilot's own output"]
    assert "Copilot's own output" not in _ask(server, "/lines")[2].decode()


def test_a_website_using_its_own_name_for_this_computer_is_refused(
    server: ScompServer, log: RunLog,
) -> None:
    log.write("Coder", "secret")
    status, _, body = _ask(server, "/lines", host=f"evil.example:{server.server_port}")
    assert status == 403
    assert b"secret" not in body
    assert _ask(server, "/lines", host=f"localhost:{server.server_port}")[0] == 200


def test_with_a_secret_only_its_address_shows_the_page(log: RunLog) -> None:
    log.write("Coder", "hello")
    with ScompServer(lambda: log.path, secret="s3cret") as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def status(address: str) -> int:
                asked = HTTPConnection("127.0.0.1", server.server_port)
                asked.request("GET", address)
                code = asked.getresponse().status
                asked.close()
                return code

            assert server.page_url == f"{server.url}s3cret/"
            assert status("/s3cret/lines") == status("/s3cret/") == 200
            assert status("/s3cret/parts/key.webp") == 200
            assert status("/parts/key.webp") == status("/other/parts/key.webp") == 404
            assert status("/lines") == status("/s3cretlines") == status("/other/lines") == 404
        finally:
            server.shutdown()


def test_a_log_of_more_than_one_file_is_read_by_whoever_knows_them(log: RunLog) -> None:
    asked: list[str] = []

    def read(position: str) -> dict[str, object]:
        asked.append(position)
        if position == "9,9":
            raise OSError("it is gone")
        return {"log": "both", "lines": [], "position": "3,4", "restarted": False}

    with ScompServer(log.path, read=read) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            assert json.loads(_ask(server, "/lines")[2])["position"] == "3,4"
            assert _ask(server, "/lines?from=3,4")[0] == 200
            assert _ask(server, "/lines?from=9,9")[0] == 500
            for bad in ("x", "1,", "1,2,3", "-1"):
                assert _ask(server, f"/lines?from={bad}")[0] == 400
        finally:
            server.shutdown()
    assert asked == ["0", "3,4", "9,9"]


def test_other_computers_cannot_connect(server: ScompServer) -> None:
    assert server.server_address[0] == "127.0.0.1"


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_nothing_can_be_changed(server: ScompServer, log: RunLog, method: str) -> None:
    log.write("Coder", "still here")
    before = log.path.read_bytes()
    assert _ask(server, "/lines", method=method)[0] == 501
    assert log.path.read_bytes() == before


@pytest.mark.parametrize("path", [
    "/build-1.log", "/../cli.py", "/reader.py", "/page.html",
    "/parts/room.webp", "/parts/../page.css",
])
def test_no_other_file_is_served(server: ScompServer, path: str) -> None:
    assert _ask(server, path)[0] == 404


@pytest.mark.parametrize("position", ["-1", "x", "1.5", "9" * 20, "%C2%B2"])
def test_a_bad_position_is_refused(server: ScompServer, position: str) -> None:
    assert _ask(server, f"/lines?from={position}")[0] == 400


# The command

def _scomp(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(["scomp", *argv], environ={}, stdout=out), out.getvalue()


def test_the_command_needs_no_runbook_and_opens_the_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    opened: list[str] = []

    def stop_at_once(self: ScompServer, poll_interval: float = 0.5) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(ScompServer, "serve_forever", stop_at_once)
    monkeypatch.setattr("webbrowser.open", opened.append)
    code, text = _scomp(str(tmp_path / "later.log"))
    assert code == 0
    assert "isn't there yet" in text and "stopped" in text
    assert len(opened) == 1 and opened[0] in text
    assert not (tmp_path / "later.log").exists()

    assert _scomp(str(tmp_path / "later.log"), "--no-browser")[0] == 0
    assert len(opened) == 1


def test_a_place_with_no_log_is_a_bad_request(tmp_path: Path) -> None:
    code, text = _scomp(str(tmp_path))
    assert code == EXIT_USAGE and "no .log file" in text
    code, text = _scomp(str(tmp_path / "typo" / "build-1.log"))
    assert code == EXIT_USAGE and "no folder" in text
    assert not (tmp_path / "typo").exists()


def test_a_port_in_use_is_a_bad_request(server: ScompServer, tmp_path: Path) -> None:
    code, text = _scomp(str(tmp_path / "x.log"), "--no-browser", "--port", str(server.server_port))
    assert code == EXIT_USAGE and text.startswith("error:")
    with pytest.raises(OSError):
        watch(tmp_path / "x.log", server.server_port, False, lambda text: None)
