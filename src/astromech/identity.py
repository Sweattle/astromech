"""Credential seam for Azure sign-in.

Three production credentials, all secret-free, and deliberately **not**
`DefaultAzureCredential` (no secret, certificate, environment, or interactive
fallbacks): the worker's own managed identity, an Azure DevOps service
connection's identity by workload identity federation, and an app registration
signed in from GitHub Actions by workload identity federation. `resolve_credential` is
the single indirection so tests and callers can inject their own factory.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

import json
import urllib.parse
import urllib.request
from collections.abc import Callable

from azure.core.credentials import TokenCredential
from azure.identity import (
    AzurePipelinesCredential,
    ClientAssertionCredential,
    ManagedIdentityCredential,
)


class CredentialFactory(Protocol):
    """A zero-arg callable that returns a `TokenCredential`."""

    def __call__(self) -> TokenCredential: ...


def managed_identity_credential(*, client_id: str | None = None) -> TokenCredential:
    """Managed-identity ONLY. Deliberately NOT DefaultAzureCredential — that chain
    keeps EnvironmentCredential (client-secret / client-cert via env vars) and other
    fallbacks live even with interactive browser excluded. On the worker the only
    acceptable identity is the managed identity: no client secret, no cert in the
    pipeline, no interactive login, no secrets on disk."""
    return ManagedIdentityCredential(client_id=client_id)


# Set by the Azure DevOps AzureCLI@2 / AzurePowerShell@5 tasks for a service
# connection that uses workload identity federation. SYSTEM_ACCESSTOKEN is not
# set by default: the pipeline must map it (env: SYSTEM_ACCESSTOKEN: $(System.AccessToken)).
PIPELINE_ENV_VARS = (
    "AZURESUBSCRIPTION_TENANT_ID",
    "AZURESUBSCRIPTION_CLIENT_ID",
    "AZURESUBSCRIPTION_SERVICE_CONNECTION_ID",
    "SYSTEM_ACCESSTOKEN",
)


def azure_pipelines_credential(environ: Mapping[str, str]) -> TokenCredential:
    """The Azure DevOps service connection's own identity, by workload identity
    federation: no client secret or certificate anywhere. Reads the values the
    pipeline task exposes (see `PIPELINE_ENV_VARS`).

    Raises:
        ValueError: If any of those values is missing, naming which.
    """
    missing = [name for name in PIPELINE_ENV_VARS if not environ.get(name)]
    if missing:
        raise ValueError(
            "the azure-pipelines credential needs these environment variables: "
            + ", ".join(missing)
            + " (run inside an AzureCLI@2 task with a workload-identity service "
            "connection, and map SYSTEM_ACCESSTOKEN: $(System.AccessToken))"
        )
    return AzurePipelinesCredential(
        tenant_id=environ["AZURESUBSCRIPTION_TENANT_ID"],
        client_id=environ["AZURESUBSCRIPTION_CLIENT_ID"],
        service_connection_id=environ["AZURESUBSCRIPTION_SERVICE_CONNECTION_ID"],
        system_access_token=environ["SYSTEM_ACCESSTOKEN"],
    )


# GitHub sets the two ACTIONS_ID_TOKEN_* values only in a job that has
# `permissions: id-token: write`. AZURE_TENANT_ID and AZURE_CLIENT_ID are the
# app registration (or user-assigned identity) whose federated credential
# trusts this repository; they are the same names azure/login reads.
GITHUB_ENV_VARS = (
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
)

# The audience Entra ID expects on a federated token.
GITHUB_AUDIENCE = "api://AzureADTokenExchange"


def github_oidc_token_reader(environ: Mapping[str, str]) -> Callable[[], str]:
    """A function that asks GitHub for a fresh OIDC token for this job.

    The token says which repository, branch or environment the job runs in;
    Entra ID trades it for an Azure token only if a federated credential on the
    app matches that. Each call asks again, because GitHub's tokens are short
    lived and Azure asks for a new one whenever its own token runs out.
    """
    url = environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    # The request URL already has a query string, so add the audience to it.
    sep = "&" if "?" in url else "?"
    url = f"{url}{sep}audience={urllib.parse.quote(GITHUB_AUDIENCE)}"
    bearer = environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]

    def read() -> str:
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}"})
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 (GitHub's own URL)
            return str(json.load(response)["value"])

    return read


def github_actions_credential(environ: Mapping[str, str]) -> TokenCredential:
    """An app registration's identity, signed in from a GitHub Actions job by
    workload identity federation: no client secret or certificate anywhere.

    Raises:
        ValueError: If any value in `GITHUB_ENV_VARS` is missing, naming which.
    """
    missing = [name for name in GITHUB_ENV_VARS if not environ.get(name)]
    if missing:
        raise ValueError(
            "the github-actions credential needs these environment variables: "
            + ", ".join(missing)
            + " (give the job `permissions: id-token: write` and set AZURE_TENANT_ID "
            "and AZURE_CLIENT_ID to the app whose federated credential trusts this repo)"
        )
    return ClientAssertionCredential(
        tenant_id=environ["AZURE_TENANT_ID"],
        client_id=environ["AZURE_CLIENT_ID"],
        func=github_oidc_token_reader(environ),
    )


def resolve_credential(factory: CredentialFactory) -> TokenCredential:
    """Single indirection point so tests and callers inject a fake/real factory."""
    return factory()
