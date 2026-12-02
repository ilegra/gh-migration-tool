"""Per-unit parallel MigrationTool and UnitRunner orchestration."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from gh_migration_tool.contracts import (
    CheckResult,
    GitHubSetup,
    InventoryClient,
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
from gh_migration_tool.engine._concurrency import run_parallel_by_unit
from gh_migration_tool.engine.git_sync import GitSyncMigrator, SourceDriftPostCheck
from gh_migration_tool.engine.inventory import update_inventory
from gh_migration_tool.engine.loader import FileWaveLoader
from gh_migration_tool.engine.report import build_wave_report
from gh_migration_tool.origins.jenkins import JenkinsJobPreCheck
from gh_migration_tool.settings import MigrationSettings

logger = logging.getLogger(__name__)


def run_origin_lock_operation(
    origin_lock: OriginLock,
    units: list[MigrationUnit],
    context: WaveContext,
    *,
    operation: Literal["lock", "unlock"],
    max_workers: int,
    executor: ThreadPoolExecutor | None = None,
) -> dict[str, OriginLockResult]:
    """Execute an OriginLock lock or unlock operation in parallel with isolation."""
    if not units:
        return {}

    invoke = origin_lock.lock if operation == "lock" else origin_lock.unlock

    def _run_unit(unit: MigrationUnit) -> OriginLockResult:
        try:
            return invoke(unit, context)
        except Exception as exc:
            logger.error("OriginLock '%s' %s failed for unit '%s': %s", origin_lock.name, operation, unit.name, exc)
            return OriginLockResult(unit_name=unit.name, passed=False, lock_name=origin_lock.name, message=str(exc))

    return run_parallel_by_unit(units, _run_unit, max_workers, executor=executor)


def run_pipeline_rollback_operation(
    pipeline_migrators: Sequence[PipelineMigrator],
    units: list[MigrationUnit],
    context: WaveContext,
    *,
    max_workers: int,
    executor: ThreadPoolExecutor | None = None,
) -> dict[str, list[PipelineMigrationResult]]:
    """Execute PipelineMigrator rollbacks in reverse order per unit with isolation."""
    if not units or not pipeline_migrators:
        return {}

    reversed_migrators = list(reversed(pipeline_migrators))

    def _run_unit(unit: MigrationUnit) -> list[PipelineMigrationResult]:
        results: list[PipelineMigrationResult] = []
        for migrator in reversed_migrators:
            try:
                res = migrator.rollback(unit, context)
            except Exception as exc:
                logger.error("PipelineMigrator '%s' rollback failed for unit '%s': %s", migrator.name, unit.name, exc)
                res = PipelineMigrationResult(migrator_name=migrator.name, passed=False, message=str(exc))
            results.append(res)
        return results

    return run_parallel_by_unit(units, _run_unit, max_workers, executor=executor)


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
        self.pre_checks: list[PreCheck] = list(pre_checks) if pre_checks is not None else [JenkinsJobPreCheck()]
        self.github_setup: GitHubSetup = github_setup or GitHubApiSetup()
        self.migrator: Migrator = migrator or GitSyncMigrator()
        self.post_checks: list[PostCheck] = list(post_checks) if post_checks is not None else [SourceDriftPostCheck()]
        self.pipeline_migrators: list[PipelineMigrator] = list(pipeline_migrators) if pipeline_migrators is not None else []
        self.origin_lock: OriginLock | None = origin_lock
        self._inventory_client: InventoryClient = inventory_client

    def run(self, unit: MigrationUnit, context: WaveContext, write_state: Callable[[str, str, Any], None] | None = None) -> UnitExecutionRecord:
        """Execute all migration stages and rollbacks for a single MigrationUnit."""
        record = UnitExecutionRecord(unit=unit, status=UnitStatus.SUCCEEDED)

        if not self._run_pre_checks(unit, context, record):
            return record
        if not self._run_github_setup(unit, context, record):
            return record

        mig_result = self._run_migration(unit, context, record)
        if mig_result is None:
            return record

        if not self._run_pipeline_migrators(unit, mig_result, context, record, write_state):
            return record
        if not self._run_post_checks(unit, mig_result, context, record):
            return record
        if not self._run_origin_lock(unit, context, record):
            return record

        self._run_inventory_update(unit, context, record)
        return record

    def _run_pre_checks(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> bool:
        checks = self._execute_checks(self.pre_checks, lambda check: check.execute(unit, context))
        record.pre_checks = checks
        if all(c.passed for c in checks):
            return True
        failed_msgs = [c.message for c in checks if not c.passed and c.message]
        record.status = UnitStatus.PRE_CHECK_FAILED
        record.error_summary = "; ".join(failed_msgs) or "Failed pre-checks."
        return False

    def _run_github_setup(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> bool:
        try:
            setup_res = self.github_setup.setup_unit(unit, context)
        except Exception as exc:
            setup_res = SetupResult(unit_name=unit.name, passed=False, message=str(exc))
        record.setup_result = setup_res
        if setup_res.passed:
            return True
        record.status = UnitStatus.GITHUB_SETUP_FAILED
        record.error_summary = setup_res.message or "GitHub setup failed."
        return False

    def _run_migration(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> MigrationStageResult | None:
        try:
            mig_res = self.migrator.migrate(unit, context)
        except Exception as exc:
            mig_res = MigrationStageResult(unit_name=unit.name, passed=False, errors=[str(exc)])
        record.migration_result = mig_res
        if mig_res.passed:
            return mig_res
        record.status = UnitStatus.MIGRATION_FAILED
        record.error_summary = "; ".join(mig_res.errors) or "Migration failed."
        return None

    def _run_pipeline_migrators(
        self,
        unit: MigrationUnit,
        mig_result: MigrationStageResult,
        context: WaveContext,
        record: UnitExecutionRecord,
        write_state: Callable[[str, str, Any], None] | None,
    ) -> bool:
        if not self.pipeline_migrators:
            return True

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

        record.pipeline_migrations = results
        if all(r.passed for r in results):
            return True

        failed_msgs = [r.message for r in results if not r.passed and r.message]
        record.status = UnitStatus.PIPELINE_MIGRATION_FAILED
        record.error_summary = "; ".join(failed_msgs) or "Pipeline migration failed."
        self._rollback_pipeline_migrators(unit, context, record)
        return False

    def _rollback_pipeline_migrators(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> None:
        to_revert = [
            migrator
            for migrator, res in zip(self.pipeline_migrators, record.pipeline_migrations, strict=False)
            if res.passed and not res.already_in_target_state
        ]
        if not to_revert:
            return

        logger.info("Rolling back %d pipeline migrator(s) for unit '%s'", len(to_revert), unit.name)
        rollbacks: list[PipelineMigrationResult] = []
        for migrator in reversed(to_revert):
            try:
                rb = migrator.rollback(unit, context)
            except Exception as exc:
                logger.error("PipelineMigrator '%s' rollback failed for unit '%s': %s", migrator.name, unit.name, exc)
                rb = PipelineMigrationResult(migrator_name=migrator.name, passed=False, message=str(exc))
            rollbacks.append(rb)
            if not rb.passed:
                rollback_err = rb.message or "Pipeline rollback failed."
                logger.error("Pipeline rollback '%s' failed for unit '%s': %s", rb.migrator_name, unit.name, rollback_err)
                record.error_summary = f"{record.error_summary}; Pipeline rollback failed ({rb.migrator_name}): {rollback_err}"
        record.pipeline_rollbacks = rollbacks

    def _run_post_checks(self, unit: MigrationUnit, mig_result: MigrationStageResult, context: WaveContext, record: UnitExecutionRecord) -> bool:
        checks = self._execute_checks(self.post_checks, lambda check: check.execute(unit, mig_result, context))
        record.post_checks = checks
        if all(c.passed for c in checks):
            return True
        failed_msgs = [c.message for c in checks if not c.passed and c.message]
        record.status = UnitStatus.POST_CHECK_FAILED
        record.error_summary = "; ".join(failed_msgs) or "Post-check failed."
        return False

    def _run_origin_lock(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> bool:
        if self.origin_lock is None or not unit.lock_origin:
            return True

        try:
            lock_res = self.origin_lock.lock(unit, context)
        except Exception as exc:
            logger.error("OriginLock '%s' lock failed for unit '%s': %s", self.origin_lock.name, unit.name, exc)
            lock_res = OriginLockResult(unit_name=unit.name, passed=False, lock_name=self.origin_lock.name, message=str(exc))

        record.origin_lock_result = lock_res
        if lock_res.passed:
            return True
        record.status = UnitStatus.ORIGIN_LOCK_FAILED
        record.error_summary = lock_res.message or "Origin lock failed."
        return False

    def _run_inventory_update(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> None:
        inv_results = update_inventory([unit], self.settings, inventory_client=self._inventory_client)
        inv_res = inv_results.get(unit.name)
        record.inventory_result = inv_res
        if inv_res is not None and inv_res.passed:
            return

        record.status = UnitStatus.INVENTORY_UPDATE_FAILED
        record.error_summary = inv_res.message if inv_res else "Inventory update returned no result."

        lock_res = record.origin_lock_result
        if lock_res is not None and lock_res.passed and not lock_res.already_in_target_state:
            self._rollback_origin_lock(unit, context, record)

    def _rollback_origin_lock(self, unit: MigrationUnit, context: WaveContext, record: UnitExecutionRecord) -> None:
        if self.origin_lock is None:
            return

        logger.info("Rolling back origin lock for unit '%s' after inventory update failure", unit.name)
        try:
            unlock_res = self.origin_lock.unlock(unit, context)
        except Exception as exc:
            logger.error("OriginLock '%s' unlock failed for unit '%s': %s", self.origin_lock.name, unit.name, exc)
            unlock_res = OriginLockResult(unit_name=unit.name, passed=False, lock_name=self.origin_lock.name, message=str(exc))

        record.origin_unlock_result = unlock_res
        if not unlock_res.passed:
            rollback_err = unlock_res.message or "Origin unlock rollback failed."
            logger.error("Origin lock rollback failed for unit '%s': %s", unit.name, rollback_err)
            record.error_summary = f"{record.error_summary}; Rollback failed: {rollback_err}"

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

        units = self.wave_loader.load(wavePath)
        started_at = datetime.now(timezone.utc)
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
        finished_at = datetime.now(timezone.utc)
        return build_wave_report(started_at, finished_at, ordered_records)
