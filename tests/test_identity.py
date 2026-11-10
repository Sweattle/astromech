from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from azure.core.credentials import AccessToken
from azure.identity import ManagedIdentityCredential

from astromech.identity import (
    CredentialFactory,
    managed_identity_credential,
    resolve_credential,
)


class FakeCredential:
    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        expires = int(datetime(2026, 7, 21, 13, 0, tzinfo=timezone.utc).timestamp())
        return AccessToken("fake-token", expires)


def test_resolve_credential_uses_injected_factory() -> None:
    marker = FakeCredential()

    def factory() -> FakeCredential:
        return marker

    assert resolve_credential(factory) is marker


def test_credential_factory_is_a_structural_protocol() -> None:
    # A zero-arg callable returning a credential satisfies the protocol.
    def factory() -> FakeCredential:
        return FakeCredential()

    typed: CredentialFactory = factory
    assert typed() is not None


def test_managed_identity_credential_default_is_managed_identity_only() -> None:
    # Guards the managed-identity-only security contract: the default MUST be ManagedIdentityCredential,
    # never DefaultAzureCredential (whose chain keeps the client-secret / env fallback
    # live). Construction is offline — no token is fetched until get_token — so this
    # needs no live Azure. A regression swapping the default would otherwise pass silently.
    assert isinstance(managed_identity_credential(), ManagedIdentityCredential)
    assert isinstance(
        managed_identity_credential(client_id="fake-client-id"),
        ManagedIdentityCredential,
    )
