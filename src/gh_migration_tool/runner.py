from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gh_migration_tool.contracts import (
    CheckResult,
    GitHubSetup,
    InventoryUpdateResult,
    MigrationStageResult,
    MigrationUnit,
    Migrator,
    OriginLock,
    OriginLockResult,
    PipelineMigrationResult,
    PipelineMigrator,
    PostCheck,
    PreCheck,
    SetupResult,
    TokenProvider,
    UnitExecutionRecord,
    UnitStatus,
    WaveContext,
    WaveLoader,
    WaveReport,
)
from gh_migration_tool.destinations.github import GitHubApiSetup
from gh_migration_tool.destinations.github.setup import update_repository_default_branch
from gh_migration_tool.engine._concurrency import run_parallel_by_unit
from gh_migration_tool.engine.git_sync import GitSyncMigrator, SourceDriftPostCheck
from gh_migration_tool.engine.inventory import (
    InventoryClient,
    is_record_already_migrated,
    resolve_default_branch,
    resolve_target_status,
    update_inventory,
)
from gh_migration_tool.engine.loader import FileWaveLoader
from gh_migration_tool.engine.report import build_wave_report
from gh_migration_tool.settings import MigrationSettings

logger = logging.getLogger(__name__)


class UnitRunner:
    """Executes all migration stages and rollbacks for a single MigrationUnit."""

    def __init__(
        self,
        settings: MigrationSettings,
        inventory_client: InventoryClient,
        pre_checks: Sequence[PreCheck] | None = None,
        github_setup: GitHubSetup | None = None,
        migrator: Migrator | None = None,
        post_checks: Sequence[PostCheck] | None = None,
        pipeline_migrators: Sequence[PipelineMigrator] | None = None,
        origin_lock: OriginLock | None = None,
    ) -> None:
        if inventory_client is None:
            raise ValueError("inventory_client must be provided via dependency injection.")
        self.settings = settings
        self.pre_checks: list[PreCheck] = list(pre_checks) if pre_checks is not None else []
        self.github_setup: GitHubSetup = github_setup or GitHubApiSetup()
        self.migrator: Migrator = migrator or GitSyncMigrator()
        self.post_checks: list[PostCheck] = list(post_checks) if post_checks is not None else [SourceDriftPostCheck()]
        self.pipeline_migrators: list[PipelineMigrator] = list(pipeline_migrators) if pipeline_migrators is not None else []
        self.origin_lock: OriginLock | None = origin_lock
        self._inventory_client: InventoryClient = inventory_client

    def run(self, unit: MigrationUnit, context: WaveContext, write_state: Callable[[str, str, Any], None] | None = None) -> UnitExecutionRecord:
        """Execute all migration stages and rollbacks for a single MigrationUnit."""
        record = UnitExecutionRecord(unit=unit, status=UnitStatus.SUCCEEDED)

        logger.info("Unit '%s': starting inventory_check", unit.name)
        try:
            inventory_record = self._inventory_client.get_repository(repository_name=unit.name, project=unit.project)
            already_migrated = is_record_already_migrated(inventory_record, unit, self.settings)
        except Exception as exc:
            return self._fail(record, UnitStatus.INVENTORY_CHECK_FAILED, f"Failed to check inventory status: {exc}")
        if already_migrated:
            target_status = resolve_target_status(unit, self.settings)
            skip_msg = f"Skipped: already at inventory status '{target_status}'."
            logger.info("Unit '%s': skipping (%s)", unit.name, skip_msg)
            record.status = UnitStatus.SKIPPED
            record.inventory_result = InventoryUpdateResult(unit_name=unit.name, passed=True, target_status=target_status, message=skip_msg)
            return record
        logger.info("Unit '%s': completed inventory_check (not yet migrated)", unit.name)

        resolved_default_branch = resolve_default_branch(unit, inventory_record)
        if resolved_default_branch and not (isinstance(unit.default_branch, str) and unit.default_branch.strip()):
            logger.info("Unit '%s': resolved default branch '%s' from inventory", unit.name, resolved_default_branch)
        effective_unit = replace(unit, default_branch=resolved_default_branch) if resolved_default_branch != unit.default_branch else unit

        logger.info("Unit '%s': starting pre_checks", unit.name)
        record.pre_checks = self._run_pre_checks(unit, context)
        if not all(c.passed for c in record.pre_checks):
            failed_msgs = [c.message for c in record.pre_checks if not c.passed and c.message]
            return self._fail(record, UnitStatus.PRE_CHECK_FAILED, "; ".join(failed_msgs) or "Failed pre-checks.")
        logger.info("Unit '%s': completed pre_checks", unit.name)

        logger.info("Unit '%s': starting github_setup", unit.name)
        record.setup_result = self._run_github_setup(unit, context)
        if not record.setup_result.passed:
            return self._fail(record, UnitStatus.GITHUB_SETUP_FAILED, record.setup_result.message or "GitHub setup failed.")
        if record.setup_result.missing_teams:
            logger.info("Unit '%s': completed github_setup (missing teams skipped: %s)", unit.name, ", ".join(record.setup_result.missing_teams))
        else:
            logger.info("Unit '%s': completed github_setup", unit.name)

        if self.origin_lock is not None and unit.lock_origin:
            logger.info("Unit '%s': starting origin_lock", unit.name)
        record.origin_lock_result = self._run_origin_lock(unit, context)
        if record.origin_lock_result is not None and not record.origin_lock_result.passed:
            return self._fail(record, UnitStatus.ORIGIN_LOCK_FAILED, record.origin_lock_result.message or "Origin lock failed.")
        if record.origin_lock_result is not None:
            logger.info("Unit '%s': completed origin_lock", unit.name)

        logger.info("Unit '%s': starting migration", unit.name)
        mig_result = self._run_migration(unit, context)
        record.migration_result = mig_result
        if not mig_result.passed:
            error_summary = self._rollback(record, context, "; ".join(mig_result.errors) or "Migration failed.", trigger_stage="migration")
            return self._fail(record, UnitStatus.MIGRATION_FAILED, error_summary)
        logger.info("Unit '%s': completed migration", unit.name)

        if effective_unit.default_branch:
            logger.info("Unit '%s': setting default branch to '%s'", unit.name, effective_unit.default_branch)
            ok, err = self._run_set_default_branch(effective_unit, context)
            if not ok:
                mig_result.passed = False
                mig_result.errors.append(err)
                error_summary = self._rollback(record, context, err, trigger_stage="migration")
                return self._fail(record, UnitStatus.MIGRATION_FAILED, error_summary)
            logger.info("Unit '%s': completed setting default branch to '%s'", unit.name, effective_unit.default_branch)

        logger.info("Unit '%s': starting pipeline_migrators", unit.name)
        record.pipeline_migrations = self._run_pipeline_migrators(effective_unit, mig_result, context, write_state)
        if not all(r.passed for r in record.pipeline_migrations):
            failed_msgs = [r.message for r in record.pipeline_migrations if not r.passed and r.message]
            error_summary = self._rollback(
                record, context, "; ".join(failed_msgs) or "Pipeline migration failed.", trigger_stage="pipeline_migrators"
            )
            return self._fail(record, UnitStatus.PIPELINE_MIGRATION_FAILED, error_summary)
        logger.info("Unit '%s': completed pipeline_migrators", unit.name)

        logger.info("Unit '%s': starting post_checks", unit.name)
        record.post_checks = self._run_post_checks(effective_unit, mig_result, context)
        if not all(c.passed for c in record.post_checks):
            failed_msgs = [c.message for c in record.post_checks if not c.passed and c.message]
            error_summary = self._rollback(record, context, "; ".join(failed_msgs) or "Post-check failed.", trigger_stage="post_checks")
            return self._fail(record, UnitStatus.POST_CHECK_FAILED, error_summary)
        logger.info("Unit '%s': completed post_checks", unit.name)

        logger.info("Unit '%s': starting inventory_update", unit.name)
        record.inventory_result = self._run_inventory_update(unit)
        if record.inventory_result is None or not record.inventory_result.passed:
            base_err = record.inventory_result.message if record.inventory_result else "Inventory update returned no result."
            error_summary = self._rollback(record, context, base_err, trigger_stage="inventory_update")
            return self._fail(record, UnitStatus.INVENTORY_UPDATE_FAILED, error_summary)
        logger.info("Unit '%s': completed inventory_update", unit.name)

        return record

    def _rollback(self, record: UnitExecutionRecord, context: WaveContext, error_summary: str, *, trigger_stage: str = "unknown") -> str:
        logger.info("Unit '%s': starting rollback (trigger=%s, reason=%s)", record.unit.name, trigger_stage, error_summary)

        if record.pipeline_migrations:
            record.pipeline_rollbacks = self._rollback_pipeline_migrators(record.unit, record.pipeline_migrations, context)
            for rb in record.pipeline_rollbacks:
                if not rb.passed:
                    rollback_err = rb.message or "Pipeline rollback failed."
                    error_summary = f"{error_summary}; Pipeline rollback failed ({rb.migrator_name}): {rollback_err}"

        lock_res = record.origin_lock_result
        if lock_res is None or not lock_res.passed:
            return error_summary
        if lock_res.already_in_target_state:
            logger.info("Unit '%s': skipping origin lock rollback (already in target state)", record.unit.name)
            return error_summary

        unlock_res = self._rollback_origin_lock(record.unit, context)
        record.origin_unlock_result = unlock_res
        if unlock_res is not None and not unlock_res.passed:
            rollback_err = unlock_res.message or "Origin unlock rollback failed."
            error_summary = f"{error_summary}; Rollback failed: {rollback_err}"

        return error_summary

    @staticmethod
    def _fail(record: UnitExecutionRecord, status: UnitStatus, error_summary: str) -> UnitExecutionRecord:
        logger.error("Unit '%s' failed with status %s: %s", record.unit.name, status.value, error_summary)
        record.status = status
        record.error_summary = error_summary
        return record

    def _run_pre_checks(self, unit: MigrationUnit, context: WaveContext) -> list[CheckResult]:
        return self._execute_checks(self.pre_checks, lambda check: check.execute(unit, context))

    def _run_github_setup(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        try:
            return self.github_setup.setup_unit(unit, context)
        except Exception as exc:
            return SetupResult(unit_name=unit.name, passed=False, message=str(exc))

    def _run_migration(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
        try:
            return self.migrator.migrate(unit, context)
        except Exception as exc:
            return MigrationStageResult(unit_name=unit.name, passed=False, errors=[str(exc)])

    @staticmethod
    def _run_set_default_branch(unit: MigrationUnit, context: WaveContext) -> tuple[bool, str]:
        try:
            return update_repository_default_branch(unit, context)
        except Exception as exc:
            logger.error("Failed to set default branch '%s' for unit '%s': %s", unit.default_branch, unit.name, exc)
            return False, f"Failed to set default branch '{unit.default_branch}': {exc}"

    def _run_pipeline_migrators(
        self, unit: MigrationUnit, mig_result: MigrationStageResult, context: WaveContext, write_state: Callable[[str, str, Any], None] | None
    ) -> list[PipelineMigrationResult]:
        results: list[PipelineMigrationResult] = []
        for hook in self.pipeline_migrators:
            try:
                res = hook.execute(unit, mig_result, context)
            except Exception as exc:
                logger.error("PipelineMigrator '%s' failed for unit '%s': %s", hook.name, unit.name, exc)
                res = PipelineMigrationResult(migrator_name=hook.name, passed=False, message=str(exc))
            if res.rollback_data is not None:
                if write_state is not None:
                    write_state(unit.name, hook.name, res.rollback_data)
                res.rollback_data = None
            results.append(res)
            if not res.passed:
                break
        return results

    def _rollback_pipeline_migrators(
        self, unit: MigrationUnit, completed: Sequence[PipelineMigrationResult], context: WaveContext
    ) -> list[PipelineMigrationResult]:
        to_revert: list[PipelineMigrator] = []
        for migrator, res in zip(self.pipeline_migrators, completed, strict=False):
            if res.passed and res.already_in_target_state:
                logger.info("Unit '%s': skipping pipeline rollback '%s' (already in target state)", unit.name, migrator.name)
            elif res.passed:
                to_revert.append(migrator)
        if not to_revert:
            return []

        logger.info("Rolling back %d pipeline migrator(s) for unit '%s'", len(to_revert), unit.name)
        rollbacks: list[PipelineMigrationResult] = []
        for migrator in reversed(to_revert):
            try:
                rb = migrator.rollback(unit, context)
            except Exception as exc:
                logger.error("PipelineMigrator '%s' rollback failed for unit '%s': %s", migrator.name, unit.name, exc)
                rb = PipelineMigrationResult(migrator_name=migrator.name, passed=False, message=str(exc))
            if not rb.passed:
                logger.error(
                    "Pipeline rollback '%s' failed for unit '%s': %s", rb.migrator_name, unit.name, rb.message or "Pipeline rollback failed."
                )
            elif rb.already_in_target_state:
                logger.info("Unit '%s': pipeline rollback '%s' skipped (already in target state)", unit.name, rb.migrator_name)
            else:
                logger.info("Unit '%s': pipeline rollback '%s' succeeded", unit.name, rb.migrator_name)
            rollbacks.append(rb)
        return rollbacks

    def _run_post_checks(self, unit: MigrationUnit, mig_result: MigrationStageResult, context: WaveContext) -> list[CheckResult]:
        return self._execute_checks(self.post_checks, lambda check: check.execute(unit, mig_result, context))

    def _run_origin_lock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult | None:
        if self.origin_lock is None or not unit.lock_origin:
            return None

        try:
            return self.origin_lock.lock(unit, context)
        except Exception as exc:
            logger.error("OriginLock '%s' lock failed for unit '%s': %s", self.origin_lock.name, unit.name, exc)
            return OriginLockResult(unit_name=unit.name, passed=False, lock_name=self.origin_lock.name, message=str(exc))

    def _run_inventory_update(self, unit: MigrationUnit) -> InventoryUpdateResult | None:
        inv_results = update_inventory([unit], self.settings, inventory_client=self._inventory_client)
        return inv_results.get(unit.name)

    def _rollback_origin_lock(self, unit: MigrationUnit, context: WaveContext) -> OriginLockResult | None:
        if self.origin_lock is None:
            return None

        logger.info("Rolling back origin lock for unit '%s'", unit.name)
        try:
            unlock_res = self.origin_lock.unlock(unit, context)
        except Exception as exc:
            logger.error("OriginLock '%s' unlock failed for unit '%s': %s", self.origin_lock.name, unit.name, exc)
            unlock_res = OriginLockResult(unit_name=unit.name, passed=False, lock_name=self.origin_lock.name, message=str(exc))

        if not unlock_res.passed:
            logger.error("Origin lock rollback failed for unit '%s': %s", unit.name, unlock_res.message or "Origin unlock rollback failed.")
        elif unlock_res.already_in_target_state:
            logger.info("Unit '%s': origin lock rollback skipped (already in target state)", unit.name)
        else:
            logger.info("Unit '%s': origin lock rollback succeeded", unit.name)
        return unlock_res

    @staticmethod
    def _execute_checks(checks: Sequence[PreCheck | PostCheck], invoke: Callable[[Any], CheckResult]) -> list[CheckResult]:
        results: list[CheckResult] = []
        for check in checks:
            try:
                results.append(invoke(check))
            except Exception as exc:
                results.append(CheckResult(check_name=check.name, passed=False, message=str(exc)))
        return results


class MigrationTool:
    """Entrypoint that loads a Migration Wave and runs UnitRunner in parallel per unit."""

    def __init__(
        self,
        settings: MigrationSettings,
        inventory_client: InventoryClient,
        pre_checks: Sequence[PreCheck] | None = None,
        github_setup: GitHubSetup | None = None,
        migrator: Migrator | None = None,
        post_checks: Sequence[PostCheck] | None = None,
        token_provider: TokenProvider | None = None,
        pipeline_migrators: Sequence[PipelineMigrator] | None = None,
        origin_lock: OriginLock | None = None,
        wave_loader: WaveLoader | None = None,
        unit_runner: UnitRunner | None = None,
    ) -> None:
        self.settings = settings
        self.wave_loader: WaveLoader = wave_loader if wave_loader is not None else FileWaveLoader()
        self._token_provider: TokenProvider | None = token_provider
        self._unit_runner: UnitRunner = (
            unit_runner
            if unit_runner is not None
            else UnitRunner(
                settings=settings,
                inventory_client=inventory_client,
                pre_checks=pre_checks,
                github_setup=github_setup,
                migrator=migrator,
                post_checks=post_checks,
                pipeline_migrators=pipeline_migrators,
                origin_lock=origin_lock,
            )
        )

    def run(self, wavePath: Path) -> WaveReport:
        """Load Migration Units from wavePath and execute UnitRunner in parallel per unit."""
        if not isinstance(wavePath, Path):
            raise TypeError("wavePath must be a pathlib.Path instance.")

        logger.info("Loading migration units from '%s'", wavePath)
        units = self.wave_loader.load(wavePath)
        started_at = datetime.now(UTC)
        state_lock = threading.Lock()
        pipeline_state: dict[tuple[str, str], Any] = {}

        def _read_pipeline_state(unit_name: str, migrator_name: str) -> Any:
            with state_lock:
                return pipeline_state.get((unit_name, migrator_name))

        def _write_pipeline_state(unit_name: str, migrator_name: str, value: Any) -> None:
            with state_lock:
                pipeline_state[(unit_name, migrator_name)] = value

        context = WaveContext(settings=self.settings, github_token_provider=self._token_provider, state_reader=_read_pipeline_state)
        max_workers = max(1, self.settings.max_workers)

        logger.info("Starting Migration Wave with %d units", len(units))
        records_by_name = run_parallel_by_unit(units, lambda unit: self._unit_runner.run(unit, context, _write_pipeline_state), max_workers)

        ordered_records: list[UnitExecutionRecord] = [records_by_name[u.name] for u in units]
        finished_at = datetime.now(UTC)
        succeeded = sum(1 for r in ordered_records if r.status == UnitStatus.SUCCEEDED)
        skipped = sum(1 for r in ordered_records if r.status == UnitStatus.SKIPPED)
        failed = len(ordered_records) - succeeded - skipped
        logger.info("Completed Migration Wave: %d total, %d succeeded, %d skipped, %d failed", len(ordered_records), succeeded, skipped, failed)
        return build_wave_report(started_at, finished_at, ordered_records)
