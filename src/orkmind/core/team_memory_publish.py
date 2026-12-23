"""Team memory publication (RM-121 F2 of orkastery): a team's index in the Organization.

Reads every record of one team in the Team instance, builds the index entries and reconciles
them with what the Organization instance has for that team. The entries of other teams are
neither read nor written. Repeating it without a change in the team writes nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from orkmind.core.team_memory import validate_catalog
from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    DeclaredInstance,
    require_instance,
)
from orkmind.core.team_memory_index import index_entry_from_record

Item = dict[str, Any]
CatalogKey = tuple[str, str]
Key = TypeVar("Key", str, CatalogKey)


class PublishSource(DeclaredInstance, Protocol):
    """The Team instance seen through the connection that publishes."""

    def consistent_read(self) -> AbstractContextManager[None]:
        """A read transaction in which every read sees the same state of the database."""

    def sees_every_row(self) -> bool:
        """False when row security limits what the login of the connection reads."""

    def list_catalog(self, tenant_id: str) -> list[Item]: ...

    def list_records(
        self, tenant_id: str, team_id: str, importance: list[str] | None = None
    ) -> list[Item]: ...


class PublishDestination(DeclaredInstance, Protocol):
    """The Organization instance seen through the connection that publishes."""

    def publication(self, tenant_id: str, team_id: str) -> AbstractContextManager[None]:
        """A write transaction that holds the lock of the team from its start.

        Reads inside it see what the previous publication of the team wrote. An exception
        discards every write.
        """

    def may_publish(self, tenant_id: str, team_id: str) -> bool:
        """Whether the login of the connection is an active publisher of the team."""

    def list_index(self, tenant_id: str, team_id: str | None = None) -> list[Item]:
        """The same groups as `OrganizationInstance.list_index`."""

    def put_index_catalog(self, tenant_id: str, team_id: str, items: list[Item]) -> None: ...

    def put_index_entries(self, tenant_id: str, team_id: str, entries: list[Item]) -> None: ...

    def delete_index_entries(self, tenant_id: str, team_id: str, ids: list[str]) -> None: ...

    def delete_index_catalog(
        self, tenant_id: str, team_id: str, keys: list[CatalogKey]
    ) -> None: ...


@dataclass(frozen=True)
class PublishResult:
    """How many index entries of the team were created, updated, removed and kept."""

    created: int
    updated: int
    removed: int
    kept: int


def _catalog_key(ref: Item) -> CatalogKey:
    return (ref["kind"], ref["id"])


def _entry_id(entry: Item) -> str:
    return str(entry["id"])


def _read_team(
    source: PublishSource, tenant_id: str, team_id: str
) -> tuple[list[Item], list[Item]]:
    """The entries of the whole team and the catalog items they cite."""
    with source.consistent_read():
        # Part of the team would look like removed records and take valid entries out.
        if not source.sees_every_row():
            raise ValueError("memory.publish.source-forbidden")
        catalog = {_catalog_key(i): i for i in validate_catalog(source.list_catalog(tenant_id))}
        if ("team", team_id) not in catalog:
            raise ValueError("memory.publish.team-unknown")
        records = source.list_records(tenant_id, team_id)

    entries = [index_entry_from_record(record) for record in records]
    cited: set[CatalogKey] = set()
    for entry in entries:
        cited.update(
            (
                ("team", entry["team_id"]),
                _catalog_key(entry["context"]),
                *(_catalog_key(tag["context"]) for tag in entry["layer_tags"]),
            )
        )
    if any((e["tenant_id"], e["team_id"]) != (tenant_id, team_id) for e in entries) or (
        cited - catalog.keys()
    ):
        raise ValueError("memory.index.invalid")
    return entries, [catalog[key] for key in sorted(cited)]


def _changes(
    current: list[Item], wanted: list[Item], key: Callable[[Item], Key]
) -> tuple[list[Item], list[Item], list[Key]]:
    """What to create, to update and to remove so that `current` becomes `wanted`."""
    before = {key(item): item for item in current}
    after = {key(item): item for item in wanted}
    return (
        [item for k, item in after.items() if k not in before],
        [item for k, item in after.items() if k in before and before[k] != item],
        [k for k in before if k not in after],
    )


def publish_team_index(
    source: PublishSource, destination: PublishDestination, tenant_id: str, team_id: str
) -> PublishResult:
    """Make the index of the team in the Organization equal to the records of the team.

    The source is read only after the lock of the team is held, so an older reading never
    replaces a newer one. Any refusal or failure keeps the previous index.
    """
    require_instance(source, TEAM, tenant_id)
    require_instance(destination, ORGANIZATION, tenant_id)
    with destination.publication(tenant_id, team_id):
        if not destination.may_publish(tenant_id, team_id):
            raise ValueError("memory.publish.forbidden")
        entries, catalog = _read_team(source, tenant_id, team_id)
        published = destination.list_index(tenant_id, team_id)
        old_entries = [entry for group in published for entry in group["entries"]]
        old_catalog = [item for group in published for item in group["catalog"]]

        created, updated, removed = _changes(old_entries, entries, _entry_id)
        new_items, changed_items, unused_items = _changes(old_catalog, catalog, _catalog_key)
        # The catalog enters before the entries that cite it and leaves after them.
        if new_items or changed_items:
            destination.put_index_catalog(tenant_id, team_id, new_items + changed_items)
        if created or updated:
            destination.put_index_entries(tenant_id, team_id, created + updated)
        if removed:
            destination.delete_index_entries(tenant_id, team_id, removed)
        if unused_items:
            destination.delete_index_catalog(tenant_id, team_id, unused_items)
    return PublishResult(
        created=len(created),
        updated=len(updated),
        removed=len(removed),
        kept=len(entries) - len(created) - len(updated),
    )
