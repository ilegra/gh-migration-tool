"""Unit tests for Step 7 Migration Report stage."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from gh_migration_tool.contracts import (
    InventoryUpdateResult,
    MigrationStageResult,
    MigrationUnit,
    OriginSnapshot,
    PipelineMigrationResult,
    SetupResult,
    UnitExecutionRecord,
    UnitStatus,
)
from gh_migration_tool.engine.report import ReportFormatter, build_wave_report

STARTED = datetime(2026, 11, 15, 10, 0, 0, tzinfo=timezone.utc)
FINISHED = datetime(2026, 11, 15, 10, 5, 0, tzinfo=timezone.utc)


def _unit(name: str) -> MigrationUnit:
    return MigrationUnit(name=name, origin_url=f"https://dev.azure.com/org/p/_git/{name}", destination_url=f"https://github.com/org/{name}.git")


class TestBuildWaveReport:
    def test_given_execution_records_when_building_wave_report_then_aggregates_status_counts(self) -> None:
        records = [
            UnitExecutionRecord(unit=_unit("service-a"), status=UnitStatus.SUCCEEDED),
            UnitExecutionRecord(unit=_unit("service-b"), status=UnitStatus.MIGRATION_FAILED, error_summary="sync error"),
        ]

        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        assert report.started_at == STARTED
        assert report.finished_at == FINISHED
        assert report.total_units == 2
        assert report.records == records
        assert report.status_counts == {
            UnitStatus.SUCCEEDED: 1,
            UnitStatus.SKIPPED: 0,
            UnitStatus.PRE_CHECK_FAILED: 0,
            UnitStatus.BLOCKED_BY_GROUP: 0,
            UnitStatus.GITHUB_SETUP_FAILED: 0,
            UnitStatus.MIGRATION_FAILED: 1,
            UnitStatus.PIPELINE_MIGRATION_FAILED: 0,
            UnitStatus.POST_CHECK_FAILED: 0,
            UnitStatus.ORIGIN_LOCK_FAILED: 0,
            UnitStatus.INVENTORY_CHECK_FAILED: 0,
            UnitStatus.INVENTORY_UPDATE_FAILED: 0,
        }

    def test_given_empty_records_when_building_wave_report_then_returns_zero_counts(self) -> None:
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=[])

        assert report.started_at == STARTED
        assert report.finished_at == FINISHED
        assert report.total_units == 0
        assert report.records == []
        assert all(count == 0 for count in report.status_counts.values())


class TestReportFormatter:
    def test_given_wave_report_with_special_chars_when_formatting_markdown_then_escapes_pipes_and_newlines(self) -> None:
        records = [
            UnitExecutionRecord(unit=_unit("service-a"), status=UnitStatus.SUCCEEDED),
            UnitExecutionRecord(unit=_unit("service-b"), status=UnitStatus.MIGRATION_FAILED, error_summary="line 1\nerr | detail"),
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        md = ReportFormatter.to_markdown(report)

        assert "# Migration Wave Report" in md
        assert "`SUCCEEDED`: 1" in md
        assert "`MIGRATION_FAILED`: 1" in md
        assert "| Unit | Status | Missing Teams | Error Summary |" in md
        assert "| :--- | :--- | :--- | :--- |" in md
        assert "| service-a | `SUCCEEDED` | — | — |" in md
        assert "| service-b | `MIGRATION_FAILED` | — | line 1 err \\| detail |" in md

    def test_given_wave_report_with_origin_snapshot_when_formatting_json_then_serializes_datetimes_and_enums(self) -> None:
        captured = datetime(2026, 11, 15, 10, 1, 0, tzinfo=timezone.utc)
        records = [
            UnitExecutionRecord(
                unit=_unit("service-a"),
                status=UnitStatus.SUCCEEDED,
                migration_result=MigrationStageResult(
                    unit_name="service-a", passed=True, origin_snapshot=OriginSnapshot(captured_at=captured, branch_heads={"main": "abc123"})
                ),
            )
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        payload = json.loads(ReportFormatter.to_json(report))

        assert payload["started_at"] == STARTED.isoformat()
        assert payload["finished_at"] == FINISHED.isoformat()
        assert payload["total_units"] == 1
        assert payload["status_counts"]["SUCCEEDED"] == 1
        assert payload["records"][0]["status"] == "SUCCEEDED"
        assert payload["records"][0]["migration_result"]["origin_snapshot"]["captured_at"] == captured.isoformat()

    def test_given_wave_report_when_formatting_console_then_renders_non_zero_statuses_and_unit_lines(self) -> None:
        records = [
            UnitExecutionRecord(unit=_unit("service-a"), status=UnitStatus.SUCCEEDED),
            UnitExecutionRecord(unit=_unit("service-b"), status=UnitStatus.MIGRATION_FAILED, error_summary="sync error"),
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        console = ReportFormatter.to_console(report)

        assert "Migration Wave Complete (2 units)" in console
        assert "  SUCCEEDED: 1" in console
        assert "  MIGRATION_FAILED: 1" in console
        assert "POST_CHECK_FAILED" not in console
        assert "  [SUCCEEDED] service-a" in console
        assert "  [MIGRATION_FAILED] service-b - sync error" in console

    def test_given_pipeline_rollbacks_and_rollback_data_when_formatting_json_then_serializes_rollbacks_and_omits_rollback_data(self) -> None:
        records = [
            UnitExecutionRecord(
                unit=_unit("service-a"),
                status=UnitStatus.PIPELINE_MIGRATION_FAILED,
                pipeline_migrations=[
                    PipelineMigrationResult(
                        migrator_name="jenkins_scm", passed=True, already_in_target_state=False, message="updated", rollback_data=object()
                    )
                ],
                pipeline_rollbacks=[
                    PipelineMigrationResult(
                        migrator_name="jenkins_scm", passed=True, already_in_target_state=False, message="restored", rollback_data=object()
                    )
                ],
            )
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        payload = json.loads(ReportFormatter.to_json(report))
        rec = payload["records"][0]

        assert len(rec["pipeline_migrations"]) == 1
        assert "rollback_data" not in rec["pipeline_migrations"][0]
        assert rec["pipeline_migrations"][0]["already_in_target_state"] is False
        assert len(rec["pipeline_rollbacks"]) == 1
        assert "rollback_data" not in rec["pipeline_rollbacks"][0]
        assert rec["pipeline_rollbacks"][0]["migrator_name"] == "jenkins_scm"
        assert rec["pipeline_rollbacks"][0]["passed"] is True

    def test_given_missing_teams_when_formatting_markdown_then_lists_missing_teams_in_table_column(self) -> None:
        records = [
            UnitExecutionRecord(
                unit=_unit("service-a"),
                status=UnitStatus.SUCCEEDED,
                setup_result=SetupResult(unit_name="service-a", passed=True, missing_teams=["legacy-team", "old-qa"]),
            ),
            UnitExecutionRecord(
                unit=_unit("service-b"), status=UnitStatus.SUCCEEDED, setup_result=SetupResult(unit_name="service-b", passed=True, missing_teams=[])
            ),
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        md = ReportFormatter.to_markdown(report)

        assert "## Missing Teams" not in md
        assert "| service-a | `SUCCEEDED` | `legacy-team`, `old-qa` | — |" in md
        assert "| service-b | `SUCCEEDED` | — | — |" in md

    def test_given_no_missing_teams_when_formatting_markdown_then_renders_dash_and_omits_section(self) -> None:
        records = [UnitExecutionRecord(unit=_unit("service-a"), status=UnitStatus.SUCCEEDED)]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        md = ReportFormatter.to_markdown(report)

        assert "## Missing Teams" not in md
        assert "| service-a | `SUCCEEDED` | — | — |" in md

    def test_given_missing_teams_when_formatting_json_then_serializes_missing_teams_array(self) -> None:
        records = [
            UnitExecutionRecord(
                unit=_unit("service-a"),
                status=UnitStatus.SUCCEEDED,
                setup_result=SetupResult(unit_name="service-a", passed=True, missing_teams=["legacy-team", "old-qa"]),
            )
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        payload = json.loads(ReportFormatter.to_json(report))

        assert payload["records"][0]["setup_result"]["missing_teams"] == ["legacy-team", "old-qa"]

    def test_given_missing_teams_when_formatting_console_then_includes_missing_teams_on_unit_line(self) -> None:
        records = [
            UnitExecutionRecord(
                unit=_unit("service-a"),
                status=UnitStatus.SUCCEEDED,
                setup_result=SetupResult(unit_name="service-a", passed=True, missing_teams=["legacy-team", "old-qa"]),
            ),
            UnitExecutionRecord(
                unit=_unit("service-b"),
                status=UnitStatus.GITHUB_SETUP_FAILED,
                setup_result=SetupResult(unit_name="service-b", passed=False, missing_teams=["missing-one"]),
                error_summary="HTTP 403",
            ),
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        console = ReportFormatter.to_console(report)

        assert "  [SUCCEEDED] service-a - missing teams: legacy-team, old-qa" in console
        assert "  [GITHUB_SETUP_FAILED] service-b - missing teams: missing-one; HTTP 403" in console

    def test_given_skipped_unit_when_formatting_report_then_includes_skip_reason_in_all_formats(self) -> None:
        skip_msg = "Skipped: already at inventory status 'migrated'."
        records = [
            UnitExecutionRecord(
                unit=_unit("service-a"),
                status=UnitStatus.SKIPPED,
                inventory_result=InventoryUpdateResult(unit_name="service-a", passed=True, target_status="migrated", message=skip_msg),
            )
        ]
        report = build_wave_report(started_at=STARTED, finished_at=FINISHED, records=records)

        md = ReportFormatter.to_markdown(report)
        console = ReportFormatter.to_console(report)
        payload = json.loads(ReportFormatter.to_json(report))

        assert "`SKIPPED`: 1" in md
        assert f"| service-a | `SKIPPED` | — | {skip_msg} |" in md
        assert "  SKIPPED: 1" in console
        assert f"  [SKIPPED] service-a - {skip_msg}" in console
        assert payload["status_counts"]["SKIPPED"] == 1
        assert payload["records"][0]["status"] == "SKIPPED"
        assert payload["records"][0]["error_summary"] == ""
        assert payload["records"][0]["inventory_result"]["message"] == skip_msg
