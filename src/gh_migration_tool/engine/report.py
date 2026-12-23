"""Step 7: Core Migration Report builder and formatters."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime

from gh_migration_tool.contracts import UnitExecutionRecord, UnitStatus, WaveReport


def build_wave_report(started_at: datetime, finished_at: datetime, records: list[UnitExecutionRecord]) -> WaveReport:
    """Aggregate execution records into a WaveReport."""
    counts: dict[UnitStatus, int] = {status: 0 for status in UnitStatus}
    for record in records:
        counts[record.status] = counts.get(record.status, 0) + 1

    return WaveReport(started_at=started_at, finished_at=finished_at, total_units=len(records), status_counts=counts, records=records)


def _record_summary(rec: UnitExecutionRecord) -> str:
    if rec.error_summary:
        return rec.error_summary
    if rec.status == UnitStatus.SKIPPED and rec.inventory_result is not None:
        return rec.inventory_result.message
    return ""


class ReportFormatter:
    """Formats a WaveReport into Markdown, JSON, or Console text."""

    @staticmethod
    def to_markdown(report: WaveReport) -> str:
        """Render WaveReport as a Markdown summary."""
        lines = [
            "# Migration Wave Report",
            "",
            f"- **Started**: {report.started_at.isoformat()}",
            f"- **Finished**: {report.finished_at.isoformat()}",
            f"- **Total Units**: {report.total_units}",
            "",
            "## Status Summary",
            "",
        ]
        for status in UnitStatus.__members__.values():
            lines.append(f"- `{status.value}`: {report.status_counts.get(status, 0)}")

        lines.extend(["", "## Unit Details", "", "| Unit | Status | Missing Teams | Error Summary |", "| :--- | :--- | :--- | :--- |"])
        for rec in report.records:
            err = _record_summary(rec).replace("\n", " ").replace("|", "\\|")
            missing_teams = (
                ", ".join(f"`{team}`" for team in rec.setup_result.missing_teams) if rec.setup_result and rec.setup_result.missing_teams else "—"
            )
            lines.append(f"| {rec.unit.name} | `{rec.status.value}` | {missing_teams} | {err or '—'} |")
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def to_json(report: WaveReport) -> str:
        """Render WaveReport as a JSON string."""
        payload = asdict(report)
        payload["started_at"] = report.started_at.isoformat()
        payload["finished_at"] = report.finished_at.isoformat()
        payload["status_counts"] = {k.value: v for k, v in report.status_counts.items()}
        for rec in payload["records"]:
            rec["status"] = rec["status"].value
            mig = rec.get("migration_result")
            if mig and mig.get("origin_snapshot"):
                mig["origin_snapshot"]["captured_at"] = mig["origin_snapshot"]["captured_at"].isoformat()
            for item in rec.get("pipeline_migrations", []):
                item.pop("rollback_data", None)
            for item in rec.get("pipeline_rollbacks", []):
                item.pop("rollback_data", None)
        return json.dumps(payload, indent=2)

    @staticmethod
    def to_console(report: WaveReport) -> str:
        """Render WaveReport as a concise console summary."""
        lines = [f"Migration Wave Complete ({report.total_units} units)", "-" * 50]
        for status in UnitStatus.__members__.values():
            count = report.status_counts.get(status, 0)
            if count > 0:
                lines.append(f"  {status.value}: {count}")
        lines.append("-" * 50)
        for rec in report.records:
            parts: list[str] = []
            if rec.setup_result and rec.setup_result.missing_teams:
                parts.append(f"missing teams: {', '.join(rec.setup_result.missing_teams)}")
            summary = _record_summary(rec)
            if summary:
                parts.append(summary)
            suffix = f" - {'; '.join(parts)}" if parts else ""
            lines.append(f"  [{rec.status.value}] {rec.unit.name}{suffix}")
        return "\n".join(lines)
