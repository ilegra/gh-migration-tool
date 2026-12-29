"""Unit tests for Step 6 Inventory Update stage."""

from __future__ import annotations

from enum import Enum
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from gh_migration_tool.contracts import MigrationUnit
from gh_migration_tool.engine.inventory import is_unit_already_migrated, update_inventory
from gh_migration_tool.settings import MigrationSettings


class _MigrationStatus(Enum):
    MIGRATED = "migrated"
    WAITING = "waiting"


def _unit(name: str = "service-a") -> MigrationUnit:
    return MigrationUnit(
        name=name, project="payments", origin_url="https://dev.azure.com/org/p/_git/service-a", destination_url="https://github.com/org/service-a.git"
    )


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


def test_given_none_inventory_client_when_checking_inventory_then_raises_value_error() -> None:
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    with pytest.raises(ValueError, match="inventory_client"):
        is_unit_already_migrated(_unit(), settings, inventory_client=cast(Any, None))
