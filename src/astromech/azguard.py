"""Refuse to run Azure CLI work unless `az` is signed in to an allowed account.

Astromech is a personal project, but the machine it is developed on may have
the Azure CLI signed in to a work account. A sample or script stage that calls
``az`` would then act on work Azure. This guard stops that: before an
az-using script runs, it asks ``az account show`` who az is signed in as and
refuses unless the account is allowed.

``az account show`` only reads az's local sign-in cache (azureProfile.json).
It does not call Azure, change anything, or touch the sign-in.

The rules, in order (the first that matches refuses):

1. az must be installed, signed in, and print an account we can read. If the
   guard cannot tell whose account it is, nothing runs ("fail closed").
2. The tenant must not be on the block list. The Microsoft corporate tenant is
   always on it; add more with ``ASTROMECH_AZ_BLOCK_TENANTS``.
3. The user name must not end in a blocked domain. ``@microsoft.com`` is always
   blocked; add more with ``ASTROMECH_AZ_BLOCK_DOMAINS``.
4. If an allow list is set (``ASTROMECH_AZ_ALLOW_TENANTS``), the tenant must
   be on it. With an allow list, only the tenants you name can be used.

Lists are separated by commas, spaces or semicolons. Tenant ids are compared
in lower case.

Use it from code with `check_az_account`, from a `ScriptStage` with
``needs_az=True``, or by hand::

    python -m astromech.azguard

which prints who az is signed in as and whether the guard allows it (exit 0
allowed, 1 refused).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from .operations import PreIssuanceFailure

# The Microsoft corporate tenant ("microsoft.onmicrosoft.com"). Always blocked:
# nothing in this repo may ever act on it.
MICROSOFT_CORP_TENANT = "72f988bf-86f1-41af-91ab-2d7cd011db47"
# User names in these domains are work accounts, whatever the tenant.
BLOCKED_DOMAINS = ("microsoft.com",)

# Environment variables that extend the built-in lists.
BLOCK_TENANTS_VAR = "ASTROMECH_AZ_BLOCK_TENANTS"
BLOCK_DOMAINS_VAR = "ASTROMECH_AZ_BLOCK_DOMAINS"
ALLOW_TENANTS_VAR = "ASTROMECH_AZ_ALLOW_TENANTS"

# `az account show` reads a local file, so it should be quick. On Windows az
# is a Python program and can take a few seconds to start, so allow 60s.
_AZ_TIMEOUT_SECONDS = 60.0

# Runs a command and returns (exit code, stdout, stderr). Tests swap in a fake
# so the real az is never called.
AzRunner = Callable[[Sequence[str], Mapping[str, str]], "tuple[int, str, str]"]


class AzAccountRefused(PreIssuanceFailure):
    """az is not signed in to an allowed account, so nothing was run.

    A `PreIssuanceFailure`: the Runner records the stage as "rejected before
    anything started (safe to re-run)", so after switching accounts the same
    run can simply be run again.
    """


@dataclass(frozen=True)
class AzAccount:
    """Who `az account show` says az is signed in as."""

    tenant_id: str
    user_name: str
    user_type: str  # "user" or "servicePrincipal"
    subscription: str  # the default subscription's name, for messages


@dataclass(frozen=True)
class AzGuardPolicy:
    """Which accounts the guard allows. Built from the environment by `from_env`."""

    # Tenants that are always refused (lower case).
    blocked_tenants: frozenset[str] = frozenset({MICROSOFT_CORP_TENANT})
    # User-name domains that are always refused (lower case, no "@").
    blocked_domains: frozenset[str] = frozenset(BLOCKED_DOMAINS)
    # If not empty, only these tenants are allowed (lower case).
    allowed_tenants: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> AzGuardPolicy:
        """The built-in lists plus whatever the environment adds.

        The environment can only add to the block lists, never take the
        Microsoft tenant or domain off them.
        """
        environ = os.environ if environ is None else environ
        return cls(
            blocked_tenants=frozenset({MICROSOFT_CORP_TENANT})
            | _split(environ.get(BLOCK_TENANTS_VAR)),
            blocked_domains=frozenset(BLOCKED_DOMAINS)
            | {d.lstrip("@") for d in _split(environ.get(BLOCK_DOMAINS_VAR))},
            allowed_tenants=_split(environ.get(ALLOW_TENANTS_VAR)),
        )

    def refusal(self, account: AzAccount) -> str | None:
        """Why `account` is refused, or None if it is allowed."""
        tenant = account.tenant_id.strip().lower()
        user = account.user_name.strip().lower()
        who = f"{account.user_name or '(no user)'} in tenant {account.tenant_id}"
        # An empty tenant means we cannot tell where az points: fail closed.
        if not tenant:
            return "az account show gave no tenant id, so the account is unknown"
        if tenant == MICROSOFT_CORP_TENANT:
            return f"az is signed in to the Microsoft corporate tenant ({who})"
        if tenant in self.blocked_tenants:
            return f"az is signed in to a blocked tenant ({who}; see {BLOCK_TENANTS_VAR})"
        # Compare the part after the last "@", so "x@corp.microsoft.com" is not
        # mistaken for a microsoft.com account, but "x@microsoft.com" is caught.
        domain = user.rsplit("@", 1)[1] if "@" in user else ""
        if domain in self.blocked_domains:
            return f"az is signed in as a work account ({who})"
        # With an allow list, anything not on it is refused.
        if self.allowed_tenants and tenant not in self.allowed_tenants:
            return (f"tenant {account.tenant_id} is not on the allow list "
                    f"{ALLOW_TENANTS_VAR} ({who})")
        return None


def read_az_account(
    *, environ: Mapping[str, str] | None = None, run: AzRunner | None = None,
) -> AzAccount:
    """Ask `az account show` who az is signed in as.

    `environ` is the environment az runs with: pass the one the script will
    get, so that an ``AZURE_CONFIG_DIR`` set for the script is the one checked.

    Raises:
        AzAccountRefused: If az is missing, not signed in, or prints something
            that is not an account.
    """
    environ = dict(os.environ if environ is None else environ)
    run = run or _run_az
    try:
        code, out, err = run(["account", "show", "--output", "json"], environ)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AzAccountRefused(f"could not run az to check the account: {exc}") from None
    if code != 0:
        # Usually "Please run 'az login' to setup account."
        detail = err.strip().splitlines()[-1] if err.strip() else f"exit {code}"
        raise AzAccountRefused(f"az account show failed, so the account is unknown: {detail}")
    try:
        data = json.loads(out)
        user = data.get("user") or {}
        return AzAccount(
            tenant_id=str(data.get("tenantId") or ""),
            user_name=str(user.get("name") or ""),
            user_type=str(user.get("type") or ""),
            subscription=str(data.get("name") or ""),
        )
    except (ValueError, AttributeError) as exc:
        raise AzAccountRefused(f"az account show printed something unreadable: {exc}") from None


def check_az_account(
    *,
    environ: Mapping[str, str] | None = None,
    policy: AzGuardPolicy | None = None,
    run: AzRunner | None = None,
) -> AzAccount:
    """Return az's account if the guard allows it; raise `AzAccountRefused` if not."""
    environ = os.environ if environ is None else environ
    policy = policy or AzGuardPolicy.from_env(environ)
    account = read_az_account(environ=environ, run=run)
    reason = policy.refusal(account)
    if reason is not None:
        # Say what to do, not just what is wrong. Nothing here signs anyone out.
        raise AzAccountRefused(
            f"{reason}. Astromech will not run az work on this account. Sign az "
            f"in to a personal account (az login --tenant <personal tenant>), or "
            f"set AZURE_CONFIG_DIR to a folder signed in to one, then run again.")
    return account


def _split(value: str | None) -> frozenset[str]:
    """Split a comma, space or semicolon separated list into lower-case items."""
    return frozenset(p.lower() for p in re.split(r"[,;\s]+", value or "") if p)


def _run_az(args: Sequence[str], environ: Mapping[str, str]) -> tuple[int, str, str]:
    """Run az for real. On Windows az is az.cmd, which shutil.which finds."""
    az = shutil.which("az", path=environ.get("PATH"))
    if az is None:
        raise OSError("az was not found on PATH")
    proc = subprocess.run(
        [az, *args], shell=False, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", env=dict(environ),
        timeout=_AZ_TIMEOUT_SECONDS,
    )
    return proc.returncode, proc.stdout, proc.stderr


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m astromech.azguard`: say whether az work would be allowed."""
    del argv  # no options
    try:
        account = check_az_account()
    except AzAccountRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    print(f"allowed: {account.user_name} ({account.user_type}) in tenant "
          f"{account.tenant_id}, subscription {account.subscription!r}")
    return 0


__all__ = [
    "ALLOW_TENANTS_VAR",
    "BLOCK_DOMAINS_VAR",
    "BLOCK_TENANTS_VAR",
    "MICROSOFT_CORP_TENANT",
    "AzAccount",
    "AzAccountRefused",
    "AzGuardPolicy",
    "check_az_account",
    "read_az_account",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
