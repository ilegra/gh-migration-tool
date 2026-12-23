"""Jenkins Pre-check and Post-check implementations."""

from __future__ import annotations

import base64
import logging
import time
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

import requests

from gh_migration_tool.contracts import CheckResult, MigrationStageResult, MigrationUnit, PostCheck, PreCheck, WaveContext
from gh_migration_tool.engine._http import build_http_session
from gh_migration_tool.engine.inventory import PipelineInventoryClient

logger = logging.getLogger(__name__)

JENKINS_COLOR_GREEN = "blue"
JENKINS_COLOR_DISABLED_PREFIX = "disabled"
JENKINS_COLOR_RUNNING_SUFFIX = "_anime"
JENKINS_BUILD_RESULT_SUCCESS = "SUCCESS"
JENKINS_TRIGGER_SUCCESS_STATUSES = (HTTPStatus.OK, HTTPStatus.CREATED, HTTPStatus.ACCEPTED)
JENKINS_PLATFORM_NAME = "jenkins"


def build_jenkins_headers(username: str | None, token: str) -> dict[str, str]:
    """Build Jenkins Authorization headers using Basic or Bearer credentials."""
    if username and token:
        encoded = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def format_jenkins_job_path(job_name: str) -> str:
    """Convert a slash-delimited Jenkins job name into a Jenkins API job path."""
    parts = [p.strip() for p in job_name.strip("/").split("/") if p.strip()]
    return "/".join(f"job/{urllib.parse.quote(part)}" for part in parts)


def _get_jenkins_job_names(unit: MigrationUnit, pipeline_inventory: PipelineInventoryClient) -> list[str]:
    """Return deduplicated Jenkins workflow IDs associated with unit from pipeline_inventory."""
    records = pipeline_inventory.get_pipelines_for_repository(project_slug=unit.project or "", repo_slug=unit.name)
    seen: set[str] = set()
    job_names: list[str] = []
    for record in records:
        platform = str(getattr(record, "platform", "")).strip().lower()
        if platform != JENKINS_PLATFORM_NAME:
            continue
        raw_id = getattr(record, "workflow_id", None)
        job_name = str(raw_id).strip() if raw_id is not None else ""
        if job_name and job_name not in seen:
            seen.add(job_name)
            job_names.append(job_name)
    return job_names


class JenkinsJobPreCheck(PreCheck):
    """Verifies that all Jenkins jobs for a Migration Unit exist and are not running."""

    def __init__(self, pipeline_inventory: PipelineInventoryClient, session: requests.Session | None = None) -> None:
        if pipeline_inventory is None:
            raise ValueError("pipeline_inventory must be provided via dependency injection.")
        self._pipeline_inventory = pipeline_inventory
        self._session = session or build_http_session(allowed_methods={"GET"})

    @property
    def name(self) -> str:
        """Human-readable identifier for this Pre-check."""
        return "jenkins_job_pre_check"

    def _check_single_job(self, job_name: str, jenkins_url: str, headers: dict[str, str], timeout: float, unit_name: str) -> dict[str, Any]:
        job_path = format_jenkins_job_path(job_name)
        job_api_url = f"{jenkins_url}/{job_path}/api/json"
        try:
            response = self._session.get(job_api_url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            logger.error("Jenkins pre-check request failed for unit '%s' job '%s': %s", unit_name, job_name, exc)
            return {"job": job_name, "passed": False, "message": f"Jenkins job '{job_name}': request failed: {exc}"}

        if response.status_code != HTTPStatus.OK:
            return {
                "job": job_name,
                "passed": False,
                "status_code": response.status_code,
                "message": (
                    f"Jenkins job '{job_name}' does not exist (HTTP {response.status_code})."
                    if response.status_code == HTTPStatus.NOT_FOUND
                    else f"Jenkins job '{job_name}': API returned HTTP {response.status_code}."
                ),
            }

        job_data: dict[str, Any] = response.json()
        in_queue = bool(job_data.get("inQueue", False))
        raw_color = job_data.get("color")
        color = raw_color if isinstance(raw_color, str) else ""
        is_animating = color.endswith(JENKINS_COLOR_RUNNING_SUFFIX)

        if in_queue or is_animating:
            return {
                "job": job_name,
                "passed": False,
                "in_queue": in_queue,
                "building": is_animating,
                "color": raw_color,
                "message": f"Jenkins job '{job_name}' is currently queued or running.",
            }

        return {
            "job": job_name,
            "passed": True,
            "in_queue": in_queue,
            "building": is_animating,
            "color": raw_color,
            "message": f"Jenkins job '{job_name}' exists and is idle.",
        }

    def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
        """Check that every Jenkins job for unit in PipelineInventory exists and is not running."""
        try:
            job_names = _get_jenkins_job_names(unit, self._pipeline_inventory)
        except Exception as exc:
            logger.error("Failed to query pipeline inventory for unit '%s': %s", unit.name, exc)
            return CheckResult(check_name=self.name, passed=False, message=f"Failed to query pipeline inventory: {exc}")

        if not job_names:
            return CheckResult(check_name=self.name, passed=True, message="No Jenkins jobs found in pipeline inventory; skipping Jenkins pre-check.")

        jenkins_url = context.settings.jenkins_url.strip().rstrip("/")
        if not jenkins_url:
            return CheckResult(check_name=self.name, passed=False, message="JENKINS_URL is not configured.")

        headers = build_jenkins_headers(context.settings.jenkins_username, context.settings.jenkins_token)
        timeout = context.settings.http_timeout_seconds

        job_results = [self._check_single_job(job_name, jenkins_url, headers, timeout, unit.name) for job_name in job_names]
        failures = [res for res in job_results if not res["passed"]]
        if failures:
            summary = "; ".join(res["message"] for res in failures)
            return CheckResult(check_name=self.name, passed=False, message=summary, details={"jobs": job_results})

        return CheckResult(
            check_name=self.name, passed=True, message=f"All {len(job_results)} Jenkins job(s) exist and are idle.", details={"jobs": job_results}
        )


class JenkinsTriggerPostCheck(PostCheck):
    """Triggers a Jenkins job and polls until completion."""

    def __init__(self, session: requests.Session | None = None, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self._session = session or build_http_session()
        self._sleep = sleep_fn

    @property
    def name(self) -> str:
        """Human-readable identifier for this Post-check."""
        return "jenkins_trigger_post_check"

    def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
        """Trigger unit.jenkins_job on Jenkins and poll for SUCCESS."""
        if not unit.jenkins_job or not unit.jenkins_job.strip():
            return CheckResult(check_name=self.name, passed=True, message="No jenkins_job configured; skipping Jenkins post-check.")

        jenkins_url = context.settings.jenkins_url.strip().rstrip("/")
        if not jenkins_url:
            return CheckResult(check_name=self.name, passed=False, message="JENKINS_URL is not configured.")

        http_timeout = context.settings.http_timeout_seconds
        headers = build_jenkins_headers(context.settings.jenkins_username, context.settings.jenkins_token)
        job_path = format_jenkins_job_path(unit.jenkins_job)
        trigger_url = f"{jenkins_url}/{job_path}/build"
        try:
            crumb_timeout = min(context.settings.jenkins_crumb_timeout_seconds, http_timeout)
            crumb_resp = self._session.get(f"{jenkins_url}/crumbIssuer/api/json", headers=headers, timeout=crumb_timeout)
            if crumb_resp.status_code == HTTPStatus.OK:
                crumb_data = crumb_resp.json()
                field = crumb_data.get("crumbRequestField")
                crumb = crumb_data.get("crumb")
                if field and crumb:
                    headers[str(field)] = str(crumb)

            trigger_resp = self._session.post(trigger_url, headers=headers, timeout=http_timeout)
        except requests.RequestException as exc:
            logger.error("Jenkins trigger request failed for unit '%s': %s", unit.name, exc)
            return CheckResult(check_name=self.name, passed=False, message=f"Failed to trigger Jenkins job '{unit.jenkins_job}': {exc}")

        if trigger_resp.status_code not in JENKINS_TRIGGER_SUCCESS_STATUSES:
            return CheckResult(
                check_name=self.name, passed=False, message=(f"Failed to trigger Jenkins job '{unit.jenkins_job}': HTTP {trigger_resp.status_code}.")
            )

        deadline = time.monotonic() + context.settings.ci_poll_timeout_seconds
        poll_interval = context.settings.ci_poll_interval_seconds
        status_url = f"{jenkins_url}/{job_path}/lastBuild/api/json"

        while time.monotonic() < deadline:
            self._sleep(poll_interval)
            try:
                resp = self._session.get(status_url, headers=headers, timeout=http_timeout)
            except requests.RequestException as exc:
                logger.warning("Jenkins poll request failed for unit '%s': %s", unit.name, exc)
                continue
            if resp.status_code != HTTPStatus.OK:
                continue
            data = resp.json()
            if data.get("building"):
                continue
            result = data.get("result")
            if result == JENKINS_BUILD_RESULT_SUCCESS:
                return CheckResult(check_name=self.name, passed=True, message=f"Triggered Jenkins job '{unit.jenkins_job}' succeeded.")
            return CheckResult(
                check_name=self.name,
                passed=False,
                message=(f"Triggered Jenkins job '{unit.jenkins_job}' finished with '{result}'."),
                details={"result": result},
            )

        return CheckResult(check_name=self.name, passed=False, message=f"Timed out waiting for Jenkins job '{unit.jenkins_job}'.")
