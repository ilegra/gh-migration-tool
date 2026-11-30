"""Unit tests for Jenkins Pre-check, Post-check, and header helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
import requests
import responses

from gh_migration_tool.contracts import (
    MigrationStageResult,
    MigrationUnit,
    OriginSnapshot,
    WaveContext,
)
from gh_migration_tool.origins.jenkins.checks import (
    JenkinsJobPreCheck,
    JenkinsTriggerPostCheck,
    build_jenkins_headers,
)
from gh_migration_tool.settings import MigrationSettings

JOB_API_URL = "https://jenkins.example.com/job/team/job/service-a/api/json"
LAST_BUILD_API_URL = (
    "https://jenkins.example.com/job/team/job/service-a/lastBuild/api/json"
)
CRUMB_API_URL = "https://jenkins.example.com/crumbIssuer/api/json"
BUILD_TRIGGER_URL = "https://jenkins.example.com/job/team/job/service-a/build"


def _unit(jenkins_job: str | None = "team/service-a") -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        origin_url="https://dev.azure.com/org/p/_git/service-a",
        destination_url="https://github.com/org/service-a.git",
        jenkins_job=jenkins_job,
    )


def _context(
    jenkins_url: str = "https://jenkins.example.com",
    poll_timeout: float = 0.2,
) -> WaveContext:
    settings = MigrationSettings(
        JENKINS_URL=jenkins_url,
        JENKINS_USERNAME="bot",
        JENKINS_TOKEN="tok",
        CI_POLL_INTERVAL_SECONDS=0.0,
        CI_POLL_TIMEOUT_SECONDS=poll_timeout,
    )
    return WaveContext(settings=settings)


def _mig_result() -> MigrationStageResult:
    return MigrationStageResult(
        unit_name="service-a",
        passed=True,
        origin_snapshot=OriginSnapshot(
            captured_at=datetime.now(timezone.utc),
            branch_heads={"main": "sha1"},
        ),
    )


def _mock_green_job() -> None:
    responses.add(
        responses.GET,
        JOB_API_URL,
        json={"buildable": True, "inQueue": False, "color": "blue"},
        status=200,
    )


class TestBuildJenkinsHeaders:
    def test_given_token_without_username_when_building_jenkins_headers_then_returns_bearer_header(
        self,
    ) -> None:
        headers = build_jenkins_headers(username=None, token="api-token")

        assert headers == {"Authorization": "Bearer api-token"}

    def test_given_empty_credentials_when_building_jenkins_headers_then_returns_empty_dict(
        self,
    ) -> None:
        headers = build_jenkins_headers(username=None, token="")

        assert headers == {}


class TestJenkinsJobPreCheck:
    @responses.activate
    def test_given_successful_jenkins_build_when_executing_pre_check_then_passes(
        self,
    ) -> None:
        _mock_green_job()
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": False, "result": "SUCCESS"},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {"color": "blue", "result": "SUCCESS"}

    @responses.activate
    def test_given_disabled_jenkins_job_by_buildable_false_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        responses.add(
            responses.GET,
            JOB_API_URL,
            json={"buildable": False, "inQueue": False, "color": "blue"},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "disabled" in res.message
        assert res.details == {"buildable": False, "color": "blue"}

    @responses.activate
    def test_given_disabled_jenkins_job_by_color_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        responses.add(
            responses.GET,
            JOB_API_URL,
            json={"buildable": True, "inQueue": False, "color": "disabled"},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "disabled" in res.message
        assert res.details == {"buildable": True, "color": "disabled"}

    @responses.activate
    def test_given_queued_jenkins_job_when_executing_pre_check_then_fails(self) -> None:
        responses.add(
            responses.GET,
            JOB_API_URL,
            json={"buildable": True, "inQueue": True, "color": "blue"},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "queued or running" in res.message
        assert res.details == {"in_queue": True, "building": False, "color": "blue"}

    @responses.activate
    def test_given_animating_jenkins_job_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        responses.add(
            responses.GET,
            JOB_API_URL,
            json={"buildable": True, "inQueue": False, "color": "blue_anime"},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "queued or running" in res.message
        assert res.details == {
            "in_queue": False,
            "building": True,
            "color": "blue_anime",
        }

    @pytest.mark.parametrize("color", ["red", "yellow", "aborted", "notbuilt"])
    @responses.activate
    def test_given_non_green_jenkins_job_color_when_executing_pre_check_then_fails(
        self,
        color: str,
    ) -> None:
        responses.add(
            responses.GET,
            JOB_API_URL,
            json={"buildable": True, "inQueue": False, "color": color},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "not green" in res.message
        assert res.details == {"color": color, "result": None}

    @responses.activate
    def test_given_failed_jenkins_build_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        _mock_green_job()
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": False, "result": "FAILURE"},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "FAILURE" in res.message
        assert res.details == {"color": "blue", "result": "FAILURE"}

    @responses.activate
    def test_given_in_progress_jenkins_build_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        _mock_green_job()
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": True, "result": None},
            status=200,
        )

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "currently building" in res.message
        assert res.details == {
            "in_queue": False,
            "building": True,
            "color": "blue",
            "result": None,
        }

    @responses.activate
    def test_given_http_404_from_jenkins_job_api_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        responses.add(responses.GET, JOB_API_URL, status=404)

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "HTTP 404" in res.message
        assert res.details == {"status_code": 404}

    @responses.activate
    def test_given_http_404_from_jenkins_last_build_when_executing_pre_check_then_fails(
        self,
    ) -> None:
        _mock_green_job()
        responses.add(responses.GET, LAST_BUILD_API_URL, status=404)

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "HTTP 404" in res.message
        assert res.details == {"status_code": 404}

    @responses.activate
    def test_given_http_500_from_jenkins_when_executing_pre_check_then_retries_and_fails(
        self,
    ) -> None:
        responses.add(responses.GET, JOB_API_URL, status=500)

        res = JenkinsJobPreCheck().execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "500 error responses" in res.message
        assert res.details == {}

    def test_given_network_error_when_executing_pre_check_then_returns_failed_result(
        self,
    ) -> None:
        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("timeout")

        res = JenkinsJobPreCheck(session=session).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "timeout" in res.message
        assert res.details == {}

    def test_given_missing_jenkins_url_when_executing_pre_check_then_returns_failed_result(
        self,
    ) -> None:
        res = JenkinsJobPreCheck().execute(_unit(), _context(jenkins_url=""))

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "JENKINS_URL" in res.message
        assert res.details == {}

    def test_given_no_jenkins_job_configured_when_executing_pre_check_then_passes(
        self,
    ) -> None:
        res = JenkinsJobPreCheck().execute(_unit(jenkins_job=None), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        assert "skipping" in res.message
        assert res.details == {}


class TestJenkinsTriggerPostCheck:
    def test_given_no_jenkins_job_when_executing_post_check_then_skips_and_passes(
        self,
    ) -> None:
        res = JenkinsTriggerPostCheck().execute(
            _unit(jenkins_job=None), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "skipping" in res.message
        assert res.details == {}

    def test_given_missing_jenkins_url_when_executing_post_check_then_fails(
        self,
    ) -> None:
        res = JenkinsTriggerPostCheck().execute(
            _unit(), _mig_result(), _context(jenkins_url="")
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "JENKINS_URL" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_successful_jenkins_trigger_when_executing_post_check_then_passes(
        self,
    ) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": False, "result": "SUCCESS"},
            status=200,
        )

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_csrf_crumb_endpoint_when_executing_post_check_then_attaches_crumb_header_to_trigger(
        self,
    ) -> None:
        responses.add(
            responses.GET,
            CRUMB_API_URL,
            json={"crumbRequestField": "Jenkins-Crumb", "crumb": "crumb-xyz"},
            status=200,
        )
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": False, "result": "SUCCESS"},
            status=200,
        )

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}
        assert responses.calls[1].request.headers["Jenkins-Crumb"] == "crumb-xyz"

    @responses.activate
    def test_given_failed_jenkins_trigger_build_when_executing_post_check_then_fails(
        self,
    ) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": False, "result": "FAILURE"},
            status=200,
        )

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "FAILURE" in res.message
        assert res.details == {"result": "FAILURE"}

    @responses.activate
    def test_given_jenkins_trigger_http_403_when_executing_post_check_then_fails(
        self,
    ) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=403)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "HTTP 403" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_jenkins_trigger_http_500_when_executing_post_check_then_fails(
        self,
    ) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=500)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "500 error responses" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_transient_503_on_jenkins_trigger_when_executing_post_check_then_retries_and_passes(
        self,
    ) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=503)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(
            responses.GET,
            LAST_BUILD_API_URL,
            json={"building": False, "result": "SUCCESS"},
            status=200,
        )

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}
        assert len(responses.calls) == 4

    def test_given_building_and_transient_poll_errors_when_executing_jenkins_post_check_then_polls_until_success(
        self,
    ) -> None:
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=201)
        session.get.side_effect = [
            MagicMock(status_code=404),  # crumbIssuer
            requests.ConnectionError("transient poll error"),
            MagicMock(status_code=502),
            MagicMock(
                status_code=200,
                json=MagicMock(return_value={"building": True, "result": None}),
            ),
            MagicMock(
                status_code=200,
                json=MagicMock(return_value={"building": False, "result": "SUCCESS"}),
            ),
        ]

        res = JenkinsTriggerPostCheck(session=session, sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context(poll_timeout=1.0)
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}
        assert session.get.call_count == 5

    @responses.activate
    def test_given_jenkins_build_never_completes_when_executing_post_check_then_times_out_and_fails(
        self,
    ) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context(poll_timeout=0.0)
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "Timed out" in res.message
        assert res.details == {}

    def test_given_network_error_on_jenkins_trigger_when_executing_post_check_then_fails(
        self,
    ) -> None:
        session = MagicMock()
        session.get.side_effect = requests.Timeout("read timed out")

        res = JenkinsTriggerPostCheck(session=session, sleep_fn=lambda _: None).execute(
            _unit(), _mig_result(), _context()
        )

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "read timed out" in res.message
        assert res.details == {}
