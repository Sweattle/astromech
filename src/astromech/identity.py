"""Credential seam for Azure sign-in.

Two production credentials, both secret-free, and deliberately **not**
`DefaultAzureCredential` (no secret, certificate, environment, or interactive
fallbacks): the worker's own managed identity, and an Azure DevOps service
connection's identity by workload identity federation. `resolve_credential` is
the single indirection so tests and callers can inject their own factory.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from azure.core.credentials import TokenCredential
from azure.identity import AzurePipelinesCredential, ManagedIdentityCredential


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


def resolve_credential(factory: CredentialFactory) -> TokenCredential:
    """Single indirection point so tests and callers inject a fake/real factory."""
    return factory()
