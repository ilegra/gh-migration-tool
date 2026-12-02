"""Unit tests for WaveRunner 7-stage orchestration."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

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
    WaveLoader,
)
from gh_migration_tool.engine.loader import FileWaveLoader
from gh_migration_tool.runner import (
    WaveRunner,
    run_origin_lock_operation,
    run_pipeline_rollback_operation,
)
from gh_migration_tool.settings import MigrationSettings

_WAVE_PATH = Path("wave.yaml")


def _unit(name: str, atomic_group: str | None = None) -> MigrationUnit:
    return MigrationUnit(
        name=name,
        origin_url=f"https://dev.azure.com/org/p/_git/{name}",
        destination_url=f"https://github.com/org/{name}.git",
        atomic_group=atomic_group,
    )


class _StubPreCheck(PreCheck):
    def __init__(self, failing_units: set[str]) -> None:
        self._failing = failing_units

    @property
    def name(self) -> str:
        return "stub_pre"

    def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
        ok = unit.name not in self._failing
        return CheckResult(self.name, ok, "" if ok else "pre-check failed")


class _StubSetup(GitHubSetup):
    def __init__(self, failing_units: set[str]) -> None:
        self._failing = failing_units

    def setup_unit(self, unit: MigrationUnit, context: WaveContext) -> SetupResult:
        ok = unit.name not in self._failing
        return SetupResult(unit.name, ok, "" if ok else "setup failed")


class _StubMigrator(Migrator):
    def __init__(self, failing_units: set[str]) -> None:
        self._failing = failing_units

    def migrate(
        self, unit: MigrationUnit, context: WaveContext
    ) -> MigrationStageResult:
        ok = unit.name not in self._failing
        return MigrationStageResult(
            unit_name=unit.name,
            passed=ok,
            origin_snapshot=OriginSnapshot(datetime.now(timezone.utc), {"main": "s1"}),
            errors=[] if ok else ["sync error"],
        )


class _StubPostCheck(PostCheck):
    def __init__(self, failing_units: set[str]) -> None:
        self._failing = failing_units

    @property
    def name(self) -> str:
        return "stub_post"

    def execute(
        self,
        unit: MigrationUnit,
        migration_result: MigrationStageResult,
        context: WaveContext,
    ) -> CheckResult:
        ok = unit.name not in self._failing
        return CheckResult(self.name, ok, "" if ok else "drift detected")


class _StubWaveLoader(WaveLoader):
    def __init__(self, units: list[MigrationUnit]) -> None:
        self._units = units
        self.received_paths: list[Path] = []

    def load(self, source: Path) -> list[MigrationUnit]:
        self.received_paths.append(source)
        return list(self._units)


class TestRunOriginLockOperation:
    def test_given_empty_units_when_running_origin_lock_operation_then_returns_empty_dict(
        self,
    ) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        context = WaveContext(settings=MigrationSettings())

        results = run_origin_lock_operation(
            origin_lock, [], context, operation="lock", max_workers=2
        )

        assert results == {}
        origin_lock.lock.assert_not_called()


class TestWaveRunner:
    def test_given_mixed_stage_failures_when_running_wave_then_assigns_exact_terminal_statuses(
        self,
    ) -> None:
        units = [
            _unit("ok-repo"),
            _unit("pre-fail", atomic_group="grp"),
            _unit("grp-blocked", atomic_group="grp"),
            _unit("setup-fail"),
            _unit("mig-fail"),
            _unit("post-fail"),
            _unit("inv-fail"),
        ]
        inv_client = MagicMock()

        def _update_side_effect(repository_name: str, **_: object) -> None:
            if repository_name == "inv-fail":
                raise RuntimeError("sheet unavailable")

        inv_client.update_progress.side_effect = _update_side_effect

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=2),
            pre_checks=[_StubPreCheck({"pre-fail"})],
            github_setup=_StubSetup({"setup-fail"}),
            migrator=_StubMigrator({"mig-fail"}),
            post_checks=[_StubPostCheck({"post-fail"})],
            inventory_client=inv_client,
            wave_loader=_StubWaveLoader(units),
        )

        report = runner.run(_WAVE_PATH)
        by_name = {r.unit.name: r for r in report.records}

        assert report.total_units == 7
        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert report.status_counts[UnitStatus.PRE_CHECK_FAILED] == 1
        assert report.status_counts[UnitStatus.BLOCKED_BY_GROUP] == 1
        assert report.status_counts[UnitStatus.GITHUB_SETUP_FAILED] == 1
        assert report.status_counts[UnitStatus.MIGRATION_FAILED] == 1
        assert report.status_counts[UnitStatus.POST_CHECK_FAILED] == 1
        assert report.status_counts[UnitStatus.INVENTORY_UPDATE_FAILED] == 1

        assert by_name["ok-repo"].status == UnitStatus.SUCCEEDED
        assert by_name["ok-repo"].inventory_result is not None
        assert by_name["ok-repo"].inventory_result.passed is True
        assert by_name["pre-fail"].status == UnitStatus.PRE_CHECK_FAILED
        assert by_name["grp-blocked"].status == UnitStatus.BLOCKED_BY_GROUP
        assert by_name["setup-fail"].status == UnitStatus.GITHUB_SETUP_FAILED
        assert by_name["mig-fail"].status == UnitStatus.MIGRATION_FAILED
        assert by_name["post-fail"].status == UnitStatus.POST_CHECK_FAILED
        assert by_name["inv-fail"].status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert "sheet unavailable" in by_name["inv-fail"].error_summary

    def test_given_exception_raising_plugins_when_running_wave_then_isolates_failures(
        self,
    ) -> None:
        class _ExplodingPreCheck(PreCheck):
            @property
            def name(self) -> str:
                return "exploding_pre"

            def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
                raise RuntimeError("boom pre")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[_ExplodingPreCheck()],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_StubPostCheck(set())],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 1
        assert report.records[0].status == UnitStatus.PRE_CHECK_FAILED
        assert "boom pre" in report.records[0].error_summary

    def test_given_empty_units_when_running_wave_then_returns_empty_report(
        self,
    ) -> None:
        runner = WaveRunner(
            settings=MigrationSettings(),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 0
        assert report.records == []
        assert all(count == 0 for count in report.status_counts.values())

    def test_given_no_pipeline_migrators_when_running_wave_then_executes_normally_without_errors(
        self,
    ) -> None:
        inv_client = MagicMock()
        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=2),
            pre_checks=[_StubPreCheck(set())],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_StubPostCheck(set())],
            inventory_client=inv_client,
            wave_loader=_StubWaveLoader([_unit("repo-a"), _unit("repo-b")]),
        )

        report = runner.run(_WAVE_PATH)

        assert runner.pipeline_migrators == []
        assert report.total_units == 2
        assert report.status_counts[UnitStatus.SUCCEEDED] == 2
        for record in report.records:
            assert record.status == UnitStatus.SUCCEEDED
            assert record.pipeline_migrations == []
            assert record.error_summary == ""

    def test_given_pipeline_migrators_when_running_wave_then_executes_sequentially_per_unit_before_post_checks(
        self,
    ) -> None:
        events: list[str] = []

        class _OrderedHook(PipelineMigrator):
            def __init__(self, hook_name: str) -> None:
                self._name = hook_name

            @property
            def name(self) -> str:
                return self._name

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                assert migration_result.passed is True
                assert context.settings is not None
                events.append(f"{unit.name}:{self._name}")
                return PipelineMigrationResult(
                    migrator_name=self._name, passed=True, message="done"
                )

        class _RecordingPostCheck(PostCheck):
            @property
            def name(self) -> str:
                return "recording_post"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> CheckResult:
                events.append(f"{unit.name}:post_check")
                return CheckResult(self.name, True, "ok")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_RecordingPostCheck()],
            inventory_client=MagicMock(),
            pipeline_migrators=[_OrderedHook("hook_1"), _OrderedHook("hook_2")],
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert events == ["repo-a:hook_1", "repo-a:hook_2", "repo-a:post_check"]
        assert [r.migrator_name for r in report.records[0].pipeline_migrations] == [
            "hook_1",
            "hook_2",
        ]

    def test_given_failing_pipeline_migrator_when_running_wave_then_short_circuits_subsequent_hooks_and_skips_post_checks(
        self,
    ) -> None:
        hook_calls: list[tuple[str, str]] = []
        post_check_units: list[str] = []
        inv_client = MagicMock()

        class _FailingHook(PipelineMigrator):
            @property
            def name(self) -> str:
                return "first_hook"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                hook_calls.append((unit.name, self.name))
                if unit.name == "fail-repo":
                    return PipelineMigrationResult(
                        migrator_name=self.name,
                        passed=False,
                        message="conversion error",
                    )
                return PipelineMigrationResult(migrator_name=self.name, passed=True)

        class _SecondHook(PipelineMigrator):
            @property
            def name(self) -> str:
                return "second_hook"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                hook_calls.append((unit.name, self.name))
                return PipelineMigrationResult(migrator_name=self.name, passed=True)

        class _SpyPostCheck(PostCheck):
            @property
            def name(self) -> str:
                return "spy_post"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> CheckResult:
                post_check_units.append(unit.name)
                return CheckResult(self.name, True)

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=2),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_SpyPostCheck()],
            inventory_client=inv_client,
            pipeline_migrators=[_FailingHook(), _SecondHook()],
            wave_loader=_StubWaveLoader([_unit("ok-repo"), _unit("fail-repo")]),
        )

        report = runner.run(_WAVE_PATH)
        by_name = {r.unit.name: r for r in report.records}

        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert report.status_counts[UnitStatus.PIPELINE_MIGRATION_FAILED] == 1
        assert by_name["fail-repo"].status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert "conversion error" in by_name["fail-repo"].error_summary
        assert [r.migrator_name for r in by_name["fail-repo"].pipeline_migrations] == [
            "first_hook"
        ]
        assert ("fail-repo", "second_hook") not in hook_calls
        assert post_check_units == ["ok-repo"]
        inv_client.update_progress.assert_called_once()

    def test_given_exception_raising_pipeline_migrator_when_running_wave_then_isolates_failure(
        self,
    ) -> None:
        class _ExplodingHook(PipelineMigrator):
            @property
            def name(self) -> str:
                return "exploding_hook"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                raise RuntimeError("boom pipeline")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_StubPostCheck(set())],
            inventory_client=MagicMock(),
            pipeline_migrators=[_ExplodingHook()],
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 1
        assert report.records[0].status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert "boom pipeline" in report.records[0].error_summary
        assert report.records[0].pipeline_migrations[0].passed is False
        assert (
            report.records[0].pipeline_migrations[0].migrator_name == "exploding_hook"
        )

    def test_given_multiple_units_with_pipeline_migrators_when_running_wave_then_executes_across_units_in_parallel(
        self,
    ) -> None:
        barrier = threading.Barrier(2, timeout=2.0)
        threads: set[int] = set()
        lock = threading.Lock()

        class _ParallelHook(PipelineMigrator):
            @property
            def name(self) -> str:
                return "parallel_hook"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                with lock:
                    threads.add(threading.get_ident())
                barrier.wait()
                time.sleep(0.01)
                return PipelineMigrationResult(migrator_name=self.name, passed=True)

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=2),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            inventory_client=MagicMock(),
            pipeline_migrators=[_ParallelHook()],
            wave_loader=_StubWaveLoader([_unit("repo-a"), _unit("repo-b")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.status_counts[UnitStatus.SUCCEEDED] == 2
        assert len(threads) == 2

    def test_given_origin_lock_when_running_wave_then_runs_before_inventory_and_isolates_failures(
        self,
    ) -> None:
        locked_units: list[str] = []

        class _StubOriginLock(OriginLock):
            @property
            def name(self) -> str:
                return "stub_origin_lock"

            def lock(
                self, unit: MigrationUnit, context: WaveContext
            ) -> OriginLockResult:
                locked_units.append(unit.name)
                if unit.name == "lock-fail":
                    return OriginLockResult(
                        unit_name=unit.name,
                        passed=False,
                        lock_name=self.name,
                        message="lock error",
                    )
                if unit.name == "lock-boom":
                    raise RuntimeError("unexpected crash")
                return OriginLockResult(
                    unit_name=unit.name,
                    passed=True,
                    lock_name=self.name,
                    message="locked",
                )

            def unlock(
                self, unit: MigrationUnit, context: WaveContext
            ) -> OriginLockResult:
                return OriginLockResult(
                    unit_name=unit.name,
                    passed=True,
                    lock_name=self.name,
                    message="unlocked",
                )

        inv_client = MagicMock()
        units = [
            _unit("ok-repo"),
            MigrationUnit(
                name="opt-out-repo",
                origin_url="https://dev.azure.com/org/p/_git/opt-out-repo",
                destination_url="https://github.com/org/opt-out-repo.git",
                lock_origin=False,
            ),
            _unit("lock-fail"),
            _unit("lock-boom"),
            _unit("post-fail"),
        ]
        runner = WaveRunner(
            settings=MigrationSettings(),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_StubPostCheck({"post-fail"})],
            inventory_client=inv_client,
            origin_lock=_StubOriginLock(),
            wave_loader=_StubWaveLoader(units),
        )

        report = runner.run(_WAVE_PATH)
        by_name = {r.unit.name: r for r in report.records}

        assert set(locked_units) == {"ok-repo", "lock-fail", "lock-boom"}
        assert by_name["ok-repo"].status == UnitStatus.SUCCEEDED
        assert by_name["ok-repo"].origin_lock_result is not None
        assert by_name["ok-repo"].origin_lock_result.passed is True
        assert by_name["ok-repo"].origin_unlock_result is None
        assert by_name["opt-out-repo"].status == UnitStatus.SUCCEEDED
        assert by_name["opt-out-repo"].origin_lock_result is None
        assert by_name["lock-fail"].status == UnitStatus.ORIGIN_LOCK_FAILED
        assert by_name["lock-fail"].inventory_result is None
        assert by_name["lock-boom"].status == UnitStatus.ORIGIN_LOCK_FAILED
        assert by_name["lock-boom"].inventory_result is None
        assert by_name["post-fail"].status == UnitStatus.POST_CHECK_FAILED

        updated_repos = {
            call.kwargs["repository_name"]
            for call in inv_client.update_progress.call_args_list
        }
        assert updated_repos == {"ok-repo", "opt-out-repo"}

    def test_given_inventory_update_failure_after_lock_when_running_wave_then_rolls_back_only_newly_locked_units(
        self,
    ) -> None:
        unlocked_units: list[str] = []

        class _RollbackOriginLock(OriginLock):
            @property
            def name(self) -> str:
                return "rollback_origin_lock"

            def lock(
                self, unit: MigrationUnit, context: WaveContext
            ) -> OriginLockResult:
                return OriginLockResult(
                    unit_name=unit.name,
                    passed=True,
                    lock_name=self.name,
                    already_in_target_state=(unit.name == "pre-locked-repo"),
                    message="locked",
                )

            def unlock(
                self, unit: MigrationUnit, context: WaveContext
            ) -> OriginLockResult:
                unlocked_units.append(unit.name)
                return OriginLockResult(
                    unit_name=unit.name,
                    passed=True,
                    lock_name=self.name,
                    message="unlocked",
                )

        inv_client = MagicMock()

        def _update_progress(
            *, repository_name: str, status: str, project: str | None = None
        ) -> None:
            if repository_name in {"inv-fail-repo", "pre-locked-repo"}:
                raise RuntimeError("sheet unavailable")

        inv_client.update_progress.side_effect = _update_progress

        units = [
            _unit("ok-repo"),
            _unit("inv-fail-repo"),
            _unit("pre-locked-repo"),
        ]
        runner = WaveRunner(
            settings=MigrationSettings(),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            inventory_client=inv_client,
            origin_lock=_RollbackOriginLock(),
            wave_loader=_StubWaveLoader(units),
        )

        report = runner.run(_WAVE_PATH)
        by_name = {r.unit.name: r for r in report.records}

        assert unlocked_units == ["inv-fail-repo"]
        assert by_name["ok-repo"].status == UnitStatus.SUCCEEDED
        assert by_name["ok-repo"].origin_unlock_result is None
        assert by_name["inv-fail-repo"].status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert by_name["inv-fail-repo"].origin_unlock_result is not None
        assert by_name["inv-fail-repo"].origin_unlock_result.passed is True
        assert by_name["pre-locked-repo"].status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert by_name["pre-locked-repo"].origin_unlock_result is None

    def test_given_failing_rollback_unlock_when_inventory_fails_then_records_rollback_error(
        self,
    ) -> None:
        class _FailingUnlockOriginLock(OriginLock):
            @property
            def name(self) -> str:
                return "failing_unlock_origin_lock"

            def lock(
                self, unit: MigrationUnit, context: WaveContext
            ) -> OriginLockResult:
                return OriginLockResult(
                    unit_name=unit.name,
                    passed=True,
                    lock_name=self.name,
                    message="locked",
                )

            def unlock(
                self, unit: MigrationUnit, context: WaveContext
            ) -> OriginLockResult:
                if unit.name == "unlock-boom":
                    raise RuntimeError("unlock crashed")
                return OriginLockResult(
                    unit_name=unit.name,
                    passed=False,
                    lock_name=self.name,
                    message="unlock denied",
                )

        inv_client = MagicMock()
        inv_client.update_progress.side_effect = RuntimeError("inventory write failed")

        runner = WaveRunner(
            settings=MigrationSettings(),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            inventory_client=inv_client,
            origin_lock=_FailingUnlockOriginLock(),
            wave_loader=_StubWaveLoader([_unit("unlock-fail"), _unit("unlock-boom")]),
        )

        report = runner.run(_WAVE_PATH)
        by_name = {r.unit.name: r for r in report.records}

        assert by_name["unlock-fail"].status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert by_name["unlock-fail"].origin_unlock_result is not None
        assert by_name["unlock-fail"].origin_unlock_result.passed is False
        assert "Rollback failed: unlock denied" in by_name["unlock-fail"].error_summary

        assert by_name["unlock-boom"].status == UnitStatus.INVENTORY_UPDATE_FAILED
        assert by_name["unlock-boom"].origin_unlock_result is not None
        assert by_name["unlock-boom"].origin_unlock_result.passed is False
        assert "Rollback failed: unlock crashed" in by_name["unlock-boom"].error_summary

    def test_given_none_inventory_client_when_initializing_wave_runner_then_raises_value_error(
        self,
    ) -> None:
        with pytest.raises(ValueError, match="inventory_client"):
            WaveRunner(
                settings=MigrationSettings(),
                inventory_client=cast(Any, None),
            )

    def test_given_no_token_provider_when_running_wave_then_does_not_instantiate_token_provider_internally(
        self,
    ) -> None:
        observed_providers: list[object] = []

        class _RecordingPreCheck(PreCheck):
            @property
            def name(self) -> str:
                return "recording_pre"

            def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
                observed_providers.append(context.github_token_provider)
                return CheckResult(self.name, True, "ok")

        runner = WaveRunner(
            settings=MigrationSettings(
                GITHUB_APP_ID="12345",
                GITHUB_APP_INSTALLATION_ID="67890",
                GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\nfake",
            ),
            inventory_client=MagicMock(),
            pre_checks=[_RecordingPreCheck()],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert observed_providers == [None]

    def test_given_injected_token_provider_when_running_wave_then_passes_it_in_wave_context(
        self,
    ) -> None:
        class _StubTokenProvider:
            def get_token(self) -> str:
                return "injected-token"

        observed_tokens: list[str | None] = []
        provider = _StubTokenProvider()

        class _TokenPreCheck(PreCheck):
            @property
            def name(self) -> str:
                return "token_pre"

            def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
                token = (
                    context.github_token_provider.get_token()
                    if context.github_token_provider is not None
                    else None
                )
                observed_tokens.append(token)
                return CheckResult(self.name, True, "ok")

        runner = WaveRunner(
            settings=MigrationSettings(),
            inventory_client=MagicMock(),
            token_provider=provider,
            pre_checks=[_TokenPreCheck()],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert observed_tokens == ["injected-token"]

    def test_given_tuple_check_sequences_when_initializing_wave_runner_then_stores_lists_and_runs_checks(
        self,
    ) -> None:
        pre_check = _StubPreCheck(set())
        post_check = _StubPostCheck(set())

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            inventory_client=MagicMock(),
            pre_checks=(pre_check,),
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=(post_check,),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        assert runner.pre_checks == [pre_check]
        assert runner.post_checks == [post_check]

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 1
        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert [c.check_name for c in report.records[0].pre_checks] == ["stub_pre"]
        assert [c.check_name for c in report.records[0].post_checks] == ["stub_post"]

    def test_given_mutable_subtype_check_lists_when_mutated_after_init_then_wave_runner_keeps_defensive_copies(
        self,
    ) -> None:
        pre_check = _StubPreCheck(set())
        post_check = _StubPostCheck(set())
        caller_pre_checks: list[_StubPreCheck] = [pre_check]
        caller_post_checks: list[_StubPostCheck] = [post_check]

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            inventory_client=MagicMock(),
            pre_checks=caller_pre_checks,
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=caller_post_checks,
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        caller_pre_checks.clear()
        caller_post_checks.clear()

        assert runner.pre_checks == [pre_check]
        assert runner.post_checks == [post_check]

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 1
        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        assert [c.check_name for c in report.records[0].pre_checks] == ["stub_pre"]
        assert [c.check_name for c in report.records[0].post_checks] == ["stub_post"]

    def test_given_exception_raising_migrator_when_running_wave_then_isolates_as_migration_failed(
        self,
    ) -> None:
        class _ExplodingMigrator(Migrator):
            def migrate(
                self, unit: MigrationUnit, context: WaveContext
            ) -> MigrationStageResult:
                raise RuntimeError("boom migrate")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_ExplodingMigrator(),
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 1
        assert report.status_counts[UnitStatus.MIGRATION_FAILED] == 1
        assert report.records[0].status == UnitStatus.MIGRATION_FAILED
        assert report.records[0].migration_result is not None
        assert report.records[0].migration_result.passed is False
        assert "boom migrate" in report.records[0].error_summary

    def test_given_exception_raising_github_setup_unit_when_running_wave_then_isolates_as_github_setup_failed(
        self,
    ) -> None:
        class _ExplodingSetup(GitHubSetup):
            def setup_unit(
                self, unit: MigrationUnit, context: WaveContext
            ) -> SetupResult:
                raise RuntimeError("boom setup")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_ExplodingSetup(),
            migrator=_StubMigrator(set()),
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.total_units == 1
        assert report.status_counts[UnitStatus.GITHUB_SETUP_FAILED] == 1
        assert report.records[0].status == UnitStatus.GITHUB_SETUP_FAILED
        assert report.records[0].setup_result is not None
        assert report.records[0].setup_result.passed is False
        assert "boom setup" in report.records[0].error_summary

    def test_given_subsequent_pipeline_migrator_failure_when_running_wave_then_rolls_back_earlier_migrators_in_reverse_order_with_cached_state(
        self,
    ) -> None:
        rollback_order: list[tuple[str, str, Any]] = []

        class _ReversibleMigrator(PipelineMigrator):
            def __init__(self, migrator_name: str, snapshot: str) -> None:
                self._name = migrator_name
                self._snapshot = snapshot

            @property
            def name(self) -> str:
                return self._name

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(
                    migrator_name=self.name,
                    passed=True,
                    message="mutated",
                    rollback_data=f"{self._snapshot}:{unit.name}",
                )

            def rollback(
                self, unit: MigrationUnit, context: WaveContext
            ) -> PipelineMigrationResult:
                saved = context.get_pipeline_state(unit.name, self.name)
                rollback_order.append((self.name, unit.name, saved))
                return PipelineMigrationResult(
                    migrator_name=self.name,
                    passed=True,
                    message=f"restored {saved}",
                )

        class _FailingMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m3_fail"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(
                    migrator_name=self.name,
                    passed=False,
                    message="m3 failed",
                )

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            pipeline_migrators=[
                _ReversibleMigrator("m1", "snap1"),
                _ReversibleMigrator("m2", "snap2"),
                _FailingMigrator(),
            ],
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        rec = report.records[0]
        assert rec.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert rollback_order == [
            ("m2", "repo-a", "snap2:repo-a"),
            ("m1", "repo-a", "snap1:repo-a"),
        ]
        assert [r.migrator_name for r in rec.pipeline_rollbacks] == ["m2", "m1"]
        assert all(r.passed for r in rec.pipeline_rollbacks)
        assert all(m.rollback_data is None for m in rec.pipeline_migrations)

    def test_given_already_in_target_state_pipeline_migrator_when_subsequent_migrator_fails_then_skips_rollback_for_noop(
        self,
    ) -> None:
        rolled_back: list[str] = []

        class _NoOpStateMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m1_noop"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(
                    migrator_name=self.name,
                    passed=True,
                    already_in_target_state=True,
                    message="already migrated",
                )

            def rollback(
                self, unit: MigrationUnit, context: WaveContext
            ) -> PipelineMigrationResult:
                rolled_back.append(self.name)
                return PipelineMigrationResult(self.name, True, message="reverted")

        class _FailingMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m2_fail"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, False, message="boom")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            pipeline_migrators=[_NoOpStateMigrator(), _FailingMigrator()],
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        assert report.records[0].status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert rolled_back == []
        assert report.records[0].pipeline_rollbacks == []

    def test_given_default_pipeline_migrator_when_rollback_triggered_then_executes_safe_noop(
        self,
    ) -> None:
        class _DefaultRollbackMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m1_default"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, True, message="ok")

        class _FailingMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m2_fail"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, False, message="failed")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            pipeline_migrators=[_DefaultRollbackMigrator(), _FailingMigrator()],
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        rec = report.records[0]
        assert rec.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert len(rec.pipeline_rollbacks) == 1
        assert rec.pipeline_rollbacks[0].migrator_name == "m1_default"
        assert rec.pipeline_rollbacks[0].passed is True
        assert rec.pipeline_rollbacks[0].already_in_target_state is True

    def test_given_failing_and_exploding_rollbacks_when_pipeline_fails_then_records_all_rollbacks_and_appends_error_summary(
        self,
    ) -> None:
        class _FirstMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m1"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, True, message="ok")

            def rollback(
                self, unit: MigrationUnit, context: WaveContext
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(
                    self.name, False, message="m1 rollback denied"
                )

        class _SecondMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m2"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, True, message="ok")

            def rollback(
                self, unit: MigrationUnit, context: WaveContext
            ) -> PipelineMigrationResult:
                raise RuntimeError("m2 rollback crashed")

        class _ThirdFailingMigrator(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m3"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, False, message="m3 failed")

        runner = WaveRunner(
            settings=MigrationSettings(MAX_WORKERS=1),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            pipeline_migrators=[
                _FirstMigrator(),
                _SecondMigrator(),
                _ThirdFailingMigrator(),
            ],
            post_checks=[],
            inventory_client=MagicMock(),
            wave_loader=_StubWaveLoader([_unit("repo-a")]),
        )

        report = runner.run(_WAVE_PATH)

        rec = report.records[0]
        assert rec.status == UnitStatus.PIPELINE_MIGRATION_FAILED
        assert [r.migrator_name for r in rec.pipeline_rollbacks] == ["m2", "m1"]
        assert all(not r.passed for r in rec.pipeline_rollbacks)
        assert "Pipeline rollback failed (m2): m2 rollback crashed" in rec.error_summary
        assert "Pipeline rollback failed (m1): m1 rollback denied" in rec.error_summary

    def test_given_default_wave_loader_when_initializing_wave_runner_then_uses_file_wave_loader(
        self,
    ) -> None:
        runner = WaveRunner(
            settings=MigrationSettings(),
            inventory_client=MagicMock(),
        )

        assert isinstance(runner.wave_loader, FileWaveLoader)

    def test_given_custom_wave_loader_when_running_wave_then_delegates_loading_to_injected_loader(
        self,
    ) -> None:
        units = [_unit("repo-a")]
        loader = _StubWaveLoader(units)
        wave_path = Path("custom-wave.yaml")
        inv_client = MagicMock()
        runner = WaveRunner(
            settings=MigrationSettings(),
            pre_checks=[],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[],
            inventory_client=inv_client,
            wave_loader=loader,
        )

        report = runner.run(wave_path)

        assert loader.received_paths == [wave_path]
        assert report.total_units == 1
        assert report.status_counts[UnitStatus.SUCCEEDED] == 1
        inv_client.update_progress.assert_called_once()

    def test_given_failing_wave_loader_when_running_wave_then_propagates_error(
        self,
    ) -> None:
        loader = MagicMock(spec=WaveLoader)
        loader.load.side_effect = FileNotFoundError("Wave manifest file not found")
        runner = WaveRunner(
            settings=MigrationSettings(),
            inventory_client=MagicMock(),
            wave_loader=loader,
        )

        with pytest.raises(FileNotFoundError, match="Wave manifest file not found"):
            runner.run(Path("missing.yaml"))

    def test_given_non_path_source_when_running_wave_then_raises_type_error(
        self,
    ) -> None:
        loader = MagicMock(spec=WaveLoader)
        runner = WaveRunner(
            settings=MigrationSettings(),
            inventory_client=MagicMock(),
            wave_loader=loader,
        )

        with pytest.raises(TypeError, match="pathlib.Path"):
            runner.run("wave.yaml")  # type: ignore[arg-type]
        loader.load.assert_not_called()


class TestWaveContextState:
    def test_given_state_reader_when_getting_pipeline_state_then_returns_value_or_default(
        self,
    ) -> None:
        store = {("repo-a", "jenkins"): "<xml/>"}
        ctx = WaveContext(
            settings=MigrationSettings(),
            state_reader=lambda u, m: store.get((u, m)),
        )

        assert ctx.get_pipeline_state("repo-a", "jenkins") == "<xml/>"
        assert ctx.get_pipeline_state("repo-a", "missing", default="fallback") == (
            "fallback"
        )

    def test_given_no_state_reader_when_getting_pipeline_state_then_returns_default(
        self,
    ) -> None:
        ctx = WaveContext(settings=MigrationSettings())

        assert ctx.get_pipeline_state("repo-a", "jenkins") is None
        assert ctx.get_pipeline_state("repo-a", "jenkins", default="none") == "none"

    def test_given_empty_unit_or_migrator_name_when_getting_pipeline_state_then_raises_value_error(
        self,
    ) -> None:
        ctx = WaveContext(settings=MigrationSettings())

        with pytest.raises(ValueError, match="non-empty"):
            ctx.get_pipeline_state("", "jenkins")
        with pytest.raises(ValueError, match="non-empty"):
            ctx.get_pipeline_state("repo-a", "")


class TestRunPipelineRollbackOperation:
    def test_given_multiple_migrators_when_running_pipeline_rollback_operation_then_runs_in_reverse_and_isolates_exceptions(
        self,
    ) -> None:
        order: list[str] = []

        class _OkRollback(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m1"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, True)

            def rollback(
                self, unit: MigrationUnit, context: WaveContext
            ) -> PipelineMigrationResult:
                order.append(f"{self.name}:{unit.name}")
                return PipelineMigrationResult(self.name, True, message="ok")

        class _BoomRollback(PipelineMigrator):
            @property
            def name(self) -> str:
                return "m2"

            def execute(
                self,
                unit: MigrationUnit,
                migration_result: MigrationStageResult,
                context: WaveContext,
            ) -> PipelineMigrationResult:
                return PipelineMigrationResult(self.name, True)

            def rollback(
                self, unit: MigrationUnit, context: WaveContext
            ) -> PipelineMigrationResult:
                order.append(f"{self.name}:{unit.name}")
                raise RuntimeError("rollback boom")

        ctx = WaveContext(settings=MigrationSettings())
        results = run_pipeline_rollback_operation(
            [_OkRollback(), _BoomRollback()],
            [_unit("repo-a")],
            ctx,
            max_workers=1,
        )

        assert order == ["m2:repo-a", "m1:repo-a"]
        assert [r.migrator_name for r in results["repo-a"]] == ["m2", "m1"]
        assert results["repo-a"][0].passed is False
        assert "rollback boom" in results["repo-a"][0].message
        assert results["repo-a"][1].passed is True

    def test_given_empty_units_or_migrators_when_running_pipeline_rollback_operation_then_returns_empty_dict(
        self,
    ) -> None:
        ctx = WaveContext(settings=MigrationSettings())
        assert (
            run_pipeline_rollback_operation([], [_unit("repo-a")], ctx, max_workers=1)
            == {}
        )
