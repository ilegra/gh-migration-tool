"""Unit tests for Step 3 GitHub Setup."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
import requests
import responses

from gh_migration_tool.contracts import MigrationUnit, WaveContext
from gh_migration_tool.destinations.github.setup import (
    GitHubApiSetup,
    VerifyRepoExistsGitHubSetup,
    parse_github_owner_repo,
    update_repository_default_branch,
)
from gh_migration_tool.settings import MigrationSettings


def _context(has_token_provider: bool = True) -> WaveContext:
    provider = MagicMock()
    provider.get_token.return_value = "ghs_mock_token"
    return WaveContext(settings=MigrationSettings(), github_token_provider=provider if has_token_provider else None)


def _unit() -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        origin_url="https://dev.azure.com/org/p/_git/service-a",
        destination_url="https://github.com/my-org/service-a.git",
        teams={"devs": "push"},
        rulesets=[{"name": "protect-main", "enforcement": "active"}],
    )


class TestParseGitHubOwnerRepo:
    def test_given_ssh_url_when_parsing_owner_repo_then_extracts_owner_and_repo(self) -> None:
        owner, repo = parse_github_owner_repo("git@github.com:my-org/service-a.git")

        assert owner == "my-org"
        assert repo == "service-a"

    def test_given_invalid_destination_url_when_parsing_owner_repo_then_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Cannot parse GitHub owner/repo"):
            parse_github_owner_repo("invalid-url")


class TestVerifyRepoExistsGitHubSetup:
    @responses.activate
    def test_given_existing_repo_when_verifying_setup_then_passes(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)

        res = VerifyRepoExistsGitHubSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert "Verified" in res.message

    @responses.activate
    def test_given_missing_repo_when_verifying_setup_then_returns_failed(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", status=404)

        res = VerifyRepoExistsGitHubSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "HTTP 404" in res.message

    def test_given_missing_token_provider_when_verifying_repo_exists_then_returns_failed(self) -> None:
        res = VerifyRepoExistsGitHubSetup().setup_unit(_unit(), _context(has_token_provider=False))

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "GitHubAppTokenProvider" in res.message

    @responses.activate
    def test_given_transient_503_when_verifying_repo_exists_then_retries_and_passes(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", status=503)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)

        res = VerifyRepoExistsGitHubSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert len(responses.calls) == 2

    def test_given_network_error_when_verifying_repo_exists_then_returns_failed(self) -> None:
        session = MagicMock()
        session.get.side_effect = requests.Timeout("read timed out")

        res = VerifyRepoExistsGitHubSetup(session=session).setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "read timed out" in res.message


class TestGitHubApiSetup:
    @responses.activate
    def test_given_missing_repo_when_running_github_api_setup_then_creates_repo_teams_and_rulesets(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", status=404)
        responses.add(responses.POST, "https://api.github.com/orgs/my-org/repos", json={"name": "service-a"}, status=201)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/devs/repos/my-org/service-a", status=204)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", json=[], status=200)
        responses.add(responses.POST, "https://api.github.com/repos/my-org/service-a/rulesets", json={"id": 1, "name": "protect-main"}, status=201)

        res = GitHubApiSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is True
        assert res.missing_teams == []
        assert "my-org/service-a" in res.message

    @responses.activate
    def test_given_existing_repo_and_ruleset_when_running_github_api_setup_then_updates_idempotently(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/devs/repos/my-org/service-a", status=204)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", json=[{"id": 42, "name": "protect-main"}], status=200)
        responses.add(responses.PUT, "https://api.github.com/repos/my-org/service-a/rulesets/42", json={"id": 42, "name": "protect-main"}, status=200)

        res = GitHubApiSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert "my-org/service-a" in res.message

    @responses.activate
    def test_given_repo_create_http_422_race_when_running_github_api_setup_then_treats_as_existing_and_passes(self) -> None:
        unit = MigrationUnit(
            name="service-a", origin_url="https://bitbucket.org/org/service-a.git", destination_url="https://github.com/my-org/service-a.git"
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", status=404)
        responses.add(responses.POST, "https://api.github.com/orgs/my-org/repos", json={"message": "name already exists"}, status=422)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert "my-org/service-a" in res.message

    @responses.activate
    def test_given_repo_create_http_403_when_running_github_api_setup_then_returns_failed(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", status=404)
        responses.add(responses.POST, "https://api.github.com/orgs/my-org/repos", status=403)

        res = GitHubApiSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "HTTP 403" in res.message

    def test_given_repo_create_network_error_when_running_github_api_setup_then_returns_failed(self) -> None:
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=404)
        session.post.side_effect = requests.ConnectionError("create timed out")

        res = GitHubApiSetup(session=session).setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "create timed out" in res.message

    @responses.activate
    def test_given_repo_inspect_http_403_when_running_github_api_setup_then_returns_failed(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", status=403)

        res = GitHubApiSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "HTTP 403" in res.message

    @responses.activate
    def test_given_single_missing_team_404_when_running_github_api_setup_then_skips_team_applies_rulesets_and_logs_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://dev.azure.com/org/p/_git/service-a",
            destination_url="https://github.com/my-org/service-a.git",
            teams={"missing-team": "push"},
            rulesets=[{"name": "protect-main", "enforcement": "active"}],
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/missing-team/repos/my-org/service-a", status=404)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", json=[], status=200)
        responses.add(responses.POST, "https://api.github.com/repos/my-org/service-a/rulesets", json={"id": 1, "name": "protect-main"}, status=201)

        with caplog.at_level(logging.WARNING, logger="gh_migration_tool.destinations.github.setup"):
            res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert res.missing_teams == ["missing-team"]
        assert "missing-team" in res.message
        assert "my-org/service-a" in res.message
        assert any(c.request.method == "POST" and c.request.url == "https://api.github.com/repos/my-org/service-a/rulesets" for c in responses.calls)
        assert any(
            record.levelno == logging.WARNING and "missing-team" in record.message and "my-org/service-a" in record.message
            for record in caplog.records
        )

    @responses.activate
    def test_given_multiple_missing_teams_404_when_running_github_api_setup_then_records_all_missing_teams_and_passes(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://dev.azure.com/org/p/_git/service-a",
            destination_url="https://github.com/my-org/service-a.git",
            teams={"missing-a": "push", "missing-b": "admin"},
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/missing-a/repos/my-org/service-a", status=404)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/missing-b/repos/my-org/service-a", status=404)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert res.missing_teams == ["missing-a", "missing-b"]
        assert "missing-a, missing-b" in res.message

    @responses.activate
    def test_given_mixed_valid_and_missing_teams_when_running_github_api_setup_then_assigns_valid_teams_and_records_missing(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://dev.azure.com/org/p/_git/service-a",
            destination_url="https://github.com/my-org/service-a.git",
            teams={"missing-team": "push", "valid-team": "maintain"},
            rulesets=[{"name": "protect-main", "enforcement": "active"}],
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/missing-team/repos/my-org/service-a", status=404)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/valid-team/repos/my-org/service-a", status=204)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", json=[], status=200)
        responses.add(responses.POST, "https://api.github.com/repos/my-org/service-a/rulesets", json={"id": 1, "name": "protect-main"}, status=201)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert res.missing_teams == ["missing-team"]
        put_urls = [c.request.url for c in responses.calls if c.request.method == "PUT"]
        assert put_urls == [
            "https://api.github.com/orgs/my-org/teams/missing-team/repos/my-org/service-a",
            "https://api.github.com/orgs/my-org/teams/valid-team/repos/my-org/service-a",
        ]
        assert any(c.request.method == "POST" and c.request.url == "https://api.github.com/repos/my-org/service-a/rulesets" for c in responses.calls)

    @responses.activate
    def test_given_missing_team_followed_by_http_403_team_when_running_github_api_setup_then_fails_and_preserves_missing_teams(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://dev.azure.com/org/p/_git/service-a",
            destination_url="https://github.com/my-org/service-a.git",
            teams={"missing-team": "push", "forbidden-team": "push"},
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/missing-team/repos/my-org/service-a", status=404)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/forbidden-team/repos/my-org/service-a", status=403)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert res.missing_teams == ["missing-team"]
        assert "HTTP 403" in res.message

    @responses.activate
    def test_given_missing_team_followed_by_ruleset_failure_when_running_github_api_setup_then_fails_and_preserves_missing_teams(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://dev.azure.com/org/p/_git/service-a",
            destination_url="https://github.com/my-org/service-a.git",
            teams={"missing-team": "push"},
            rulesets=[{"name": "protect-main", "enforcement": "active"}],
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/missing-team/repos/my-org/service-a", status=404)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", json=[], status=200)
        responses.add(responses.POST, "https://api.github.com/repos/my-org/service-a/rulesets", status=422)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert res.missing_teams == ["missing-team"]
        assert "HTTP 422" in res.message

    @responses.activate
    def test_given_team_assignment_http_403_when_running_github_api_setup_then_returns_failed(self) -> None:
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PUT, "https://api.github.com/orgs/my-org/teams/devs/repos/my-org/service-a", status=403)

        res = GitHubApiSetup().setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "HTTP 403" in res.message

    def test_given_team_assignment_network_error_when_running_github_api_setup_then_returns_failed(self) -> None:
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=200)
        session.put.side_effect = requests.Timeout("team put timed out")

        res = GitHubApiSetup(session=session).setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "team put timed out" in res.message

    def test_given_missing_token_provider_when_running_setup_then_returns_failed(self) -> None:
        res = GitHubApiSetup().setup_unit(_unit(), _context(has_token_provider=False))

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "GitHubAppTokenProvider" in res.message

    def test_given_network_error_when_running_github_api_setup_then_returns_failed(self) -> None:
        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("connection refused")

        res = GitHubApiSetup(session=session).setup_unit(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "connection refused" in res.message

    @responses.activate
    def test_given_repository_settings_when_running_github_api_setup_then_patches_repo_settings(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            repository_settings={"allow_auto_merge": True, "delete_branch_on_merge": True},
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(
            responses.PATCH,
            "https://api.github.com/repos/my-org/service-a",
            json={"name": "service-a", "allow_auto_merge": True, "delete_branch_on_merge": True},
            status=200,
        )

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert "my-org/service-a" in res.message
        patch_calls = [c for c in responses.calls if c.request.method == "PATCH"]
        assert len(patch_calls) == 1
        assert patch_calls[0].request.url == "https://api.github.com/repos/my-org/service-a"
        assert patch_calls[0].request.body is not None
        assert b'"allow_auto_merge": true' in patch_calls[0].request.body
        assert b'"delete_branch_on_merge": true' in patch_calls[0].request.body

    @responses.activate
    def test_given_empty_repository_settings_when_running_github_api_setup_then_skips_patch_request(self) -> None:
        unit = MigrationUnit(
            name="service-a", origin_url="https://bitbucket.org/org/service-a.git", destination_url="https://github.com/my-org/service-a.git"
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert all(c.request.method != "PATCH" for c in responses.calls)

    @responses.activate
    def test_given_patch_repo_settings_http_422_when_running_github_api_setup_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            repository_settings={"allow_auto_merge": True},
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.PATCH, "https://api.github.com/repos/my-org/service-a", json={"message": "Validation Failed"}, status=422)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "HTTP 422" in res.message

    def test_given_patch_repo_settings_network_error_when_running_github_api_setup_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            repository_settings={"allow_auto_merge": True},
        )
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=200)
        session.patch.side_effect = requests.Timeout("patch timed out")

        res = GitHubApiSetup(session=session).setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "patch timed out" in res.message

    @responses.activate
    def test_given_ruleset_list_non_200_when_running_github_api_setup_then_creates_ruleset(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            rulesets=[{"name": "protect-main", "enforcement": "active"}],
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", status=404)
        responses.add(responses.POST, "https://api.github.com/repos/my-org/service-a/rulesets", json={"id": 1, "name": "protect-main"}, status=201)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.created is False
        assert "my-org/service-a" in res.message

    @responses.activate
    def test_given_ruleset_reconcile_http_422_when_running_github_api_setup_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            rulesets=[{"name": "protect-main", "enforcement": "active"}],
        )
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a", json={"name": "service-a"}, status=200)
        responses.add(responses.GET, "https://api.github.com/repos/my-org/service-a/rulesets", json=[], status=200)
        responses.add(responses.POST, "https://api.github.com/repos/my-org/service-a/rulesets", status=422)

        res = GitHubApiSetup().setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "HTTP 422" in res.message

    def test_given_ruleset_network_error_when_running_github_api_setup_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            rulesets=[{"name": "protect-main", "enforcement": "active"}],
        )
        session = MagicMock()
        session.get.side_effect = [MagicMock(status_code=200), requests.ConnectionError("rulesets unreachable")]

        res = GitHubApiSetup(session=session).setup_unit(unit, _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.created is False
        assert "rulesets unreachable" in res.message


class TestUpdateRepositoryDefaultBranch:
    @responses.activate
    def test_given_default_branch_when_updating_default_branch_then_patches_repo_and_succeeds(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            default_branch="master",
        )
        responses.add(responses.PATCH, "https://api.github.com/repos/my-org/service-a", json={"default_branch": "master"}, status=200)

        passed, message = update_repository_default_branch(unit, _context())

        assert passed is True
        assert message == ""
        assert len(responses.calls) == 1
        assert responses.calls[0].request.method == "PATCH"
        assert responses.calls[0].request.url == "https://api.github.com/repos/my-org/service-a"
        assert responses.calls[0].request.body == b'{"default_branch": "master"}'

    @responses.activate
    def test_given_none_default_branch_when_updating_default_branch_then_skips_http_call(self) -> None:
        unit = MigrationUnit(
            name="service-a", origin_url="https://bitbucket.org/org/service-a.git", destination_url="https://github.com/my-org/service-a.git"
        )

        passed, message = update_repository_default_branch(unit, _context())

        assert passed is True
        assert message == ""
        assert len(responses.calls) == 0

    def test_given_missing_token_provider_when_updating_default_branch_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            default_branch="master",
        )

        passed, message = update_repository_default_branch(unit, _context(has_token_provider=False))

        assert passed is False
        assert "GitHubAppTokenProvider" in message

    @responses.activate
    def test_given_http_422_with_message_when_updating_default_branch_then_returns_clear_branch_missing_error(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            default_branch="missing-branch",
        )
        responses.add(responses.PATCH, "https://api.github.com/repos/my-org/service-a", json={"message": "Validation Failed"}, status=422)

        passed, message = update_repository_default_branch(unit, _context())

        assert passed is False
        assert "missing-branch" in message
        assert "HTTP 422" in message
        assert "Validation Failed" in message
        assert "Verify the branch exists" in message

    @responses.activate
    def test_given_http_422_with_non_json_body_when_updating_default_branch_then_returns_clear_error(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            default_branch="missing-branch",
        )
        responses.add(responses.PATCH, "https://api.github.com/repos/my-org/service-a", body="not-json", status=422)

        passed, message = update_repository_default_branch(unit, _context())

        assert passed is False
        assert "HTTP 422" in message
        assert "Verify the branch exists" in message

    @responses.activate
    def test_given_http_403_when_updating_default_branch_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            default_branch="master",
        )
        responses.add(responses.PATCH, "https://api.github.com/repos/my-org/service-a", status=403)

        passed, message = update_repository_default_branch(unit, _context())

        assert passed is False
        assert "HTTP 403" in message

    def test_given_network_error_when_updating_default_branch_then_returns_failed(self) -> None:
        unit = MigrationUnit(
            name="service-a",
            origin_url="https://bitbucket.org/org/service-a.git",
            destination_url="https://github.com/my-org/service-a.git",
            default_branch="master",
        )
        session = MagicMock()
        session.patch.side_effect = requests.Timeout("patch timed out")

        passed, message = update_repository_default_branch(unit, _context(), session=session)

        assert passed is False
        assert "patch timed out" in message
