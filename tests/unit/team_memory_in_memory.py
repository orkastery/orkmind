"""Instância do Time em memória, só para os testes (RM-121 F2, decisão D8 do PLAN).

A base não filtra a leitura por pessoa, ao contrário do PostgreSQL com regra por linha. Assim o
teste mostra que a recusa vem do serviço.
"""

from __future__ import annotations

import copy

from orkmind.core.team_memory import IMPORTANCES, validate_catalog, validate_record
from orkmind.core.team_memory_access import InstanceDeclaration


class InMemoryTeamDatabase:
    """Uma base do Time, com as operações que a F2 dá a quem a opera."""

    def __init__(self, declaration: InstanceDeclaration | None = None):
        self.declaration = declaration
        self.catalog: list[dict] = []
        self.records: dict[str, dict] = {}
        self.logins: dict[str, str] = {}
        self.active_people: set[str] = set()
        self.members: dict[tuple[str, str], str] = {}

    def put_catalog(self, items: list[dict]) -> None:
        self.catalog = validate_catalog(items)

    def put_record(self, record: dict) -> None:
        valid = validate_record(record, self.catalog)
        self.records[valid["id"]] = valid

    def add_person(self, login: str, person_id: str) -> None:
        self.logins[login] = person_id
        self.active_people.add(person_id)

    def deactivate_person(self, person_id: str) -> None:
        self.active_people.discard(person_id)

    def add_member(self, person_id: str, team_id: str, profile: str) -> None:
        self.members[(person_id, team_id)] = profile

    def revoke_member(self, person_id: str, team_id: str) -> None:
        del self.members[(person_id, team_id)]

    def connect(self, login: str) -> InMemoryTeamInstance:
        return InMemoryTeamInstance(self, login)


class InMemoryTeamInstance:
    """A base vista pela conexão de um login. `reads` guarda as leituras de catálogo e registro."""

    def __init__(self, database: InMemoryTeamDatabase, login: str):
        self._database = database
        self._login = login
        self.reads: list[str] = []

    def declaration(self) -> InstanceDeclaration | None:
        return self._database.declaration

    def active_person(self) -> str | None:
        person_id = self._database.logins.get(self._login)
        return person_id if person_id in self._database.active_people else None

    def active_profile(self, person_id: str, team_id: str) -> str | None:
        return self._database.members.get((person_id, team_id))

    def list_catalog(self, tenant_id: str) -> list[dict]:
        self.reads.append("catalog")
        items = [i for i in self._database.catalog if i["tenant_id"] == tenant_id]
        return copy.deepcopy(sorted(items, key=lambda i: (i["kind"], i["id"])))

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
        # A mesma ordem do TeamMemoryStore: `mandatory` primeiro, depois o id.
        found.sort(key=lambda r: (-IMPORTANCES.index(r["importance"]), r["id"]))
        return copy.deepcopy(found)

    def get_record(self, tenant_id: str, team_id: str, record_id: str) -> dict | None:
        self.reads.append("record")
        record = self._database.records.get(record_id)
        if record is None or (record["tenant_id"], record["team_id"]) != (tenant_id, team_id):
            return None
        return copy.deepcopy(record)
