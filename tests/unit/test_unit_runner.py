from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
import responses

from gh_migration_tool.contracts import (
    CheckResult,
    GitHubSetup,
    MigrationStageResult,
    MigrationUnit,
    Migrator,
    OriginLock,
    OriginLockResult,
    OriginSnapshot,
    PipelineMigrationResult,
    PipelineMigrator,
    PostCheck,
    PreCheck,
    SetupResult,
    UnitStatus,
    WaveContext,
)
from gh_migration_tool.runner import UnitRunner
from gh_migration_tool.settings import MigrationSettings


class _MigrationStatus(Enum):
    MIGRATED = "migrated"
    ACTIVE_IN_BOTH = "active_in_both"
    WAITING = "waiting"


def _unit(name: str = "repo-a", *, lock_origin: bool = True) -> MigrationUnit:
    return MigrationUnit(
        name=name,
        origin_url=f"https://dev.azure.com/org/p/_git/{name}",
        destination_url=f"https://github.com/org/{name}.git",
        lock_origin=lock_origin,
    )


def _context(state_reader: Any = None) -> WaveContext:
    return WaveContext(settings=MigrationSettings(), state_reader=state_reader)


class _StubPreCheck(PreCheck):
    def __init__(self, passed: bool = True, message: str = "") -> None:
        self._passed = passed
        self._message = message

    @property
    def name(self) -> str:
        return "stub_pre"

    def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
        return CheckResult(self.name, self._passed, self._message)


class _ExplodingPreCheck(PreCheck):
    @property
    def name(self) -> str:
        return "exploding_pre"

    def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
        raise RuntimeError("pre-check crashed")


class _StubSetup(GitHubSetup):
    def __init__(self, passed: bool = True, message: str = "") -> None:
        self._passed = passed
        self._message = message

    def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        return SetupResult(unit.name, self._passed, self._message)


class _ExplodingSetup(GitHubSetup):
    def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        raise RuntimeError("setup crashed")


class _StubMigrator(Migrator):
    def __init__(self, passed: bool = True, errors: list[str] | None = None) -> None:
        self._passed = passed
        self._errors = errors or ([] if passed else ["sync error"])

    def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
        return MigrationStageResult(
            unit_name=unit.name, passed=self._passed, origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "s1"}), errors=list(self._errors)
        )


class _ExplodingMigrator(Migrator):
    def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
        raise RuntimeError("migrator crashed")


class _StubPostCheck(PostCheck):
    def __init__(self, passed: bool = True, message: str = "") -> None:
        self._passed = passed
        self._message = message

    @property
    def name(self) -> str:
        return "stub_post"

    def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
        return CheckResult(self.name, self._passed, self._message)


class _RecordingPipelineMigrator(PipelineMigrator):
    def __init__(
        self,
        hook_name: str,
        events: list[str],
        *,
        passed: bool = True,
        already_in_target_state: bool = False,
        rollback_data: Any = None,
        rollback_passed: bool = True,
        raise_on_execute: bool = False,
        raise_on_rollback: bool = False,
    ) -> None:
        self._name = hook_name
        self._events = events
        self._passed = passed
        self._already_in_target_state = already_in_target_state
        self._rollback_data = rollback_data
        self._rollback_passed = rollback_passed
        self._raise_on_execute = raise_on_execute
        self._raise_on_rollback = raise_on_rollback

    @property
    def name(self) -> str:
        return self._name

    def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
        self._events.append(f"exec:{self._name}")
        if self._raise_on_execute:
            raise RuntimeError(f"{self._name} exploded")
        return PipelineMigrationResult(
            migrator_name=self._name,
            passed=self._passed,
            already_in_target_state=self._already_in_target_state,
            message="" if self._passed else f"{self._name} failed",
            rollback_data=self._rollback_data,
        )

    def rollback(self, unit: MigrationUnit, context: WaveContext) -> PipelineMigrationResult:
        cached = context.get_pipeline_state(unit.name, self._name)
        self._events.append(f"rollback:{self._name}:{cached}")
        if self._raise_on_rollback:
            raise RuntimeError(f"{self._name} rollback exploded")
        return PipelineMigrationResult(
            migrator_name=self._name, passed=self._rollback_passed, message="" if self._rollback_passed else f"{self._name} rollback failed"
        )


def _make_runner(
    *,
    inventory_client: Any = None,
    pre_checks: Any = None,
    github_setup: GitHubSetup | None = None,
    migrator: Migrator | None = None,
    post_checks: Any = None,
    pipeline_migrators: Any = None,
    origin_lock: OriginLock | None = None,
) -> UnitRunner:
    return UnitRunner(
        settings=MigrationSettings(),
        inventory_client=inventory_client if inventory_client is not None else MagicMock(),
        pre_checks=pre_checks if pre_checks is not None else [_StubPreCheck()],
        github_setup=github_setup or _StubSetup(),
        migrator=migrator or _StubMigrator(),
        post_checks=post_checks if post_checks is not None else [_StubPostCheck()],
        pipeline_migrators=pipeline_migrators,
        origin_lock=origin_lock,
    )


class TestUnitRunner:
    def test_given_none_inventory_client_when_initializing_unit_runner_then_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="inventory_client"):
            UnitRunner(settings=MigrationSettings(), inventory_client=cast(Any, None))

    def test_given_tuple_check_sequences_when_initializing_unit_runner_then_stores_lists_and_runs_checks(self) -> None:
        runner = _make_runner(pre_checks=(_StubPreCheck(),), post_checks=(_StubPostCheck(),))

        assert isinstance(runner.pre_checks, list)
        assert isinstance(runner.post_checks, list)

        record = runner.run(_unit(), _context())
        assert record.status == UnitStatus.SUCCEEDED

    def test_given_mutable_subtype_check_lists_when_mutated_after_init_then_unit_runner_keeps_defensive_copies(self) -> None:
        pre_checks: list[PreCheck] = [_StubPreCheck()]
        post_checks: list[PostCheck] = [_StubPostCheck()]
        pipeline_migrators: list[PipelineMigrator] = []

        runner = _make_runner(pre_checks=pre_checks, post_checks=post_checks, pipeline_migrators=pipeline_migrators)
        pre_checks.clear()
        post_checks.clear()
        pipeline_migrators.append(_RecordingPipelineMigrator("pm", []))

        assert len(runner.pre_checks) == 1
        assert len(runner.post_checks) == 1
        assert len(runner.pipeline_migrators) == 0

    def test_given_all_stages_passing_when_running_unit_then_returns_succeeded_record(self) -> None:
        inventory = MagicMock()
        runner = _make_runner(inventory_client=inventory)

        record = runner.run(_unit("repo-ok"), _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert record.unit.name == "repo-ok"
        assert len(record.pre_checks) == 1
        assert record.setup_result is not None and record.setup_result.passed is True
        assert record.migration_result is not None and record.migration_result.passed is True
        assert len(record.post_checks) == 1
        assert record.inventory_result is not None and record.inventory_result.passed is True
        assert record.error_summary == ""
        inventory.update_progress.assert_called_once()

    def test_given_failing_pre_check_when_running_unit_then_stops_at_pre_check_failed(self) -> None:
        inventory = MagicMock()
        runner = _make_runner(inventory_client=inventory, pre_checks=[_StubPreCheck(passed=False, message="no job")])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.PRE_CHECK_FAILED
        assert record.error_summary == "no job"
        assert record.setup_result is None
        inventory.update_progress.assert_not_called()

    def test_given_exception_raising_pre_check_when_running_unit_then_isolates_as_pre_check_failed(self) -> None:
        runner = _make_runner(pre_checks=[_ExplodingPreCheck()])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.PRE_CHECK_FAILED
        assert "pre-check crashed" in record.error_summary

    def test_given_failing_github_setup_when_running_unit_then_stops_at_github_setup_failed(self) -> None:
        runner = _make_runner(github_setup=_StubSetup(passed=False, message="repo exists"))

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.GITHUB_SETUP_FAILED
        assert record.error_summary == "repo exists"
        assert record.migration_result is None

    def test_given_exception_raising_github_setup_when_running_unit_then_isolates_as_github_setup_failed(self) -> None:
        runner = _make_runner(github_setup=_ExplodingSetup())

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.GITHUB_SETUP_FAILED
        assert "setup crashed" in record.error_summary

    def test_given_failing_migrator_when_running_unit_then_stops_at_migration_failed(self) -> None:
        runner = _make_runner(migrator=_StubMigrator(passed=False, errors=["push rejected"]))

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.MIGRATION_FAILED
        assert record.error_summary == "push rejected"
        assert record.post_checks == []

    def test_given_exception_raising_migrator_when_running_unit_then_isolates_as_migration_failed(self) -> None:
        runner = _make_runner(migrator=_ExplodingMigrator())

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.MIGRATION_FAILED
        assert "migrator crashed" in record.error_summary

    def test_given_pipeline_migrators_when_running_unit_then_executes_sequentially_before_post_checks(self) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events)
        pm2 = _RecordingPipelineMigrator("pm2", events)
        runner = _make_runner(pipeline_migrators=[pm1, pm2])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert events == ["exec:pm1", "exec:pm2"]
        assert [r.migrator_name for r in record.pipeline_migrations] == ["pm1", "pm2"]

    def test_given_failing_pipeline_migrator_when_running_unit_then_short_circuits_and_skips_post_checks(self) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events, passed=False)
        pm2 = _RecordingPipelineMigrator("pm2", events)
        runner = _make_runner(pipeline_migrators=[pm1, pm2])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert events == ["exec:pm1"]
        assert record.post_checks == []

    def test_given_exception_raising_pipeline_migrator_when_running_unit_then_isolates_as_pipeline_migration_failed(self) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events, raise_on_execute=True)
        runner = _make_runner(pipeline_migrators=[pm1])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert "pm1 exploded" in record.error_summary

    def test_given_subsequent_pipeline_migrator_failure_when_running_unit_then_rolls_back_earlier_migrators_in_reverse_order_with_cached_state(
        self,
    ) -> None:
        events: list[str] = []
        state: dict[tuple[str, str], Any] = {}

        def _write(u: str, m: str, v: Any) -> None:
            state[(u, m)] = v

        def _read(u: str, m: str) -> Any:
            return state.get((u, m))

        pm1 = _RecordingPipelineMigrator("pm1", events, rollback_data="snap-1")
        pm2 = _RecordingPipelineMigrator("pm2", events, rollback_data="snap-2")
        pm3 = _RecordingPipelineMigrator("pm3", events, passed=False)
        runner = _make_runner(pipeline_migrators=[pm1, pm2, pm3])

        record = runner.run(_unit("repo-rb"), _context(state_reader=_read), write_state=_write)

        assert record.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert events == ["exec:pm1", "exec:pm2", "exec:pm3", "rollback:pm2:snap-2", "rollback:pm1:snap-1"]
        assert [r.migrator_name for r in record.pipeline_rollbacks] == ["pm2", "pm1"]
        assert all(r.rollback_data is None for r in record.pipeline_migrations)

    def test_given_already_in_target_state_pipeline_migrator_when_subsequent_migrator_fails_then_skips_rollback_for_noop(self) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events, already_in_target_state=True)
        pm2 = _RecordingPipelineMigrator("pm2", events, passed=False)
        runner = _make_runner(pipeline_migrators=[pm1, pm2])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert events == ["exec:pm1", "exec:pm2"]
        assert record.pipeline_rollbacks == []

    def test_given_failing_and_exploding_rollbacks_when_pipeline_fails_then_records_all_rollbacks_and_appends_error_summary(self) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events, rollback_passed=False)
        pm2 = _RecordingPipelineMigrator("pm2", events, raise_on_rollback=True)
        pm3 = _RecordingPipelineMigrator("pm3", events, passed=False)
        runner = _make_runner(pipeline_migrators=[pm1, pm2, pm3])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert [r.migrator_name for r in record.pipeline_rollbacks] == ["pm2", "pm1"]
        assert "Pipeline rollback failed (pm2)" in record.error_summary
        assert "Pipeline rollback failed (pm1)" in record.error_summary

    def test_given_failing_post_check_when_running_unit_then_stops_at_post_check_failed(self) -> None:
        inventory = MagicMock()
        runner = _make_runner(inventory_client=inventory, post_checks=[_StubPostCheck(passed=False, message="drift")])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.POST_CHECK_FAILED
        assert record.error_summary == "drift"
        inventory.update_progress.assert_not_called()

    def test_given_origin_lock_when_running_unit_then_locks_after_setup_and_before_migration(self) -> None:
        github_setup = MagicMock(spec=GitHubSetup)
        github_setup.setup_unit.return_value = SetupResult("repo-a", True)
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        migrator = MagicMock(spec=Migrator)
        migrator.migrate.return_value = MigrationStageResult(
            unit_name="repo-a", passed=True, origin_snapshot=OriginSnapshot(datetime.now(UTC), {"main": "s1"})
        )
        pm1 = MagicMock(spec=PipelineMigrator)
        pm1.name = "pm1"
        pm1.execute.return_value = PipelineMigrationResult(migrator_name="pm1", passed=True)
        post_check = MagicMock(spec=PostCheck)
        post_check.name = "stub_post"
        post_check.execute.return_value = CheckResult("stub_post", True)
        inventory = MagicMock()
        inventory.get_repository.return_value = None

        manager = MagicMock()
        manager.attach_mock(github_setup, "github_setup")
        manager.attach_mock(origin_lock, "origin_lock")
        manager.attach_mock(migrator, "migrator")
        manager.attach_mock(pm1, "pm1")
        manager.attach_mock(post_check, "post_check")
        manager.attach_mock(inventory, "inventory")

        runner = _make_runner(
            inventory_client=inventory,
            github_setup=github_setup,
            migrator=migrator,
            pipeline_migrators=[pm1],
            post_checks=[post_check],
            origin_lock=origin_lock,
        )

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert [c[0] for c in manager.mock_calls] == [
            "inventory.get_repository",
            "github_setup.setup_unit",
            "origin_lock.lock",
            "migrator.migrate",
            "pm1.execute",
            "post_check.execute",
            "inventory.update_progress",
        ]
        assert record.origin_lock_result is not None and record.origin_lock_result.passed is True

    def test_given_lock_origin_false_when_running_unit_then_skips_origin_lock_and_updates_inventory(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        inventory = MagicMock()
        runner = _make_runner(inventory_client=inventory, origin_lock=origin_lock)

        record = runner.run(_unit(lock_origin=False), _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert record.inventory_result is not None
        assert record.inventory_result.passed is True
        assert record.inventory_result.target_status == "active_in_both"
        origin_lock.lock.assert_not_called()
        inventory.update_progress.assert_called_once_with(repository_name="repo-a", status="active_in_both", project=None)

    def test_given_inventory_update_failure_after_lock_when_running_unit_then_rolls_back_only_if_newly_locked(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.side_effect = [
            OriginLockResult(unit_name="repo-new", passed=True, lock_name="bb-lock", already_in_target_state=False),
            OriginLockResult(unit_name="repo-existing", passed=True, lock_name="bb-lock", already_in_target_state=True),
        ]
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-new", passed=True, lock_name="bb-lock")
        inventory = MagicMock()
        inventory.update_progress.side_effect = RuntimeError("sheets down")
        runner = _make_runner(inventory_client=inventory, origin_lock=origin_lock)

        rec_new = runner.run(_unit("repo-new"), _context())
        rec_existing = runner.run(_unit("repo-existing"), _context())

        assert rec_new.status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert rec_new.origin_unlock_result is not None and rec_new.origin_unlock_result.passed is True
        assert rec_existing.status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert rec_existing.origin_unlock_result is None
        origin_lock.unlock.assert_called_once()

    def test_given_failing_rollback_unlock_when_inventory_fails_then_records_rollback_error(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        origin_lock.unlock.side_effect = RuntimeError("unlock timeout")
        inventory = MagicMock()
        inventory.update_progress.side_effect = RuntimeError("sheets down")
        runner = _make_runner(inventory_client=inventory, origin_lock=origin_lock)

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert record.origin_unlock_result is not None and record.origin_unlock_result.passed is False
        assert "Rollback failed: unlock timeout" in record.error_summary

    def test_given_failing_post_check_after_pipeline_migration_when_running_unit_then_rolls_back_pipeline_migrators_in_reverse_order(self) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events)
        pm2 = _RecordingPipelineMigrator("pm2", events)
        inventory = MagicMock()
        runner = _make_runner(inventory_client=inventory, pipeline_migrators=[pm1, pm2], post_checks=[_StubPostCheck(passed=False, message="drift")])

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.POST_CHECK_FAILED
        assert record.error_summary == "drift"
        assert events == ["exec:pm1", "exec:pm2", "rollback:pm2:None", "rollback:pm1:None"]
        assert [r.migrator_name for r in record.pipeline_rollbacks] == ["pm2", "pm1"]
        inventory.update_progress.assert_not_called()

    def test_given_failing_origin_lock_when_running_unit_then_skips_migration_pipeline_and_unlock(self) -> None:
        migrator = MagicMock(spec=Migrator)
        pm1 = MagicMock(spec=PipelineMigrator)
        pm1.name = "pm1"
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=False, lock_name="bb-lock", message="403")
        inventory = MagicMock()
        runner = _make_runner(inventory_client=inventory, migrator=migrator, pipeline_migrators=[pm1], origin_lock=origin_lock)

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.ORIGIN_LOCK_FAILED
        assert record.error_summary == "403"
        assert record.migration_result is None
        assert record.pipeline_migrations == []
        assert record.pipeline_rollbacks == []
        assert record.origin_unlock_result is None
        migrator.migrate.assert_not_called()
        pm1.execute.assert_not_called()
        origin_lock.unlock.assert_not_called()
        inventory.update_progress.assert_not_called()

    def test_given_migration_failure_after_origin_lock_when_running_unit_then_unlocks_only_if_newly_locked(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.side_effect = [
            OriginLockResult(unit_name="repo-new", passed=True, lock_name="bb-lock", already_in_target_state=False),
            OriginLockResult(unit_name="repo-existing", passed=True, lock_name="bb-lock", already_in_target_state=True),
        ]
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-new", passed=True, lock_name="bb-lock")
        runner = _make_runner(migrator=_StubMigrator(passed=False, errors=["push rejected"]), origin_lock=origin_lock)

        rec_new = runner.run(_unit("repo-new"), _context())
        rec_existing = runner.run(_unit("repo-existing"), _context())

        assert rec_new.status == UnitStatus.MIGRATION_FAILED
        assert rec_new.origin_unlock_result is not None and rec_new.origin_unlock_result.passed is True
        assert rec_existing.status == UnitStatus.MIGRATION_FAILED
        assert rec_existing.origin_unlock_result is None
        origin_lock.unlock.assert_called_once()

    def test_given_inventory_update_failure_after_pipeline_and_lock_when_running_unit_then_rolls_back_in_reverse_order(self) -> None:
        pm1 = MagicMock(spec=PipelineMigrator)
        pm1.name = "pm1"
        pm1.execute.return_value = PipelineMigrationResult(migrator_name="pm1", passed=True)
        pm1.rollback.return_value = PipelineMigrationResult(migrator_name="pm1", passed=True)
        pm2 = MagicMock(spec=PipelineMigrator)
        pm2.name = "pm2"
        pm2.execute.return_value = PipelineMigrationResult(migrator_name="pm2", passed=True)
        pm2.rollback.return_value = PipelineMigrationResult(migrator_name="pm2", passed=True)
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        inventory = MagicMock()
        inventory.get_repository.return_value = None
        inventory.update_progress.side_effect = RuntimeError("sheets down")

        manager = MagicMock()
        manager.attach_mock(origin_lock, "origin_lock")
        manager.attach_mock(pm1, "pm1")
        manager.attach_mock(pm2, "pm2")
        manager.attach_mock(inventory, "inventory")

        runner = _make_runner(inventory_client=inventory, pipeline_migrators=[pm1, pm2], origin_lock=origin_lock)

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert record.origin_unlock_result is not None and record.origin_unlock_result.passed is True
        assert [r.migrator_name for r in record.pipeline_rollbacks] == ["pm2", "pm1"]
        assert [c[0] for c in manager.mock_calls] == [
            "inventory.get_repository",
            "origin_lock.lock",
            "pm1.execute",
            "pm2.execute",
            "inventory.update_progress",
            "pm2.rollback",
            "pm1.rollback",
            "origin_lock.unlock",
        ]

    def test_given_rollback_on_inventory_failure_when_running_unit_then_logs_info_for_start_success_and_skips(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        events: list[str] = []
        pm_noop = _RecordingPipelineMigrator("pm_noop", events, already_in_target_state=True)
        pm_ok = _RecordingPipelineMigrator("pm_ok", events)
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        inventory = MagicMock()
        inventory.update_progress.side_effect = RuntimeError("sheets down")
        runner = _make_runner(inventory_client=inventory, pipeline_migrators=[pm_noop, pm_ok], origin_lock=origin_lock)

        with caplog.at_level("INFO", logger="gh_migration_tool.runner"):
            record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.INVENTORY_UPDATE_FAILED
        messages = [rec.getMessage() for rec in caplog.records if rec.levelname == "INFO"]
        assert any("starting rollback" in m and "inventory_update" in m for m in messages)
        assert any("skipping pipeline rollback 'pm_noop'" in m for m in messages)
        assert any("pipeline rollback 'pm_ok' succeeded" in m for m in messages)
        assert any("origin lock rollback succeeded" in m for m in messages)

    def test_given_already_locked_origin_when_rollback_runs_then_logs_info_skip(self, caplog: pytest.LogCaptureFixture) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock", already_in_target_state=True)
        inventory = MagicMock()
        inventory.update_progress.side_effect = RuntimeError("sheets down")
        runner = _make_runner(inventory_client=inventory, origin_lock=origin_lock)

        with caplog.at_level("INFO", logger="gh_migration_tool.runner"):
            record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.INVENTORY_UPDATE_FAILED
        messages = [rec.getMessage() for rec in caplog.records if rec.levelname == "INFO"]
        assert any("skipping origin lock rollback (already in target state)" in m for m in messages)

    def test_given_inventory_update_failure_with_failing_unlock_and_failing_pipeline_rollback_when_running_unit_then_appends_both_rollback_errors(
        self,
    ) -> None:
        events: list[str] = []
        pm1 = _RecordingPipelineMigrator("pm1", events, rollback_passed=False)
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-a", passed=True, lock_name="bb-lock")
        origin_lock.unlock.side_effect = RuntimeError("unlock timeout")
        inventory = MagicMock()
        inventory.update_progress.side_effect = RuntimeError("sheets down")
        runner = _make_runner(inventory_client=inventory, pipeline_migrators=[pm1], origin_lock=origin_lock)

        record = runner.run(_unit(), _context())

        assert record.status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert "Rollback failed: unlock timeout" in record.error_summary
        assert "Pipeline rollback failed (pm1)" in record.error_summary

    def test_given_already_migrated_unit_when_running_unit_then_skips_all_stages_and_returns_skipped_record(self) -> None:
        pre_check = MagicMock(spec=PreCheck)
        pre_check.name = "stub_pre"
        github_setup = MagicMock(spec=GitHubSetup)
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        migrator = MagicMock(spec=Migrator)
        pm1 = MagicMock(spec=PipelineMigrator)
        pm1.name = "pm1"
        post_check = MagicMock(spec=PostCheck)
        post_check.name = "stub_post"
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.MIGRATED)
        runner = _make_runner(
            inventory_client=inventory,
            pre_checks=[pre_check],
            github_setup=github_setup,
            origin_lock=origin_lock,
            migrator=migrator,
            pipeline_migrators=[pm1],
            post_checks=[post_check],
        )

        record = runner.run(_unit("repo-migrated"), _context())

        assert record.status == UnitStatus.SKIPPED
        assert record.error_summary == ""
        assert record.pre_checks == []
        assert record.setup_result is None
        assert record.origin_lock_result is None
        assert record.migration_result is None
        assert record.pipeline_migrations == []
        assert record.post_checks == []
        assert record.inventory_result is not None
        assert record.inventory_result.unit_name == "repo-migrated"
        assert record.inventory_result.passed is True
        assert record.inventory_result.target_status == "migrated"
        assert "migrated" in record.inventory_result.message
        inventory.get_repository.assert_called_once_with(repository_name="repo-migrated", project=None)
        pre_check.execute.assert_not_called()
        github_setup.setup_unit.assert_not_called()
        origin_lock.lock.assert_not_called()
        migrator.migrate.assert_not_called()
        pm1.execute.assert_not_called()
        post_check.execute.assert_not_called()
        inventory.update_progress.assert_not_called()

    @pytest.mark.parametrize(
        ("unit_name", "migration_status"), [("repo-dual", _MigrationStatus.ACTIVE_IN_BOTH), ("repo-final", _MigrationStatus.MIGRATED)]
    )
    def test_given_unlocked_unit_at_active_in_both_or_migrated_when_running_unit_then_skips_without_downgrade(
        self, unit_name: str, migration_status: _MigrationStatus
    ) -> None:
        migrator = MagicMock(spec=Migrator)
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=migration_status)
        runner = _make_runner(inventory_client=inventory, migrator=migrator)

        record = runner.run(_unit(unit_name, lock_origin=False), _context())

        assert record.status == UnitStatus.SKIPPED
        assert record.inventory_result is not None
        assert record.inventory_result.unit_name == unit_name
        assert record.inventory_result.passed is True
        assert record.inventory_result.target_status == "active_in_both"
        assert "active_in_both" in record.inventory_result.message
        migrator.migrate.assert_not_called()
        inventory.update_progress.assert_not_called()

    def test_given_active_in_both_unit_promoted_to_lock_origin_true_when_running_unit_then_locks_and_updates_to_migrated(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-cutover", passed=True, lock_name="bb-lock")
        events: list[str] = []
        pm = _RecordingPipelineMigrator("pm", events)
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.ACTIVE_IN_BOTH)
        runner = _make_runner(inventory_client=inventory, origin_lock=origin_lock, pipeline_migrators=[pm])

        record = runner.run(_unit("repo-cutover", lock_origin=True), _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert record.inventory_result is not None
        assert record.inventory_result.passed is True
        assert record.inventory_result.target_status == "migrated"
        origin_lock.lock.assert_called_once()
        assert events == ["exec:pm"]
        inventory.update_progress.assert_called_once_with(repository_name="repo-cutover", status="migrated", project=None)

    def test_given_failed_previous_unit_not_marked_migrated_when_running_unit_then_runs_all_stages_normally(self) -> None:
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING)
        runner = _make_runner(inventory_client=inventory)

        record = runner.run(_unit("repo-retry"), _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert record.inventory_result is not None and record.inventory_result.passed is True
        inventory.get_repository.assert_called_once_with(repository_name="repo-retry", project=None)
        inventory.update_progress.assert_called_once()

    def test_given_inventory_check_exception_when_running_unit_then_fails_closed_with_inventory_check_failed(self) -> None:
        pre_check = MagicMock(spec=PreCheck)
        pre_check.name = "stub_pre"
        github_setup = MagicMock(spec=GitHubSetup)
        migrator = MagicMock(spec=Migrator)
        post_check = MagicMock(spec=PostCheck)
        post_check.name = "stub_post"
        inventory = MagicMock()
        inventory.get_repository.side_effect = RuntimeError("Sheets API 503")
        runner = _make_runner(
            inventory_client=inventory, pre_checks=[pre_check], github_setup=github_setup, migrator=migrator, post_checks=[post_check]
        )

        record = runner.run(_unit("repo-err"), _context())

        assert record.status == UnitStatus.INVENTORY_CHECK_FAILED
        assert "Sheets API 503" in record.error_summary
        assert record.pre_checks == []
        assert record.setup_result is None
        assert record.migration_result is None
        assert record.post_checks == []
        pre_check.execute.assert_not_called()
        github_setup.setup_unit.assert_not_called()
        migrator.migrate.assert_not_called()
        post_check.execute.assert_not_called()
        inventory.update_progress.assert_not_called()


class TestUnitRunnerDefaultBranch:
    def test_given_default_branch_when_migration_succeeds_then_updates_default_branch_before_pipeline_migrators(self) -> None:
        events: list[str] = []

        def _fake_update(unit: MigrationUnit, context: WaveContext) -> tuple[bool, str]:
            events.append(f"default_branch:{unit.default_branch}")
            return True, ""

        migrator = _RecordingPipelineMigrator("ci", events)
        unit = MigrationUnit(
            name="repo-master",
            origin_url="https://bitbucket.org/ws/repo-master.git",
            destination_url="https://github.com/org/repo-master.git",
            default_branch="master",
        )
        runner = _make_runner(pipeline_migrators=[migrator])

        with patch("gh_migration_tool.runner.update_repository_default_branch", side_effect=_fake_update) as mock_update:
            record = runner.run(unit, _context())

        assert record.status == UnitStatus.SUCCEEDED
        assert mock_update.call_count == 1
        assert events == ["default_branch:master", "exec:ci"]

    def test_given_default_branch_none_when_migration_succeeds_then_skips_default_branch_update(self) -> None:
        runner = _make_runner()

        with patch("gh_migration_tool.runner.update_repository_default_branch") as mock_update:
            record = runner.run(_unit("repo-default"), _context())

        assert record.status == UnitStatus.SUCCEEDED
        mock_update.assert_not_called()

    def test_given_default_branch_update_failure_when_running_unit_then_marks_migration_failed_and_rolls_back_origin_lock(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-bad-default", passed=True, lock_name="bb-lock")
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-bad-default", passed=True, lock_name="bb-lock")
        unit = MigrationUnit(
            name="repo-bad-default",
            origin_url="https://bitbucket.org/ws/repo-bad-default.git",
            destination_url="https://github.com/org/repo-bad-default.git",
            default_branch="missing-branch",
            lock_origin=True,
        )
        runner = _make_runner(origin_lock=origin_lock)

        with patch(
            "gh_migration_tool.runner.update_repository_default_branch",
            return_value=(False, "Failed to set default branch 'missing-branch': HTTP 422."),
        ):
            record = runner.run(unit, _context())

        assert record.status == UnitStatus.MIGRATION_FAILED
        assert record.migration_result is not None
        assert record.migration_result.passed is False
        assert "HTTP 422" in record.error_summary
        assert "HTTP 422" in record.migration_result.errors[0]
        origin_lock.unlock.assert_called_once()

    def test_given_default_branch_update_exception_when_running_unit_then_marks_migration_failed_and_rolls_back(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-exc-default", passed=True, lock_name="bb-lock")
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-exc-default", passed=True, lock_name="bb-lock")
        unit = MigrationUnit(
            name="repo-exc-default",
            origin_url="https://bitbucket.org/ws/repo-exc-default.git",
            destination_url="https://github.com/org/repo-exc-default.git",
            default_branch="master",
            lock_origin=True,
        )
        runner = _make_runner(origin_lock=origin_lock)

        with patch("gh_migration_tool.runner.update_repository_default_branch", side_effect=RuntimeError("boom")):
            record = runner.run(unit, _context())

        assert record.status == UnitStatus.MIGRATION_FAILED
        assert "boom" in record.error_summary
        origin_lock.unlock.assert_called_once()

    @staticmethod
    def _context_with_token() -> WaveContext:
        provider = MagicMock()
        provider.get_token.return_value = "ghs_test_token"
        return WaveContext(settings=MigrationSettings(http_max_retries=0), github_token_provider=provider)

    @pytest.mark.parametrize("unit_default_branch", [None, ""])
    @responses.activate
    def test_given_unset_default_branch_and_inventory_default_branch_when_running_unit_then_patches_github_and_reuses_inventory_lookup(
        self, unit_default_branch: str | None
    ) -> None:
        responses.add(responses.PATCH, "https://api.github.com/repos/org/repo-inv", json={"default_branch": "master"}, status=200)
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch="master")
        unit = MigrationUnit(
            name="repo-inv",
            origin_url="https://bitbucket.org/ws/repo-inv.git",
            destination_url="https://github.com/org/repo-inv.git",
            default_branch=unit_default_branch,
        )
        runner = _make_runner(inventory_client=inventory)

        record = runner.run(unit, self._context_with_token())

        assert record.status == UnitStatus.SUCCEEDED
        assert record.unit is unit
        assert unit.default_branch == unit_default_branch
        assert inventory.get_repository.call_count == 1
        assert len(responses.calls) == 1
        assert responses.calls[0].request.method == "PATCH"
        assert responses.calls[0].request.body == b'{"default_branch": "master"}'

    @responses.activate
    def test_given_explicit_unit_default_branch_and_inventory_default_branch_when_running_unit_then_patches_github_with_unit_branch(self) -> None:
        responses.add(responses.PATCH, "https://api.github.com/repos/org/repo-manifest", json={"default_branch": "release"}, status=200)
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch="master")
        unit = MigrationUnit(
            name="repo-manifest",
            origin_url="https://bitbucket.org/ws/repo-manifest.git",
            destination_url="https://github.com/org/repo-manifest.git",
            default_branch="release",
        )
        runner = _make_runner(inventory_client=inventory)

        record = runner.run(unit, self._context_with_token())

        assert record.status == UnitStatus.SUCCEEDED
        assert len(responses.calls) == 1
        assert responses.calls[0].request.body == b'{"default_branch": "release"}'

    @responses.activate
    def test_given_inventory_default_branch_with_branch_mapping_when_running_unit_then_patches_github_with_mapped_branch(self) -> None:
        responses.add(responses.PATCH, "https://api.github.com/repos/org/repo-mapped", json={"default_branch": "main"}, status=200)
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch="master")
        unit = MigrationUnit(
            name="repo-mapped",
            origin_url="https://bitbucket.org/ws/repo-mapped.git",
            destination_url="https://github.com/org/repo-mapped.git",
            branch_mapping={"master": "main"},
        )
        runner = _make_runner(inventory_client=inventory)

        record = runner.run(unit, self._context_with_token())

        assert record.status == UnitStatus.SUCCEEDED
        assert len(responses.calls) == 1
        assert responses.calls[0].request.body == b'{"default_branch": "main"}'

    @pytest.mark.parametrize(
        "inventory_record",
        [
            None,
            SimpleNamespace(migration_status=_MigrationStatus.WAITING),
            SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch=None),
            SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch=""),
        ],
    )
    @responses.activate
    def test_given_no_default_branch_in_manifest_or_inventory_when_running_unit_then_succeeds_without_patching_github(
        self, inventory_record: Any
    ) -> None:
        inventory = MagicMock()
        inventory.get_repository.return_value = inventory_record
        runner = _make_runner(inventory_client=inventory)

        record = runner.run(_unit("repo-gh-default"), self._context_with_token())

        assert record.status == UnitStatus.SUCCEEDED
        assert record.error_summary == ""
        assert len(responses.calls) == 0

    @responses.activate
    def test_given_github_422_for_inventory_default_branch_when_running_unit_then_fails_migration_and_rolls_back_origin_lock(self) -> None:
        responses.add(responses.PATCH, "https://api.github.com/repos/org/repo-inv-422", json={"message": "Validation Failed"}, status=422)
        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch="missing-branch")
        origin_lock = MagicMock(spec=OriginLock)
        origin_lock.name = "bb-lock"
        origin_lock.lock.return_value = OriginLockResult(unit_name="repo-inv-422", passed=True, lock_name="bb-lock")
        origin_lock.unlock.return_value = OriginLockResult(unit_name="repo-inv-422", passed=True, lock_name="bb-lock")
        runner = _make_runner(inventory_client=inventory, origin_lock=origin_lock)

        record = runner.run(_unit("repo-inv-422", lock_origin=True), self._context_with_token())

        assert record.status == UnitStatus.MIGRATION_FAILED
        assert record.migration_result is not None
        assert record.migration_result.passed is False
        assert "missing-branch" in record.error_summary
        assert "HTTP 422" in record.error_summary
        assert record.origin_unlock_result is not None
        assert record.origin_unlock_result.passed is True

    @responses.activate
    def test_given_inventory_default_branch_when_running_unit_then_downstream_pipeline_and_post_check_receive_effective_unit(self) -> None:
        responses.add(responses.PATCH, "https://api.github.com/repos/org/repo-downstream", json={"default_branch": "develop"}, status=200)
        observed_branches: list[str | None] = []

        class _ObservingPipeline(PipelineMigrator):
            @property
            def name(self) -> str:
                return "observing_pipeline"

            def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
                observed_branches.append(unit.default_branch)
                return PipelineMigrationResult(migrator_name=self.name, passed=True)

        class _ObservingPostCheck(PostCheck):
            @property
            def name(self) -> str:
                return "observing_post"

            def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
                observed_branches.append(unit.default_branch)
                return CheckResult(self.name, True)

        inventory = MagicMock()
        inventory.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING, default_branch="develop")
        unit = _unit("repo-downstream")
        runner = _make_runner(inventory_client=inventory, pipeline_migrators=[_ObservingPipeline()], post_checks=[_ObservingPostCheck()])

        record = runner.run(unit, self._context_with_token())

        assert record.status == UnitStatus.SUCCEEDED
        assert observed_branches == ["develop", "develop"]
        assert record.unit is unit
        assert unit.default_branch is None
