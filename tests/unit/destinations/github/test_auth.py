"""Unit tests for GitHubAppTokenProvider and GitHub API header helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
import responses
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from gh_migration_tool.destinations.github.auth import (
    GitHubAppTokenProvider,
    github_headers,
)


@pytest.fixture(scope="module")
def test_pem() -> str:
    """Generate a single RSA private key once per test module."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem_bytes.decode("utf-8")


class TestGitHubHeaders:
    def test_given_token_when_building_github_headers_then_returns_standard_headers(
        self,
    ) -> None:
        headers = github_headers("ghs_token_abc")

        assert headers == {
            "Authorization": "Bearer ghs_token_abc",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }


class TestGitHubAppTokenProvider:
    @responses.activate
    def test_given_valid_app_credentials_when_getting_token_then_returns_and_caches_token(
        self,
        test_pem: str,
    ) -> None:
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"token": "ghs_mock_token_123", "expires_at": "2099-01-01T00:00:00Z"},
            status=201,
        )

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
        )

        first = provider.get_token()
        second = provider.get_token()

        assert first == "ghs_mock_token_123"
        assert second == "ghs_mock_token_123"
        assert len(responses.calls) == 1

    @responses.activate
    def test_given_valid_private_key_path_when_initializing_then_loads_key_and_mints_token(
        self,
        tmp_path: Path,
        test_pem: str,
    ) -> None:
        key_file = tmp_path / "app.pem"
        key_file.write_text(test_pem, encoding="utf-8")
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"token": "ghs_from_file", "expires_at": "2099-01-01T00:00:00Z"},
            status=201,
        )

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key_path=str(key_file),
        )

        assert provider.get_token() == "ghs_from_file"

    def test_given_missing_private_key_path_when_initializing_then_raises_file_not_found(
        self,
        tmp_path: Path,
    ) -> None:
        with pytest.raises(FileNotFoundError, match="private key file not found"):
            GitHubAppTokenProvider(
                app_id="12345",
                installation_id="999",
                private_key_path=str(tmp_path / "missing.pem"),
            )

    def test_given_empty_private_key_file_when_initializing_then_raises_value_error(
        self,
        tmp_path: Path,
    ) -> None:
        key_file = tmp_path / "empty.pem"
        key_file.write_text("   \n", encoding="utf-8")

        with pytest.raises(ValueError, match="private key file is empty"):
            GitHubAppTokenProvider(
                app_id="12345",
                installation_id="999",
                private_key_path=str(key_file),
            )

    def test_given_api_error_when_getting_token_then_raises_runtime_error(
        self,
        test_pem: str,
    ) -> None:
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=401, text="Unauthorized")

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
            session=session,
        )

        with pytest.raises(RuntimeError, match="HTTP 401"):
            provider.get_token()

    @responses.activate
    def test_given_response_without_token_when_getting_token_then_raises_runtime_error(
        self,
        test_pem: str,
    ) -> None:
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"expires_at": "2099-01-01T00:00:00Z"},
            status=201,
        )

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
        )

        with pytest.raises(RuntimeError, match="did not contain 'token'"):
            provider.get_token()

    @responses.activate
    def test_given_response_without_expires_at_when_getting_token_then_caches_with_default_ttl(
        self,
        test_pem: str,
    ) -> None:
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"token": "ghs_no_expiry"},
            status=201,
        )

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
        )

        assert provider.get_token() == "ghs_no_expiry"
        assert provider.get_token() == "ghs_no_expiry"
        assert len(responses.calls) == 1

    @responses.activate
    def test_given_expired_cached_token_when_getting_token_then_refreshes_token(
        self,
        test_pem: str,
    ) -> None:
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"token": "ghs_expired", "expires_at": "2000-01-01T00:00:00Z"},
            status=201,
        )
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"token": "ghs_fresh", "expires_at": "2099-01-01T00:00:00Z"},
            status=201,
        )

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
        )

        assert provider.get_token() == "ghs_expired"
        assert provider.get_token() == "ghs_fresh"
        assert len(responses.calls) == 2

    def test_given_missing_app_id_when_initializing_then_raises_value_error(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="App ID"):
            GitHubAppTokenProvider(app_id="", installation_id="999", private_key="key")

    def test_given_missing_installation_id_when_initializing_then_raises_value_error(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="Installation ID"):
            GitHubAppTokenProvider(app_id="123", installation_id="", private_key="key")

    def test_given_missing_private_key_when_initializing_then_raises_value_error(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="private key"):
            GitHubAppTokenProvider(app_id="123", installation_id="999")

    @responses.activate
    def test_given_transient_502_when_getting_token_then_retries_and_returns_token(
        self,
        test_pem: str,
    ) -> None:
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            status=502,
        )
        responses.add(
            responses.POST,
            "https://api.github.com/app/installations/999/access_tokens",
            json={"token": "ghs_retried", "expires_at": "2099-01-01T00:00:00Z"},
            status=201,
        )

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
            timeout=15.0,
        )

        token = provider.get_token()
        assert token == "ghs_retried"
        assert len(responses.calls) == 2

    def test_given_network_timeout_when_getting_token_then_raises_runtime_error(
        self,
        test_pem: str,
    ) -> None:
        session = MagicMock()
        session.post.side_effect = requests.Timeout("timed out")

        provider = GitHubAppTokenProvider(
            app_id="12345",
            installation_id="999",
            private_key=test_pem,
            session=session,
            timeout=10.0,
        )

        with pytest.raises(RuntimeError, match="timed out"):
            provider.get_token()
        session.post.assert_called_once()
        assert session.post.call_args.kwargs["timeout"] == 10.0
