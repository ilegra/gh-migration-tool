"""GitHub repository provisioning, team assignment, and ruleset setup."""

from __future__ import annotations

import logging
import urllib.parse
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any

import requests

from gh_migration_tool.contracts import GitHubSetup, MigrationUnit, SetupResult, WaveContext
from gh_migration_tool.destinations.github.auth import github_headers
from gh_migration_tool.engine._http import DEFAULT_HTTP_TIMEOUT_SECONDS, build_http_session

logger = logging.getLogger(__name__)


def parse_github_owner_repo(destination_url: str) -> tuple[str, str]:
    """Extract (owner, repo) from a GitHub HTTPS or SSH repository URL."""
    clean = destination_url.strip().rstrip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]

    if clean.startswith("git@"):
        # git@github.com:org/repo
        path_part = clean.split(":", 1)[1]
    else:
        parsed = urllib.parse.urlparse(clean)
        path_part = parsed.path.lstrip("/")

    parts = [p for p in path_part.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Cannot parse GitHub owner/repo from destination_url '{destination_url}'.")
    return parts[-2], parts[-1]


def _parse_bypass_app_ids(raw: str) -> tuple[int, ...]:
    """Parse comma-separated positive GitHub App IDs, preserving order without duplicates."""
    app_ids: dict[int, None] = {}
    for token in raw.split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        error_msg = f"Invalid GitHub App ID '{cleaned}' in GITHUB_RULESET_BYPASS_APP_IDS. Expected a positive integer."
        try:
            app_id = int(cleaned)
        except ValueError as exc:
            raise ValueError(error_msg) from exc
        if app_id <= 0:
            raise ValueError(error_msg)
        app_ids.setdefault(app_id, None)
    return tuple(app_ids)


def _merge_ruleset_bypass_actors(ruleset: dict[str, Any], bypass_app_ids: Sequence[int]) -> tuple[dict[str, Any], int]:
    """Return a copy of ruleset with default Integration bypass actors merged without duplicates."""
    if not bypass_app_ids:
        return ruleset, 0

    existing_actors = ruleset.get("bypass_actors")
    base_actors = existing_actors if isinstance(existing_actors, list) else []
    existing_integration_ids = {
        actor["actor_id"]
        for actor in base_actors
        if isinstance(actor, dict)
        and actor.get("actor_type") == "Integration"
        and isinstance(actor.get("actor_id"), int)
        and not isinstance(actor.get("actor_id"), bool)
    }

    new_actors: list[dict[str, Any]] = []
    for app_id in bypass_app_ids:
        if app_id in existing_integration_ids:
            continue
        new_actors.append({"actor_id": app_id, "actor_type": "Integration", "bypass_mode": "always"})
        existing_integration_ids.add(app_id)

    if not new_actors:
        return ruleset, 0

    return {**ruleset, "bypass_actors": [*base_actors, *new_actors]}, len(new_actors)


def resolve_github_target(unit: MigrationUnit, context: WaveContext) -> tuple[str, str, str, dict[str, str]] | None:
    """Resolve (owner, repo, api_url, headers) for a unit, or None if unconfigured."""
    if context.github_token_provider is None:
        return None
    owner, repo = parse_github_owner_repo(unit.destination_url)
    token = context.github_token_provider.get_token()
    api_url = context.settings.github_api_url.rstrip("/")
    return owner, repo, api_url, github_headers(token)


def update_repository_default_branch(unit: MigrationUnit, context: WaveContext, session: requests.Session | None = None) -> tuple[bool, str]:
    """Update a destination GitHub repository's default branch via PATCH /repos/{owner}/{repo}.

    Intended to run after git sync so the target branch exists on GitHub.

    Args:
        unit: Migration unit containing ``destination_url`` and optional ``default_branch``.
        context: Wave runtime context providing GitHub API settings and token provider.
        session: Optional HTTP session for connection reuse or testing.

    Returns:
        Tuple of ``(passed, error_message)``. When ``unit.default_branch`` is unset,
        returns ``(True, "")`` without issuing an HTTP request.
    """
    if not unit.default_branch:
        return True, ""

    target = resolve_github_target(unit, context)
    if target is None:
        return False, "GitHubAppTokenProvider is not configured."

    owner, repo, api_url, headers = target
    url = f"{api_url}/repos/{owner}/{repo}"
    timeout = context.settings.http_timeout_seconds
    with nullcontext(session) if session is not None else build_http_session() as http_session:
        try:
            resp = http_session.patch(url, headers=headers, json={"default_branch": unit.default_branch}, timeout=timeout)
        except requests.RequestException as exc:
            logger.error("Failed to set default branch '%s' on '%s/%s': %s", unit.default_branch, owner, repo, exc)
            return False, f"Failed to set default branch '{unit.default_branch}' on '{owner}/{repo}': {exc}"

    if resp.status_code == 200:
        logger.info("Set default branch to '%s' on '%s/%s'", unit.default_branch, owner, repo)
        return True, ""

    if resp.status_code == 422:
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("message"):
                detail = f" ({body['message']})"
        except ValueError:
            pass
        msg = (
            f"Failed to set default branch '{unit.default_branch}' on '{owner}/{repo}': "
            f"HTTP 422{detail}. Verify the branch exists on the destination after sync."
        )
        logger.error("%s", msg)
        return False, msg

    msg = f"Failed to set default branch '{unit.default_branch}' on '{owner}/{repo}': HTTP {resp.status_code}."
    logger.error("%s", msg)
    return False, msg


class VerifyRepoExistsGitHubSetup(GitHubSetup):
    """Read-only GitHubSetup for repositories already provisioned externally (e.g. via IaC).

    Verifies that the target GitHub repository exists using a single
    ``GET /repos/{owner}/{repo}`` request. It does not create repositories,
    apply repository settings, assign teams, or reconcile rulesets.
    """

    def __init__(self, session: requests.Session | None = None) -> None:
        self._session = session or build_http_session()

    def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        """Verify destination repository existence on GitHub."""
        target = resolve_github_target(unit, context)
        if target is None:
            return SetupResult(unit_name=unit.name, passed=False, message="GitHubAppTokenProvider is not configured.")

        owner, repo, api_url, headers = target
        url = f"{api_url}/repos/{owner}/{repo}"

        try:
            response = self._session.get(url, headers=headers, timeout=context.settings.http_timeout_seconds)
        except requests.RequestException as exc:
            logger.error("GitHub repository verification failed for '%s/%s': %s", owner, repo, exc)
            return SetupResult(unit_name=unit.name, passed=False, message=f"Repository '{owner}/{repo}' verification failed: {exc}")
        if response.status_code == 200:
            return SetupResult(unit_name=unit.name, passed=True, message=f"Verified repository '{owner}/{repo}' exists.", created=False)

        return SetupResult(
            unit_name=unit.name, passed=False, message=(f"Repository '{owner}/{repo}' verification failed: HTTP {response.status_code}.")
        )


class GitHubApiSetup(GitHubSetup):
    """Idempotently creates/reuses a GitHub repo and reconciles its configuration."""

    def __init__(self, session: requests.Session | None = None) -> None:
        self._session = session or build_http_session()

    def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        """Ensure GitHub repository exists, then apply settings, teams, and rulesets."""
        target = resolve_github_target(unit, context)
        if target is None:
            return SetupResult(unit_name=unit.name, passed=False, message="GitHubAppTokenProvider is not configured.")

        owner, repo, api_url, headers = target
        bypass_app_ids = _parse_bypass_app_ids(context.settings.github_ruleset_bypass_app_ids)
        timeout = context.settings.http_timeout_seconds

        created = False
        repo_url = f"{api_url}/repos/{owner}/{repo}"
        try:
            get_resp = self._session.get(repo_url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            logger.error("Failed to inspect repository '%s/%s': %s", owner, repo, exc)
            return SetupResult(unit_name=unit.name, passed=False, message=f"Failed to inspect repository '{owner}/{repo}': {exc}")

        if get_resp.status_code == 404:
            create_url = f"{api_url}/orgs/{owner}/repos"
            payload: dict[str, Any] = {"name": repo, "visibility": unit.visibility, "private": unit.visibility != "public"}
            try:
                create_resp = self._session.post(create_url, headers=headers, json=payload, timeout=timeout)
            except requests.RequestException as exc:
                logger.error("Failed to create repository '%s/%s': %s", owner, repo, exc)
                return SetupResult(unit_name=unit.name, passed=False, message=f"Failed to create repository '{owner}/{repo}': {exc}")
            if create_resp.status_code in (200, 201):
                created = True
            elif create_resp.status_code == 422:
                # Race condition: repository was created concurrently
                created = False
            else:
                return SetupResult(
                    unit_name=unit.name, passed=False, message=(f"Failed to create repository '{owner}/{repo}': HTTP {create_resp.status_code}.")
                )
        elif get_resp.status_code != 200:
            return SetupResult(
                unit_name=unit.name, passed=False, message=(f"Failed to inspect repository '{owner}/{repo}': HTTP {get_resp.status_code}.")
            )

        if unit.repository_settings:
            try:
                ok, err = self._apply_repository_settings(api_url, owner, repo, headers, unit.repository_settings, timeout=timeout)
            except requests.RequestException as exc:
                logger.error("Failed to apply repository settings on '%s/%s': %s", owner, repo, exc)
                return SetupResult(
                    unit_name=unit.name, passed=False, created=created, message=(f"Failed to apply repository settings on '{owner}/{repo}': {exc}")
                )
            if not ok:
                return SetupResult(unit_name=unit.name, passed=False, created=created, message=err)

        missing_teams: list[str] = []
        for team_slug, permission in unit.teams.items():
            team_url = f"{api_url}/orgs/{owner}/teams/{team_slug}/repos/{owner}/{repo}"
            try:
                team_resp = self._session.put(team_url, headers=headers, json={"permission": permission}, timeout=timeout)
            except requests.RequestException as exc:
                logger.error("Failed to assign team '%s' to '%s/%s': %s", team_slug, owner, repo, exc)
                return SetupResult(
                    unit_name=unit.name,
                    passed=False,
                    created=created,
                    message=(f"Failed to assign team '{team_slug}' to '{owner}/{repo}': {exc}"),
                    missing_teams=missing_teams,
                )
            if team_resp.status_code == 404:
                logger.warning("Skipping missing team '%s' for '%s/%s': team does not exist in GitHub (HTTP 404).", team_slug, owner, repo)
                missing_teams.append(team_slug)
                continue
            if team_resp.status_code not in (200, 201, 204):
                return SetupResult(
                    unit_name=unit.name,
                    passed=False,
                    created=created,
                    message=(f"Failed to assign team '{team_slug}' to '{owner}/{repo}': HTTP {team_resp.status_code}."),
                    missing_teams=missing_teams,
                )

        if unit.rulesets:
            try:
                existing_rulesets = self._list_rulesets(api_url, owner, repo, headers, timeout=timeout)
                for ruleset in unit.rulesets:
                    ok, err = self._reconcile_ruleset(
                        api_url, owner, repo, headers, ruleset, existing_rulesets, bypass_app_ids=bypass_app_ids, timeout=timeout
                    )
                    if not ok:
                        return SetupResult(unit_name=unit.name, passed=False, created=created, message=err, missing_teams=missing_teams)
            except requests.RequestException as exc:
                logger.error("Failed to reconcile rulesets on '%s/%s': %s", owner, repo, exc)
                return SetupResult(
                    unit_name=unit.name,
                    passed=False,
                    created=created,
                    message=(f"Failed to reconcile rulesets on '{owner}/{repo}': {exc}"),
                    missing_teams=missing_teams,
                )

        message = (
            f"GitHub setup completed for '{owner}/{repo}' (missing teams skipped: {', '.join(missing_teams)})."
            if missing_teams
            else f"GitHub setup completed for '{owner}/{repo}'."
        )
        return SetupResult(unit_name=unit.name, passed=True, created=created, message=message, missing_teams=missing_teams)

    def _apply_repository_settings(
        self,
        api_url: str,
        owner: str,
        repo: str,
        headers: dict[str, str],
        repository_settings: dict[str, Any],
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> tuple[bool, str]:
        url = f"{api_url}/repos/{owner}/{repo}"
        resp = self._session.patch(url, headers=headers, json=repository_settings, timeout=timeout)
        if resp.status_code == 200:
            logger.info("Applied repository settings (%s) on '%s/%s'", ", ".join(sorted(repository_settings)), owner, repo)
            return True, ""
        return (False, f"Failed to apply repository settings on '{owner}/{repo}': HTTP {resp.status_code}.")

    def _list_rulesets(
        self, api_url: str, owner: str, repo: str, headers: dict[str, str], timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS
    ) -> dict[str, int]:
        url = f"{api_url}/repos/{owner}/{repo}/rulesets"
        resp = self._session.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return {}
        items = resp.json()
        if not isinstance(items, list):
            return {}
        return {str(item["name"]): int(item["id"]) for item in items if isinstance(item, dict) and "name" in item and "id" in item}

    def _reconcile_ruleset(
        self,
        api_url: str,
        owner: str,
        repo: str,
        headers: dict[str, str],
        ruleset: dict[str, Any],
        existing: dict[str, int],
        bypass_app_ids: Sequence[int] = (),
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> tuple[bool, str]:
        name = str(ruleset.get("name", "")).strip()
        payload, added_count = _merge_ruleset_bypass_actors(ruleset, bypass_app_ids)
        if added_count:
            logger.debug("Injected %d default bypass actor(s) into ruleset '%s' for '%s/%s'", added_count, name, owner, repo)
        if name and name in existing:
            ruleset_id = existing[name]
            url = f"{api_url}/repos/{owner}/{repo}/rulesets/{ruleset_id}"
            resp = self._session.put(url, headers=headers, json=payload, timeout=timeout)
        else:
            url = f"{api_url}/repos/{owner}/{repo}/rulesets"
            resp = self._session.post(url, headers=headers, json=payload, timeout=timeout)

        if resp.status_code in (200, 201):
            return True, ""
        return (False, f"Failed to reconcile ruleset '{name}' on '{owner}/{repo}': HTTP {resp.status_code}.")
