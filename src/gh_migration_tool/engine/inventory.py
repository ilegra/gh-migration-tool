"""Step 6: Core Inventory Update stage using an injected InventoryClient."""

from __future__ import annotations

import logging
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


def is_unit_already_migrated(unit: MigrationUnit, settings: MigrationSettings, inventory_client: InventoryClient) -> bool:
    """Return True if the unit is already marked at settings.inventory_target_status.

    Args:
        unit: Migration Unit to check in the inventory.
        settings: Runtime migration settings providing ``inventory_target_status``.
        inventory_client: Injected inventory client implementing ``get_repository``.

    Returns:
        ``True`` if the repository exists in inventory with a status matching
        ``settings.inventory_target_status`` (case-insensitive), ``False`` otherwise.

    Raises:
        ValueError: If ``inventory_client`` is ``None``.
    """
    if inventory_client is None:
        raise ValueError("inventory_client must be provided via dependency injection.")

    existing = inventory_client.get_repository(repository_name=unit.name, project=unit.project)
    if existing is None:
        return False

    raw_status = getattr(existing, "migration_status", None)
    if raw_status is None:
        return False

    status_value = raw_status.value if isinstance(raw_status, Enum) else str(raw_status)
    return str(status_value).strip().lower() == settings.inventory_target_status.strip().lower()


def update_inventory(
    verified_units: list[MigrationUnit], settings: MigrationSettings, inventory_client: InventoryClient
) -> dict[str, InventoryUpdateResult]:
    """Update inventory status for all verified Migration Units.

    Args:
        verified_units: Migration Units that passed all prior stages.
        settings: Runtime migration settings providing the target inventory status.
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

    target_status = settings.inventory_target_status
    for unit in verified_units:
        try:
            inventory_client.update_progress(repository_name=unit.name, status=target_status, project=unit.project)
            results[unit.name] = InventoryUpdateResult(
                unit_name=unit.name, passed=True, target_status=target_status, message=f"Updated inventory status to '{target_status}'."
            )
        except Exception as exc:
            logger.error("Failed to update inventory for unit '%s': %s", unit.name, exc)
            results[unit.name] = InventoryUpdateResult(unit_name=unit.name, passed=False, target_status=target_status, message=str(exc))

    return results
