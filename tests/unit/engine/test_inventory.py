"""Unit tests for Step 6 Inventory Update stage."""

from __future__ import annotations

from enum import Enum
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from gh_migration_tool.contracts import MigrationUnit
from gh_migration_tool.engine.inventory import is_unit_already_migrated, resolve_target_status, update_inventory
from gh_migration_tool.settings import MigrationSettings


class _MigrationStatus(Enum):
    MIGRATED = "migrated"
    ACTIVE_IN_BOTH = "active_in_both"
    WAITING = "waiting"


def _unit(name: str = "service-a", *, lock_origin: bool = True) -> MigrationUnit:
    return MigrationUnit(
        name=name,
        project="payments",
        origin_url=f"https://dev.azure.com/org/p/_git/{name}",
        destination_url=f"https://github.com/org/{name}.git",
        lock_origin=lock_origin,
    )


def test_given_lock_origin_true_when_resolving_target_status_then_returns_inventory_target_status() -> None:
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="custom_migrated", INVENTORY_UNLOCKED_STATUS="custom_unlocked")

    assert resolve_target_status(_unit(lock_origin=True), settings) == "custom_migrated"


def test_given_lock_origin_false_when_resolving_target_status_then_returns_inventory_unlocked_status() -> None:
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="custom_migrated", INVENTORY_UNLOCKED_STATUS="custom_unlocked")

    assert resolve_target_status(_unit(lock_origin=False), settings) == "custom_unlocked"


def test_given_default_settings_when_resolving_target_status_then_uses_migrated_and_active_in_both() -> None:
    settings = MigrationSettings()

    assert resolve_target_status(_unit(lock_origin=True), settings) == "migrated"
    assert resolve_target_status(_unit(lock_origin=False), settings) == "active_in_both"


def test_given_valid_inventory_client_when_updating_inventory_then_succeeds() -> None:
    client = MagicMock()
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    results = update_inventory([_unit()], settings, inventory_client=client)

    res = results["service-a"]
    assert res.unit_name == "service-a"
    assert res.passed is True
    assert res.target_status == "migrated"
    assert "migrated" in res.message
    client.update_progress.assert_called_once_with(repository_name="service-a", status="migrated", project="payments")


def test_given_failing_inventory_client_when_updating_inventory_then_marks_failed() -> None:
    client = MagicMock()
    client.update_progress.side_effect = RuntimeError("Sheets API 503")
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    results = update_inventory([_unit()], settings, inventory_client=client)

    res = results["service-a"]
    assert res.unit_name == "service-a"
    assert res.passed is False
    assert res.target_status == "migrated"
    assert "Sheets API 503" in res.message


def test_given_unlocked_unit_when_updating_inventory_then_uses_unlocked_status() -> None:
    client = MagicMock()
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    results = update_inventory([_unit("service-dual", lock_origin=False)], settings, inventory_client=client)

    res = results["service-dual"]
    assert res.unit_name == "service-dual"
    assert res.passed is True
    assert res.target_status == "active_in_both"
    assert "active_in_both" in res.message
    client.update_progress.assert_called_once_with(repository_name="service-dual", status="active_in_both", project="payments")


def test_given_mixed_wave_when_updating_inventory_then_resolves_status_per_unit() -> None:
    client = MagicMock()
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")
    units = [_unit("locked-svc", lock_origin=True), _unit("unlocked-svc", lock_origin=False)]

    results = update_inventory(units, settings, inventory_client=client)

    assert results["locked-svc"].passed is True
    assert results["locked-svc"].target_status == "migrated"
    assert results["unlocked-svc"].passed is True
    assert results["unlocked-svc"].target_status == "active_in_both"
    client.update_progress.assert_any_call(repository_name="locked-svc", status="migrated", project="payments")
    client.update_progress.assert_any_call(repository_name="unlocked-svc", status="active_in_both", project="payments")
    assert client.update_progress.call_count == 2


def test_given_failing_inventory_client_on_unlocked_unit_when_updating_inventory_then_marks_failed_with_unlocked_status() -> None:
    client = MagicMock()
    client.update_progress.side_effect = RuntimeError("Sheets API 503")
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    results = update_inventory([_unit("service-dual", lock_origin=False)], settings, inventory_client=client)

    res = results["service-dual"]
    assert res.unit_name == "service-dual"
    assert res.passed is False
    assert res.target_status == "active_in_both"
    assert "Sheets API 503" in res.message


def test_given_none_inventory_client_when_updating_inventory_then_raises_value_error() -> None:
    settings = MigrationSettings(GOOGLE_SPREADSHEET_ID="spreadsheet-id")

    with pytest.raises(ValueError, match="inventory_client"):
        update_inventory([_unit()], settings, inventory_client=cast(Any, None))


def test_given_empty_verified_units_when_updating_inventory_then_returns_empty_dict() -> None:
    client = MagicMock()

    results = update_inventory([], MigrationSettings(), inventory_client=client)

    assert results == {}
    client.update_progress.assert_not_called()


def test_given_migrated_enum_status_when_checking_inventory_then_returns_true() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.MIGRATED)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    result = is_unit_already_migrated(_unit(), settings, inventory_client=client)

    assert result is True
    client.get_repository.assert_called_once_with(repository_name="service-a", project="payments")


def test_given_migrated_string_status_case_insensitive_when_checking_inventory_then_returns_true() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status="  MIGRATED  ")
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    result = is_unit_already_migrated(_unit(), settings, inventory_client=client)

    assert result is True


def test_given_non_migrated_status_when_checking_inventory_then_returns_false() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    result = is_unit_already_migrated(_unit(), settings, inventory_client=client)

    assert result is False


def test_given_missing_repository_when_checking_inventory_then_returns_false() -> None:
    client = MagicMock()
    client.get_repository.return_value = None
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    result = is_unit_already_migrated(_unit(), settings, inventory_client=client)

    assert result is False


def test_given_none_status_when_checking_inventory_then_returns_false() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=None)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    result = is_unit_already_migrated(_unit(), settings, inventory_client=client)

    assert result is False


def test_given_failing_inventory_client_when_checking_inventory_then_propagates_exception() -> None:
    client = MagicMock()
    client.get_repository.side_effect = RuntimeError("Sheets API 503")
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    with pytest.raises(RuntimeError, match="Sheets API 503"):
        is_unit_already_migrated(_unit(), settings, inventory_client=client)


def test_given_unlocked_unit_at_active_in_both_enum_when_checking_inventory_then_returns_true() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.ACTIVE_IN_BOTH)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    result = is_unit_already_migrated(_unit(lock_origin=False), settings, inventory_client=client)

    assert result is True


def test_given_unlocked_unit_at_active_in_both_string_case_insensitive_when_checking_inventory_then_returns_true() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status="  ACTIVE_IN_BOTH  ")
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    result = is_unit_already_migrated(_unit(lock_origin=False), settings, inventory_client=client)

    assert result is True


def test_given_locked_unit_at_active_in_both_when_checking_inventory_then_returns_false_for_cutover() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.ACTIVE_IN_BOTH)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    result = is_unit_already_migrated(_unit(lock_origin=True), settings, inventory_client=client)

    assert result is False


def test_given_unlocked_unit_already_migrated_when_checking_inventory_then_returns_true_as_downgrade_guard() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.MIGRATED)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    result = is_unit_already_migrated(_unit(lock_origin=False), settings, inventory_client=client)

    assert result is True


def test_given_unlocked_unit_waiting_when_checking_inventory_then_returns_false() -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=_MigrationStatus.WAITING)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    result = is_unit_already_migrated(_unit(lock_origin=False), settings, inventory_client=client)

    assert result is False


def test_given_none_inventory_client_when_checking_inventory_then_raises_value_error() -> None:
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    with pytest.raises(ValueError, match="inventory_client"):
        is_unit_already_migrated(_unit(), settings, inventory_client=cast(Any, None))
