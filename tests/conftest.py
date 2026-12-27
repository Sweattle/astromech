from __future__ import annotations

import platform
import sys
from collections.abc import Iterator

import pytest

from tests.doubles import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


# What the running test did that only a test marked `io` may do.
_io: list[str] = []


def _note_io(event: str, args: tuple[object, ...]) -> None:
    if event in ("subprocess.Popen", "_winapi.CreateProcess", "os.posix_spawn", "os.fork",
                 "os.system"):
        _io.append("started a program")
    elif event in ("socket.connect", "socket.bind", "socket.getaddrinfo"):
        # Not a test's doing: on Windows every asyncio loop connects a pair of sockets
        # to itself, and urllib3 tries out IPv6 when it is first imported.
        caller = sys._getframe(1).f_code.co_name
        if "socketpair" not in caller and caller != "_has_ipv6":
            _io.append("used the network")


# On Linux the first look at the platform starts `uname`, and importing an Azure package
# takes one. Python remembers the answer, so take it now, before any test can be blamed.
platform.platform()
sys.addaudithook(_note_io)


@pytest.fixture(autouse=True)
def io_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    """Keep `pytest -m "not io"` fast: a test that starts a program or uses the
    network must be marked `io`. A local SQLite file is fine without."""
    _io.clear()
    yield
    if _io and request.node.get_closest_marker("io") is None:
        pytest.fail(f"this test {_io[0]}, so mark it @pytest.mark.io", pytrace=False)


# A personal (non-work) account for the az guard. The tenant id is made up.
PERSONAL_TENANT = "11111111-2222-3333-4444-555555555555"
PERSONAL_ACCOUNT = {
    "tenantId": PERSONAL_TENANT,
    "name": "Pay-As-You-Go",
    "user": {"name": "someone@outlook.com", "type": "user"},
}


@pytest.fixture(autouse=True)
def az_account(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Stand in for `az account show` in every test, so no test ever runs the
    real az (which may be signed in to a work account on this machine).

    The az guard sees PERSONAL_ACCOUNT by default. A test can change what it
    sees by changing the returned dict: put a new account under "account", or
    set "fail" to an error message to make `az account show` fail.
    """
    import json

    import astromech.azguard

    seen: dict[str, object] = {"account": dict(PERSONAL_ACCOUNT), "fail": None,
                               "calls": 0}

    def fake_run(args, environ):  # type: ignore[no-untyped-def]
        calls = seen["calls"]
        assert isinstance(calls, int)
        seen["calls"] = calls + 1
        # Only `az account show` may reach here; anything else is a bug.
        assert list(args)[:2] == ["account", "show"], args
        if seen["fail"]:
            return 1, "", str(seen["fail"])
        return 0, json.dumps(seen["account"]), ""

    monkeypatch.setattr(astromech.azguard, "_run_az", fake_run)
    return seen
