"""RM-121 F3 (orkastery): signed requests and machines of a Team instance in PostgreSQL.

`PostgresRequestInstance` is the instance seen by the login of who sends, and
`PostgresMachineRegistry` by who operates it. The rules and their order are in
`orkmind.core.team_identity_access`. Row security repeats what the database can check by itself.

The registration may change while a request is being answered. Then the answer is
`memory.access.forbidden`, which the sender tries again, and never a refusal that would hold the
request until someone looks at it.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.core.team_identity_access import (
    MachineOwner,
    RegisteredMachine,
    add_machine,
    revoke_machine,
)
from orkmind.core.team_memory_access import InstanceDeclaration
from orkmind.store.team_memory_instance import PostgresInstance, PostgresTeamInstance


class _IdentityInstance(PostgresInstance):
    """A Team instance that has the tables of machines and requests."""

    def _one(self, query: str, params: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        try:
            return super()._one(query, params)
        except InsufficientPrivilege:
            raise ValueError("memory.access.forbidden") from None

    def _written(self, query: str, params: Mapping[str, Any]) -> bool:
        """Run a write of one row. False when it wrote nothing."""
        try:
            return self.connection.execute(query, params).rowcount == 1
        except InsufficientPrivilege:
            raise ValueError("memory.access.forbidden") from None

    def declaration(self) -> InstanceDeclaration | None:
        # A Team instance declared by 0.6.0 receives the tables when `declare` runs again. Looking
        # for a table needs no privilege, so every login gets the same answer.
        outdated = self._one(
            "SELECT 1 WHERE to_regclass('team_memory_members') IS NOT NULL"
            " AND to_regclass('team_memory_requests') IS NULL"
        )
        return super().declaration() if outdated is None else None


class PostgresRequestInstance(_IdentityInstance, PostgresTeamInstance):
    """The Team instance for `handle_request`: `RequestInstance`."""

    def declaration(self) -> InstanceDeclaration | None:
        try:
            return super().declaration()
        except ValueError:
            # Reading is granted when the person is registered: this login never was.
            raise ValueError("memory.identity.person-unknown") from None

    def machine(self, person_id: str, machine_id: str) -> RegisteredMachine | None:
        row = self._one(
            "SELECT declaration ->> 'public_key' AS public_key, active FROM team_memory_machines"
            " WHERE machine_id = %(machine)s AND person_id = %(person)s",
            {"machine": machine_id, "person": person_id},
        )
        return RegisteredMachine(row["public_key"], row["active"]) if row else None

    def list_catalog(self, tenant_id: str) -> list[dict[str, Any]]:
        # Without a membership the policy hides the catalog, and every record would look wrong.
        # One statement, so the membership is the one the catalog was read with.
        row = self._one(
            "SELECT EXISTS (SELECT 1 FROM team_memory_members) AS member,"
            " ARRAY(SELECT item FROM team_memory_catalog WHERE tenant_id = %(tenant)s"
            " ORDER BY kind, id) AS items",
            {"tenant": tenant_id},
        )
        if row is None or not row["member"]:
            raise ValueError("memory.access.forbidden")
        items: list[dict[str, Any]] = row["items"]
        return items

    def request_exists(self, request_id: str) -> bool:
        row = self._one(
            "SELECT team_memory_request_exists(%(id)s::uuid) AS found", {"id": request_id}
        )
        return row is not None and row["found"] is True

    def received_hash(self, person_id: str, request_id: str) -> str | None:
        # The policy also hides the requests of a person who was deactivated, and the person's own
        # request would look like one of another person.
        row = self._one(
            "SELECT p.person_id, r.request_hash FROM team_memory_people p"
            " LEFT JOIN team_memory_requests r"
            " ON r.person_id = p.person_id AND r.request_id = %(id)s::uuid"
            " WHERE p.active AND p.person_id = %(person)s",
            {"id": request_id, "person": person_id},
        )
        if row is None:
            raise ValueError("memory.access.forbidden")
        found: str | None = row["request_hash"]
        return found

    def store_request(self, request: dict[str, Any], request_hash: str) -> bool:
        return self._written(
            "INSERT INTO team_memory_requests"
            " (request_id, tenant_id, team_id, person_id, machine_id, request, request_hash)"
            " VALUES (%(request_id)s, %(tenant_id)s, %(team_id)s, %(person_id)s, %(machine_id)s,"
            " %(request)s, %(request_hash)s) ON CONFLICT DO NOTHING",
            {
                **{
                    key: request[key]
                    for key in ("request_id", "tenant_id", "team_id", "person_id", "machine_id")
                },
                "request": Jsonb(request),
                "request_hash": request_hash,
            },
        )


class PostgresMachineRegistry(_IdentityInstance):
    """The Team instance for who operates it: `MachineRegistry`. Each change is a transaction."""

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self.connection.transaction():
            # Each statement must see a machine that another registration has just written.
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            yield

    def add(self, tenant_id: str, registration: dict[str, Any]) -> str:
        """`add_machine` of the service, in one transaction."""
        with self._transaction():
            return add_machine(self, tenant_id, registration)

    def revoke(self, tenant_id: str, machine_id: str) -> str:
        """`revoke_machine` of the service, in one transaction."""
        with self._transaction():
            return revoke_machine(self, tenant_id, machine_id)

    def operates(self) -> bool:
        row = self._one(
            "SELECT has_table_privilege('team_memory_machines', 'INSERT')"
            " AND NOT row_security_active('team_memory_machines') AS operates"
        )
        return row is not None and row["operates"] is True

    def person_is_active(self, person_id: str) -> bool:
        found = self._one(
            "SELECT 1 FROM team_memory_people WHERE active AND person_id = %(person)s",
            {"person": person_id},
        )
        return found is not None

    def machine_owner(self, machine_id: str) -> MachineOwner | None:
        row = self._one(
            "SELECT person_id, active FROM team_memory_machines WHERE machine_id = %(machine)s",
            {"machine": machine_id},
        )
        return MachineOwner(row["person_id"], row["active"]) if row else None

    def store_machine(self, registration: dict[str, Any]) -> bool:
        machine = registration["machine"]
        return self._written(
            "INSERT INTO team_memory_machines"
            " (machine_id, tenant_id, person_id, declaration, evidence)"
            " VALUES (%(machine_id)s, %(tenant_id)s, %(person_id)s, %(declaration)s, %(evidence)s)"
            " ON CONFLICT DO NOTHING",
            {
                **{key: machine[key] for key in ("machine_id", "tenant_id", "person_id")},
                "declaration": Jsonb(machine),
                "evidence": Jsonb(registration["evidence"]),
            },
        )

    def store_revocation(self, machine_id: str) -> bool:
        return self._written(
            "UPDATE team_memory_machines SET active = false, updated_at = now()"
            " WHERE active AND machine_id = %(machine)s",
            {"machine": machine_id},
        )
