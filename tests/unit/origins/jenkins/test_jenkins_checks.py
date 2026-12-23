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


def _unit(project: str | None = "team") -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        project=project,
        origin_url="https://dev.azure.com/org/p/_git/service-a",
        destination_url="https://github.com/org/service-a.git",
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

    def test_given_missing_project_on_unit_when_executing_pre_check_then_fails_without_querying_inventory(self) -> None:
        inv = _pipeline_inventory([])

        res = JenkinsJobPreCheck(pipeline_inventory=inv).execute(_unit(project=None), _context())

        assert res.check_name == "jenkins_job_pre_check"
        assert res.passed is False
        assert "missing required 'project'" in res.message
        assert res.details == {}
        inv.get_pipelines_for_repository.assert_not_called()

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
    def test_given_none_pipeline_inventory_when_initializing_post_check_then_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="pipeline_inventory"):
            JenkinsTriggerPostCheck(pipeline_inventory=None)  # type: ignore[arg-type]

    def test_given_no_jenkins_records_in_inventory_when_executing_post_check_then_skips_and_passes(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("ci.yml", platform="github")])

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert "skipping" in res.message
        assert res.details == {}
        inv.get_pipelines_for_repository.assert_called_once_with(project_slug="team", repo_slug="service-a")

    def test_given_missing_project_on_unit_when_executing_post_check_then_fails_without_querying_inventory(self) -> None:
        inv = _pipeline_inventory([])

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(project=None), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "missing required 'project'" in res.message
        assert res.details == {}
        inv.get_pipelines_for_repository.assert_not_called()

    def test_given_pipeline_inventory_error_when_executing_post_check_then_returns_failed_result(self) -> None:
        inv = MagicMock()
        inv.get_pipelines_for_repository.side_effect = RuntimeError("sheet unavailable")

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "sheet unavailable" in res.message
        assert res.details == {}

    def test_given_missing_jenkins_url_when_executing_post_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context(jenkins_url=""))

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "JENKINS_URL" in res.message
        assert res.details == {}

    @responses.activate
    def test_given_multiple_valid_jenkins_jobs_when_executing_post_check_then_verifies_read_only_and_passes(self) -> None:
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

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is True
        assert res.message == "All 2 Jenkins job(s) exist and are in a valid state."
        assert len(responses.calls) == 2
        assert all(call.request.method == "GET" for call in responses.calls)
        assert res.details["jobs"] == [
            {
                "job": "team/service-a",
                "passed": True,
                "buildable": True,
                "in_queue": False,
                "building": False,
                "color": "blue",
                "message": "Jenkins job 'team/service-a' exists and is in a valid state.",
            },
            {
                "job": "team/service-a-deploy",
                "passed": True,
                "buildable": True,
                "in_queue": False,
                "building": False,
                "color": "red",
                "message": "Jenkins job 'team/service-a-deploy' exists and is in a valid state.",
            },
        ]

    @pytest.mark.parametrize(("buildable", "color"), [(False, "blue"), (True, "disabled"), (False, "disabled")])
    @responses.activate
    def test_given_disabled_or_unbuildable_job_when_executing_post_check_then_fails(self, buildable: bool, color: str) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": buildable, "inQueue": False, "color": color}, status=200)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "disabled or not buildable" in res.message
        assert res.details["jobs"][0]["passed"] is False
        assert res.details["jobs"][0]["buildable"] is buildable
        assert res.details["jobs"][0]["color"] == color

    @responses.activate
    def test_given_queued_jenkins_job_when_executing_post_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": True, "inQueue": True, "color": "blue"}, status=200)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "queued or running" in res.message
        assert res.details["jobs"][0]["passed"] is False
        assert res.details["jobs"][0]["in_queue"] is True

    @responses.activate
    def test_given_animating_jenkins_job_when_executing_post_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json={"buildable": True, "inQueue": False, "color": "blue_anime"}, status=200)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "queued or running" in res.message
        assert res.details["jobs"][0]["passed"] is False
        assert res.details["jobs"][0]["building"] is True

    @responses.activate
    def test_given_mixed_missing_and_valid_jobs_when_executing_post_check_then_reports_all_outcomes(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a"), _jenkins_record("team/service-a-deploy")])
        responses.add(responses.GET, JOB_API_URL, status=404)
        responses.add(responses.GET, SECOND_JOB_API_URL, json={"buildable": True, "inQueue": False, "color": "blue"}, status=200)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "does not exist (HTTP 404)" in res.message
        assert len(res.details["jobs"]) == 2
        assert res.details["jobs"][0]["status_code"] == 404
        assert res.details["jobs"][0]["passed"] is False
        assert res.details["jobs"][1]["passed"] is True

    @responses.activate
    def test_given_invalid_json_response_when_executing_post_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, body="not-json", status=200)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "invalid JSON" in res.message
        assert res.details["jobs"][0]["passed"] is False

    @responses.activate
    def test_given_non_dict_json_response_when_executing_post_check_then_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, json=["unexpected"], status=200)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "invalid JSON" in res.message
        assert res.details["jobs"][0]["passed"] is False

    @responses.activate
    def test_given_http_500_from_jenkins_when_executing_post_check_then_retries_and_fails(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        responses.add(responses.GET, JOB_API_URL, status=500)

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "500 error responses" in res.message
        assert res.details["jobs"][0]["passed"] is False

    def test_given_network_error_when_executing_post_check_then_returns_failed_result(self) -> None:
        inv = _pipeline_inventory([_jenkins_record("team/service-a")])
        session = MagicMock()
        session.get.side_effect = requests.Timeout("read timed out")

        res = JenkinsTriggerPostCheck(pipeline_inventory=inv, session=session).execute(_unit(), _mig_result(), _context())

        assert res.check_name == "jenkins_trigger_post_check"
        assert res.passed is False
        assert "read timed out" in res.message
        assert res.details["jobs"][0]["passed"] is False
