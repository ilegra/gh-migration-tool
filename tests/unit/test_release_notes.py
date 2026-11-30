"""Unit tests for release_notes generator."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from gh_migration_tool.release_notes import generate_notes, get_commit_log, main


def test_given_conventional_commits_when_generating_notes_then_categorizes_sections() -> (
    None
):
    notes = generate_notes(
        [
            "feat: add WaveRunner",
            "fix: handle empty manifest",
            "ci: add workflow",
        ]
    )

    assert "### 🚀 Features" in notes
    assert "- feat: add WaveRunner" in notes
    assert "### 🐛 Bug Fixes" in notes
    assert "- fix: handle empty manifest" in notes
    assert "### 🧰 Maintenance & CI" in notes
    assert "- ci: add workflow" in notes


def test_given_non_conventional_commits_when_generating_notes_then_places_under_other_changes() -> (
    None
):
    notes = generate_notes(["Merge pull request #12 from feature/x"])

    assert "### 📦 Other Changes" in notes
    assert "- Merge pull request #12 from feature/x" in notes


def test_given_empty_commits_when_generating_notes_then_returns_fallback_message() -> (
    None
):
    notes = generate_notes([])

    assert notes.startswith("# Release Notes")
    assert "Maintenance and library updates." in notes


def test_given_existing_git_tag_when_getting_commit_log_then_queries_since_latest_tag() -> (
    None
):
    with patch(
        "gh_migration_tool.release_notes.subprocess.check_output",
        side_effect=[b"v0.1.0\n", b"feat: one\nfix: two\n"],
    ) as mock_check:
        commits = get_commit_log()

    assert commits == ["feat: one", "fix: two"]
    assert mock_check.call_count == 2
    assert mock_check.call_args_list[1].args[0][1:3] == ["log", "v0.1.0..HEAD"]


def test_given_no_git_tags_when_getting_commit_log_then_falls_back_to_head() -> None:
    with patch(
        "gh_migration_tool.release_notes.subprocess.check_output",
        side_effect=[
            subprocess.CalledProcessError(128, "git describe"),
            b"feat: initial\n",
        ],
    ) as mock_check:
        commits = get_commit_log()

    assert commits == ["feat: initial"]
    assert mock_check.call_args_list[1].args[0][1:3] == ["log", "HEAD"]


def test_given_empty_or_failing_git_log_when_getting_commit_log_then_returns_empty_list() -> (
    None
):
    with patch(
        "gh_migration_tool.release_notes.subprocess.check_output",
        side_effect=[b"v0.1.0\n", b""],
    ):
        assert get_commit_log() == []

    with patch(
        "gh_migration_tool.release_notes.subprocess.check_output",
        side_effect=[
            b"v0.1.0\n",
            subprocess.CalledProcessError(128, "git log"),
        ],
    ):
        assert get_commit_log() == []


def test_given_output_path_when_running_release_notes_main_then_writes_markdown_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_file = tmp_path / "NOTES.md"
    monkeypatch.setattr("sys.argv", ["release_notes", "--output", str(out_file)])

    with patch(
        "gh_migration_tool.release_notes.get_commit_log",
        return_value=["feat: add cli"],
    ):
        main()

    content = out_file.read_text(encoding="utf-8")
    assert "# Release Notes" in content
    assert "- feat: add cli" in content
