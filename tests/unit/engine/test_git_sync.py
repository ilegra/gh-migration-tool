"""Unit tests for Step 4 GitSyncMigrator and origin snapshot helpers."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gh_migration_tool.contracts import (
    MigrationStageResult,
    MigrationUnit,
    OriginSnapshot,
    WaveContext,
)
from gh_migration_tool.engine.git_sync import (
    GitSyncMigrator,
    SourceDriftPostCheck,
    build_authenticated_origin_url,
    capture_origin_branch_heads,
)
from gh_migration_tool.settings import MigrationSettings


def _unit() -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        origin_url="https://dev.azure.com/org/proj/_git/service-a",
        destination_url="https://github.com/org/service-a.git",
        branch_mapping={"master": "main"},
        origin_exclusive_paths=["azure-pipelines.yml"],
        destination_exclusive_paths=[".github"],
    )


def _context(has_token_provider: bool = True) -> WaveContext:
    provider = MagicMock()
    provider.get_token.return_value = "ghs_mock_token"
    return WaveContext(
        settings=MigrationSettings(ORIGIN_TOKEN="ado_tok"),
        github_token_provider=provider if has_token_provider else None,
    )


def _drift_unit() -> MigrationUnit:
    return MigrationUnit(
        name="service-a",
        origin_url="https://dev.azure.com/org/p/_git/service-a",
        destination_url="https://github.com/org/service-a.git",
    )


def _mig_result(
    branch_heads: dict[str, str] | None = None,
    with_snapshot: bool = True,
) -> MigrationStageResult:
    snapshot = (
        OriginSnapshot(
            captured_at=datetime.now(timezone.utc),
            branch_heads=branch_heads or {"main": "sha1"},
        )
        if with_snapshot
        else None
    )
    return MigrationStageResult(
        unit_name="service-a",
        passed=True,
        origin_snapshot=snapshot,
    )


def _drift_context() -> WaveContext:
    return WaveContext(settings=MigrationSettings())


class TestBuildAuthenticatedOriginUrl:
    def test_given_https_origin_url_when_building_authenticated_url_then_embeds_credentials(
        self,
    ) -> None:
        url = build_authenticated_origin_url(
            "https://dev.azure.com/org/proj/_git/repo",
            token="secret",
            username="user",
        )

        assert url == "https://user:secret@dev.azure.com/org/proj/_git/repo"

    @pytest.mark.parametrize(
        "provider",
        ["bitbucket", "bitbucket_cloud", "bitbucket-cloud", " Bitbucket "],
    )
    def test_given_bitbucket_provider_and_no_username_when_building_authenticated_url_then_uses_x_token_auth(
        self,
        provider: str,
    ) -> None:
        url = build_authenticated_origin_url(
            "https://git.internal.example/ws/repo.git",
            token="bb_tok",
            username=None,
            origin_provider=provider,
        )

        assert url == "https://x-token-auth:bb_tok@git.internal.example/ws/repo.git"

    def test_given_bitbucket_url_and_no_provider_or_username_when_building_authenticated_url_then_uses_x_token_auth(
        self,
    ) -> None:
        url = build_authenticated_origin_url(
            "https://bitbucket.org/ws/repo.git",
            token="bb_tok",
        )

        assert url == "https://x-token-auth:bb_tok@bitbucket.org/ws/repo.git"

    def test_given_bitbucket_provider_and_explicit_username_when_building_authenticated_url_then_uses_explicit_username(
        self,
    ) -> None:
        url = build_authenticated_origin_url(
            "https://bitbucket.org/ws/repo.git",
            token="bb_tok",
            username="bb_user",
            origin_provider="bitbucket",
        )

        assert url == "https://bb_user:bb_tok@bitbucket.org/ws/repo.git"

    def test_given_non_bitbucket_provider_and_bitbucket_url_when_building_authenticated_url_then_uses_x_access_token(
        self,
    ) -> None:
        url = build_authenticated_origin_url(
            "https://bitbucket.org/ws/repo.git",
            token="ado_tok",
            username=None,
            origin_provider="ado",
        )

        assert url == "https://x-access-token:ado_tok@bitbucket.org/ws/repo.git"

    def test_given_empty_token_when_building_authenticated_url_then_returns_original_url(
        self,
    ) -> None:
        origin = "https://dev.azure.com/org/proj/_git/repo"

        assert build_authenticated_origin_url(origin, token="") == origin

    def test_given_ssh_origin_url_when_building_authenticated_url_then_returns_original_url(
        self,
    ) -> None:
        origin = "git@bitbucket.org:ws/repo.git"

        assert build_authenticated_origin_url(origin, token="secret") == origin

    def test_given_https_url_with_port_when_building_authenticated_url_then_preserves_port(
        self,
    ) -> None:
        url = build_authenticated_origin_url(
            "https://git.internal.example:8443/ws/repo.git",
            token="secret",
            username="user",
        )

        assert url == "https://user:secret@git.internal.example:8443/ws/repo.git"


class TestCaptureOriginBranchHeads:
    def test_given_bitbucket_provider_when_capturing_heads_then_passes_x_token_auth_url_to_git(
        self,
    ) -> None:
        fake_proc = SimpleNamespace(
            returncode=0,
            stdout="abc123\trefs/heads/main\n",
            stderr="",
        )
        with patch(
            "gh_migration_tool.engine.git_sync.subprocess.run", return_value=fake_proc
        ) as mock_run:
            heads = capture_origin_branch_heads(
                "https://bitbucket.org/ws/repo.git",
                "bb_tok",
                username=None,
                origin_provider="bitbucket",
            )

        assert heads == {"main": "abc123"}
        cmd = mock_run.call_args[0][0]
        assert cmd[1:] == [
            "ls-remote",
            "--heads",
            "https://x-token-auth:bb_tok@bitbucket.org/ws/repo.git",
        ]

    def test_given_git_ls_remote_output_when_capturing_heads_then_returns_branch_sha_map(
        self,
    ) -> None:
        fake_proc = SimpleNamespace(
            returncode=0,
            stdout="abc123\trefs/heads/main\ndef456\trefs/heads/feat/x\n",
            stderr="",
        )
        with patch(
            "gh_migration_tool.engine.git_sync.subprocess.run", return_value=fake_proc
        ):
            heads = capture_origin_branch_heads("https://example.com/repo.git", "tok")

        assert heads == {"main": "abc123", "feat/x": "def456"}

    def test_given_failing_git_ls_remote_when_capturing_heads_then_masks_token_and_raises(
        self,
    ) -> None:
        fake_proc = SimpleNamespace(
            returncode=128,
            stdout="",
            stderr="fatal: auth failed for secret_tok",
        )
        with patch(
            "gh_migration_tool.engine.git_sync.subprocess.run", return_value=fake_proc
        ):
            with pytest.raises(RuntimeError) as exc_info:
                capture_origin_branch_heads(
                    "https://example.com/repo.git", "secret_tok"
                )

        assert "secret_tok" not in str(exc_info.value)
        assert "***" in str(exc_info.value)


class TestGitSyncMigrator:
    def test_given_missing_token_provider_when_migrating_then_returns_failed_result(
        self,
    ) -> None:
        res = GitSyncMigrator().migrate(_unit(), _context(has_token_provider=False))

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.origin_snapshot is None
        assert res.errors == ["GitHubAppTokenProvider is not configured."]

    def test_given_successful_sync_manager_when_migrating_then_returns_snapshot_and_metrics(
        self,
    ) -> None:
        fake_sync_result = SimpleNamespace(
            already_disabled=False,
            errors=[],
            evaluated_branches=["main"],
            updated_branches=["main"],
            removed_branches=[],
            synced_tags=["v1.0.0"],
        )
        mock_manager = MagicMock()
        mock_manager.execute.return_value = fake_sync_result

        with (
            patch(
                "gh_migration_tool.engine.git_sync.capture_origin_branch_heads",
                return_value={"main": "sha1"},
            ) as mock_capture,
            patch("gh_migration_tool.engine.git_sync.Git"),
            patch("gh_migration_tool.engine.git_sync.get_origin_provider"),
            patch("gh_migration_tool.engine.git_sync.GitHubProvider"),
            patch(
                "gh_migration_tool.engine.git_sync.SyncManager",
                return_value=mock_manager,
            ),
        ):
            unit = _unit()
            res = GitSyncMigrator().migrate(unit, _context())

        mock_capture.assert_called_once_with(
            unit.origin_url,
            "ado_tok",
            None,
            unit.origin_provider,
        )

        assert res.unit_name == "service-a"
        assert res.passed is True
        assert res.origin_snapshot is not None
        assert res.origin_snapshot.branch_heads == {"main": "sha1"}
        assert res.evaluated_branches == ["main"]
        assert res.updated_branches == ["main"]
        assert res.removed_branches == []
        assert res.synced_tags == ["v1.0.0"]
        assert res.already_disabled is False
        assert res.errors == []

    def test_given_disabled_origin_repo_when_migrating_then_returns_failed_result(
        self,
    ) -> None:
        fake_sync_result = SimpleNamespace(
            already_disabled=True,
            errors=[],
            evaluated_branches=[],
            updated_branches=[],
            removed_branches=[],
            synced_tags=[],
        )
        mock_manager = MagicMock()
        mock_manager.execute.return_value = fake_sync_result

        with (
            patch(
                "gh_migration_tool.engine.git_sync.capture_origin_branch_heads",
                return_value={"main": "sha1"},
            ) as mock_capture,
            patch("gh_migration_tool.engine.git_sync.Git"),
            patch("gh_migration_tool.engine.git_sync.get_origin_provider"),
            patch("gh_migration_tool.engine.git_sync.GitHubProvider"),
            patch(
                "gh_migration_tool.engine.git_sync.SyncManager",
                return_value=mock_manager,
            ),
        ):
            unit = _unit()
            res = GitSyncMigrator().migrate(unit, _context())

        mock_capture.assert_called_once_with(
            unit.origin_url,
            "ado_tok",
            None,
            unit.origin_provider,
        )

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.already_disabled is True
        assert "Origin repository is disabled or archived." in res.errors

    def test_given_snapshot_subprocess_error_when_migrating_then_returns_failed_result(
        self,
    ) -> None:
        with patch(
            "gh_migration_tool.engine.git_sync.capture_origin_branch_heads",
            side_effect=subprocess.TimeoutExpired(cmd="git", timeout=60),
        ):
            res = GitSyncMigrator().migrate(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.origin_snapshot is None
        assert len(res.errors) == 1
        assert "Origin snapshot failed" in res.errors[0]

    def test_given_sync_manager_exception_when_migrating_then_returns_failed_result_with_snapshot(
        self,
    ) -> None:
        mock_manager = MagicMock()
        mock_manager.execute.side_effect = RuntimeError("push rejected")

        with (
            patch(
                "gh_migration_tool.engine.git_sync.capture_origin_branch_heads",
                return_value={"main": "sha1"},
            ),
            patch("gh_migration_tool.engine.git_sync.Git"),
            patch("gh_migration_tool.engine.git_sync.get_origin_provider"),
            patch("gh_migration_tool.engine.git_sync.GitHubProvider"),
            patch(
                "gh_migration_tool.engine.git_sync.SyncManager",
                return_value=mock_manager,
            ),
        ):
            res = GitSyncMigrator().migrate(_unit(), _context())

        assert res.unit_name == "service-a"
        assert res.passed is False
        assert res.origin_snapshot is not None
        assert res.origin_snapshot.branch_heads == {"main": "sha1"}
        assert res.errors == ["push rejected"]


class TestSourceDriftPostCheck:
    def test_given_unchanged_origin_refs_when_checking_drift_then_passes(self) -> None:
        check = SourceDriftPostCheck(ls_remote_fn=lambda *_: {"main": "sha1"})
        res = check.execute(
            _drift_unit(), _mig_result({"main": "sha1"}), _drift_context()
        )

        assert res.check_name == "source_drift_post_check"
        assert res.passed is True
        assert "No source drift" in res.message
        assert res.details == {}

    def test_given_advanced_commit_and_new_branch_when_checking_drift_then_fails(
        self,
    ) -> None:
        check = SourceDriftPostCheck(
            ls_remote_fn=lambda *_: {"main": "sha2", "feat/new": "sha3"}
        )
        res = check.execute(
            _drift_unit(), _mig_result({"main": "sha1"}), _drift_context()
        )

        assert res.check_name == "source_drift_post_check"
        assert res.passed is False
        assert "Source drift detected" in res.message
        assert res.details == {
            "advanced_branches": ["main"],
            "new_branches": ["feat/new"],
        }

    def test_given_missing_origin_snapshot_when_checking_drift_then_fails(self) -> None:
        check = SourceDriftPostCheck(ls_remote_fn=lambda *_: {"main": "sha1"})
        res = check.execute(
            _drift_unit(), _mig_result(with_snapshot=False), _drift_context()
        )

        assert res.check_name == "source_drift_post_check"
        assert res.passed is False
        assert "OriginSnapshot is missing" in res.message
        assert res.details == {}

    def test_given_ls_remote_error_when_checking_drift_then_fails(self) -> None:
        def _boom(*_: object) -> dict[str, str]:
            raise RuntimeError("git ls-remote timeout")

        check = SourceDriftPostCheck(ls_remote_fn=_boom)
        res = check.execute(
            _drift_unit(), _mig_result({"main": "sha1"}), _drift_context()
        )

        assert res.check_name == "source_drift_post_check"
        assert res.passed is False
        assert "git ls-remote timeout" in res.message
        assert res.details == {}

    def test_given_bitbucket_unit_when_checking_drift_then_forwards_origin_provider_to_ls_remote(
        self,
    ) -> None:
        captured_args: list[tuple[object, ...]] = []

        def _fake_ls_remote(*args: object) -> dict[str, str]:
            captured_args.append(args)
            return {"main": "sha1"}

        unit = MigrationUnit(
            name="bb-service",
            origin_url="https://bitbucket.org/ws/bb-service.git",
            destination_url="https://github.com/org/bb-service.git",
            origin_provider="bitbucket",
        )
        check = SourceDriftPostCheck(ls_remote_fn=_fake_ls_remote)
        res = check.execute(unit, _mig_result({"main": "sha1"}), _drift_context())

        assert res.check_name == "source_drift_post_check"
        assert res.passed is True
        assert "No source drift" in res.message
        assert res.details == {}
        assert captured_args == [
            ("https://bitbucket.org/ws/bb-service.git", "", None, "bitbucket")
        ]
