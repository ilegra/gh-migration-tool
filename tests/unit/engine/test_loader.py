"""Unit tests for FileWaveLoader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gh_migration_tool.engine.loader import FileWaveLoader


class TestFileWaveLoader:
    def test_given_valid_yaml_manifest_when_loading_then_returns_migration_units(self, tmp_path: Path) -> None:
        manifest = tmp_path / "wave.yaml"
        manifest.write_text(
            """
units:
  - name: service-a
    origin_url: https://dev.azure.com/org/proj/_git/service-a
    destination_url: https://github.com/org/service-a.git
    project: proj
    atomic_group: core-app
    origin_provider: ado
    branch_mapping:
      master: main
    default_branch: main
    origin_exclusive_paths:
      - azure-pipelines.yml
    destination_exclusive_paths:
      - .github
    visibility: internal
    repository_settings:
      allow_auto_merge: true
      delete_branch_on_merge: true
    teams:
      platform: push
    rulesets:
      - name: protect-main
        enforcement: active
    jenkins_job: folder/service-a-build
    github_workflow: ci.yml
    metadata:
      owner: team-a
""",
            encoding="utf-8",
        )

        units = FileWaveLoader().load(manifest)

        assert len(units) == 1
        unit = units[0]
        assert unit.name == "service-a"
        assert unit.origin_url == "https://dev.azure.com/org/proj/_git/service-a"
        assert unit.destination_url == "https://github.com/org/service-a.git"
        assert unit.project == "proj"
        assert unit.atomic_group == "core-app"
        assert unit.origin_provider == "ado"
        assert unit.branch_mapping == {"master": "main"}
        assert unit.default_branch == "main"
        assert unit.origin_exclusive_paths == ["azure-pipelines.yml"]
        assert unit.destination_exclusive_paths == [".github"]
        assert unit.visibility == "internal"
        assert unit.repository_settings == {"allow_auto_merge": True, "delete_branch_on_merge": True}
        assert unit.teams == {"platform": "push"}
        assert unit.rulesets == [{"name": "protect-main", "enforcement": "active"}]
        assert unit.jenkins_job == "folder/service-a-build"
        assert unit.github_workflow == "ci.yml"
        assert unit.metadata == {"owner": "team-a"}

    def test_given_valid_json_list_when_loading_then_returns_migration_units(self, tmp_path: Path) -> None:
        manifest = tmp_path / "wave.json"
        manifest.write_text(
            json.dumps(
                [
                    {
                        "name": "service-b",
                        "origin_url": "https://bitbucket.org/ws/service-b.git",
                        "destination_url": "https://github.com/org/service-b.git",
                    }
                ]
            ),
            encoding="utf-8",
        )

        units = FileWaveLoader().load(manifest)

        assert len(units) == 1
        unit = units[0]
        assert unit.name == "service-b"
        assert unit.origin_url == "https://bitbucket.org/ws/service-b.git"
        assert unit.destination_url == "https://github.com/org/service-b.git"
        assert unit.project is None
        assert unit.atomic_group is None
        assert unit.origin_provider is None
        assert unit.branch_mapping == {}
        assert unit.default_branch is None
        assert unit.origin_exclusive_paths == []
        assert unit.destination_exclusive_paths == []
        assert unit.visibility == "private"
        assert unit.repository_settings == {}
        assert unit.teams == {}
        assert unit.rulesets == []
        assert unit.jenkins_job is None
        assert unit.github_workflow is None
        assert unit.metadata == {}

    def test_given_missing_manifest_file_when_loading_then_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            FileWaveLoader().load(tmp_path / "missing.yaml")

    def test_given_non_path_input_when_loading_then_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="pathlib.Path"):
            FileWaveLoader().load("wave.yaml")  # type: ignore[arg-type]

    def test_given_unsupported_extension_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "wave.txt"
        bad_file.write_text("name: a", encoding="utf-8")

        with pytest.raises(ValueError, match="Unsupported wave manifest format"):
            FileWaveLoader().load(bad_file)

    def test_given_manifest_object_without_units_key_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "no_units.yaml"
        manifest.write_text("metadata:\n  wave: 1\n", encoding="utf-8")

        with pytest.raises(ValueError, match="must contain a 'units' list"):
            FileWaveLoader().load(manifest)

    def test_given_scalar_manifest_root_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "scalar.yaml"
        manifest.write_text("just-a-string\n", encoding="utf-8")

        with pytest.raises(ValueError, match="must be a YAML/JSON list or an object"):
            FileWaveLoader().load(manifest)

    def test_given_non_list_units_field_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "bad_units.yaml"
        manifest.write_text("units: not-a-list\n", encoding="utf-8")

        with pytest.raises(ValueError, match="'units' in wave manifest must be a list"):
            FileWaveLoader().load(manifest)

    def test_given_non_mapping_unit_entry_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "bad_entry.yaml"
        manifest.write_text("units:\n  - not-a-mapping\n", encoding="utf-8")

        with pytest.raises(ValueError, match="must be a mapping/object"):
            FileWaveLoader().load(manifest)

    def test_given_missing_unit_name_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "missing_name.yaml"
        manifest.write_text("units:\n  - origin_url: https://a\n    destination_url: https://b\n", encoding="utf-8")

        with pytest.raises(ValueError, match="missing required field 'name'"):
            FileWaveLoader().load(manifest)

    def test_given_missing_required_field_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "invalid.yaml"
        manifest.write_text("units:\n  - name: only-name\n", encoding="utf-8")

        with pytest.raises(ValueError, match="origin_url"):
            FileWaveLoader().load(manifest)

    def test_given_missing_destination_url_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "missing_dest.yaml"
        manifest.write_text("units:\n  - name: svc\n    origin_url: https://a\n", encoding="utf-8")

        with pytest.raises(ValueError, match="destination_url"):
            FileWaveLoader().load(manifest)

    def test_given_invalid_visibility_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "bad_vis.yaml"
        manifest.write_text(
            """
units:
  - name: service-c
    origin_url: https://dev.azure.com/org/proj/_git/service-c
    destination_url: https://github.com/org/service-c.git
    visibility: secret
""",
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="invalid visibility"):
            FileWaveLoader().load(manifest)

    def test_given_lock_origin_in_manifest_when_loading_then_parses_boolean_and_defaults_false(self, tmp_path: Path) -> None:
        manifest = tmp_path / "lock.yaml"
        manifest.write_text(
            """
units:
  - name: repo-default
    origin_url: https://bitbucket.org/ws/repo-default
    destination_url: https://github.com/org/repo-default.git
  - name: repo-opt-in
    origin_url: https://bitbucket.org/ws/repo-opt-in
    destination_url: https://github.com/org/repo-opt-in.git
    lock_origin: true
""",
            encoding="utf-8",
        )

        units = FileWaveLoader().load(manifest)
        assert units[0].lock_origin is False
        assert units[1].lock_origin is True

    def test_given_null_lock_origin_when_loading_then_defaults_to_false(self, tmp_path: Path) -> None:
        manifest = tmp_path / "null_lock.yaml"
        manifest.write_text(
            """
units:
  - name: repo-null-lock
    origin_url: https://bitbucket.org/ws/repo-null-lock
    destination_url: https://github.com/org/repo-null-lock.git
    lock_origin: null
""",
            encoding="utf-8",
        )

        units = FileWaveLoader().load(manifest)

        assert len(units) == 1
        assert units[0].lock_origin is False

    def test_given_non_boolean_lock_origin_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "bad_lock.yaml"
        manifest.write_text(
            """
units:
  - name: repo-bad
    origin_url: https://bitbucket.org/ws/repo-bad
    destination_url: https://github.com/org/repo-bad.git
    lock_origin: "false"
""",
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="invalid lock_origin"):
            FileWaveLoader().load(manifest)

    def test_given_non_mapping_repository_settings_when_loading_then_raises_value_error(self, tmp_path: Path) -> None:
        manifest = tmp_path / "bad_repo_settings.yaml"
        manifest.write_text(
            """
units:
  - name: repo-bad-settings
    origin_url: https://bitbucket.org/ws/repo-bad-settings
    destination_url: https://github.com/org/repo-bad-settings.git
    repository_settings:
      - allow_auto_merge
""",
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="invalid repository_settings"):
            FileWaveLoader().load(manifest)

    def test_given_null_default_branch_when_loading_then_defaults_to_none(self, tmp_path: Path) -> None:
        manifest = tmp_path / "null_default_branch.yaml"
        manifest.write_text(
            """
units:
  - name: repo-null-branch
    origin_url: https://bitbucket.org/ws/repo-null-branch
    destination_url: https://github.com/org/repo-null-branch.git
    default_branch: null
""",
            encoding="utf-8",
        )

        units = FileWaveLoader().load(manifest)

        assert len(units) == 1
        assert units[0].default_branch is None

    def test_given_default_branch_with_whitespace_when_loading_then_strips_value(self, tmp_path: Path) -> None:
        manifest = tmp_path / "padded_default_branch.json"
        manifest.write_text(
            json.dumps(
                [
                    {
                        "name": "repo-padded",
                        "origin_url": "https://bitbucket.org/ws/repo-padded.git",
                        "destination_url": "https://github.com/org/repo-padded.git",
                        "default_branch": "  master  ",
                    }
                ]
            ),
            encoding="utf-8",
        )

        units = FileWaveLoader().load(manifest)

        assert len(units) == 1
        assert units[0].default_branch == "master"

    @pytest.mark.parametrize("bad_value", [123, "", "   ", ["master"]])
    def test_given_invalid_default_branch_when_loading_then_raises_value_error(self, tmp_path: Path, bad_value: object) -> None:
        manifest = tmp_path / "bad_default_branch.json"
        manifest.write_text(
            json.dumps(
                [
                    {
                        "name": "repo-bad-branch",
                        "origin_url": "https://bitbucket.org/ws/repo-bad-branch.git",
                        "destination_url": "https://github.com/org/repo-bad-branch.git",
                        "default_branch": bad_value,
                    }
                ]
            ),
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="invalid default_branch"):
            FileWaveLoader().load(manifest)
