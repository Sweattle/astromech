from __future__ import annotations

import pytest

from tests.doubles import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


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
