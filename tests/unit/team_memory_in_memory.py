"""Instâncias do Time e da Organização em memória, só para os testes (RM-121 F2 a F6a).

As bases não filtram a leitura nem a gravação por login, ao contrário do PostgreSQL com regra por
linha. Assim o teste mostra que a recusa vem do serviço.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager

from orkmind.core.team_identity_access import (
    MAX_LISTED,
    ApprovedMemory,
    Decision,
    MachineOwner,
    MemoryRequest,
    RegisteredMachine,
)
from orkmind.core.team_memory import IMPORTANCES, validate_catalog, validate_record
from orkmind.core.team_memory_access import InstanceDeclaration


def _catalog_order(item: dict) -> tuple[str, str]:
    return (item["kind"], item["id"])


def _record_order(record: dict) -> tuple[int, str]:
    """A mesma ordem do TeamMemoryStore: `mandatory` primeiro, depois o id."""
    return (-IMPORTANCES.index(record["importance"]), record["id"])


class InMemoryDatabase:
    """O que as duas bases têm em comum: a declaração e as pessoas."""

    def __init__(self, declaration: InstanceDeclaration | None = None):
        self.declaration = declaration
        self.logins: dict[str, str] = {}
        self.active_people: set[str] = set()

    def add_person(self, login: str, person_id: str) -> None:
        self.logins[login] = person_id
        self.active_people.add(person_id)

    def deactivate_person(self, person_id: str) -> None:
        self.active_people.discard(person_id)


class InMemoryInstance:
    """Uma base vista pela conexão de um login."""

    def __init__(self, database: InMemoryDatabase, login: str):
        self._database = database
        self._login = login

    def declaration(self) -> InstanceDeclaration | None:
        return self._database.declaration

    def active_person(self) -> str | None:
        person_id = self._database.logins.get(self._login)
        return person_id if person_id in self._database.active_people else None


class InMemoryTeamDatabase(InMemoryDatabase):
    """Uma base do Time, com as operações que a F2 dá a quem a opera."""

    def __init__(self, declaration: InstanceDeclaration | None = None):
        super().__init__(declaration)
        self.catalog: list[dict] = []
        self.records: dict[str, dict] = {}
        self.members: dict[tuple[str, str], str] = {}
        self.operators: set[str] = set()
        self.machines: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}
        # A revisão: se `declare` já a deu, a data de cada pedido, as decisões e a hora da base.
        self.has_review = True
        # Se `declare` já deu a leitura das memórias que valem.
        self.has_list = True
        self.received_at: dict[str, str] = {}
        self.decisions: dict[str, tuple[Decision, str]] = {}
        self.now = "2026-12-29T12:00:05Z"
        self.in_review: set[str] = set()

    def put_catalog(self, items: list[dict]) -> None:
        self.catalog = validate_catalog(items)

    def put_record(self, record: dict) -> None:
        valid = validate_record(record, self.catalog)
        self.records[valid["id"]] = valid

    def remove_record(self, record_id: str) -> None:
        del self.records[record_id]

    def add_member(self, person_id: str, team_id: str, profile: str) -> None:
        self.members[(person_id, team_id)] = profile

    def revoke_member(self, person_id: str, team_id: str) -> None:
        del self.members[(person_id, team_id)]

    def put_machine(self, declaration: dict) -> None:
        self.machines[declaration["machine_id"]] = {
            "declaration": copy.deepcopy(declaration),
            "active": True,
        }

    def revoke_machine(self, machine_id: str) -> None:
        self.machines[machine_id]["active"] = False

    def connect(self, login: str) -> InMemoryTeamInstance:
        return InMemoryTeamInstance(self, login)


class InMemoryTeamInstance(InMemoryInstance):
    """A base do Time vista por um login. `reads` guarda as leituras de catálogo e registro."""

    _database: InMemoryTeamDatabase

    def __init__(self, database: InMemoryTeamDatabase, login: str):
        super().__init__(database, login)
        self.reads: list[str] = []

    @contextmanager
    def consistent_read(self):
        """Toda leitura de dentro do bloco vê a base como ela estava na entrada."""
        current = self._database
        self._database = copy.deepcopy(current)
        try:
            yield
        finally:
            self._database = current

    def sees_every_row(self) -> bool:
        return self._login in self._database.operators

    def active_profile(self, person_id: str, team_id: str) -> str | None:
        return self._database.members.get((person_id, team_id))

    def list_catalog(self, tenant_id: str) -> list[dict]:
        self.reads.append("catalog")
        items = [i for i in self._database.catalog if i["tenant_id"] == tenant_id]
        return copy.deepcopy(sorted(items, key=_catalog_order))

    def list_records(
        self, tenant_id: str, team_id: str, importance: list[str] | None = None
    ) -> list[dict]:
        self.reads.append("records")
        wanted = IMPORTANCES if importance is None else importance
        found = [
            r
            for r in self._database.records.values()
            if (r["tenant_id"], r["team_id"]) == (tenant_id, team_id) and r["importance"] in wanted
        ]
        return copy.deepcopy(sorted(found, key=_record_order))

    def get_record(self, tenant_id: str, team_id: str, record_id: str) -> dict | None:
        self.reads.append("record")
        record = self._database.records.get(record_id)
        if record is None or (record["tenant_id"], record["team_id"]) != (tenant_id, team_id):
            return None
        return copy.deepcopy(record)

    def machine(self, person_id: str, machine_id: str) -> RegisteredMachine | None:
        found = self._database.machines.get(machine_id)
        if found is None or found["declaration"]["person_id"] != person_id:
            return None
        return RegisteredMachine(found["declaration"]["public_key"], found["active"])

    def request_exists(self, request_id: str) -> bool:
        return request_id in self._database.requests

    def received_hash(self, person_id: str, request_id: str) -> str | None:
        stored = self._database.requests.get(request_id)
        if stored is None or stored["request"]["person_id"] != person_id:
            return None
        return stored["request_hash"]

    def store_request(self, request: dict, request_hash: str) -> bool:
        if request["request_id"] in self._database.requests:
            return False
        self._database.requests[request["request_id"]] = {
            "request": copy.deepcopy(request),
            "request_hash": request_hash,
        }
        self._database.received_at[request["request_id"]] = self._database.now
        return True

    def has_review(self) -> bool:
        return self._database.has_review

    @contextmanager
    def review_transaction(self, request_id: str):
        database = self._database
        written = ("requests", "received_at", "decisions", "records", "members")
        previous = {name: copy.deepcopy(getattr(database, name)) for name in written}
        assert request_id not in database.in_review
        database.in_review.add(request_id)
        try:
            yield
        except BaseException:
            vars(database).update(previous)
            raise
        finally:
            database.in_review.remove(request_id)

    def _memory_requests(self, person_id: str, team_id: str, profile: str) -> list[MemoryRequest]:
        """Os pedidos de memória do time, do mais antigo para o mais novo, de qualquer pessoa."""
        database = self._database
        if person_id not in database.active_people or profile != self.active_profile(
            person_id, team_id
        ):
            raise ValueError("memory.access.forbidden")
        found = []
        for request_id, stored in database.requests.items():
            request = stored["request"]
            if request["team_id"] != team_id or request["operation"] not in (
                "memory.submit",
                "memory.write",
            ):
                continue
            status, answered = "pending", None
            if request_id in database.decisions:
                decision, decided_at = database.decisions[request_id]
                status = decision.status
                answered = {
                    "person_id": decision.person_id,
                    "decided_at": decided_at,
                    "reason": decision.reason,
                    "evidence": decision.evidence,
                }
            received_at = database.received_at[request_id]
            found.append(
                MemoryRequest(stored["request_hash"], received_at, status, request, answered)
            )
        return copy.deepcopy(
            sorted(found, key=lambda stored: (stored.received_at, stored.request["request_id"]))
        )

    def list_memory_requests(
        self, person_id: str, team_id: str, profile: str, scope: str
    ) -> tuple[int, list[MemoryRequest]]:
        found = self._memory_requests(person_id, team_id, profile)
        if scope == "team":
            found = [stored for stored in found if stored.status == "pending"]
        else:
            found = [s for s in reversed(found) if s.request["person_id"] == person_id]
        for stored in found:
            del stored.request["payload"]["content"]
        return len(found), found[:MAX_LISTED]

    def find_memory_requests(
        self, person_id: str, team_id: str, profile: str, request_hash: str
    ) -> list[MemoryRequest]:
        found = self._memory_requests(person_id, team_id, profile)
        return [stored for stored in found if stored.request_hash == request_hash]

    def has_list(self) -> bool:
        return self._database.has_list

    def list_approved_memories(
        self, person_id: str, tenant_id: str, team_id: str, importance: list[str]
    ) -> tuple[int, list[ApprovedMemory]]:
        self.reads.append("records")
        profile = self.active_profile(person_id, team_id)
        if profile is None:
            raise ValueError("memory.access.forbidden")
        approved = [
            stored
            for stored in self._memory_requests(person_id, team_id, profile)
            if stored.status == "approved" and stored.request["tenant_id"] == tenant_id
        ]
        # A aprovação mais nova primeiro. No mesmo segundo, o hash e depois o `request_id`.
        approved.sort(key=lambda stored: (stored.request_hash, stored.request["request_id"]))
        approved.sort(key=lambda stored: stored.decision["decided_at"], reverse=True)
        found: dict[str, ApprovedMemory] = {}
        for stored in approved:
            record = stored.request["payload"]
            if (
                record == self._database.records.get(record.get("id"))
                and record["team_id"] == team_id
                and record["importance"] in importance
                and record["id"] not in found
            ):
                machine = self._database.machines[stored.request["machine_id"]]
                found[record["id"]] = ApprovedMemory(
                    **vars(stored), public_key=machine["declaration"]["public_key"]
                )
        return len(found), list(found.values())[:MAX_LISTED]

    def _write_review(self) -> None:
        assert self._database.in_review, "gravação fora da transação da revisão"

    def store_decision(self, decision: Decision) -> bool:
        self._write_review()
        if decision.request_id in self._database.decisions:
            return False
        self._database.decisions[decision.request_id] = (
            copy.deepcopy(decision),
            self._database.now,
        )
        return True

    def record_exists(self, record_id: str) -> bool:
        return record_id in self._database.records

    def store_record(self, record: dict) -> bool:
        self._write_review()
        if record["id"] in self._database.records:
            return False
        self._database.records[record["id"]] = copy.deepcopy(record)
        return True

    def change_profile(self, team_id: str, person_id: str, profile: str) -> bool:
        self._write_review()
        if person_id not in self._database.active_people or not self.active_profile(
            person_id, team_id
        ):
            return False
        self._database.add_member(person_id, team_id, profile)
        return True

    def operates(self) -> bool:
        return self._login in self._database.operators

    def person_is_active(self, person_id: str) -> bool:
        return person_id in self._database.active_people

    def machine_owner(self, machine_id: str) -> MachineOwner | None:
        found = self._database.machines.get(machine_id)
        if found is None:
            return None
        return MachineOwner(found["declaration"]["person_id"], found["active"])

    def store_machine(self, registration: dict) -> bool:
        machine = registration["machine"]
        if machine["machine_id"] in self._database.machines:
            return False
        self._database.put_machine(machine)
        evidence = copy.deepcopy(registration["evidence"])
        self._database.machines[machine["machine_id"]]["evidence"] = evidence
        return True

    def store_revocation(self, machine_id: str) -> bool:
        if not self._database.machines[machine_id]["active"]:
            return False
        self._database.revoke_machine(machine_id)
        return True


class InMemoryOrganizationDatabase(InMemoryDatabase):
    """Uma base da Organização: o índice e o catálogo de cada time, com o time na chave."""

    def __init__(self, declaration: InstanceDeclaration | None = None):
        super().__init__(declaration)
        self.entries: dict[tuple[str, str, str], dict] = {}
        self.catalog: dict[tuple[str, str, str, str], dict] = {}
        self.publishers: set[tuple[str, str, str]] = set()
        self.locked: set[tuple[str, str]] = set()

    def add_publisher(self, login: str, tenant_id: str, team_id: str) -> None:
        self.publishers.add((login, tenant_id, team_id))

    def revoke_publisher(self, login: str, tenant_id: str, team_id: str) -> None:
        self.publishers.remove((login, tenant_id, team_id))

    def connect(self, login: str) -> InMemoryOrganizationInstance:
        return InMemoryOrganizationInstance(self, login)


class InMemoryOrganizationInstance(InMemoryInstance):
    """A base da Organização vista por um login. `reads` e `writes` guardam o que ele pediu."""

    _database: InMemoryOrganizationDatabase

    def __init__(self, database: InMemoryOrganizationDatabase, login: str):
        super().__init__(database, login)
        self.reads: list[str] = []
        self.writes: list[str] = []

    @contextmanager
    def publication(self, tenant_id: str, team_id: str):
        database = self._database
        previous = (copy.deepcopy(database.entries), copy.deepcopy(database.catalog))
        assert (tenant_id, team_id) not in database.locked
        database.locked.add((tenant_id, team_id))
        try:
            yield
        except BaseException:
            database.entries, database.catalog = previous
            raise
        finally:
            database.locked.remove((tenant_id, team_id))

    def may_publish(self, tenant_id: str, team_id: str) -> bool:
        return (self._login, tenant_id, team_id) in self._database.publishers

    def list_index(self, tenant_id: str, team_id: str | None = None) -> list[dict]:
        self.reads.append("index")
        groups: dict[str, dict] = {}
        database = self._database
        for name, stored in (("catalog", database.catalog), ("entries", database.entries)):
            for (tenant, team, *_), value in stored.items():
                if tenant == tenant_id and team_id in (None, team):
                    empty = {"team_id": team, "catalog": [], "entries": []}
                    groups.setdefault(team, empty)[name].append(copy.deepcopy(value))
        for group in groups.values():
            group["catalog"].sort(key=_catalog_order)
            group["entries"].sort(key=_record_order)
        return [groups[team] for team in sorted(groups)]

    def _write(self, name: str, tenant_id: str, team_id: str) -> None:
        assert (tenant_id, team_id) in self._database.locked, "gravação fora da publicação"
        self.writes.append(name)

    def put_index_catalog(self, tenant_id: str, team_id: str, items: list[dict]) -> None:
        self._write("put_catalog", tenant_id, team_id)
        for item in copy.deepcopy(items):
            self._database.catalog[(tenant_id, team_id, item["kind"], item["id"])] = item

    def put_index_entries(self, tenant_id: str, team_id: str, entries: list[dict]) -> None:
        self._write("put_entries", tenant_id, team_id)
        for entry in copy.deepcopy(entries):
            self._database.entries[(tenant_id, team_id, entry["id"])] = entry

    def delete_index_entries(self, tenant_id: str, team_id: str, ids: list[str]) -> None:
        self._write("delete_entries", tenant_id, team_id)
        for entry_id in ids:
            del self._database.entries[(tenant_id, team_id, entry_id)]

    def delete_index_catalog(
        self, tenant_id: str, team_id: str, keys: list[tuple[str, str]]
    ) -> None:
        self._write("delete_catalog", tenant_id, team_id)
        for kind, item_id in keys:
            del self._database.catalog[(tenant_id, team_id, kind, item_id)]
