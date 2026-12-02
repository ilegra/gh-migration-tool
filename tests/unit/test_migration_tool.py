"""Unit tests for MigrationTool wave orchestration and standalone helpers."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from gh_migration_tool.contracts import (
    CheckResult,
    GitHubSetup,
    MigrationStageResult,
    MigrationUnit,
    Migrator,
    OriginLock,
    OriginSnapshot,
    PipelineMigrationResult,
    PipelineMigrator,
    PostCheck,
    PreCheck,
    SetupResult,
    TokenProvider,
    UnitStatus,
    WaveContext,
    WaveLoader,
)
from gh_migration_tool.engine.loader import FileWaveLoader
from gh_migration_tool.runner import MigrationTool, run_origin_lock_operation, run_pipeline_rollback_operation
from gh_migration_tool.settings import MigrationSettings

_WAVE_PATH = Path("wave.yaml")


def _unit(name: str) -> MigrationUnit:
    return MigrationUnit(name=name, origin_url=f"https://dev.azure.com/org/p/_git/{name}", destination_url=f"https://github.com/org/{name}.git")


class _StubWaveLoader(WaveLoader):
    def __init__(self, units: list[MigrationUnit]) -> None:
        self._units = units
        self.received_paths: list[Path] = []

    def load(self, source: Path) -> list[MigrationUnit]:
        self.received_paths.append(source)
        return list(self._units)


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

    def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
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

    def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> CheckResult:
        ok = unit.name not in self._failing
        return CheckResult(self.name, ok, "" if ok else "drift detected")


class TestRunOriginLockOperation:
    def test_given_empty_units_when_running_origin_lock_operation_then_returns_empty_dict(self) -> None:
        origin_lock = MagicMock(spec=OriginLock)
        context = WaveContext(settings=MigrationSettings())

        results = run_origin_lock_operation(origin_lock, [], context, operation="lock", max_workers=2)

        assert results == {}
        origin_lock.lock.assert_not_called()


class TestRunPipelineRollbackOperation:
    def test_given_multiple_migrators_when_running_pipeline_rollback_operation_then_runs_in_reverse_and_isolates_exceptions(self) -> None:
        events: list[str] = []

        class _Hook(PipelineMigrator):
            def __init__(self, hook_name: str, *, explode: bool = False) -> None:
                self._name = hook_name
                self._explode = explode

            @property
            def name(self) -> str:
                return self._name

            def execute(self, unit: MigrationUnit, migration_result: MigrationStageResult, context: WaveContext) -> PipelineMigrationResult:
                return PipelineMigrationResult(migrator_name=self._name, passed=True)

            def rollback(self, unit: MigrationUnit, context: WaveContext) -> PipelineMigrationResult:
                events.append(self._name)
                if self._explode:
                    raise RuntimeError("boom")
                return PipelineMigrationResult(migrator_name=self._name, passed=True)

        results = run_pipeline_rollback_operation(
            [_Hook("first"), _Hook("second", explode=True)], [_unit("repo-a")], WaveContext(settings=MigrationSettings()), max_workers=1
        )

        assert events == ["second", "first"]
        assert [r.migrator_name for r in results["repo-a"]] == ["second", "first"]
        assert results["repo-a"][0].passed is False
        assert results["repo-a"][1].passed is True

    def test_given_empty_units_or_migrators_when_running_pipeline_rollback_operation_then_returns_empty_dict(self) -> None:
        context = WaveContext(settings=MigrationSettings())

        assert run_pipeline_rollback_operation([], [_unit("repo-a")], context, max_workers=1) == {}
        assert run_pipeline_rollback_operation([MagicMock(spec=PipelineMigrator)], [], context, max_workers=1) == {}


class TestWaveContextState:
    def test_given_state_reader_when_getting_pipeline_state_then_returns_value_or_default(self) -> None:
        ctx = WaveContext(settings=MigrationSettings(), state_reader=lambda u, m: "cached" if (u, m) == ("r1", "pm") else None)

        assert ctx.get_pipeline_state("r1", "pm") == "cached"
        assert ctx.get_pipeline_state("r1", "other", default="fallback") == "fallback"

    def test_given_no_state_reader_when_getting_pipeline_state_then_returns_default(self) -> None:
        ctx = WaveContext(settings=MigrationSettings())

        assert ctx.get_pipeline_state("r1", "pm", default="none") == "none"

    def test_given_empty_unit_or_migrator_name_when_getting_pipeline_state_then_raises_value_error(self) -> None:
        ctx = WaveContext(settings=MigrationSettings())

        with pytest.raises(ValueError):
            ctx.get_pipeline_state("", "pm")
        with pytest.raises(ValueError):
            ctx.get_pipeline_state("r1", "")


class TestMigrationTool:
    def test_given_none_inventory_client_when_initializing_migration_tool_then_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="inventory_client"):
            MigrationTool(settings=MigrationSettings(), inventory_client=cast(Any, None))

    def test_given_empty_units_when_running_migration_tool_then_returns_empty_report(self) -> None:
        tool = MigrationTool(settings=MigrationSettings(), inventory_client=MagicMock(), wave_loader=_StubWaveLoader([]))

        report = tool.run(_WAVE_PATH)

        assert report.total_units == 0
        assert report.records == []
        assert all(count == 0 for count in report.status_counts.values())

    def test_given_non_path_source_when_running_migration_tool_then_raises_type_error(self) -> None:
        tool = MigrationTool(settings=MigrationSettings(), inventory_client=MagicMock(), wave_loader=_StubWaveLoader([]))

        with pytest.raises(TypeError, match="pathlib.Path"):
            tool.run(cast(Any, "wave.yaml"))

    def test_given_default_wave_loader_when_initializing_migration_tool_then_uses_file_wave_loader(self) -> None:
        tool = MigrationTool(settings=MigrationSettings(), inventory_client=MagicMock())

        assert isinstance(tool.wave_loader, FileWaveLoader)

    def test_given_custom_wave_loader_when_running_migration_tool_then_delegates_loading_to_injected_loader(self) -> None:
        loader = _StubWaveLoader([])
        tool = MigrationTool(settings=MigrationSettings(), inventory_client=MagicMock(), wave_loader=loader)

        tool.run(_WAVE_PATH)

        assert loader.received_paths == [_WAVE_PATH]

    def test_given_failing_wave_loader_when_running_migration_tool_then_propagates_error(self) -> None:
        loader = MagicMock(spec=WaveLoader)
        loader.load.side_effect = OSError("missing file")
        tool = MigrationTool(settings=MigrationSettings(), inventory_client=MagicMock(), wave_loader=loader)

        with pytest.raises(OSError, match="missing file"):
            tool.run(_WAVE_PATH)

    def test_given_multiple_units_when_running_migration_tool_then_executes_units_in_parallel_and_preserves_order(self) -> None:
        active = 0
        max_active = 0
        lock = threading.Lock()

        class _SlowMigrator(Migrator):
            def migrate(self, unit: MigrationUnit, context: WaveContext) -> MigrationStageResult:
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.03 if unit.name == "unit-1" else 0.01)
                with lock:
                    active -= 1
                return MigrationStageResult(unit_name=unit.name, passed=True)

        units = [_unit("unit-1"), _unit("unit-2"), _unit("unit-3")]
        tool = MigrationTool(
            settings=MigrationSettings(max_workers=3),
            inventory_client=MagicMock(),
            pre_checks=[_StubPreCheck(set())],
            github_setup=_StubSetup(set()),
            migrator=_SlowMigrator(),
            post_checks=[_StubPostCheck(set())],
            wave_loader=_StubWaveLoader(units),
        )

        report = tool.run(_WAVE_PATH)

        assert max_active >= 2
        assert [r.unit.name for r in report.records] == ["unit-1", "unit-2", "unit-3"]
        assert report.status_counts[UnitStatus.SUCCEEDED] == 3

    def test_given_mixed_unit_outcomes_when_running_migration_tool_then_aggregates_exact_terminal_statuses(self) -> None:
        units = [_unit("ok"), _unit("pre-bad"), _unit("setup-bad"), _unit("mig-bad"), _unit("post-bad")]
        tool = MigrationTool(
            settings=MigrationSettings(max_workers=2),
            inventory_client=MagicMock(),
            pre_checks=[_StubPreCheck({"pre-bad"})],
            github_setup=_StubSetup({"setup-bad"}),
            migrator=_StubMigrator({"mig-bad"}),
            post_checks=[_StubPostCheck({"post-bad"})],
            wave_loader=_StubWaveLoader(units),
        )

        report = tool.run(_WAVE_PATH)

        statuses = {r.unit.name: r.status for r in report.records}
        assert statuses == {
            "ok": UnitStatus.SUCCEEDED,
            "pre-bad": UnitStatus.PRE_CHECK_FAILED,
            "setup-bad": UnitStatus.GITHUB_SETUP_FAILED,
            "mig-bad": UnitStatus.MIGRATION_FAILED,
            "post-bad": UnitStatus.POST_CHECK_FAILED,
        }

    def test_given_no_token_provider_when_running_migration_tool_then_does_not_instantiate_token_provider_internally(self) -> None:
        observed_providers: list[Any] = []

        class _CheckingPre(PreCheck):
            @property
            def name(self) -> str:
                return "checking_pre"

            def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
                observed_providers.append(context.github_token_provider)
                return CheckResult(self.name, True)

        with patch("gh_migration_tool.destinations.github.GitHubAppTokenProvider") as provider_cls:
            tool = MigrationTool(
                settings=MigrationSettings(),
                inventory_client=MagicMock(),
                pre_checks=[_CheckingPre()],
                github_setup=_StubSetup(set()),
                migrator=_StubMigrator(set()),
                post_checks=[_StubPostCheck(set())],
                wave_loader=_StubWaveLoader([_unit("u1")]),
            )
            tool.run(_WAVE_PATH)

        provider_cls.assert_not_called()
        assert observed_providers == [None]

    def test_given_injected_token_provider_when_running_migration_tool_then_passes_it_in_wave_context(self) -> None:
        token_provider = MagicMock(spec=TokenProvider)
        observed_providers: list[Any] = []

        class _CheckingPre(PreCheck):
            @property
            def name(self) -> str:
                return "checking_pre"

            def execute(self, unit: MigrationUnit, context: WaveContext) -> CheckResult:
                observed_providers.append(context.github_token_provider)
                return CheckResult(self.name, True)

        tool = MigrationTool(
            settings=MigrationSettings(),
            inventory_client=MagicMock(),
            pre_checks=[_CheckingPre()],
            github_setup=_StubSetup(set()),
            migrator=_StubMigrator(set()),
            post_checks=[_StubPostCheck(set())],
            token_provider=token_provider,
            wave_loader=_StubWaveLoader([_unit("u1")]),
        )

        tool.run(_WAVE_PATH)

        assert observed_providers == [token_provider]
