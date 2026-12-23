"""Team memory access (RM-121 F2 of orkastery): who may read a team's memories and the index.

The same rules serve the PostgreSQL instances and the in-memory ones used by the tests. The
person comes from the login of the connection, never from an argument. Only a person with an
active membership in the team reads its catalog and records. Any active person of the
Organization instance reads the index, which has no content.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from orkmind.core.team_memory import IMPORTANCES, PROFILES

TEAM = "team"
ORGANIZATION = "organization"


@dataclass(frozen=True)
class InstanceDeclaration:
    """What a database says it is: its kind (`team` or `organization`) and its tenant."""

    kind: str
    tenant_id: str


class DeclaredInstance(Protocol):
    def declaration(self) -> InstanceDeclaration | None:
        """The declaration stored in the database, or None when there is none."""


class TeamInstance(DeclaredInstance, Protocol):
    """A Team instance seen through one connection. It answers; the functions below decide."""

    def active_person(self) -> str | None:
        """The active person bound to the login of the connection."""

    def active_profile(self, person_id: str, team_id: str) -> str | None:
        """The profile of the person's active membership in the team."""

    def list_catalog(self, tenant_id: str) -> list[dict[str, Any]]: ...

    def list_records(
        self, tenant_id: str, team_id: str, importance: list[str] | None = None
    ) -> list[dict[str, Any]]: ...

    def get_record(self, tenant_id: str, team_id: str, record_id: str) -> dict[str, Any] | None:
        """The record with this id in this team, or None."""


class OrganizationInstance(DeclaredInstance, Protocol):
    """An Organization instance seen through one connection."""

    def active_person(self) -> str | None:
        """The active person bound to the login of the connection."""

    def list_index(self, tenant_id: str, team_id: str | None = None) -> list[dict[str, Any]]:
        """The index grouped by team, in the order of the team id; all teams without `team_id`.

        Each group has `team_id`, `catalog` (the items cited by the entries, by kind and id) and
        `entries` (`mandatory` first, then by id). A team with nothing published has no group.
        """


def require_instance(instance: DeclaredInstance, kind: str, tenant_id: str) -> None:
    """Refuse a database that does not declare the expected kind and tenant."""
    declared = instance.declaration()
    if declared is None:
        raise ValueError("memory.instance.undeclared")
    if declared.kind != kind:
        raise ValueError("memory.instance.kind-mismatch")
    if declared.tenant_id != tenant_id:
        raise ValueError("memory.instance.tenant-mismatch")


def _require_active_member(instance: TeamInstance, tenant_id: str, team_id: str) -> None:
    require_instance(instance, TEAM, tenant_id)
    person_id = instance.active_person()
    # The five profiles read; none of them grants writing in F2.
    if person_id is None or instance.active_profile(person_id, team_id) not in PROFILES:
        raise ValueError("memory.access.forbidden")


def list_team_records(
    instance: TeamInstance,
    tenant_id: str,
    team_id: str,
    importance: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the catalog of the tenant and the records of the team, for an active member."""
    if importance is not None and (
        not isinstance(importance, list)
        or not all(isinstance(i, str) and i in IMPORTANCES for i in importance)
    ):
        raise ValueError("memory.query.importance-invalid")
    _require_active_member(instance, tenant_id, team_id)
    return instance.list_catalog(tenant_id), instance.list_records(tenant_id, team_id, importance)


def open_team_record(
    instance: TeamInstance, tenant_id: str, team_id: str, record_id: str
) -> dict[str, Any]:
    """Return one record with its content, for an active member of the team.

    Membership is decided before the record is looked up, so the refusal does not tell whether
    the id exists.
    """
    _require_active_member(instance, tenant_id, team_id)
    record = instance.get_record(tenant_id, team_id, record_id)
    if record is None:
        raise ValueError("memory.record.not-found")
    return record


def list_team_index(
    instance: OrganizationInstance, tenant_id: str, team_id: str | None = None
) -> list[dict[str, Any]]:
    """Return the index grouped by team, for an active person of the Organization instance.

    Two teams may give different titles to the same catalog item, so each group has its own.
    """
    require_instance(instance, ORGANIZATION, tenant_id)
    if instance.active_person() is None:
        raise ValueError("memory.access.forbidden")
    return instance.list_index(tenant_id, team_id)
