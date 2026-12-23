"""Jenkins Pre-check and Post-check implementations."""

from __future__ import annotations

import base64
import logging
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

import requests

from gh_migration_tool.contracts import CheckResult, MigrationStageResult, MigrationUnit, PostCheck, PreCheck, WaveContext
from gh_migration_tool.engine._http import build_http_session
from gh_migration_tool.engine.inventory import PipelineInventoryClient

logger = logging.getLogger(__name__)

JENKINS_COLOR_RUNNING_SUFFIX = "_anime"
JENKINS_COLOR_DISABLED = "disabled"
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
    project_slug = (unit.project or "").strip()
    if not project_slug:
        raise ValueError(f"Unit '{unit.name}' is missing required 'project' for pipeline inventory lookup.")
    records = pipeline_inventory.get_pipelines_for_repository(project_slug=project_slug, repo_slug=unit.name)
    job_names = (
        str(raw_id).strip()
        for record in records
        if str(getattr(record, "platform", "")).strip().lower() == JENKINS_PLATFORM_NAME
        and (raw_id := getattr(record, "workflow_id", None)) is not None
    )
    return list(dict.fromkeys(name for name in job_names if name))


def _fetch_jenkins_job_data(
    session: requests.Session, job_name: str, jenkins_url: str, headers: dict[str, str], timeout: float, unit_name: str, stage_label: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch Jenkins job JSON, returning (job_data, None) on success or (None, failure_result) on error."""
    job_path = format_jenkins_job_path(job_name)
    job_api_url = f"{jenkins_url}/{job_path}/api/json"
    try:
        response = session.get(job_api_url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        logger.error("Jenkins %s request failed for unit '%s' job '%s': %s", stage_label, unit_name, job_name, exc)
        return None, {"job": job_name, "passed": False, "message": f"Jenkins job '{job_name}': request failed: {exc}"}

    if response.status_code != HTTPStatus.OK:
        return None, {
            "job": job_name,
            "passed": False,
            "status_code": response.status_code,
            "message": (
                f"Jenkins job '{job_name}' does not exist (HTTP {response.status_code})."
                if response.status_code == HTTPStatus.NOT_FOUND
                else f"Jenkins job '{job_name}': API returned HTTP {response.status_code}."
            ),
        }

    try:
        job_data = response.json()
    except ValueError as exc:
        logger.error("Jenkins %s returned invalid JSON for unit '%s' job '%s': %s", stage_label, unit_name, job_name, exc)
        return None, {"job": job_name, "passed": False, "message": f"Jenkins job '{job_name}': invalid JSON response."}

    if not isinstance(job_data, dict):
        return None, {"job": job_name, "passed": False, "message": f"Jenkins job '{job_name}': invalid JSON response."}

    return job_data, None


def _run_jenkins_job_check(
    check_name: str,
    skip_message: str,
    success_message_template: str,
    unit: MigrationUnit,
    context: WaveContext,
    pipeline_inventory: PipelineInventoryClient,
    check_job: Callable[[str, str, dict[str, str], float, str], dict[str, Any]],
) -> CheckResult:
    """Shared orchestration for read-only Jenkins inventory job checks."""
    try:
        job_names = _get_jenkins_job_names(unit, pipeline_inventory)
    except Exception as exc:
        logger.error("Failed to query pipeline inventory for unit '%s': %s", unit.name, exc)
        return CheckResult(check_name=check_name, passed=False, message=f"Failed to query pipeline inventory: {exc}")

    if not job_names:
        return CheckResult(check_name=check_name, passed=True, message=skip_message)

    jenkins_url = context.settings.jenkins_url.strip().rstrip("/")
    if not jenkins_url:
        return CheckResult(check_name=check_name, passed=False, message="JENKINS_URL is not configured.")

    headers = build_jenkins_headers(context.settings.jenkins_username, context.settings.jenkins_token)
    timeout = context.settings.http_timeout_seconds

    job_results = [check_job(job_name, jenkins_url, headers, timeout, unit.name) for job_name in job_names]
    failures = [res for res in job_results if not res["passed"]]
    if failures:
        summary = "; ".join(res["message"] for res in failures)
        return CheckResult(check_name=check_name, passed=False, message=summary, details={"jobs": job_results})

    return CheckResult(
        check_name=check_name, passed=True, message=success_message_template.format(count=len(job_results)), details={"jobs": job_results}
    )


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
        job_data, error = _fetch_jenkins_job_data(self._session, job_name, jenkins_url, headers, timeout, unit_name, "pre-check")
        if error is not None or job_data is None:
            return error or {"job": job_name, "passed": False, "message": f"Jenkins job '{job_name}': invalid JSON response."}

        in_queue = bool(job_data.get("inQueue", False))
        raw_color = job_data.get("color")
        color = raw_color if isinstance(raw_color, str) else ""
        is_animating = color.endswith(JENKINS_COLOR_RUNNING_SUFFIX)

        is_busy = in_queue or is_animating
        message = f"Jenkins job '{job_name}' is currently queued or running." if is_busy else f"Jenkins job '{job_name}' exists and is idle."
        return {"job": job_name, "passed": not is_busy, "in_queue": in_queue, "building": is_animating, "color": raw_color, "message": message}

    def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
        """Check that every Jenkins job for unit in PipelineInventory exists and is not running."""
        return _run_jenkins_job_check(
            check_name=self.name,
            skip_message="No Jenkins jobs found in pipeline inventory; skipping Jenkins pre-check.",
            success_message_template="All {count} Jenkins job(s) exist and are idle.",
            unit=unit,
            context=context,
            pipeline_inventory=self._pipeline_inventory,
            check_job=self._check_single_job,
        )


class JenkinsTriggerPostCheck(PostCheck):
    """Verifies that all Jenkins jobs for a Migration Unit exist and are in a valid state (read-only)."""

    def __init__(self, pipeline_inventory: PipelineInventoryClient, session: requests.Session | None = None) -> None:
        if pipeline_inventory is None:
            raise ValueError("pipeline_inventory must be provided via dependency injection.")
        self._pipeline_inventory = pipeline_inventory
        self._session = session or build_http_session(allowed_methods={"GET"})

    @property
    def name(self) -> str:
        """Human-readable identifier for this Post-check."""
        return "jenkins_trigger_post_check"

    def _verify_single_job(self, job_name: str, jenkins_url: str, headers: dict[str, str], timeout: float, unit_name: str) -> dict[str, Any]:
        job_data, error = _fetch_jenkins_job_data(self._session, job_name, jenkins_url, headers, timeout, unit_name, "post-check")
        if error is not None or job_data is None:
            return error or {"job": job_name, "passed": False, "message": f"Jenkins job '{job_name}': invalid JSON response."}

        buildable = job_data.get("buildable")
        raw_color = job_data.get("color")
        color = raw_color if isinstance(raw_color, str) else ""
        in_queue = bool(job_data.get("inQueue", False))
        is_animating = color.endswith(JENKINS_COLOR_RUNNING_SUFFIX)
        is_disabled = buildable is False or color == JENKINS_COLOR_DISABLED
        is_busy = in_queue or is_animating

        if is_disabled:
            message = f"Jenkins job '{job_name}' is disabled or not buildable."
        elif is_busy:
            message = f"Jenkins job '{job_name}' is currently queued or running."
        else:
            message = f"Jenkins job '{job_name}' exists and is in a valid state."

        return {
            "job": job_name,
            "passed": not is_disabled and not is_busy,
            "buildable": buildable,
            "in_queue": in_queue,
            "building": is_animating,
            "color": raw_color,
            "message": message,
        }

    def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
        """Verify that every Jenkins job for unit in PipelineInventory exists and is in a valid state."""
        return _run_jenkins_job_check(
            check_name=self.name,
            skip_message="No Jenkins jobs found in pipeline inventory; skipping Jenkins post-check.",
            success_message_template="All {count} Jenkins job(s) exist and are in a valid state.",
            unit=unit,
            context=context,
            pipeline_inventory=self._pipeline_inventory,
            check_job=self._verify_single_job,
        )
