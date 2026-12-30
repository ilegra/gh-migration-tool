from __future__ import annotations

import logging
from collections.abc import Sequence
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from gh_migration_tool.contracts import InventoryUpdateResult, MigrationUnit
from gh_migration_tool.settings import MigrationSettings

logger = logging.getLogger(__name__)


@runtime_checkable
class InventoryClient(Protocol):
    """Structural contract for inventory persistence clients."""

    def get_repository(self, repository_name: str, project: str | None = None) -> Any:
        """Return the current inventory record for a repository, or None if absent."""

    def update_progress(self, repository_name: str, status: str, project: str | None = None) -> Any:
        """Update the migration status for a repository in the inventory."""


@runtime_checkable
class PipelineInventoryClient(Protocol):
    """Structural contract for pipeline/workflow inventory clients."""

    def get_pipelines_for_repository(self, project_slug: str, repo_slug: str) -> list[Any]:
        """Return all pipeline records associated with the given project and repository."""


def resolve_target_status(unit: MigrationUnit, settings: MigrationSettings) -> str:
    """Resolve the target inventory status for a Migration Unit based on lock_origin.

    Args:
        unit: Migration Unit whose ``lock_origin`` flag determines the target status.
        settings: Runtime migration settings providing locked and unlocked statuses.

    Returns:
        ``settings.inventory_target_status`` when ``unit.lock_origin`` is ``True``,
        otherwise ``settings.inventory_unlocked_status``.
    """
    return settings.inventory_target_status if unit.lock_origin else settings.inventory_unlocked_status


def is_record_already_migrated(inventory_record: Any, unit: MigrationUnit, settings: MigrationSettings) -> bool:
    """Return True if an already-fetched inventory record is at its target status or fully migrated.

    Args:
        inventory_record: Record returned by ``InventoryClient.get_repository``, or ``None``.
        unit: Migration Unit to evaluate.
        settings: Runtime migration settings providing locked and unlocked target statuses.

    Returns:
        ``True`` if ``inventory_record`` has a status matching the unit's resolved target
        status or ``settings.inventory_target_status`` (case-insensitive), ``False`` otherwise.
    """
    if inventory_record is None:
        return False

    raw_status = getattr(inventory_record, "migration_status", None)
    if raw_status is None:
        return False

    status_value = raw_status.value if isinstance(raw_status, Enum) else str(raw_status)
    current_status = str(status_value).strip().lower()
    target_status = resolve_target_status(unit, settings).strip().lower()
    locked_status = settings.inventory_target_status.strip().lower()
    return current_status in {target_status, locked_status}


def resolve_default_branch(unit: MigrationUnit, inventory_record: Any = None) -> str | None:
    """Resolve the target GitHub default branch for a Migration Unit.

    Precedence:
    1. ``unit.default_branch`` when explicitly set (non-empty string) in the wave manifest.
    2. ``inventory_record.default_branch`` when present (non-empty string), remapped
       through ``unit.branch_mapping`` if a mapping exists for that source branch.
    3. ``None`` when neither source provides a default branch (preserves GitHub default).

    Args:
        unit: Migration Unit being executed.
        inventory_record: Optional inventory record returned by ``InventoryClient.get_repository``.

    Returns:
        Resolved target default branch name, or ``None`` when unset.
    """
    if isinstance(unit.default_branch, str) and unit.default_branch.strip():
        return unit.default_branch.strip()

    if inventory_record is None:
        return None

    raw_inv_branch = getattr(inventory_record, "default_branch", None)
    if not isinstance(raw_inv_branch, str) or not raw_inv_branch.strip():
        return None

    source_branch = raw_inv_branch.strip()
    mapped_branch = unit.branch_mapping.get(source_branch)
    if isinstance(mapped_branch, str) and mapped_branch.strip():
        return mapped_branch.strip()
    return source_branch


def is_unit_already_migrated(unit: MigrationUnit, settings: MigrationSettings, inventory_client: InventoryClient) -> bool:
    """Return True if the unit is already at its resolved target status or fully migrated.

    Args:
        unit: Migration Unit to check in the inventory.
        settings: Runtime migration settings providing locked and unlocked target statuses.
        inventory_client: Injected inventory client implementing ``get_repository``.

    Returns:
        ``True`` if the repository exists in inventory with a status matching the
        unit's resolved target status or ``settings.inventory_target_status``
        (case-insensitive, preventing downgrade from locked to unlocked), ``False`` otherwise.

    Raises:
        ValueError: If ``inventory_client`` is ``None``.
    """
    if inventory_client is None:
        raise ValueError("inventory_client must be provided via dependency injection.")

    existing = inventory_client.get_repository(repository_name=unit.name, project=unit.project)
    return is_record_already_migrated(existing, unit, settings)


def update_inventory(
    verified_units: Sequence[MigrationUnit], settings: MigrationSettings, inventory_client: InventoryClient
) -> dict[str, InventoryUpdateResult]:
    """Update inventory status for all verified Migration Units.

    Args:
        verified_units: Migration Units that passed all prior stages.
        settings: Runtime migration settings providing locked and unlocked target statuses.
        inventory_client: Injected inventory client implementing ``update_progress``.

    Returns:
        Mapping of unit name to its ``InventoryUpdateResult``.

    Raises:
        ValueError: If ``inventory_client`` is ``None``.
    """
    if inventory_client is None:
        raise ValueError("inventory_client must be provided via dependency injection.")

    results: dict[str, InventoryUpdateResult] = {}
    if not verified_units:
        return results

    for unit in verified_units:
        target_status = resolve_target_status(unit, settings)
        try:
            inventory_client.update_progress(repository_name=unit.name, status=target_status, project=unit.project)
            results[unit.name] = InventoryUpdateResult(
                unit_name=unit.name, passed=True, target_status=target_status, message=f"Updated inventory status to '{target_status}'."
            )
        except Exception as exc:
            logger.error("Failed to update inventory for unit '%s': %s", unit.name, exc)
            results[unit.name] = InventoryUpdateResult(unit_name=unit.name, passed=False, target_status=target_status, message=str(exc))

    return results
