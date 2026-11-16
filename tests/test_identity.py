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


# --- github-actions credential -------------------------------------------------

GITHUB_ENV = {
    "AZURE_TENANT_ID": "tenant",
    "AZURE_CLIENT_ID": "client",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.actions.example/abc?api-version=2.0",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-bearer",
}


def test_github_actions_credential_is_a_client_assertion() -> None:
    # Secret-free: the app signs in with GitHub's OIDC token, never a secret.
    # Construction is offline, so no token is fetched here.
    from azure.identity import ClientAssertionCredential

    from astromech.identity import github_actions_credential

    assert isinstance(github_actions_credential(GITHUB_ENV), ClientAssertionCredential)


def test_github_actions_credential_names_what_is_missing() -> None:
    import pytest

    from astromech.identity import github_actions_credential

    with pytest.raises(ValueError) as caught:
        github_actions_credential({"AZURE_TENANT_ID": "tenant"})
    message = str(caught.value)
    assert "AZURE_CLIENT_ID" in message
    assert "ACTIONS_ID_TOKEN_REQUEST_URL" in message
    assert "id-token: write" in message


def test_github_oidc_reader_asks_for_the_entra_audience(monkeypatch: Any) -> None:
    # The reader adds Entra ID's audience to GitHub's URL (which already has a
    # query string) and sends GitHub's request token as the bearer.
    import io
    import json
    import urllib.request

    from astromech.identity import github_oidc_token_reader

    seen: dict[str, Any] = {}

    class Response(io.BytesIO):
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *exc: object) -> None:
            self.close()

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> Response:
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return Response(json.dumps({"value": "github-jwt"}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert github_oidc_token_reader(GITHUB_ENV)() == "github-jwt"
    assert seen["url"] == (
        "https://token.actions.example/abc?api-version=2.0"
        "&audience=api%3A//AzureADTokenExchange"
    )
    assert seen["auth"] == "Bearer request-bearer"
