"""Unit tests for Jenkins Pre-check, Post-check, and header helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
import responses

from gh_migration_tool.contracts import MigrationStageResult, MigrationUnit, OriginSnapshot, WaveContext
from gh_migration_tool.origins.jenkins.checks import JenkinsJobPreCheck, JenkinsTriggerPostCheck, build_jenkins_headers
from gh_migration_tool.settings import MigrationSettings

JOB_API_URL = "https://jenkins.example.com/job/team/job/service-a/api/json"
SECOND_JOB_API_URL = "https://jenkins.example.com/job/team/job/service-a-deploy/api/json"
LAST_BUILD_API_URL = "https://jenkins.example.com/job/team/job/service-a/lastBuild/api/json"
CRUMB_API_URL = "https://jenkins.example.com/crumbIssuer/api/json"
BUILD_TRIGGER_URL = "https://jenkins.example.com/job/team/job/service-a/build"


def _unit(jenkins_job: str | None = "team/service-a", project: str | None = "team") -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        project=project,
        origin_url="https://dev.azure.com/org/p/_git/service-a",
        destination_url="https://github.com/org/service-a.git",
        jenkins_job=jenkins_job,
    )


def _pipeline_inventory(records: list[SimpleNamespace]) -> MagicMock:
    inv = MagicMock()
    inv.get_pipelines_for_repository.return_value = records
    return inv


def _jenkins_record(workflow_id: str, platform: str = "jenkins") -> SimpleNamespace:
    return SimpleNamespace(workflow_id=workflow_id, platform=platform)


def _context(jenkins_url: str = "https://jenkins.example.com", poll_timeout: float = 0.2) -> WaveContext:
    settings = MigrationSettings(
        JENKINS_URL=jenkins_url, JENKINS_USERNAME="bot", JENKINS_TOKEN="tok", CI_POLL_INTERVAL_SECONDS=0.0, CI_POLL_TIMEOUT_SECONDS=poll_timeout
    )
    return WaveContext(settings=settings)


def _mig_result() -> MigrationStageResult:
    return MigrationStageResult(
        unit_name="service-a", passed=True, origin_snapshot=OriginSnapshot(captured_at=datetime.now(UTC), branch_heads={"main": "sha1"})
    )


class TestBuildJenkinsHeaders:
    def test_given_token_without_username_when_building_jenkins_headers_then_returns_bearer_header(self) -> None:
        headers = build_jenkins_headers(username=None, token="api-token")

        assert headers == {"Authorization": "Bearer api-token"}

    def test_given_empty_credentials_when_building_jenkins_headers_then_returns_empty_dict(self) -> None:
        headers = build_jenkins_headers(username=None, token="")

        assert headers == {}


class TestJenkinsJobPreCheck:
    def test_given_none_pipeline_inventory_when_initializing_pre_check_then_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="pipeline_inventory"):
            JenkinsJobPreCheck(pipeline_inventory=None)  # type: ignore[arg-type]

    def test_given_no_jenkins_records_in_inventory_when_executing_pre_check_then_skips_and_passes(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("ci.yml", platform="github")])

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        assert "skipping" in res.message
        assert res.details == {}
        inv.get_pipelines_for_repository.assert_called_once_with(project_slug="team", repo_slug="service-a")

    def test_given_missing_project_on_unit_when_querying_pipeline_inventory_then_passes_empty_project_slug(self) -> None:
        inv = _pipeline_inventory([])

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(project=None), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        inv.get_pipelines_for_repository.assert_called_once_with(project_slug="", repo_slug="service-a")

    def test_given_pipeline_inventory_error_when_executing_pre_check_then_returns_failed_result(self) -> None:
        inv = MagicMock()
        inv.get_pipelines_for_repository.side_effect = RuntimeError("sheet unavailable")

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "sheet unavailable" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_multiple_idle_jenkins_jobs_when_executing_pre_check_then_passes_read_only(self) -> None:
        inv = _pipeline_inventory(
            [
                _jenkins_record("team/service-a"),
                _jenkins_record("team/service-a"),  # duplicate ignored
                _jenkins_record("team/service-a-deploy"),
                _jenkins_record("ci.yml", platform="github"),
            ]
        )
        responses.add(responses.GET, JOB_API_URL, json={"buildable": True, "inQueue": False, "color": "blue"}, status=200)
        responses.add(responses.GET, SECOND_JOB_API_URL, json={"buildable": True, "inQueue": False, "color": "red"}, status=200)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        assert "All 2 Jenkins job(s) exist and are idle." == res.message
        assert len(responses.calls) == 2
        assert all(call.request.method == "GET" for call in responses.calls)
        assert len(res.details["jobs"]) == 2
        assert res.details["jobs"][0]["job"] == "team/service-a"
        assert res.details["jobs"][0]["passed"] is True
        assert res.details["jobs"][1]["job"] == "team/service-a-deploy"
        assert res.details["jobs"][1]["passed"] is True

    @responses.activate
    def test_given_disabled_jenkins_job_when_executing_pre_check_then_passes(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": False, "inQueue": False, "color": "disabled"}, status=200)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        assert res.details["jobs"][0]["job"] == "team/service-a"
        assert res.details["jobs"][0]["passed"] is True
        assert res.details["jobs"][0]["color"] == "disabled"

    @pytest.mark.parametrize("color", ["red", "yellow", "aborted", "notbuilt"])
    @responses.activate
    def test_given_non_green_idle_jenkins_job_when_executing_pre_check_then_passes(self, color: str) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": True, "inQueue": False, "color": color}, status=200)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is True
        assert res.details["jobs"][0]["color"] == color

    @responses.activate
    def test_given_queued_jenkins_job_when_executing_pre_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": True, "inQueue": True, "color": "blue"}, status=200)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "queued or running" in res.message
        assert res.details["jobs"][0]["in_queue"] is True
        assert res.details["jobs"][0]["passed"] is False

    @responses.activate
    def test_given_animating_jenkins_job_when_executing_pre_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": True, "inQueue": False, "color": "blue_anime"}, status=200)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "queued or running" in res.message
        assert res.details["jobs"][0]["building"] is True
        assert res.details["jobs"][0]["passed"] is False

    @responses.activate
    def test_given_mixed_missing_and_running_jobs_when_executing_pre_check_then_reports_all_failures(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a"), _jenkins_record("team/service-a-deploy")])
        responses.add(responses.GET, JOB_API_URL, status=404)
        responses.add(responses.GET, SECOND_JOB_API_URL, json={"buildable": True, "inQueue": False, "color": "red_anime"}, status=200)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "does not exist (HTTP 404)" in res.message
        assert "queued or running" in res.message
        assert len(res.details["jobs"]) == 2
        assert res.details["jobs"][0]["status_code"] == 404
        assert res.details["jobs"][0]["passed"] is False
        assert res.details["jobs"][1]["building"] is True
        assert res.details["jobs"][1]["passed"] is False

    @responses.activate
    def test_given_http_500_from_jenkins_when_executing_pre_check_then_retries_and_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, status=500)

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "500 error responses" in res.message
        assert res.details["jobs"][0]["passed"] is False

    def test_given_network_error_when_executing_pre_check_then_returns_failed_result(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("timeout")

        res = JenkinsJobPreCheck(pipeline_inventory=inv, session=session).execute(_unit(), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "timeout" in res.message
        assert res.details["jobs"][0]["passed"] is False

    def test_given_missing_jenkins_url_when_jobs_exist_then_returns_failed_result(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(), _context(jenkins_url=""))

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "JENKINS_URL" in res.message
        assert res.details == {}


class TestJenkinsTriggerPostCheck:
    def test_given_no_jenkins_job_when_executing_post_check_then_skips_and_passes(self) -> None:
        res = JenkinsTriggerPostCheck().execute(_unit(jenkins_job=None), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "skipping" in res.message
        assert res.details == {}

    def test_given_missing_jenkins_url_when_executing_post_check_then_fails(self) -> None:
        res = JenkinsTriggerPostCheck().execute(_unit(), _mig_result(), _context(jenkins_url=""))

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "JENKINS_URL" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_successful_jenkins_trigger_when_executing_post_check_then_passes(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(responses.GET, LAST_BUILD_API_URL, json={"building": False, "result": "SUCCESS"}, status=200)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_csrf_crumb_endpoint_when_executing_post_check_then_attaches_crumb_header_to_trigger(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "crumb-xyz"}, status=200)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(responses.GET, LAST_BUILD_API_URL, json={"building": False, "result": "SUCCESS"}, status=200)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}
        assert responses.calls[1].request.headers["Jenkins-Crumb"] == "crumb-xyz"

    @responses.activate
    def test_given_failed_jenkins_trigger_build_when_executing_post_check_then_fails(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(responses.GET, LAST_BUILD_API_URL, json={"building": False, "result": "FAILURE"}, status=200)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "FAILURE" in res.message
        assert res.details == {"result": "FAILURE"}

    @responses.activate
    def test_given_jenkins_trigger_http_403_when_executing_post_check_then_fails(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=403)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "HTTP 403" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_jenkins_trigger_http_500_when_executing_post_check_then_fails(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=500)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "500 error responses" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_transient_503_on_jenkins_trigger_when_executing_post_check_then_retries_and_passes(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=503)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)
        responses.add(responses.GET, LAST_BUILD_API_URL, json={"building": False, "result": "SUCCESS"}, status=200)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}
        assert len(responses.calls) == 4

    def test_given_building_and_transient_poll_errors_when_executing_jenkins_post_check_then_polls_until_success(self) -> None:
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=201)
        session.get.side_effect = [
            MagicMock(status_code=404),  # crumbIssuer
            requests.ConnectionError("transient poll error"),
            MagicMock(status_code=502),
            MagicMock(status_code=200, json=MagicMock(return_value={"building": True, "result": None})),
            MagicMock(status_code=200, json=MagicMock(return_value={"building": False, "result": "SUCCESS"})),
        ]

        res = JenkinsTriggerPostCheck(session=session, sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context(poll_timeout=1.0))

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "succeeded" in res.message
        assert res.details == {}
        assert session.get.call_count == 5

    @responses.activate
    def test_given_jenkins_build_never_completes_when_executing_post_check_then_times_out_and_fails(self) -> None:
        responses.add(responses.GET, CRUMB_API_URL, status=404)
        responses.add(responses.POST, BUILD_TRIGGER_URL, status=201)

        res = JenkinsTriggerPostCheck(sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context(poll_timeout=0.0))

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "Timed out" in res.message
        assert res.details == {}

    def test_given_network_error_on_jenkins_trigger_when_executing_post_check_then_fails(self) -> None:
        session = MagicMock()
        session.get.side_effect = requests.Timeout("read timed out")

        res = JenkinsTriggerPostCheck(session=session, sleep_fn=lambda _: None).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "read timed out" in res.message
        assert res.details == {}
