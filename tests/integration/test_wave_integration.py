"""Integration test for FileWaveLoader + MigrationTool + ReportFormatter."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import responses

from gh_migration_tool import (
    BitbucketCloudOriginLock,
    CheckResult,
    GitHubSetup,
    MigrationSettings,
    MigrationStageResult,
    MigrationTool,
    MigrationUnit,
    Migrator,
    OriginLock,
    OriginLockResult,
    OriginSnapshot,
    PipelineMigrationResult,
    PipelineMigrator,
    PostCheck,
    PreCheck,
    ReportFormatter,
    SetupResult,
    UnitStatus,
    WaveContext,
)


class _PassPre(PreCheck):
    @property
    def name(self) -> str:
        return "pass_pre"

    def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
        return CheckResult(self.name, True, "ok")


class _PassSetup(GitHubSetup):
    def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        return SetupResult(unit.name, True, "ok", created=True)


class _PassMigrator(Migrator):
    def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
        return MigrationStageResult(
            unit_name=unit.name,
            passed=True,
            origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "abc"}),
            evaluated_branches=["main"],
            updated_branches=["main"],
        )


class _PassPost(PostCheck):
    @property
    def name(self) -> str:
        return "pass_post"

    def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
        return CheckResult(self.name, True, "ok")


def test_given_yaml_manifest_when_running_end_to_end_wave_then_produces_succeeded_report(tmp_path: Path) -> None:
    manifest = tmp_path / "wave.yaml"
    manifest.write_text(
        """
units:
  - name: demo-repo
    origin_url: https://dev.azure.com/org/proj/_git/demo-repo
    destination_url: https://github.com/org/demo-repo.git
    project: proj
""",
        encoding="utf-8",
    )

    inv_client = MagicMock()
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_PassMigrator(),
        post_checks=[_PassPost()],
        inventory_client=inv_client,
    )

    report = runner.run(manifest)
    rendered = ReportFormatter.to_markdown(report)

    assert report.status_counts[UnitStatus.SUCCEEDED] == 1
    assert "demo-repo" in rendered
    inv_client.update_progress.assert_called_once()


def test_given_yaml_manifest_and_pipeline_migrator_when_running_wave_then_commits_change_to_destination_repo(tmp_path: Path) -> None:
    dest_repo = tmp_path / "dest.git"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(dest_repo)], check=True, capture_output=True, text=True)

    manifest = tmp_path / "wave.yaml"
    manifest.write_text(
        f"""
units:
  - name: demo-repo
    origin_url: https://dev.azure.com/org/proj/_git/demo-repo
    destination_url: {dest_repo.as_uri()}
    project: proj
""",
        encoding="utf-8",
    )

    def _commit_and_push_file(
        repo_url: str, work_dir: Path, rel_path: str, content: str, commit_message: str, push_refspec: str, branch: str | None = None
    ) -> None:
        clone_cmd = ["git", "clone"]
        if branch is not None:
            clone_cmd.extend(["--branch", branch])
        clone_cmd.extend([repo_url, str(work_dir)])
        subprocess.run(clone_cmd, check=True, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=work_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Migration Bot"], cwd=work_dir, check=True)
        target = work_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", rel_path], cwd=work_dir, check=True)
        subprocess.run(["git", "commit", "-m", commit_message], cwd=work_dir, check=True, capture_output=True, text=True)
        subprocess.run(["git", "push", "origin", push_refspec], cwd=work_dir, check=True, capture_output=True, text=True)

    class _GitMirrorMigrator(Migrator):
        def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
            _commit_and_push_file(
                repo_url=unit.destination_url,
                work_dir=tmp_path / "mirror-work",
                rel_path="README.md",
                content="# Demo Repo\n",
                commit_message="chore: initial mirror",
                push_refspec="HEAD:main",
            )
            return MigrationStageResult(
                unit_name=unit.name,
                passed=True,
                origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "abc"}),
                evaluated_branches=["main"],
                updated_branches=["main"],
            )

    class _WorkflowCommitPipelineMigrator(PipelineMigrator):
        @property
        def name(self) -> str:
            return "workflow_commit_migrator"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
            _commit_and_push_file(
                repo_url=unit.destination_url,
                work_dir=tmp_path / "pipeline-work",
                rel_path=".github/workflows/ci.yml",
                content="name: CI\non: [push]\n",
                commit_message="ci: add migrated GitHub Actions workflow",
                push_refspec="main",
                branch="main",
            )
            return PipelineMigrationResult(migrator_name=self.name, passed=True, message="Committed .github/workflows/ci.yml")

    class _VerifyWorkflowPostCheck(PostCheck):
        @property
        def name(self) -> str:
            return "verify_workflow_post"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
            out = subprocess.run(
                ["git", "--git-dir", str(dest_repo), "show", "main:.github/workflows/ci.yml"], check=False, capture_output=True, text=True
            )
            passed = out.returncode == 0 and "name: CI" in out.stdout
            return CheckResult(self.name, passed, "ok" if passed else out.stderr)

    inv_client = MagicMock()
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_GitMirrorMigrator(),
        post_checks=[_VerifyWorkflowPostCheck()],
        inventory_client=inv_client,
        pipeline_migrators=[_WorkflowCommitPipelineMigrator()],
    )

    report = runner.run(manifest)

    assert report.status_counts[UnitStatus.SUCCEEDED] == 1
    assert len(report.records[0].pipeline_migrations) == 1
    assert report.records[0].pipeline_migrations[0].passed is True

    committed = subprocess.run(
        ["git", "--git-dir", str(dest_repo), "show", "main:.github/workflows/ci.yml"], check=True, capture_output=True, text=True
    )
    assert "name: CI" in committed.stdout
    inv_client.update_progress.assert_called_once()


def test_given_bitbucket_origin_lock_when_running_wave_then_locks_succeeded_rolls_back_on_inventory_failure_and_skips_on_lock_failure(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "wave_lock.yaml"
    manifest.write_text(
        """
units:
  - name: repo-lock-ok
    origin_url: https://bitbucket.org/acme-ws/repo-lock-ok.git
    destination_url: https://github.com/acme/repo-lock-ok.git
    lock_origin: true
  - name: repo-opt-out
    origin_url: https://bitbucket.org/acme-ws/repo-opt-out.git
    destination_url: https://github.com/acme/repo-opt-out.git
    lock_origin: false
  - name: repo-lock-fail
    origin_url: https://bitbucket.org/acme-ws/repo-lock-fail.git
    destination_url: https://github.com/acme/repo-lock-fail.git
    lock_origin: true
  - name: repo-inv-fail-rollback
    origin_url: https://bitbucket.org/acme-ws/repo-inv-fail-rollback.git
    destination_url: https://github.com/acme/repo-inv-fail-rollback.git
    lock_origin: true
""",
        encoding="utf-8",
    )

    inv_client = MagicMock()

    def _update_progress(*, repository_name: str, status: str, project: str | None = None) -> None:
        if repository_name == "repo-inv-fail-rollback":
            raise RuntimeError("sheet write error")

    inv_client.update_progress.side_effect = _update_progress
    settings = MigrationSettings(origin_token="bb-admin-token", http_max_retries=0)

    with responses.RequestsMock() as rsps:
        # repo-lock-ok: lock succeeds
        rsps.add(
            responses.GET, "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-lock-ok/branch-restrictions", json={"values": []}, status=200
        )
        rsps.add(
            responses.POST,
            "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-lock-ok/branch-restrictions",
            json={"id": 1, "kind": "push", "pattern": "*"},
            status=201,
        )
        # repo-lock-fail: lock returns HTTP 403
        rsps.add(
            responses.GET,
            "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-lock-fail/branch-restrictions",
            json={"error": {"message": "Forbidden"}},
            status=403,
        )
        # repo-inv-fail-rollback: lock succeeds, then inventory fails -> automatic unlock
        rsps.add(
            responses.GET,
            "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-inv-fail-rollback/branch-restrictions",
            json={"values": []},
            status=200,
        )
        rsps.add(
            responses.POST,
            "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-inv-fail-rollback/branch-restrictions",
            json={"id": 77, "kind": "push", "pattern": "*"},
            status=201,
        )
        rsps.add(
            responses.GET,
            "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-inv-fail-rollback/branch-restrictions",
            json={"values": [{"id": 77, "kind": "push", "pattern": "*", "users": [], "groups": []}]},
            status=200,
        )
        rsps.add(responses.DELETE, "https://api.bitbucket.org/2.0/repositories/acme-ws/repo-inv-fail-rollback/branch-restrictions/77", status=204)

        runner = MigrationTool(
            settings=settings,
            pre_checks=[],
            github_setup=_PassSetup(),
            migrator=_PassMigrator(),
            post_checks=[],
            inventory_client=inv_client,
            origin_lock=BitbucketCloudOriginLock(),
        )
        report = runner.run(manifest)

    by_name = {r.unit.name: r for r in report.records}
    assert by_name["repo-lock-ok"].status == UnitStatus.SUCCEEDED
    assert by_name["repo-lock-ok"].origin_lock_result is not None
    assert by_name["repo-lock-ok"].origin_lock_result.passed is True
    assert by_name["repo-lock-ok"].origin_unlock_result is None
    assert by_name["repo-opt-out"].status == UnitStatus.SUCCEEDED
    assert by_name["repo-opt-out"].origin_lock_result is None
    assert by_name["repo-lock-fail"].status == UnitStatus.ORIGIN_LOCK_FAILED
    assert by_name["repo-lock-fail"].inventory_result is None
    assert by_name["repo-inv-fail-rollback"].status == UnitStatus.INVENTORY_UPDATE_FAILED
    assert by_name["repo-inv-fail-rollback"].origin_lock_result is not None
    assert by_name["repo-inv-fail-rollback"].origin_lock_result.passed is True
    assert by_name["repo-inv-fail-rollback"].origin_unlock_result is not None
    assert by_name["repo-inv-fail-rollback"].origin_unlock_result.passed is True
    assert by_name["repo-inv-fail-rollback"].origin_unlock_result.details["push_restrictions_removed"] == 1

    updated_statuses = {call.kwargs["repository_name"]: call.kwargs["status"] for call in inv_client.update_progress.call_args_list}
    assert updated_statuses == {"repo-lock-ok": "migrated", "repo-opt-out": "active_in_both", "repo-inv-fail-rollback": "migrated"}


def test_given_no_origin_lock_when_running_wave_then_completes_without_locking(tmp_path: Path) -> None:
    manifest = tmp_path / "wave_no_lock.yaml"
    manifest.write_text(
        """
units:
  - name: repo-a
    origin_url: https://bitbucket.org/acme-ws/repo-a.git
    destination_url: https://github.com/acme/repo-a.git
""",
        encoding="utf-8",
    )

    inv_client = MagicMock()
    runner = MigrationTool(
        settings=MigrationSettings(), pre_checks=[], github_setup=_PassSetup(), migrator=_PassMigrator(), post_checks=[], inventory_client=inv_client
    )
    report = runner.run(manifest)

    assert report.status_counts[UnitStatus.SUCCEEDED] == 1
    assert report.records[0].origin_lock_result is None
    assert report.records[0].origin_unlock_result is None
    inv_client.update_progress.assert_called_once()


def test_given_reversible_pipeline_migrator_when_subsequent_pipeline_migrator_fails_then_restores_previous_config_from_wave_context(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "wave_pipeline_rollback.yaml"
    manifest.write_text(
        """
units:
  - name: service-api
    origin_url: https://bitbucket.org/acme-ws/service-api.git
    destination_url: https://github.com/acme/service-api.git
    lock_origin: true
""",
        encoding="utf-8",
    )

    jenkins_configs: dict[str, str] = {"service-api": "<project><scm>BitbucketSCMSource</scm></project>"}

    class _JenkinsScmMigrator(PipelineMigrator):
        @property
        def name(self) -> str:
            return "jenkins_scm_update"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
            previous_xml = jenkins_configs[unit.name]
            jenkins_configs[unit.name] = "<project><scm>GitHubSCMSource</scm></project>"
            return PipelineMigrationResult(migrator_name=self.name, passed=True, message="Updated Jenkins SCM to GitHub", rollback_data=previous_xml)

        def rollback(self, unit: MigrationUnit, context: WaveContext) -> PipelineMigrationResult:
            previous_xml = context.get_pipeline_state(unit.name, self.name)
            if not isinstance(previous_xml, str):
                return PipelineMigrationResult(migrator_name=self.name, passed=False, message="Missing cached Jenkins config.xml")
            jenkins_configs[unit.name] = previous_xml
            return PipelineMigrationResult(migrator_name=self.name, passed=True, message="Restored Jenkins config.xml")

    class _FailingFollowUpMigrator(PipelineMigrator):
        @property
        def name(self) -> str:
            return "webhook_migrator"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
            return PipelineMigrationResult(migrator_name=self.name, passed=False, message="Webhook registration failed")

    inv_client = MagicMock()
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_PassMigrator(),
        pipeline_migrators=[_JenkinsScmMigrator(), _FailingFollowUpMigrator()],
        post_checks=[_PassPost()],
        inventory_client=inv_client,
    )

    report = runner.run(manifest)

    assert report.status_counts[UnitStatus.PIPELINE_MIGRATION_FAILED] == 1
    assert jenkins_configs["service-api"] == "<project><scm>BitbucketSCMSource</scm></project>"
    assert len(report.records[0].pipeline_rollbacks) == 1
    assert report.records[0].pipeline_rollbacks[0].passed is True
    inv_client.update_progress.assert_not_called()


def test_given_inventory_failure_after_pipeline_and_origin_lock_when_running_wave_then_unlocks_origin_and_restores_pipeline_state(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "wave_full_rollback.yaml"
    manifest.write_text(
        """
units:
  - name: service-api
    origin_url: https://bitbucket.org/acme-ws/service-api.git
    destination_url: https://github.com/acme/service-api.git
    lock_origin: true
""",
        encoding="utf-8",
    )

    jenkins_configs: dict[str, str] = {"service-api": "<project><scm>BitbucketSCMSource</scm></project>"}
    lock_events: list[str] = []

    class _JenkinsScmMigrator(PipelineMigrator):
        @property
        def name(self) -> str:
            return "jenkins_scm_update"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
            previous_xml = jenkins_configs[unit.name]
            jenkins_configs[unit.name] = "<project><scm>GitHubSCMSource</scm></project>"
            return PipelineMigrationResult(migrator_name=self.name, passed=True, message="Updated Jenkins SCM", rollback_data=previous_xml)

        def rollback(self, unit: MigrationUnit, context: WaveContext) -> PipelineMigrationResult:
            previous_xml = context.get_pipeline_state(unit.name, self.name)
            if not isinstance(previous_xml, str):
                return PipelineMigrationResult(migrator_name=self.name, passed=False, message="Missing cached Jenkins config.xml")
            jenkins_configs[unit.name] = previous_xml
            return PipelineMigrationResult(migrator_name=self.name, passed=True, message="Restored Jenkins config.xml")

    class _StubOriginLock(OriginLock):
        @property
        def name(self) -> str:
            return "stub_origin_lock"

        def lock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult:
            lock_events.append(f"lock:{unit.name}")
            return OriginLockResult(unit_name=unit.name, passed=True, lock_name=self.name)

        def unlock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult:
            lock_events.append(f"unlock:{unit.name}")
            return OriginLockResult(unit_name=unit.name, passed=True, lock_name=self.name)

    inv_client = MagicMock()
    inv_client.update_progress.side_effect = RuntimeError("inventory unavailable")

    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_PassMigrator(),
        pipeline_migrators=[_JenkinsScmMigrator()],
        post_checks=[_PassPost()],
        origin_lock=_StubOriginLock(),
        inventory_client=inv_client,
    )

    report = runner.run(manifest)

    assert report.status_counts[UnitStatus.INVENTORY_UPDATE_FAILED] == 1
    assert lock_events == ["lock:service-api", "unlock:service-api"]
    assert jenkins_configs["service-api"] == "<project><scm>BitbucketSCMSource</scm></project>"
    assert report.records[0].origin_unlock_result is not None and report.records[0].origin_unlock_result.passed is True
    assert len(report.records[0].pipeline_rollbacks) == 1
    assert report.records[0].pipeline_rollbacks[0].passed is True


class _MigrationStatus(Enum):
    MIGRATED = "migrated"
    ACTIVE_IN_BOTH = "active_in_both"
    WAITING = "waiting"


class _InMemoryInventory:
    """Minimal in-memory InventoryClient stub for wave integration testing."""

    def __init__(self, records: dict[tuple[str, str | None], _MigrationStatus]) -> None:
        self._records: dict[tuple[str, str | None], _MigrationStatus] = dict(records)

    def get_repository(self, repository_name: str, project: str | None = None) -> SimpleNamespace | None:
        status = self._records.get((repository_name, project))
        if status is None:
            return None
        return SimpleNamespace(name=repository_name, project=project, migration_status=status)

    def update_progress(self, repository_name: str, status: str, project: str | None = None) -> SimpleNamespace:
        new_status = _MigrationStatus(status.strip().lower())
        self._records[(repository_name, project)] = new_status
        return SimpleNamespace(name=repository_name, project=project, migration_status=new_status)


def test_given_wave_with_already_migrated_and_pending_units_when_running_wave_then_skips_migrated_without_downstream_calls(tmp_path: Path) -> None:
    manifest = tmp_path / "wave_skip_migrated.yaml"
    manifest.write_text(
        """
units:
  - name: already-migrated
    origin_url: https://bitbucket.org/acme-ws/already-migrated.git
    destination_url: https://github.com/acme/already-migrated.git
    project: proj
    lock_origin: true
  - name: pending-repo
    origin_url: https://bitbucket.org/acme-ws/pending-repo.git
    destination_url: https://github.com/acme/pending-repo.git
    project: proj
    lock_origin: true
""",
        encoding="utf-8",
    )

    pre_calls: list[str] = []
    setup_calls: list[str] = []
    lock_calls: list[str] = []
    migrate_calls: list[str] = []
    post_calls: list[str] = []

    class _TrackingPre(PreCheck):
        @property
        def name(self) -> str:
            return "track_pre"

        def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
            pre_calls.append(unit.name)
            return CheckResult(self.name, True, "ok")

    class _TrackingSetup(GitHubSetup):
        def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
            setup_calls.append(unit.name)
            return SetupResult(unit.name, True, "ok")

    class _TrackingLock(OriginLock):
        @property
        def name(self) -> str:
            return "track_lock"

        def lock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult:
            lock_calls.append(unit.name)
            return OriginLockResult(unit_name=unit.name, passed=True, lock_name=self.name)

        def unlock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult:
            return OriginLockResult(unit_name=unit.name, passed=True, lock_name=self.name)

    class _TrackingMigrator(Migrator):
        def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
            migrate_calls.append(unit.name)
            return MigrationStageResult(unit_name=unit.name, passed=True, origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "abc"}))

    class _TrackingPost(PostCheck):
        @property
        def name(self) -> str:
            return "track_post"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
            post_calls.append(unit.name)
            return CheckResult(self.name, True, "ok")

    inv_client = _InMemoryInventory({("already-migrated", "proj"): _MigrationStatus.MIGRATED, ("pending-repo", "proj"): _MigrationStatus.WAITING})

    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_TrackingPre()],
        github_setup=_TrackingSetup(),
        origin_lock=_TrackingLock(),
        migrator=_TrackingMigrator(),
        post_checks=[_TrackingPost()],
        inventory_client=inv_client,
    )

    report = runner.run(manifest)
    by_name = {r.unit.name: r for r in report.records}
    markdown = ReportFormatter.to_markdown(report)
    console = ReportFormatter.to_console(report)
    skip_msg = "Skipped: already at inventory status 'migrated'."

    assert report.status_counts[UnitStatus.SKIPPED] == 1
    assert report.status_counts[UnitStatus.SUCCEEDED] == 1
    assert by_name["already-migrated"].status == UnitStatus.SKIPPED
    assert by_name["pending-repo"].status == UnitStatus.SUCCEEDED
    assert pre_calls == ["pending-repo"]
    assert setup_calls == ["pending-repo"]
    assert lock_calls == ["pending-repo"]
    assert migrate_calls == ["pending-repo"]
    assert post_calls == ["pending-repo"]

    migrated_rec = inv_client.get_repository("already-migrated", project="proj")
    pending_rec = inv_client.get_repository("pending-repo", project="proj")
    assert migrated_rec is not None and migrated_rec.migration_status == _MigrationStatus.MIGRATED
    assert pending_rec is not None and pending_rec.migration_status == _MigrationStatus.MIGRATED

    assert "`SKIPPED`: 1" in markdown
    assert "`SUCCEEDED`: 1" in markdown
    assert f"| already-migrated | `SKIPPED` | — | {skip_msg} |" in markdown
    assert "| pending-repo | `SUCCEEDED` | — | — |" in markdown
    assert "  SKIPPED: 1" in console
    assert "  SUCCEEDED: 1" in console
    assert f"  [SKIPPED] already-migrated - {skip_msg}" in console
    assert "  [SUCCEEDED] pending-repo" in console


def test_given_unlocked_unit_when_running_wave_and_rerunning_then_marks_active_in_both_and_skips_rerun(tmp_path: Path) -> None:
    manifest = tmp_path / "wave_unlocked.yaml"
    manifest.write_text(
        """
units:
  - name: dual-active-repo
    origin_url: https://bitbucket.org/acme-ws/dual-active-repo.git
    destination_url: https://github.com/acme/dual-active-repo.git
    project: proj
    lock_origin: false
""",
        encoding="utf-8",
    )

    migrate_calls: list[str] = []

    class _TrackingMigrator(Migrator):
        def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
            migrate_calls.append(unit.name)
            return MigrationStageResult(unit_name=unit.name, passed=True, origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "abc"}))

    inv_client = _InMemoryInventory({("dual-active-repo", "proj"): _MigrationStatus.WAITING})
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_TrackingMigrator(),
        post_checks=[_PassPost()],
        inventory_client=inv_client,
    )

    first_report = runner.run(manifest)
    first_rec = first_report.records[0]
    assert first_report.status_counts[UnitStatus.SUCCEEDED] == 1
    assert first_rec.status == UnitStatus.SUCCEEDED
    assert first_rec.inventory_result is not None
    assert first_rec.inventory_result.passed is True
    assert first_rec.inventory_result.target_status == "active_in_both"
    stored = inv_client.get_repository("dual-active-repo", project="proj")
    assert stored is not None and stored.migration_status == _MigrationStatus.ACTIVE_IN_BOTH
    assert migrate_calls == ["dual-active-repo"]

    second_report = runner.run(manifest)
    second_rec = second_report.records[0]
    assert second_report.status_counts[UnitStatus.SKIPPED] == 1
    assert second_rec.status == UnitStatus.SKIPPED
    assert second_rec.inventory_result is not None
    assert second_rec.inventory_result.passed is True
    assert second_rec.inventory_result.target_status == "active_in_both"
    assert "active_in_both" in second_rec.inventory_result.message
    assert migrate_calls == ["dual-active-repo"]


def test_given_active_in_both_unit_when_running_two_phase_cutover_with_lock_origin_true_then_locks_migrates_and_promotes_to_migrated(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "wave_cutover.yaml"
    manifest.write_text(
        """
units:
  - name: cutover-repo
    origin_url: https://bitbucket.org/acme-ws/cutover-repo.git
    destination_url: https://github.com/acme/cutover-repo.git
    project: proj
    lock_origin: true
""",
        encoding="utf-8",
    )

    lock_calls: list[str] = []
    pipeline_calls: list[str] = []

    class _TrackingLock(OriginLock):
        @property
        def name(self) -> str:
            return "track_lock"

        def lock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult:
            lock_calls.append(unit.name)
            return OriginLockResult(unit_name=unit.name, passed=True, lock_name=self.name)

        def unlock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult:
            return OriginLockResult(unit_name=unit.name, passed=True, lock_name=self.name)

    class _TrackingPipeline(PipelineMigrator):
        @property
        def name(self) -> str:
            return "track_pipeline"

        def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
            pipeline_calls.append(unit.name)
            return PipelineMigrationResult(migrator_name=self.name, passed=True, message="cutover ok")

    inv_client = _InMemoryInventory({("cutover-repo", "proj"): _MigrationStatus.ACTIVE_IN_BOTH})
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        origin_lock=_TrackingLock(),
        migrator=_PassMigrator(),
        pipeline_migrators=[_TrackingPipeline()],
        post_checks=[_PassPost()],
        inventory_client=inv_client,
    )

    report = runner.run(manifest)
    rec = report.records[0]

    assert report.status_counts[UnitStatus.SUCCEEDED] == 1
    assert rec.status == UnitStatus.SUCCEEDED
    assert lock_calls == ["cutover-repo"]
    assert pipeline_calls == ["cutover-repo"]
    assert rec.inventory_result is not None
    assert rec.inventory_result.passed is True
    assert rec.inventory_result.target_status == "migrated"
    stored = inv_client.get_repository("cutover-repo", project="proj")
    assert stored is not None and stored.migration_status == _MigrationStatus.MIGRATED


def test_given_already_migrated_unit_when_running_downgrade_guard_wave_with_lock_origin_false_then_skips_and_preserves_migrated_status(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "wave_downgrade_guard.yaml"
    manifest.write_text(
        """
units:
  - name: finalized-repo
    origin_url: https://bitbucket.org/acme-ws/finalized-repo.git
    destination_url: https://github.com/acme/finalized-repo.git
    project: proj
    lock_origin: false
""",
        encoding="utf-8",
    )

    migrate_calls: list[str] = []

    class _TrackingMigrator(Migrator):
        def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
            migrate_calls.append(unit.name)
            return MigrationStageResult(unit_name=unit.name, passed=True, origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "abc"}))

    inv_client = _InMemoryInventory({("finalized-repo", "proj"): _MigrationStatus.MIGRATED})
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_TrackingMigrator(),
        post_checks=[_PassPost()],
        inventory_client=inv_client,
    )

    report = runner.run(manifest)
    rec = report.records[0]

    assert report.status_counts[UnitStatus.SKIPPED] == 1
    assert rec.status == UnitStatus.SKIPPED
    assert rec.inventory_result is not None
    assert rec.inventory_result.passed is True
    assert rec.inventory_result.target_status == "active_in_both"
    assert migrate_calls == []
    stored = inv_client.get_repository("finalized-repo", project="proj")
    assert stored is not None and stored.migration_status == _MigrationStatus.MIGRATED


def test_given_mixed_wave_with_locked_and_unlocked_units_when_running_wave_then_updates_per_unit_target_statuses(tmp_path: Path) -> None:
    manifest = tmp_path / "wave_mixed_statuses.yaml"
    manifest.write_text(
        """
units:
  - name: locked-repo
    origin_url: https://bitbucket.org/acme-ws/locked-repo.git
    destination_url: https://github.com/acme/locked-repo.git
    project: proj
    lock_origin: true
  - name: unlocked-repo
    origin_url: https://bitbucket.org/acme-ws/unlocked-repo.git
    destination_url: https://github.com/acme/unlocked-repo.git
    project: proj
    lock_origin: false
""",
        encoding="utf-8",
    )

    inv_client = _InMemoryInventory({("locked-repo", "proj"): _MigrationStatus.WAITING, ("unlocked-repo", "proj"): _MigrationStatus.WAITING})
    runner = MigrationTool(
        settings=MigrationSettings(),
        pre_checks=[_PassPre()],
        github_setup=_PassSetup(),
        migrator=_PassMigrator(),
        post_checks=[_PassPost()],
        inventory_client=inv_client,
    )

    report = runner.run(manifest)
    by_name = {r.unit.name: r for r in report.records}

    assert report.status_counts[UnitStatus.SUCCEEDED] == 2
    assert by_name["locked-repo"].inventory_result is not None
    assert by_name["locked-repo"].inventory_result.target_status == "migrated"
    assert by_name["unlocked-repo"].inventory_result is not None
    assert by_name["unlocked-repo"].inventory_result.target_status == "active_in_both"

    locked_stored = inv_client.get_repository("locked-repo", project="proj")
    unlocked_stored = inv_client.get_repository("unlocked-repo", project="proj")
    assert locked_stored is not None and locked_stored.migration_status == _MigrationStatus.MIGRATED
    assert unlocked_stored is not None and unlocked_stored.migration_status == _MigrationStatus.ACTIVE_IN_BOTH
