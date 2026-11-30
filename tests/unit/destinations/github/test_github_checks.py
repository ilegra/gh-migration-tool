"""Unit tests for GitHub Actions trigger Post-check."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import requests
import responses

from gh_migration_tool.contracts import (
    MigrationStageResult,
    MigrationUnit,
    OriginSnapshot,
    WaveContext,
)
from gh_migration_tool.destinations.github.checks import GitHubActionsTriggerPostCheck
from gh_migration_tool.settings import MigrationSettings

DISPATCH_URL = (
    "https://api.github.com/repos/org/service-a/actions/workflows/ci.yml/dispatches"
)
RUNS_URL = "https://api.github.com/repos/org/service-a/actions/workflows/ci.yml/runs"


def _unit(github_workflow: str | None = "ci.yml") -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        origin_url="https://dev.azure.com/org/p/_git/service-a",
        destination_url="https://github.com/org/service-a.git",
        github_workflow=github_workflow,
    )


def _mig_result() -> MigrationStageResult:
    return MigrationStageResult(
        unit_name="service-a",
        passed=True,
        origin_snapshot=OriginSnapshot(
            captured_at=datetime.now(timezone.utc),
            branch_heads={"main": "sha1"},
        ),
    )


def _context(
    has_token_provider: bool = True,
    poll_timeout: float = 0.2,
) -> WaveContext:
    provider = MagicMock()
    provider.get_token.return_value = "ghs_mock_token"
    return WaveContext(
        settings=MigrationSettings(
            CI_POLL_INTERVAL_SECONDS=0.0,
            CI_POLL_TIMEOUT_SECONDS=poll_timeout,
        ),
        github_token_provider=provider if has_token_provider else None,
    )


class TestGitHubActionsTriggerPostCheck:
    def test_given_no_github_workflow_configured_when_executing_post_check_then_skips_and_passes(
        self,
    ) -> None:
        res = GitHubActionsTriggerPostCheck().execute(
            _unit(github_workflow=None), _mig_result(), _context()
        )

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is True
        assert "skipping" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_successful_gh_workflow_when_executing_post_check_then_passes(
        self,
    ) -> None:
        responses.add(responses.POST, DISPATCH_URL, status=204)
        responses.add(
            responses.GET,
            RUNS_URL,
            json={"workflow_runs": [{"status": "completed", "conclusion": "success"}]},
            status=200,
        )

        res = GitHubActionsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is True
        assert "success" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_failed_gh_workflow_when_executing_post_check_then_fails(
        self,
    ) -> None:
        responses.add(responses.POST, DISPATCH_URL, status=204)
        responses.add(
            responses.GET,
            RUNS_URL,
            json={"workflow_runs": [{"status": "completed", "conclusion": "failure"}]},
            status=200,
        )

        res = GitHubActionsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is False
        assert "failure" in res.message
        assert res.details == {"conclusion": "failure"}

    def test_given_missing_token_provider_when_executing_gh_post_check_then_fails(
        self,
    ) -> None:
        res = GitHubActionsTriggerPostCheck().execute(
            _unit(), _mig_result(), _context(has_token_provider=False)
        )

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is False
        assert "GitHubAppTokenProvider" in res.message
        assert res.details == {}

    def test_given_network_error_on_gh_dispatch_when_executing_post_check_then_fails(
        self,
    ) -> None:
        session = MagicMock()
        session.post.side_effect = requests.ConnectionError("connection reset")

        res = GitHubActionsTriggerPostCheck(
            session=session, sleep_fn=lambda _: None
        ).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is False
        assert "connection reset" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_http_422_on_gh_dispatch_when_executing_post_check_then_fails(
        self,
    ) -> None:
        responses.add(responses.POST, DISPATCH_URL, status=422)

        res = GitHubActionsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is False
        assert "HTTP 422" in res.message
        assert res.details == {}

    def test_given_in_progress_and_transient_poll_errors_when_executing_post_check_then_polls_until_success(
        self,
    ) -> None:
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=204)
        session.get.side_effect = [
            requests.ConnectionError("transient poll error"),
            MagicMock(status_code=502),
            MagicMock(
                status_code=200, json=MagicMock(return_value={"workflow_runs": []})
            ),
            MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value={"workflow_runs": [{"status": "in_progress"}]}
                ),
            ),
            MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value={
                        "workflow_runs": [
                            {"status": "completed", "conclusion": "success"}
                        ]
                    }
                ),
            ),
        ]

        res = GitHubActionsTriggerPostCheck(
            session=session, sleep_fn=lambda _: None
        ).execute(_unit(), _mig_result(), _context(poll_timeout=1.0))

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is True
        assert "success" in res.message
        assert res.details == {}
        assert session.get.call_count == 5

    @responses.activate
    def test_given_workflow_never_completes_when_executing_post_check_then_times_out_and_fails(
        self,
    ) -> None:
        responses.add(responses.POST, DISPATCH_URL, status=204)

        res = GitHubActionsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context(poll_timeout=0.0)
        )

        assert res.check_name == "github_actions_trigger_post_check"
        assert res.passed is False
        assert "Timed out" in res.message
        assert res.details == {}
