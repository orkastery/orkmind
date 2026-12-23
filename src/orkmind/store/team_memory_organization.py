"""RM-121 F2 (orkastery): the Organization instance in PostgreSQL.

`PostgresOrganizationInstance` is the index seen by the login of one connection: a reader or a
publisher. `OrganizationOperations` is for whoever operates the instance. No connection to a Team
instance is kept here, and nothing in this database has the content of a memory.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from psycopg import sql
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.core.team_memory import IMPORTANCES
from orkmind.core.team_memory_access import ORGANIZATION
from orkmind.core.team_memory_index import validate_index_entry
from orkmind.store.team_memory_instance import (
    InstanceOperations,
    PostgresInstance,
    _require_identifier,
)

_PUBLISHED_TABLES = ("team_memory_index", "team_memory_index_catalog")


class PostgresOrganizationInstance(PostgresInstance):
    """The Organization instance for the services: `OrganizationInstance`, `PublishDestination`."""

    def list_index(self, tenant_id: str, team_id: str | None = None) -> list[dict[str, Any]]:
        # One statement, so a publication never shows up between the catalog and the entries.
        rows = self.connection.execute(
            "SELECT team_id, 'catalog' AS part, item AS value FROM team_memory_index_catalog"
            " WHERE tenant_id = %(tenant)s AND team_id = coalesce(%(team)s::text, team_id)"
            " UNION ALL SELECT team_id, 'entries', entry FROM team_memory_index"
            " WHERE tenant_id = %(tenant)s AND team_id = coalesce(%(team)s::text, team_id)",
            {"tenant": tenant_id, "team": team_id},
        ).fetchall()
        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            empty = {"team_id": row["team_id"], "catalog": [], "entries": []}
            groups.setdefault(row["team_id"], empty)[row["part"]].append(row["value"])
        for group in groups.values():
            # A publisher writes without the service: what leaves here obeys the contract too.
            group["entries"] = [validate_index_entry(entry) for entry in group["entries"]]
            group["catalog"].sort(key=lambda i: (i["kind"], i["id"]))
            group["entries"].sort(key=lambda e: (-IMPORTANCES.index(e["importance"]), e["id"]))
        return [groups[team] for team in sorted(groups)]

    @contextmanager
    def publication(self, tenant_id: str, team_id: str) -> Iterator[None]:
        with self.connection.transaction():
            # Each statement must see what the publication that held the lock before has written.
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            self.connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('team_memory_index'), hashtext(%s))",
                (f"{tenant_id} {team_id}",),
            )
            yield

    def may_publish(self, tenant_id: str, team_id: str) -> bool:
        row = self._one(
            "SELECT 1 FROM team_memory_publishers p CROSS JOIN team_memory_instance i"
            " WHERE p.active AND p.login = session_user::text AND p.team_id = %(team)s"
            " AND i.tenant_id = %(tenant)s",
            {"tenant": tenant_id, "team": team_id},
        )
        return row is not None

    def put_index_catalog(self, tenant_id: str, team_id: str, items: list[dict[str, Any]]) -> None:
        self._write(
            "INSERT INTO team_memory_index_catalog (tenant_id, team_id, kind, id, item)"
            " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (tenant_id, team_id, kind, id)"
            " DO UPDATE SET item = EXCLUDED.item, updated_at = now()",
            [(tenant_id, team_id, i["kind"], i["id"], Jsonb(i)) for i in items],
        )

    def put_index_entries(
        self, tenant_id: str, team_id: str, entries: list[dict[str, Any]]
    ) -> None:
        self._write(
            "INSERT INTO team_memory_index (tenant_id, team_id, id, entry)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, team_id, id)"
            " DO UPDATE SET entry = EXCLUDED.entry, updated_at = now()",
            [(tenant_id, team_id, e["id"], Jsonb(e)) for e in entries],
        )

    def delete_index_entries(self, tenant_id: str, team_id: str, ids: list[str]) -> None:
        self._write(
            "DELETE FROM team_memory_index WHERE tenant_id = %s AND team_id = %s AND id = %s",
            [(tenant_id, team_id, entry_id) for entry_id in ids],
        )

    def delete_index_catalog(
        self, tenant_id: str, team_id: str, keys: list[tuple[str, str]]
    ) -> None:
        self._write(
            "DELETE FROM team_memory_index_catalog"
            " WHERE tenant_id = %s AND team_id = %s AND kind = %s AND id = %s",
            [(tenant_id, team_id, kind, item_id) for kind, item_id in keys],
        )

    def _write(self, query: str, rows: list[tuple[Any, ...]]) -> None:
        """Run the query once for each row, and refuse when a policy skips one.

        Row security raises on an insert but only ignores a delete. A publisher revoked during
        the publication would otherwise commit part of it.
        """
        with self.connection.cursor() as cursor:
            try:
                cursor.executemany(query, rows)
            except InsufficientPrivilege:
                raise ValueError("memory.publish.forbidden") from None
            if cursor.rowcount != len(rows):
                raise ValueError("memory.publish.forbidden")


class OrganizationOperations(InstanceOperations):
    """The operator of an Organization instance. The index enters only by publication."""

    kind = ORGANIZATION
    scripts = ("team_memory_instance_v1.sql", "team_memory_organization_v1.sql")
    tenant_tables = _PUBLISHED_TABLES
    tables = (
        "team_memory_instance",
        "team_memory_people",
        "team_memory_publishers",
        *_PUBLISHED_TABLES,
    )

    def add_reader(self, login: str, person_id: str) -> str:
        """Bind a login to a person who reads the index. `deactivate_person` ends the reading."""
        with self._transaction():
            result = self.add_person(login, person_id)
            self._grant_reading(login, self.tables)
            return result

    def add_publisher(self, login: str, team_id: str) -> str:
        """Let the login publish the index of the team. It does not need to be a person."""
        with self._operation():
            _require_identifier(team_id)
            self._require_restricted_login(login)
            self._grant_reading(login, self.tables)
            self.connection.execute(
                sql.SQL("GRANT INSERT, UPDATE, DELETE ON {} TO {}").format(
                    sql.SQL(", ").join(map(sql.Identifier, _PUBLISHED_TABLES)),
                    sql.Identifier(login),
                )
            )
            current = self._publisher(login, team_id)
            if current is not None and current["active"]:
                return "igual"
            self.connection.execute(
                "INSERT INTO team_memory_publishers (login, team_id) VALUES (%s, %s)"
                " ON CONFLICT (login, team_id) DO UPDATE SET active = true, updated_at = now()",
                (login, team_id),
            )
            return "atualizado" if current else "criado"

    def revoke_publisher(self, login: str, team_id: str) -> str:
        """The login stops reading and writing the index of the team at the next statement."""
        with self._operation():
            current = self._publisher(login, team_id)
            if current is None:
                raise ValueError("memory.query.invalid")
            if not current["active"]:
                return "igual"
            self.connection.execute(
                "UPDATE team_memory_publishers SET active = false, updated_at = now()"
                " WHERE login = %s AND team_id = %s",
                (login, team_id),
            )
            return "atualizado"

    def _publisher(self, login: str, team_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT active FROM team_memory_publishers"
            " WHERE login = %(login)s AND team_id = %(team)s FOR UPDATE",
            {"login": login, "team": team_id},
        )
