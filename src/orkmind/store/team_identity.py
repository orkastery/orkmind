"""RM-121 F3 to F6a (orkastery): signed requests, their review and the machines in PostgreSQL.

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

from orkmind.core.company_brain import digest
from orkmind.core.team_identity_access import (
    MAX_LISTED,
    ApprovedMemory,
    Decision,
    MachineOwner,
    MemoryRequest,
    RegisteredMachine,
    add_machine,
    revoke_machine,
)
from orkmind.core.team_memory_access import InstanceDeclaration
from orkmind.store.team_memory_instance import PostgresInstance, PostgresTeamInstance

# Where a scope of `review.list` looks, and the direction of its order.
_SCOPES = {
    "team": ("d.request_id IS NULL", "ASC"),
    "own": ("r.person_id = %(person)s", "DESC"),
}


def _utc(column: str) -> str:
    """The date in the form of the contract, by the clock of the database."""
    return f"""to_char({column} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')"""


# The decision as it is answered, from the columns of its table.
_DECISION = (
    f"jsonb_build_object('person_id', person_id, 'decided_at', {_utc('decided_at')},"
    " 'reason', reason, 'evidence', evidence)"
)
# The order of `memory.list`. The contract compares the dates by the second, as they are answered.
# Only requests stored with the same hash get to the last column.
_NEWEST_APPROVAL = "date_trunc('second', decided_at) DESC, request_hash COLLATE \"C\", request_id"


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

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self.connection.transaction():
            # Each statement must see what another transaction has just written.
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            yield

    def declaration(self) -> InstanceDeclaration | None:
        # A Team instance declared by 0.6.0 receives the tables when `declare` runs again. Looking
        # for a table needs no privilege, so every login gets the same answer.
        outdated = self._one(
            "SELECT 1 WHERE to_regclass('team_memory_members') IS NOT NULL"
            " AND to_regclass('team_memory_requests') IS NULL"
        )
        return super().declaration() if outdated is None else None


class PostgresRequestInstance(_IdentityInstance, PostgresTeamInstance):
    """The Team instance for `handle_request`: `ListInstance` and what it extends."""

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

    def has_review(self) -> bool:
        # Like in `declaration`, every login gets the same answer.
        found = self._one("SELECT 1 WHERE to_regclass('team_memory_decisions') IS NOT NULL")
        return found is not None

    @contextmanager
    def review_transaction(self, request_id: str) -> Iterator[None]:
        with self._transaction():
            # Held until the end. The second copy of a request then finds the first one stored.
            self._one(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('team_memory_requests:' || %(id)s::uuid, 0))",
                {"id": request_id},
            )
            yield

    def list_memory_requests(
        self, person_id: str, team_id: str, profile: str, scope: str
    ) -> tuple[int, list[MemoryRequest]]:
        where, direction = _SCOPES[scope]
        return self._memory_requests(
            where,
            direction,
            {
                "person": person_id,
                "team": team_id,
                "profile": profile,
                "limit": MAX_LISTED,
                "omitted": ["payload", "content"],
            },
        )

    def find_memory_requests(
        self, person_id: str, team_id: str, profile: str, request_hash: str
    ) -> list[MemoryRequest]:
        _, found = self._memory_requests(
            "r.request_hash = %(hash)s",
            "ASC",
            {
                "person": person_id,
                "team": team_id,
                "profile": profile,
                "hash": request_hash,
                "limit": None,
                "omitted": [],
            },
        )
        return found

    def _memory_requests(
        self, where: str, direction: str, params: Mapping[str, Any]
    ) -> tuple[int, list[MemoryRequest]]:
        """How many memory requests of the team match, and the first ones.

        One statement, so the total, the requests, their decisions and the profile that lets the
        person read them are of the same moment.
        """
        row = self._one(
            "WITH found AS (SELECT r.request_id, r.request_hash, r.received_at, r.request,"
            " d.status, d.person_id, d.decided_at, d.reason, d.evidence"
            " FROM team_memory_requests r LEFT JOIN team_memory_decisions d USING (request_id)"
            " WHERE r.team_id = %(team)s"
            " AND r.request ->> 'operation' IN ('memory.submit', 'memory.write')"
            f" AND {where})"
            " SELECT EXISTS (SELECT 1 FROM team_memory_members WHERE active"
            " AND person_id = %(person)s AND team_id = %(team)s"
            " AND profile = %(profile)s) AS reads,"
            " (SELECT count(*) FROM found) AS total,"
            " ARRAY(SELECT jsonb_build_object("
            f"'request_hash', request_hash, 'received_at', {_utc('received_at')},"
            " 'status', coalesce(status, 'pending'),"
            " 'request', request #- %(omitted)s::text[],"
            f" 'decision', CASE WHEN status IS NOT NULL THEN {_DECISION} END)"
            f" FROM found ORDER BY received_at {direction}, request_id {direction}"
            " LIMIT %(limit)s::integer) AS requests",
            params,
        )
        if row is None or not row["reads"]:
            raise ValueError("memory.access.forbidden")
        return row["total"], [MemoryRequest(**request) for request in row["requests"]]

    def store_decision(self, decision: Decision) -> bool:
        # The database gives the date. A decision still being written is waited for.
        return self._written(
            "INSERT INTO team_memory_decisions"
            " (request_id, decision_request_id, status, person_id, reason, evidence)"
            " VALUES (%(request_id)s, %(decision_request_id)s, %(status)s, %(person_id)s,"
            " %(reason)s, %(evidence)s) ON CONFLICT DO NOTHING",
            {
                **vars(decision),
                "evidence": None if decision.evidence is None else Jsonb(decision.evidence),
            },
        )

    def record_exists(self, record_id: str) -> bool:
        row = self._one("SELECT team_memory_record_exists(%(id)s) AS found", {"id": record_id})
        return row is not None and row["found"] is True

    def store_record(self, record: dict[str, Any]) -> bool:
        # Not `put_record`, which replaces the memory that has the same id.
        return self._written(
            "INSERT INTO team_memory_records"
            " (tenant_id, id, team_id, importance, record, content_hash)"
            " VALUES (%(tenant_id)s, %(id)s, %(team_id)s, %(importance)s, %(record)s,"
            " %(content_hash)s) ON CONFLICT DO NOTHING",
            {
                **{key: record[key] for key in ("tenant_id", "id", "team_id", "importance")},
                "record": Jsonb(record),
                "content_hash": digest(record),
            },
        )

    def change_profile(self, team_id: str, person_id: str, profile: str) -> bool:
        row = self._one(
            "SELECT team_memory_change_profile(%(team)s, %(person)s, %(profile)s) AS changed",
            {"team": team_id, "person": person_id, "profile": profile},
        )
        return row is not None and row["changed"] is True

    def has_list(self) -> bool:
        # The reading has no table. Looking for a function needs no privilege either, so every
        # login gets the same answer. An Organization instance never has the reading, and `declare`
        # would not give it: only a Team instance can be outdated.
        outdated = self._one(
            "SELECT 1 WHERE to_regclass('team_memory_members') IS NOT NULL"
            " AND to_regprocedure('team_memory_lists_request(uuid)') IS NULL"
        )
        return outdated is None

    def list_approved_memories(
        self, person_id: str, tenant_id: str, team_id: str, importance: list[str]
    ) -> tuple[int, list[ApprovedMemory]]:
        # The policies let some people read more requests, so the query itself says what enters.
        # One statement, so the total, the memories, their decisions and keys and the membership
        # that lets the person read them are of the same moment.
        #
        # As in `team_memory_lists_request`, the memory is found by the primary key alone and
        # OFFSET 0 keeps the other conditions out of the search. Without statistics, PostgreSQL
        # would compare each request with every memory of the team. Each key is read once: the
        # policy that shows it may go through all the requests of the machine.
        row = self._one(
            "WITH approved AS (SELECT DISTINCT ON (stored.id) r.request_id, r.request_hash,"
            " r.received_at, r.request, r.machine_id,"
            " d.status, d.person_id, d.decided_at, d.reason, d.evidence"
            " FROM team_memory_requests r JOIN team_memory_decisions d USING (request_id)"
            " CROSS JOIN LATERAL (SELECT s.id, s.team_id, s.record FROM team_memory_records s"
            " WHERE s.tenant_id = r.tenant_id AND s.id = r.request #>> '{payload,id}'"
            " OFFSET 0) AS stored"
            " WHERE r.tenant_id = %(tenant)s AND r.team_id = %(team)s"
            " AND r.request ->> 'operation' IN ('memory.submit', 'memory.write')"
            " AND r.request #>> '{payload,importance}' = ANY(%(importance)s::text[])"
            " AND d.status = 'approved'"
            " AND stored.team_id = r.team_id AND stored.record = r.request -> 'payload'"
            f" ORDER BY stored.id, {_NEWEST_APPROVAL}),"
            f" listed AS (SELECT * FROM approved ORDER BY {_NEWEST_APPROVAL} LIMIT %(limit)s),"
            " keys AS MATERIALIZED (SELECT machine_id, (SELECT k.declaration ->> 'public_key'"
            " FROM team_memory_machines k WHERE k.machine_id = signers.machine_id) AS public_key"
            " FROM (SELECT DISTINCT machine_id FROM listed) AS signers)"
            " SELECT EXISTS (SELECT 1 FROM team_memory_members WHERE active"
            " AND person_id = %(person)s AND team_id = %(team)s) AS reads,"
            " (SELECT count(*) FROM approved) AS total,"
            " ARRAY(SELECT jsonb_build_object("
            f"'request_hash', request_hash, 'received_at', {_utc('received_at')},"
            f" 'status', status, 'request', request, 'decision', {_DECISION},"
            " 'public_key', public_key)"
            f" FROM listed JOIN keys USING (machine_id) ORDER BY {_NEWEST_APPROVAL}) AS memories",
            {
                "person": person_id,
                "tenant": tenant_id,
                "team": team_id,
                "importance": importance,
                "limit": MAX_LISTED,
            },
        )
        if row is None or not row["reads"]:
            raise ValueError("memory.access.forbidden")
        return row["total"], [ApprovedMemory(**memory) for memory in row["memories"]]


class PostgresMachineRegistry(_IdentityInstance):
    """The Team instance for who operates it: `MachineRegistry`. Each change is a transaction."""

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
