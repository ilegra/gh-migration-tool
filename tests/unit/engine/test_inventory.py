from __future__ import annotations

from enum import Enum
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from gh_migration_tool.contracts import MigrationUnit
from gh_migration_tool.engine.inventory import (
    is_record_already_migrated,
    is_unit_already_migrated,
    resolve_default_branch,
    resolve_target_status,
    update_inventory,
)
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


@pytest.mark.parametrize(
    ("lock_origin", "settings", "expected"),
    [
        (True, MigrationSettings(INVENTORY_TARGET_STATUS="custom_migrated", INVENTORY_UNLOCKED_STATUS="custom_unlocked"), "custom_migrated"),
        (False, MigrationSettings(INVENTORY_TARGET_STATUS="custom_migrated", INVENTORY_UNLOCKED_STATUS="custom_unlocked"), "custom_unlocked"),
        (True, MigrationSettings(), "migrated"),
        (False, MigrationSettings(), "active_in_both"),
    ],
)
def test_given_lock_origin_and_settings_when_resolving_target_status_then_returns_expected_status(
    lock_origin: bool, settings: MigrationSettings, expected: str
) -> None:
    assert resolve_target_status(_unit(lock_origin=lock_origin), settings) == expected


@pytest.mark.parametrize(("name", "lock_origin", "expected_status"), [("service-a", True, "migrated"), ("service-dual", False, "active_in_both")])
def test_given_valid_inventory_client_when_updating_inventory_then_succeeds_with_resolved_status(
    name: str, lock_origin: bool, expected_status: str
) -> None:
    client = MagicMock()
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    results = update_inventory([_unit(name, lock_origin=lock_origin)], settings, inventory_client=client)

    res = results[name]
    assert res.unit_name == name
    assert res.passed is True
    assert res.target_status == expected_status
    assert expected_status in res.message
    client.update_progress.assert_called_once_with(repository_name=name, status=expected_status, project="payments")


@pytest.mark.parametrize(("name", "lock_origin", "expected_status"), [("service-a", True, "migrated"), ("service-dual", False, "active_in_both")])
def test_given_failing_inventory_client_when_updating_inventory_then_marks_failed_with_resolved_status(
    name: str, lock_origin: bool, expected_status: str
) -> None:
    client = MagicMock()
    client.update_progress.side_effect = RuntimeError("Sheets API 503")
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    results = update_inventory([_unit(name, lock_origin=lock_origin)], settings, inventory_client=client)

    res = results[name]
    assert res.unit_name == name
    assert res.passed is False
    assert res.target_status == expected_status
    assert "Sheets API 503" in res.message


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


def test_given_none_inventory_client_when_updating_inventory_then_raises_value_error() -> None:
    settings = MigrationSettings(GOOGLE_SPREADSHEET_ID="spreadsheet-id")

    with pytest.raises(ValueError, match="inventory_client"):
        update_inventory([_unit()], settings, inventory_client=cast(Any, None))


def test_given_empty_verified_units_when_updating_inventory_then_returns_empty_dict() -> None:
    client = MagicMock()

    results = update_inventory([], MigrationSettings(), inventory_client=client)

    assert results == {}
    client.update_progress.assert_not_called()


@pytest.mark.parametrize(
    ("lock_origin", "migration_status", "expected"),
    [
        (True, _MigrationStatus.MIGRATED, True),
        (True, "  MIGRATED  ", True),
        (True, _MigrationStatus.WAITING, False),
        (True, _MigrationStatus.ACTIVE_IN_BOTH, False),
        (False, _MigrationStatus.ACTIVE_IN_BOTH, True),
        (False, "  ACTIVE_IN_BOTH  ", True),
        (False, _MigrationStatus.MIGRATED, True),
        (False, _MigrationStatus.WAITING, False),
    ],
)
def test_given_inventory_status_and_lock_origin_when_checking_inventory_then_returns_expected_migrated_flag(
    lock_origin: bool, migration_status: _MigrationStatus | str, expected: bool
) -> None:
    client = MagicMock()
    client.get_repository.return_value = SimpleNamespace(migration_status=migration_status)
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")

    result = is_unit_already_migrated(_unit(lock_origin=lock_origin), settings, inventory_client=client)

    assert result is expected
    client.get_repository.assert_called_once_with(repository_name="service-a", project="payments")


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


def test_given_inventory_record_at_target_status_when_checking_record_migrated_then_returns_true() -> None:
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated", INVENTORY_UNLOCKED_STATUS="active_in_both")
    record = SimpleNamespace(migration_status=_MigrationStatus.MIGRATED)

    assert is_record_already_migrated(record, _unit(lock_origin=True), settings) is True


@pytest.mark.parametrize("record", [None, SimpleNamespace(migration_status=None), SimpleNamespace(migration_status=_MigrationStatus.WAITING)])
def test_given_none_or_unmigrated_inventory_record_when_checking_record_migrated_then_returns_false(record: Any) -> None:
    settings = MigrationSettings(INVENTORY_TARGET_STATUS="migrated")

    assert is_record_already_migrated(record, _unit(lock_origin=True), settings) is False


def test_given_explicit_unit_default_branch_when_resolving_default_branch_then_unit_takes_precedence_over_inventory() -> None:
    unit = MigrationUnit(
        name="service-a",
        origin_url="https://bitbucket.org/org/service-a.git",
        destination_url="https://github.com/org/service-a.git",
        default_branch="  release  ",
        branch_mapping={"release": "main", "master": "main"},
    )
    record = SimpleNamespace(default_branch="master")

    assert resolve_default_branch(unit, record) == "release"


@pytest.mark.parametrize("unit_default_branch", [None, "", "   "])
def test_given_unset_unit_default_branch_and_inventory_branch_when_resolving_default_branch_then_returns_inventory_branch(
    unit_default_branch: str | None,
) -> None:
    unit = MigrationUnit(
        name="service-a",
        origin_url="https://bitbucket.org/org/service-a.git",
        destination_url="https://github.com/org/service-a.git",
        default_branch=unit_default_branch,
    )
    record = SimpleNamespace(default_branch="  master  ")

    assert resolve_default_branch(unit, record) == "master"


def test_given_inventory_default_branch_in_branch_mapping_when_resolving_default_branch_then_returns_mapped_branch() -> None:
    unit = MigrationUnit(
        name="service-a",
        origin_url="https://bitbucket.org/org/service-a.git",
        destination_url="https://github.com/org/service-a.git",
        branch_mapping={"master": "  main  "},
    )
    record = SimpleNamespace(default_branch="master")

    assert resolve_default_branch(unit, record) == "main"


def test_given_inventory_default_branch_not_in_branch_mapping_when_resolving_default_branch_then_returns_inventory_branch() -> None:
    unit = MigrationUnit(
        name="service-a",
        origin_url="https://bitbucket.org/org/service-a.git",
        destination_url="https://github.com/org/service-a.git",
        branch_mapping={"develop": "dev"},
    )
    record = SimpleNamespace(default_branch="master")

    assert resolve_default_branch(unit, record) == "master"


@pytest.mark.parametrize(
    "record",
    [
        None,
        SimpleNamespace(migration_status=_MigrationStatus.WAITING),
        SimpleNamespace(default_branch=None),
        SimpleNamespace(default_branch=""),
        SimpleNamespace(default_branch="   "),
        SimpleNamespace(default_branch=123),
    ],
)
def test_given_missing_or_empty_inventory_default_branch_when_resolving_default_branch_then_returns_none(record: Any) -> None:
    assert resolve_default_branch(_unit(), record) is None
