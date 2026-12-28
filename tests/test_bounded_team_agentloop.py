"""The agent that Astromech runs itself, through a pretend endpoint: no real model is asked.
What a model may say, well or badly, is the subject, and what is done about it."""

from __future__ import annotations

import http.client
import itertools
import json
import threading
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from astromech.processtree import StopSignals
from samples.cli.bounded_team import agent, agentloop, filetools
from samples.cli.bounded_team.agent import AgentStopped, Role, wait_for
from samples.cli.bounded_team.endpoint import LINKS, Endpoint, Known, LinkError
from samples.cli.bounded_team.runlog import RunLog, Speaker
from samples.cli.bounded_team.vendors import ask as ask_vendor

FORMAT = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
LOOKS = ("Read", "Grep", "Glob")
ALL = (*LOOKS, "Edit", "Write")


def call(name: str, number: int = 0, **given: Any) -> dict[str, Any]:
    return {"index": number, "id": f"id-{name}-{number}",
            "function": {"name": name, "arguments": json.dumps(given)}}


def reply(*calls: dict[str, Any], text: str = "", ended: str = "tool_calls",
          usage: dict[str, Any] | None = None, **more: Any) -> list[dict[str, Any]]:
    """One turn, as the pieces of a stream."""
    pieces: list[dict[str, Any]] = [{"choices": [{"delta": {"content": text, **more}}]}]
    pieces += [{"choices": [{"delta": {"tool_calls": [one]}}]} for one in calls]
    return [*pieces, {"choices": [{"delta": {}, "finish_reason": ended}]},
            {"choices": [], "usage": usage or {}}]


ANSWER = reply(call("give_answer", answer="42"))


class Pretend:
    """The endpoint, and the line to it. `turns` is what it says each time it is asked: a
    turn's pieces, a status with what it says, an error, or a function that says."""

    def __init__(self) -> None:
        self.turns: list[Any] = []
        self.asked: list[dict[str, Any]] = []
        self.logins: list[str | None] = []
        self.hung_up = threading.Event()
        self.sock: Any = self
        self.status = 200
        self._lines: Iterator[bytes] = iter([])
        self.headers: dict[str, str] = {}
        self._said = b""

    def connect(self) -> None: ...
    def settimeout(self, seconds: float | None) -> None: ...
    def close(self) -> None: ...

    def shutdown(self, how: int) -> None:
        self.hung_up.set()

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        assert (method, path) == ("POST", "/v1/chat/completions")
        self.asked.append(json.loads(body))
        assert headers["User-Agent"].startswith("Astromech/")
        self.logins.append(headers.get("Authorization"))

    def getresponse(self) -> Pretend:
        turn = self.turns.pop(0)
        if callable(turn):
            turn = turn()
        if isinstance(turn, Exception):
            raise turn
        self.status, self.headers, self._said = 200, {"Content-Type": "text/event-stream"}, b""
        if isinstance(turn, tuple):
            self.status, said, *more = turn
            self._said = json.dumps(said).encode()
            self.headers = {"Content-Type": "application/json", **(more[0] if more else {})}
            turn = []
        self._lines = iter([line for piece in turn for line in (
            b"data: " + json.dumps(piece).encode() + b"\n", b"\n")] + [b"data: [DONE]\n"])
        return self

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name)

    def read(self) -> bytes:
        return self._said

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._lines)

    def told(self, turn: int) -> list[str]:
        """What it was told of the calls it made, by the time of this turn."""
        return [one["content"] for one in self.asked[turn]["messages"] if one["role"] == "tool"]


@pytest.fixture
def end(monkeypatch: pytest.MonkeyPatch) -> Pretend:
    made = Pretend()
    monkeypatch.setattr(agentloop, "_line_to", lambda url: (made, url.removeprefix("http://x")))
    monkeypatch.setattr(agentloop, "_LOOK_SECONDS", .01)
    monkeypatch.setattr(type(LINKS["Qwen"]), "reach", lambda link: (
        Endpoint("http://x/v1", "sk-1"), {"a-qwen": Known(0, ("low", "high"))}))
    return made


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr(filetools, "all_files", lambda folder: ["a.txt"])
    monkeypatch.setattr("samples.cli.bounded_team.worklog.tree_id", lambda folder: "same")
    return work


def role(tools: tuple[str, ...] = ALL, effort: str = "high", model: str = "a-qwen",
         minutes: float = 1) -> Role:
    return Role(Speaker.CODER, model, effort, tools, minutes, 0, "Qwen")


def ask(work: Path, one: Role | None = None, results: list[dict[str, Any]] | None = None) -> Any:
    return agentloop.ask(one or role(), "Do it", FORMAT, folder=work, log=RunLog(work.parent / "run.log"),
                         results=[] if results is None else results)


def logged(work: Path) -> str:
    return (work.parent / "run.log").read_text(encoding="utf-8")


# -- a talk that goes well ---------------------------------------------------------- #

def test_it_works_with_tools_until_it_answers(end: Pretend, work: Path) -> None:
    end.turns = [
        reply(call("read_file", path="a.txt"), text="CHECKING: what it says",
              usage={"prompt_tokens": 100, "completion_tokens": 10,
                     "prompt_tokens_details": {"cached_tokens": 40}}),
        reply(call("write_file", 0, path="b.txt", text="new"), call("give_answer", 1, answer="42"),
              usage={"prompt_tokens": 200, "completion_tokens": 20, "prompt_cache_hit_tokens": 150})]
    results: list[dict[str, Any]] = []
    assert ask(work, results=results) == {"answer": "42"}
    assert (work / "b.txt").read_text(encoding="utf-8") == "new"
    first, second = end.asked
    assert (first["model"], first["reasoning_effort"], first["stream"]) == ("a-qwen", "high", True)
    assert end.logins == ["Bearer sk-1"] * 2
    assert [one["function"]["name"] for one in first["tools"]] == [
        "read_file", "search", "list_files", "edit_file", "write_file", "give_answer"]
    assert first["tools"][-1]["function"]["parameters"] == FORMAT
    assert [one["role"] for one in second["messages"]] == ["system", "user", "assistant", "tool"]
    assert second["messages"][2]["tool_calls"][0]["id"] == second["messages"][3]["tool_call_id"]
    assert end.told(1) == ["1\thello"]
    assert results == [{"usage": {"input_tokens": 110, "output_tokens": 30,
                                  "cache_read_input_tokens": 190, "cache_creation_input_tokens": 0}}]
    assert "CHECKING: what it says" in logged(work) and "finished in" in logged(work)
    assert "sk-1" not in logged(work)


def test_the_vendor_counts_its_tokens(end: Pretend, work: Path) -> None:
    end.turns = [reply(call("give_answer", answer="1"),
                       usage={"prompt_tokens": 5, "completion_tokens": 2})]
    used: list[int] = []
    ask_vendor(role(), "hi", FORMAT, folder=work, log=RunLog(work.parent / "run.log"),
               used=used.append)
    assert used == [7]


def test_calls_that_come_in_pieces_or_all_at_once_are_the_same(end: Pretend, work: Path) -> None:
    def part(**more: Any) -> dict[str, Any]:
        return {"choices": [{"delta": {"tool_calls": [{"index": 0, **more}]}}]}

    end.turns = [
        [part(id="x", function={"name": "give_answer", "arguments": ""}),
         part(function={"arguments": '{"answer"'}), part(function={"arguments": ': "4"}'})],
        # Not a stream, no ids, and the arguments as an object: some servers do each of these.
        (200, {"choices": [{"message": {"content": None, "tool_calls": [
            {"function": {"name": "give_answer", "arguments": {"answer": "5"}}}]}}]})]
    assert [ask(work), ask(work)] == [{"answer": "4"}, {"answer": "5"}]


@pytest.mark.parametrize("name", ["reasoning_content", "reasoning"])
def test_thinking_is_given_back_but_never_logged(end: Pretend, work: Path, name: str) -> None:
    thoughts: dict[str, Any] = {name: "secret thoughts"}
    end.turns = [reply(call("list_files"), **thoughts), ANSWER]
    ask(work)
    assert end.asked[1]["messages"][2][name] == "secret thoughts"
    assert "secret thoughts" not in logged(work)


@pytest.mark.parametrize("has, wanted, sent", [
    (("low", "high"), "xhigh", "high"), (("high", "max"), "low", "high"), ((), "high", None),
    (("high",), "high", "high"), (("low", "high"), "", None)])
def test_an_effort_the_model_does_not_have_is_never_dropped_in_silence(
        end: Pretend, work: Path, monkeypatch: pytest.MonkeyPatch, has: tuple[str, ...],
        wanted: str, sent: str | None) -> None:
    monkeypatch.setattr(type(LINKS["Qwen"]), "reach", lambda link: (
        Endpoint("http://x/v1"), {"a-qwen": Known(0, has)}))
    end.turns = [ANSWER]
    ask(work, role(effort=wanted))
    assert end.asked[0].get("reasoning_effort") == sent and end.logins == [None]
    assert (f"has no {wanted} effort" in logged(work)) == (sent not in (None, wanted))
    assert f"Asking a-qwen at x with {sent or 'no'} effort{'' if sent else ' set'}]" in logged(work)


@pytest.mark.parametrize("count, thoughts, says", [
    ({"completion_tokens_details": {"reasoning_tokens": 30}}, "secret " * 9, "30 tokens, in 1 of 2 turns"),
    ({"completion_tokens_details": {"reasoning_tokens": 30}}, "", "30 tokens, in 1 of 2 turns"),
    ({}, "secret " * 40, "about 70 tokens, in 1 of 2 turns. The endpoint sent it but didn't count it"),
    ({}, "", "the endpoint reported none, in 2 turns")])
def test_the_log_says_how_much_thinking_there_was_and_never_what(
        end: Pretend, work: Path, count: dict[str, Any], thoughts: str, says: str) -> None:
    more: dict[str, Any] = {"reasoning_content": thoughts} if thoughts else {}
    end.turns = [reply(call("list_files"), usage={"completion_tokens": 40, **count}, **more), ANSWER]
    ask(work)
    assert f"Thinking by the Coder: {says}]" in logged(work) and "secret" not in logged(work)


def test_a_reason_is_logged_once_for_all_its_changes(
        end: Pretend, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trees = iter(["0", "1", "2"])
    monkeypatch.setattr("samples.cli.bounded_team.worklog.tree_id", lambda folder: next(trees))
    monkeypatch.setattr("samples.cli.bounded_team.worklog.difference", lambda folder, old, new: (
        f"diff --git a/a b/a\n--- a/a{new}\n+++ b/a{new}\n@@ -1 +1 @@\n+x"))
    end.turns = [reply(call("write_file", 0, path="a1", text="x"), call("write_file", 1, path="a2", text="x"),
                       text="Because of this."), ANSWER]
    ask(work)
    assert logged(work).count("SAYS: Because of this.") == 1
    assert "EDIT: a1" in logged(work) and "EDIT: a2" in logged(work)


def test_the_log_says_which_model_answered(end: Pretend, work: Path) -> None:
    end.turns = [[{"model": "a-qwen"}, *reply(call("list_files"))], [{"model": "b"}, *ANSWER]]
    ask(work)
    assert logged(work).count("The endpoint says a-qwen is answering]") == 1
    assert "The endpoint says b is answering. a-qwen was asked for" in logged(work)


# -- what a model gets wrong --------------------------------------------------------- #

def test_it_is_told_what_it_got_wrong_and_can_put_it_right(end: Pretend, work: Path) -> None:
    end.turns = [
        reply(call("run_shell", command="rm -rf /")),
        reply(call("write_file", path="../out.txt", text="x")),
        reply({"index": 0, "id": "c", "function": {"name": "write_file", "arguments": '{"path": "a'}},
              ended="length"),
        reply({"index": 0, "id": "d", "function": {"name": "give_answer", "arguments": "nope"}}),
        ANSWER]
    assert ask(work) == {"answer": "42"}
    shell, out, cut, answer = end.told(4)
    assert "no tool called run_shell" in shell and "outside your folder" in out
    assert "smaller parts" in cut and "isn't a JSON object" in answer
    assert not (work.parent / "out.txt").exists()
    assert "FAILED: run_shell" in logged(work)


def test_an_answer_given_with_work_that_failed_is_not_taken(end: Pretend, work: Path) -> None:
    end.turns = [reply(call("give_answer", 0, answer="done"),
                       call("edit_file", 1, path="a.txt", old="nope", new="x")), ANSWER]
    assert ask(work) == {"answer": "42"}
    assert any("Not taken" in one for one in end.told(1))


@pytest.mark.parametrize("given, says", [
    # What Qwen once put in a box that should have been empty, at the end of a good job.
    ({"answer": "</parameter>\n<parameter =conflict>"}, "answer has pieces of the tool call"),
    ({"answer": "All done.\n</parameter>\n"}, "answer has pieces of the tool call"),
    ({"answer": "ok", "more": [{"x": "<tool_call>"}]}, "more has pieces of the tool call"),
    ({"other": "x"}, "answer is missing")])
def test_an_answer_with_scraps_or_gaps_is_asked_for_again(
        end: Pretend, work: Path, given: dict[str, Any], says: str) -> None:
    end.turns = [reply(call("give_answer", **given)), ANSWER]
    assert ask(work) == {"answer": "42"}
    assert says in end.told(1)[0] and f"FAILED: give_answer: {says}" in logged(work)


@pytest.mark.parametrize("said", ["", "It reads <parameter> tags, then stops.", "a < b", "<b>x</b>"])
def test_an_answer_that_only_speaks_of_tags_is_taken(end: Pretend, work: Path, said: str) -> None:
    end.turns = [reply(call("give_answer", answer=said))]
    assert ask(work) == {"answer": said}


def test_a_reader_cannot_write(end: Pretend, work: Path) -> None:
    end.turns = [reply(call("write_file", path="a.txt", text="x")), ANSWER]
    ask(work, role(LOOKS))
    assert "no tool called write_file" in end.told(1)[0]
    assert (work / "a.txt").read_text(encoding="utf-8") == "hello\n"


def test_an_answer_that_is_only_said_is_taken_and_no_answer_is_asked_for(
        end: Pretend, work: Path) -> None:
    end.turns = [reply(text="Well.", ended="stop"), reply(text='So: {"answer": "7"}', ended="stop")]
    assert ask(work) == {"answer": "7"}
    assert "ended without an answer" in end.asked[1]["messages"][-1]["content"]
    end.turns = [reply(text="Hm.", ended="stop") for _ in range(3)]
    with pytest.raises(AgentStopped, match="a setting that turns tool calls on"):
        ask(work)


def test_going_round_in_circles_ends(end: Pretend, work: Path) -> None:
    end.turns = [reply(call("read_file", path="a.txt")) for _ in range(9)]
    with pytest.raises(AgentStopped, match="kept doing the same thing: read_file"):
        ask(work)
    assert len(end.asked) == 4


# -- what an endpoint gets wrong ------------------------------------------------------ #

@pytest.mark.parametrize("trouble", [
    (503, {"error": {"message": "loading"}}), (429, {}, {"Retry-After": "0"}),
    ConnectionResetError("gone"), http.client.IncompleteRead(b""), [],
    [{"error": {"message": "it broke"}}]])
def test_a_turn_that_fails_is_asked_for_again(
        end: Pretend, work: Path, monkeypatch: pytest.MonkeyPatch, trouble: Any) -> None:
    clock = iter(range(10_000))
    monkeypatch.setattr(agentloop, "time", SimpleNamespace(
        sleep=lambda seconds: None, monotonic=lambda: next(clock) * .5))
    end.turns = [trouble, ANSWER]
    assert ask(work, role(minutes=99)) == {"answer": "42"} and "RETRYING in 2 seconds" in logged(work)
    assert end.asked[0]["messages"] == end.asked[1]["messages"]
    end.turns = [trouble] * 4
    with pytest.raises(AgentStopped, match="endpoint isn't working"):
        ask(work, role(minutes=99))


@pytest.mark.parametrize("status, says", [(401, "refused the key: no"), (403, "answered 403: no"), (404, "answered 404: no")])
def test_what_will_not_get_better_stops_at_once(
        end: Pretend, work: Path, status: int, says: str) -> None:
    end.turns = [(status, {"error": {"message": "no"}})]
    with pytest.raises(AgentStopped, match=says):
        ask(work)


@pytest.mark.parametrize("turn", [
    (401, {"error": {"message": "bad key sk-not-a-real-one"}}),
    (500, {"error": {"message": f"{'x' * 290} sk-not-a-real-one"}}),
    [{"error": {"message": "bad key sk-not-a-real-one"}}]])
def test_a_key_that_an_endpoint_repeats_is_not_told_or_logged(
        end: Pretend, work: Path, monkeypatch: pytest.MonkeyPatch, turn: Any) -> None:
    monkeypatch.setattr(type(LINKS["Qwen"]), "reach", lambda link: (
        Endpoint("http://x/v1", "sk-not-a-real-one"), {"a-qwen": Known()}))
    monkeypatch.setattr(agentloop, "_TRIES", 2)
    clock = itertools.count()
    monkeypatch.setattr(agentloop, "time", SimpleNamespace(
        sleep=lambda seconds: None, monotonic=lambda: next(clock) * .5))
    end.turns = [turn, turn]
    with pytest.raises(AgentStopped) as stopped:
        ask(work)
    assert "[key]" in str(stopped.value) and "sk-" not in str(stopped.value) + logged(work)


@pytest.mark.parametrize("wait, says", [
    ("121", "2 minutes"), ("3929", "1 hour"), ("90000", "1 day"), ("200000", "2 days")])
def test_a_limit_that_is_used_up_is_not_waited_for(
        end: Pretend, work: Path, wait: str, says: str) -> None:
    end.turns = [(429, {"error": {"message": "limit reached"}}, {"Retry-After": wait})]
    with pytest.raises(AgentStopped, match=f"won't answer for another {says}: limit reached"):
        ask(work)
    assert len(end.asked) == 1 and "RETRYING" not in logged(work)


def test_the_oldest_reading_makes_room(end: Pretend, work: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(5):
        (work / f"{number}.txt").write_text(f"{number}" * 6000, encoding="utf-8")
    monkeypatch.setattr(type(LINKS["Qwen"]), "reach", lambda link: (
        Endpoint("http://x/v1"), {"a-qwen": Known(9000)}))
    end.turns = [*(reply(call("read_file", path=f"{number}.txt")) for number in range(5)), ANSWER]
    ask(work)
    told = end.told(5)
    assert told[0] == agentloop._LEFT_OUT and told[-1] == "1\t" + "4" * 6000
    assert end.asked[5]["messages"][1]["content"] == "Do it"  # never its job


def test_an_endpoint_that_says_it_is_too_much_gets_less_once(end: Pretend, work: Path) -> None:
    (work / "long.txt").write_text("x" * 6000, encoding="utf-8")
    full = (400, {"error": {"message": "exceeds the maximum context length"}})
    end.turns = [*(reply(call("read_file", path="long.txt", first=1, lines=n)) for n in (1, 2, 3)),
                 full, ANSWER]
    assert ask(work) == {"answer": "42"}
    assert end.told(3)[0].startswith("1\tx") and end.told(4)[0] == agentloop._LEFT_OUT
    end.turns = [full]
    with pytest.raises(AgentStopped, match="more than a-qwen can read at once"):
        ask(work)


# -- being stopped --------------------------------------------------------------------- #

def _thinking(end: Pretend, at_work: threading.Event) -> Callable[[], Exception]:
    def think() -> Exception:
        at_work.set()
        assert end.hung_up.wait(30)  # nothing comes until the line is closed
        return ConnectionResetError("closed")
    return think


def test_a_call_that_runs_past_its_minutes_hangs_up(end: Pretend, work: Path) -> None:
    end.turns = [_thinking(end, threading.Event())]
    with pytest.raises(AgentStopped, match="ran past its 0.001 minutes"):
        ask(work, role(minutes=.001))
    assert end.hung_up.is_set()


def test_being_told_to_stop_ends_the_agents_on_other_threads(end: Pretend, work: Path) -> None:
    at_work = threading.Event()
    end.turns = [_thinking(end, at_work)]

    class Told:
        """Someone presses Ctrl+C once the agent is at work."""

        def check(self) -> None:
            if at_work.is_set():
                raise KeyboardInterrupt

    with ThreadPoolExecutor() as pool:
        going = pool.submit(ask, work)
        with pytest.raises(KeyboardInterrupt):
            wait_for([going], cast(StopSignals, Told()))
        with pytest.raises(AgentStopped, match="was stopped"):
            going.result()
    assert end.hung_up.is_set() and not agent._working


def test_what_was_used_before_it_stopped_still_counts(end: Pretend, work: Path) -> None:
    end.turns = [reply(call("list_files"), usage={"prompt_tokens": 9, "completion_tokens": 1}),
                 (401, {})]
    results: list[dict[str, Any]] = []
    with pytest.raises(AgentStopped):
        ask(work, results=results)
    assert results[0]["usage"]["input_tokens"] == 9


def test_a_model_that_cannot_be_reached_stops_the_call(
        end: Pretend, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(AgentStopped, match="Qwen has no model called other: it has a-qwen"):
        ask(work, role(model="other"))

    def unreachable(link: object) -> None:
        raise LinkError("Nothing answers.")

    monkeypatch.setattr(type(LINKS["Qwen"]), "reach", unreachable)
    with pytest.raises(AgentStopped, match="can't reach its model: Nothing answers"):
        ask(work)
    assert end.asked == []


@pytest.mark.parametrize("url, proxies, host, port, path", [
    ("http://localhost:1/v1/x", {}, "localhost", 1, "/v1/x"),
    ("https://api.example/x", {}, "api.example", 443, "/x"),
    ("http://far.example/x", {"http": "http://proxy:8"}, "proxy", 8, "http://far.example/x"),
    ("https://far.example/x", {"https": "proxy:8"}, "proxy", 8, "/x"),
    # What is on this computer is asked directly, whatever the proxy is for.
    ("http://127.0.0.1:1/v1/x", {"http": "http://proxy:8"}, "127.0.0.1", 1, "/v1/x"),
    ("http://localhost:1/v1/x", {"http": "http://proxy:8"}, "localhost", 1, "/v1/x"),
    ("http://[::1]:1/v1/x", {"http": "http://proxy:8"}, "::1", 1, "/v1/x"),
    ("https://localhost:1/v1/x", {"https": "http://proxy:8"}, "localhost", 1, "/v1/x")])
def test_the_line_goes_through_a_proxy_if_there_is_one(
        monkeypatch: pytest.MonkeyPatch, url: str, proxies: dict[str, str], host: str, port: int,
        path: str) -> None:
    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda name: False)
    line, asked = agentloop._line_to(url)
    assert (line.host, line.port, asked) == (host, port, path)
    assert isinstance(line, http.client.HTTPSConnection) == url.startswith("https")
    tunnelled = host == "proxy" and url.startswith("https")
    assert vars(line)["_tunnel_host"] == ("far.example" if tunnelled else None)
