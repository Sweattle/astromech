"""How a droid that works through any endpoint is connected. The endpoints are pretend, and
none of the models come with Astromech: that is much of the point."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import os
import ssl
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from typing import Any

import pytest

from astromech import connections
from samples.cli.bounded_team.contract import _NOTES
from samples.cli.bounded_team.endpoint import (
    DROIDS,
    LINKS,
    Endpoint,
    Known,
    LinkError,
    not_ready,
    real_effort,
    unknown_models,
)
from samples.cli.bounded_team.roles import CREWS, crew
from samples.cli.bounded_team.vendors import VENDORS

QWEN = LINKS["Qwen"]
HOME = "http://localhost:11434/v1"
AWAY = "https://elsewhere.example/v1"


class Pretend:
    """Endpoints, where every opener of `urllib.request` ends up, with a proxy or without.
    What each says to /models, or how it fails."""

    def __init__(self) -> None:
        self.says: dict[str, Any] = {}
        self.keys: list[str | None] = []
        self.body = b"error code:\n1010"  # of a failure

    def open(self, request: urllib.request.Request, data: None = None,
             timeout: float | None = None) -> io.BytesIO:
        assert timeout  # one that never answers mustn't hold the panel up
        headers = dict(request.header_items())
        assert headers["User-agent"].startswith("Astromech/")  # some turn Python's own away
        self.keys.append(headers.get("Authorization"))
        said = self.says.get(request.full_url.removesuffix("/models"),
                             urllib.error.URLError("connection refused"))
        if isinstance(said, int):
            raise urllib.error.HTTPError(request.full_url, said, "No", email.message.Message(),
                                         io.BytesIO(self.body))
        if isinstance(said, Exception):
            raise said
        return io.BytesIO(said if isinstance(said, bytes) else json.dumps(said).encode())


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> Pretend:
    made = Pretend()
    monkeypatch.setattr(urllib.request.OpenerDirector, "open",
                        lambda opener, *given, **more: made.open(*given, **more))
    return made


@pytest.fixture
def file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "droid-connections.json"
    monkeypatch.setenv(connections.FILE_ENV, str(path))
    return path


def models(*names: str, **more: Any) -> dict[str, Any]:
    return {"object": "list", "data": [{"id": name, "object": "model", **more} for name in names]}


def boxes(link: Any) -> dict[str, Any]:
    return {box.name: box for box in link.boxes}


def test_nothing_is_assumed_before_it_is_connected(endpoints: Pretend, file: Path) -> None:
    for name, droid in DROIDS.items():
        link = LINKS[name].show()
        assert not link.on and link.models == () and "Give it an endpoint" in link.says
        assert {one: box.value for one, box in boxes(link).items()} == {
            "endpoint": droid.endpoint, "key": ""}
        assert not_ready(name).startswith(f"{droid.title} isn't connected. Give it an endpoint")
        assert {role.model for role in (CREWS[name].planner, *CREWS[name].team)} == {""}
        assert VENDORS[name] and "your code leaves it" in " ".join(_NOTES[name])
    assert endpoints.keys == []


def test_one_model_is_used_and_of_several_one_has_to_be_picked(
        endpoints: Pretend, file: Path) -> None:
    endpoints.says[HOME] = models("only", context_length=100_000,
                                  reasoning={"supported_efforts": ["none", "high", "low"]})
    link = QWEN.connect({"endpoint": f" {HOME}/ "})
    assert link.on and link.model == QWEN.usual() == "only" and not_ready("Qwen") == ""
    assert link.models[0].efforts == ("low", "high") and link.note == ""
    endpoints.says[HOME] = models("b", "a")
    assert "only isn't there any more. Pick one of its 2 models." in QWEN.show().says  # the one it used has gone
    endpoints.says[HOME] = models("new")  # another was loaded: nobody chose it, so it waits
    assert QWEN.show().says == "only isn't there any more. It has new now. Pick that to use it."
    endpoints.says[HOME] = models("b", "a")
    link = QWEN.connect({"endpoint": HOME})
    assert not link.on and link.brief == "Pick a model" and QWEN.usual() == ""
    assert [model.value for model in link.models] == ["a", "b"]
    assert QWEN.choose("b").on
    assert "no model called c" in QWEN.choose("c").says and QWEN.usual() == "b"
    assert QWEN.connect({"endpoint": HOME}).model == "b"  # connecting again keeps the choice
    assert unknown_models("Qwen", ["a", "z", "z"]) == ["Qwen has no model called z: it has b, a"]
    team = crew("Qwen", "coder=a:low")
    assert (team.planner.model, team.coder.model, team.coder.effort) == ("b", "a", "low")
    assert crew("DeepSeek") == CREWS["DeepSeek"]
    del endpoints.says[HOME]
    assert unknown_models("Qwen", ["z"]) == []  # nobody can say


def test_a_key_is_kept_for_its_own_endpoint_and_never_shown(
        endpoints: Pretend, file: Path) -> None:
    endpoints.says = {HOME: models("a"), AWAY: models("b")}
    link = QWEN.connect({"endpoint": HOME, "key": "sk-1"})
    assert boxes(link)["key"].kept and "sk-1" not in repr(link) + repr(Endpoint(HOME, "sk-1"))
    QWEN.connect({"endpoint": HOME, "key": ""})
    assert set(endpoints.keys) == {"Bearer sk-1"}
    endpoints.keys.clear()
    assert not boxes(QWEN.connect({"endpoint": AWAY, "key": ""}))["key"].kept
    assert set(endpoints.keys) == {None}


@pytest.mark.parametrize("before", [0, 110])  # letters. A cut at 120 would go through the key
def test_a_key_that_an_endpoint_repeats_is_not_shown(
        endpoints: Pretend, file: Path, before: int) -> None:
    key = "sk-not-a-real-one"
    endpoints.says, endpoints.body = {HOME: 403}, f"{'x' * before} {key} is wrong".encode()
    says = QWEN.connect({"endpoint": HOME, "key": key}).says
    assert "[key]" in says and "sk-" not in says


@pytest.mark.parametrize("written", ['sk-made/up"key', r'sk-made/up\"key', r'sk-made\/up\"key'])
def test_a_key_that_is_repeated_in_json_is_not_shown(written: str) -> None:
    said = Endpoint(HOME, 'sk-made/up"key').without_key(f"{written} is wrong", 100)
    assert said == "[key] is wrong"


LISTENED = ("some", "Not private", "Connected, but not private. Use https to hide your key and code.")
_OPEN = "Connected, but unprotected. Set a key on the server, then enter it here."
UNLOCKED = ("high", "No key", f"{_OPEN} Consider using https.")
SAFE = ("", "Connected", "Connected. 1 model to pick from.")


@pytest.mark.parametrize("url, key, says", [
    ("http://localhost:1/v1", "", SAFE), ("http://127.0.0.1:1/v1", "sk-1", SAFE),
    ("http://[::1]:1/v1", "sk-1", SAFE), ("https://ai.example/v1", "", SAFE),
    ("https://192.168.1.5/v1", "sk-1", SAFE),
    ("https://192.168.1.5/v1", "", ("high", "No key", _OPEN)),
    ("http://192.168.1.5:1/v1", "", UNLOCKED), ("http://gpu-box:1/v1", "", UNLOCKED),
    ("http://192.168.1.5:1/v1", "sk-1", LISTENED),
    ("http://gpu.local/v1", "sk-1", LISTENED), ("http://gpu.lan/v1", "sk-1", LISTENED),
    ("http://gpu.home.arpa/v1", "sk-1", LISTENED), ("http://gpu.internal/v1", "sk-1", LISTENED),
    ("http://gpu.tail1234.ts.net/v1", "sk-1", LISTENED), ("http://100.64.0.1/v1", "", UNLOCKED),
    ("https://gpu.tail1234.ts.net/v1", "sk-1", SAFE), ("http://100.127.255.254/v1", "sk-1", LISTENED),
    ("http://[::ffff:127.0.0.1]:1/v1", "sk-1", SAFE), ("http://0.0.0.0:1/v1", "", SAFE),
    ("http://[::]:1/v1", "", SAFE), ("http://3090box:1/v1", "sk-1", LISTENED),
    ("http://[::ffff:192.168.1.5]:1/v1", "sk-1", LISTENED)])
def test_a_line_of_ones_own_is_used_and_its_risk_is_said(
        endpoints: Pretend, file: Path, url: str, key: str, says: tuple[str, str, str]) -> None:
    endpoints.says = {url: models("a", context_length=9000)}
    link = QWEN.connect({"endpoint": url, "key": key})
    assert link.on and (link.risk, link.brief, link.says) == says


def test_what_else_is_worth_knowing_is_said_with_a_risk_and_without(
        endpoints: Pretend, file: Path) -> None:
    listed = {"data": [{"id": "a"}, {"id": "b", "api": {"messages": {}}}]}
    near = "http://192.168.1.5:1/v1"
    endpoints.says = {HOME: listed, near: listed}
    for url, key, risk in ((HOME, "", ""), (near, "sk-1", "some"), (near, "", "high")):
        connections.keep({"Qwen": {"endpoint": url, "key": key, "model": "a"}})
        link = QWEN.show()
        assert link.risk == risk and link.note == (
            "The endpoint lists 2: 1 can't be used through this address. Nothing says how much "
            "this one can read at once, so a long job could run out of room.")
    connections.keep({"Qwen": {"endpoint": near}})  # no model is in use, so none has a size
    link = QWEN.show()
    assert (link.brief, link.risk) == ("Pick a model", "")
    assert link.note == "The endpoint lists 2: 1 can't be used through this address."


@pytest.mark.parametrize("url, key", [
    ("http://ai.example/v1", ""), ("http://ai.example/v1", "sk-1"), ("http://8.8.8.8/v1", ""),
    ("http://134744072/v1", ""), ("http://localhost.example/v1", "sk-1"),
    ("http://localhost@ai.example/v1", "sk-1"), ("http://[::ffff:8.8.8.8]/v1", "sk-1"),
    ("http://100.63.255.255/v1", "sk-1"), ("http://100.128.0.1/v1", "sk-1"),
    ("http://ts.net.example/v1", "sk-1"), ("http://0x8080808/v1", "sk-1"),
    ("http://ai\u3002example/v1", "sk-1"), ("http://ai\uff0eexample/v1", "sk-1"),
    ("http://ai\uff61example/v1", "sk-1"), ("http://ai%2eexample/v1", "sk-1"),
    ("http://ai\u3002example/a.local", "sk-1"), ("http://ai%2eexample%2f.local/v1", "sk-1")])
def test_nothing_is_sent_where_others_could_read_it(
        endpoints: Pretend, file: Path, url: str, key: str) -> None:
    endpoints.says = {url: models("a")}
    assert "Use https" in QWEN.connect({"endpoint": url, "key": key}).says and not file.exists()
    connections.keep({"Qwen": {"endpoint": url, "key": key, "model": "a"}})  # by hand, say
    assert "Use https" in QWEN.show().says
    with pytest.raises(LinkError, match="Use https"):
        QWEN.reach()
    assert endpoints.keys == []  # it was never asked


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """What would leave by http, on a computer with a proxy: to which computer, and the key.
    /away/models sends whoever asks to another computer."""
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
    monkeypatch.setattr(urllib.request, "_opener", None)  # it would remember an earlier proxy
    made: list[tuple[str, str | None]] = []

    def send(handler: object, request: urllib.request.Request) -> urllib.response.addinfourl:
        made.append((request.host, request.get_header("Authorization")))
        headers, moved = email.message.Message(), "/away/" in request.full_url
        if moved:
            headers["Location"] = "http://192.168.1.5/models"
        answer = urllib.response.addinfourl(io.BytesIO(json.dumps(models("a")).encode()), headers,
                                            request.full_url, 302 if moved else 200)
        answer.msg = "OK"  # type: ignore[attr-defined]
        return answer

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", send)
    return made


@pytest.mark.parametrize("url, to", [
    ("http://127.0.0.1:1/v1", "127.0.0.1:1"), ("http://localhost:1/v1", "localhost:1"),
    ("http://[::1]:1/v1", "[::1]:1"), ("http://192.168.1.5:1/v1", "proxy.example:3128")])
def test_a_proxy_is_used_but_never_for_this_computer(
        sent: list[tuple[str, str | None]], url: str, to: str) -> None:
    Endpoint(url, "sk-1").listed()
    assert sent == [(to, "Bearer sk-1")]


def test_the_key_is_not_sent_on_when_this_computer_sends_us_elsewhere(
        sent: list[tuple[str, str | None]]) -> None:
    Endpoint("http://127.0.0.1:1/away", "sk-1").listed()
    assert sent == [("127.0.0.1:1", "Bearer sk-1"), ("192.168.1.5", None)]


def test_capitals_in_a_kept_address_change_nothing(endpoints: Pretend, file: Path) -> None:
    connections.keep({"Qwen": {"endpoint": "HTTP://ai.example/v1", "key": "sk-1", "model": "a"}})
    assert "Use https" in QWEN.show().says and endpoints.keys == []


def test_a_word_given_for_a_key_is_left_in_what_is_said(endpoints: Pretend, file: Path) -> None:
    endpoints.says, endpoints.body = {HOME: 403}, b"none of these"
    assert "none of these" in QWEN.connect({"endpoint": HOME, "key": "none"}).says


def test_a_key_that_can_not_be_sent_is_refused_and_not_shown(endpoints: Pretend, file: Path) -> None:
    endpoints.says = {HOME: models("a")}
    for key in ("sk-fake\nX", "sk-fak\u00e9"):
        link = QWEN.connect({"endpoint": HOME, "key": key})
        assert not link.on and "Copy it again" in link.says and "sk-" not in link.says
    assert endpoints.keys == [] and not file.exists()
    QWEN.connect({"endpoint": HOME, "key": " sk-fake "})
    assert set(endpoints.keys) == {"Bearer sk-fake"}


UNTRUSTED = ssl.SSLCertVerificationError(1, "certificate verify failed")
UNTRUSTED.verify_message = "self-signed certificate"


@pytest.mark.parametrize("said, key, says", [
    (401, "", "wants a key"), (401, "sk-1", "refused the key"),
    (403, "sk-1", r"turned this away (403: error code: 1010)"),
    (urllib.error.URLError("refused"), "", "Nothing answers at"),
    (urllib.error.URLError(UNTRUSTED), "", "doesn't trust the certificate of "
                                           f"{AWAY}: self-signed certificate."),
    (http.client.BadStatusLine("x"), "", "Nothing answers at"),
    (http.client.InvalidURL("port"), "", "Nothing answers at")])
def test_what_is_wrong_is_said_and_what_was_kept_stands(
        endpoints: Pretend, file: Path, said: Any, key: str, says: str) -> None:
    endpoints.says = {HOME: models("a"), AWAY: said}
    QWEN.connect({"endpoint": HOME})
    link = QWEN.connect({"endpoint": AWAY, "key": key})
    assert not link.on and says in link.says and link.models == () and "names" not in boxes(link)
    assert connections.kept("Qwen")["endpoint"] == HOME and QWEN.show().on


@pytest.mark.parametrize("url", ["", "localhost:1234", "ftp://x", "http://", "http://a b"])
def test_an_address_that_is_not_one_is_refused(endpoints: Pretend, file: Path, url: str) -> None:
    assert "should look like" in QWEN.connect({"endpoint": url}).says
    assert not file.exists() and endpoints.keys == []


@pytest.mark.parametrize("said", [404, 500, {"models": "no"}, {"data": []}, [], b"<html>"])
def test_an_endpoint_that_does_not_say_has_its_models_typed(
        endpoints: Pretend, file: Path, said: Any) -> None:
    endpoints.says[HOME] = said
    link = QWEN.connect({"endpoint": HOME})
    assert not link.on and "names" in link.says and {"names", "size"} <= set(boxes(link))
    link = QWEN.connect({"endpoint": HOME, "names": "one, two", "size": "32,768"})
    assert [model.value for model in link.models] == ["one", "two"]
    assert QWEN.reach()[1] == {"one": Known(32768), "two": Known(32768)}
    assert boxes(link)["names"].value == "one, two"  # still there to change


def test_a_model_of_unknown_size_works_and_the_risk_is_said(endpoints: Pretend, file: Path) -> None:
    endpoints.says[HOME] = models("coder")
    link = QWEN.connect({"endpoint": HOME})
    assert link.on and "run out of room" in link.note and "size" in boxes(link)
    assert "whole number" in QWEN.connect({"endpoint": HOME, "size": "big"}).says
    link = QWEN.connect({"endpoint": HOME, "size": "8192"})
    assert link.on and link.note == ""


def test_efforts_can_be_typed_for_a_model_that_does_not_say(endpoints: Pretend, file: Path) -> None:
    endpoints.says[HOME] = {"data": [
        {"id": "quiet"}, {"id": "says", "reasoning": {"supported_efforts": ["max"]}}]}
    QWEN.connect({"endpoint": HOME})
    link = QWEN.choose("quiet")
    assert boxes(link)["efforts"].value == "" and link.models[0].efforts == ()
    link = QWEN.connect({"endpoint": HOME, "efforts": "High, low"})
    assert [one.efforts for one in link.models] == [("low", "high"), ("max",)]  # its own word counts
    assert boxes(link)["efforts"].value == "low, high"
    assert "no effort called huge" in QWEN.connect({"endpoint": HOME, "efforts": "huge"}).says
    endpoints.says[HOME] = models("only", reasoning={"supported_efforts": ["low"]})
    assert "efforts" not in boxes(QWEN.connect({"endpoint": HOME}))


@pytest.mark.parametrize("said, size", [
    ({"max_model_len": 4096}, 4096), ({"meta": {"n_ctx": 8192, "n_ctx_train": 9999}}, 8192),
    ({"meta": {"n_ctx_train": 9999}}, 9999), ({"limit": {"context": 7777}}, 7777), ({"context_length": "big"}, 0), ({}, 0)])
def test_each_kind_of_server_has_its_own_word_for_the_size(
        endpoints: Pretend, said: dict[str, Any], size: int) -> None:
    endpoints.says[HOME] = models("coder", **said)
    assert Endpoint(HOME).listed().models == {"coder": Known(size)}


def test_a_service_can_say_more_of_its_models(endpoints: Pretend) -> None:
    effort = {"capabilities": {"reasoning": {"supported": True, "effort": ["none", "max", "low"]}}}
    endpoints.says[HOME] = {"data": [
        {"id": "a", **effort, "api": {"chat-completions": {}}},
        {"id": "b", "api": {"messages": {}}},  # it isn't there under this API
        {"id": "c", "capabilities": {"reasoning": True}, "api": "?"}]}
    found = Endpoint(HOME).listed()
    assert found.models == {"a": Known(0, ("low", "max")), "c": Known()} and found.unusable == 1


def test_a_contract_promises_only_the_effort_that_will_be_asked_for(
        endpoints: Pretend, file: Path) -> None:
    endpoints.says[HOME] = {"data": [
        {"id": "quiet"}, {"id": "says", "reasoning": {"supported_efforts": ["low", "high"]}}]}
    QWEN.connect({"endpoint": HOME})
    assert [real_effort("Qwen", "says", one) for one in ("high", "max", "medium", "")] == [
        "high", "high", "low", ""]
    assert real_effort("Qwen", "quiet", "high") == ""
    assert real_effort("Codex", "anything", "high") == "high"
    del endpoints.says[HOME]
    assert real_effort("Qwen", "says", "high") == "high"  # nobody can say now


def test_a_shops_long_list_shows_only_the_droids_own(endpoints: Pretend, file: Path) -> None:
    others = [f"other-{number}" for number in range(30)]
    endpoints.says[HOME] = models("big/Qwen-9", *others)
    link = QWEN.connect({"endpoint": HOME})
    assert [one.value for one in link.models] == ["big/Qwen-9"]
    assert "1 model to pick from." in link.says
    assert link.note.startswith("The endpoint lists 31: 30 aren't Qwen models.")
    endpoints.says[HOME]["data"].append({"id": "qwen-elsewhere", "api": {"messages": {}}})
    assert ("The endpoint lists 32: 1 can't be used through this address and 30 aren't Qwen models."
            in QWEN.show().note)
    endpoints.says[HOME] = models(*others)
    assert len(QWEN.show().models) == 30  # none has its name, so it can't choose for you
    endpoints.says[HOME] = models("qwen-9", "coder")
    assert len(QWEN.show().models) == 2  # a short list is someone's own


def test_a_file_that_makes_no_sense_is_said_and_left(endpoints: Pretend, file: Path) -> None:
    file.write_text("not JSON", encoding="utf-8")
    endpoints.says[HOME] = models("a")
    assert "can't be read" in QWEN.show().says and QWEN.usual() == ""
    assert "can't be read" in QWEN.connect({"endpoint": HOME}).says
    assert file.read_text(encoding="utf-8") == "not JSON"
    file.write_text("[]", encoding="utf-8")
    assert "doesn't make sense" in QWEN.show().says


def test_with_nowhere_to_keep_it_connecting_says_so(
        endpoints: Pretend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(connections.FILE_ENV, raising=False)
    endpoints.says[HOME] = models("a")
    assert "nowhere to keep this" in QWEN.connect({"endpoint": HOME}).says


def test_each_section_is_kept_apart(file: Path) -> None:
    connections.keep({"A": {"x": 1}, "B": {"y": 2}})
    connections.keep({"A": {"x": 3}})
    assert json.loads(file.read_text(encoding="utf-8")) == {"A": {"x": 3}, "B": {"y": 2}}
    assert connections.kept("C") == {}


@pytest.mark.skipif(os.name == "nt", reason="the folder's own permissions decide")
def test_only_its_owner_can_read_the_file(file: Path) -> None:
    file.write_text("{}", encoding="utf-8")
    file.chmod(0o644)
    connections.keep({"A": {}})
    assert file.stat().st_mode & 0o777 == 0o600
