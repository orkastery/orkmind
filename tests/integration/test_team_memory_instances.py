"""RM-121 F2 (orkastery): as instâncias da memória do time no PostgreSQL.

O que só o banco prova: a regra por linha, as permissões de cada login e o cadastro. As regras do
serviço, iguais nas duas versões, ficam em `tests/unit/test_team_memory_instances.py`.
"""

import json
from pathlib import Path

import pytest
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    InstanceDeclaration,
    list_team_records,
    open_team_record,
    require_instance,
)
from orkmind.store.team_memory import TeamMemoryStore
from orkmind.store.team_memory_instance import (
    InstanceOperations,
    PostgresTeamInstance,
    TeamOperations,
)
from tests.integration.team_memory_databases import disposable_databases

pytestmark = pytest.mark.integration

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text(
        encoding="utf-8"
    )
)
TENANT = "synthetic"
TEAM_A = "team-example"
TEAM_B = "team-other"
CATALOG = [
    *CORPUS["catalog"],
    {
        "schema": "orkmind.team-memory-catalog-item/v1",
        "tenant_id": TENANT,
        "id": TEAM_B,
        "kind": "team",
        "title": "Other team",
    },
]
RECORD_A = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")
RECORD_B = {
    **RECORD_A,
    "id": "mem-other",
    "team_id": TEAM_B,
    "content": "The other team keeps this content.",
}
TEAM_TABLES = (
    "team_memory_instance",
    "team_memory_people",
    "team_memory_members",
    "team_memory_catalog",
    "team_memory_records",
)


class TeamDatabase:
    """Uma base do Time declarada, com um membro em cada time e uma pessoa sem time."""

    def __init__(self, databases):
        self.databases = databases
        self.operator = databases.login("operator")
        self.name = databases.database("team", self.operator)
        self.connection = databases.connect(self.name, self.operator)
        self.operations = TeamOperations(self.connection, TENANT)
        assert self.operations.declare() == "criado"
        store = TeamMemoryStore(self.connection)
        store.put_catalog(CATALOG)
        for record in (RECORD_A, RECORD_B):
            store.put_record(record)
        self.logins = {name: databases.login(name) for name in ("a", "b", "teamless", "unknown")}
        for name in ("a", "b", "teamless"):
            assert self.operations.add_person(self.logins[name], f"person-{name}") == "criado"
        assert self.operations.add_member("person-a", TEAM_A, "builder") == "criado"
        assert self.operations.add_member("person-b", TEAM_B, "leadership") == "criado"

    def connect(self, name):
        return self.databases.connect(self.name, self.logins[name])

    def grant(self, privilege, name):
        """Dá permissão nas tabelas além do que o cadastro dá, para sobrar só a regra por linha."""
        for table in TEAM_TABLES:
            self.connection.execute(f'GRANT {privilege} ON {table} TO "{self.logins[name]}"')


@pytest.fixture
def databases():
    with disposable_databases() as created:
        yield created


@pytest.fixture
def team(databases):
    return TeamDatabase(databases)


def refused(reason, call, *args):
    with pytest.raises(ValueError) as caught:
        call(*args)
    assert str(caught.value) == reason


def assert_forbidden(connection, team_id=TEAM_A):
    instance = PostgresTeamInstance(connection)
    refused("memory.access.forbidden", list_team_records, instance, TENANT, team_id)
    for record_id in (RECORD_A["id"], RECORD_B["id"], "mem-missing"):
        refused("memory.access.forbidden", open_team_record, instance, TENANT, team_id, record_id)


def visible(connection, table, column):
    rows = connection.execute(f"SELECT {column} AS value FROM {table}").fetchall()
    return sorted(row["value"] if isinstance(row, dict) else row[0] for row in rows)


def nothing_visible(connection):
    return all(visible(connection, table, "1") == [] for table in TEAM_TABLES[1:])


# Teste com banco 1.
def test_direct_select_returns_only_the_teams_of_an_active_member(team):
    for name in ("teamless", "unknown"):
        team.grant("SELECT", name)
    teamless = team.connect("teamless")
    assert visible(teamless, "team_memory_people", "person_id") == ["person-teamless"]
    for table in TEAM_TABLES[2:]:
        assert visible(teamless, table, "1") == []
    assert nothing_visible(team.connect("unknown"))

    for name, record in (("a", RECORD_A), ("b", RECORD_B)):
        member = team.connect(name)
        assert visible(member, "team_memory_records", "id") == [record["id"]]
        assert visible(member, "team_memory_people", "person_id") == [f"person-{name}"]
        assert visible(member, "team_memory_members", "team_id") == [record["team_id"]]
        assert len(visible(member, "team_memory_catalog", "id")) == len(CATALOG)

    # A mesma conexão deixa de ver as linhas na consulta seguinte à revogação.
    member = team.connect("a")
    assert visible(member, "team_memory_records", "id") == [RECORD_A["id"]]
    assert team.operations.revoke_member("person-a", TEAM_A) == "atualizado"
    for table in TEAM_TABLES[2:]:
        assert visible(member, table, "1") == []


def test_records_of_another_tenant_stay_hidden(team):
    team.connection.execute(
        "INSERT INTO team_memory_records (tenant_id, id, team_id, importance, record, content_hash)"
        " VALUES ('another', 'mem-another', %s, 'low', %s, 'hash')",
        (TEAM_A, Jsonb({})),
    )
    assert visible(team.connect("a"), "team_memory_records", "id") == [RECORD_A["id"]]


# Teste com banco 2.
@pytest.mark.parametrize("granted", [False, True], ids=["as registered", "with ALL granted"])
def test_member_writes_neither_records_nor_memberships(team, granted):
    if granted:
        team.grant("ALL", "a")
    member = team.connect("a")
    inserts = (
        "INSERT INTO team_memory_records (tenant_id, id, team_id, importance, record, content_hash)"
        f" VALUES ('{TENANT}', 'mem-new', '{TEAM_A}', 'low', '{{}}', 'hash')",
        "INSERT INTO team_memory_catalog (tenant_id, kind, id, item)"
        f" VALUES ('{TENANT}', 'team', 'team-new', '{{}}')",
        "INSERT INTO team_memory_members (person_id, team_id, profile)"
        f" VALUES ('person-a', '{TEAM_B}', 'reader')",
        "INSERT INTO team_memory_people (person_id, login) VALUES ('person-new', 'new')",
        f"INSERT INTO team_memory_instance (singleton, kind, tenant_id)"
        f" VALUES (true, 'team', '{TENANT}') ON CONFLICT DO NOTHING",
    )
    changes = (
        "UPDATE team_memory_records SET importance = 'low'",
        "UPDATE team_memory_catalog SET kind = 'team'",
        f"UPDATE team_memory_members SET team_id = '{TEAM_B}'",
        "UPDATE team_memory_people SET person_id = 'person-b'",
        "UPDATE team_memory_instance SET tenant_id = 'another'",
        *(f"DELETE FROM {table}" for table in TEAM_TABLES),
    )
    before = [
        team.connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
        for table in TEAM_TABLES
    ]
    for statement in inserts:
        with pytest.raises(InsufficientPrivilege):
            member.execute(statement)
    for statement in changes:
        if granted:
            # Sem regra de gravação, o PostgreSQL não acha linha para alterar.
            assert member.execute(statement).rowcount == 0
        else:
            with pytest.raises(InsufficientPrivilege):
                member.execute(statement)
    after = [
        team.connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
        for table in TEAM_TABLES
    ]
    assert after == before


def test_member_does_not_operate_the_instance(team):
    operations = TeamOperations(team.connect("a"), TENANT)
    forbidden = "memory.access.forbidden"
    refused(forbidden, operations.add_member, "person-a", TEAM_B, "reader")
    refused(forbidden, operations.add_person, team.logins["unknown"], "person-new")
    refused(forbidden, operations.deactivate_person, "person-a")
    refused(forbidden, operations.revoke_member, "person-a", TEAM_A)


def test_only_active_member_opens_content(team):
    member = PostgresTeamInstance(team.connect("a"))
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A
    refused("memory.record.not-found", open_team_record, member, TENANT, TEAM_A, RECORD_B["id"])
    catalog, records = list_team_records(member, TENANT, TEAM_A)
    assert len(catalog) == len(CATALOG)
    assert records == [RECORD_A]

    assert_forbidden(team.connect("unknown"))
    assert_forbidden(team.connect("teamless"))
    assert_forbidden(team.connect("b"))
    assert_forbidden(member.connection, TEAM_B)

    assert team.operations.revoke_member("person-a", TEAM_A) == "atualizado"
    assert team.operations.revoke_member("person-a", TEAM_A) == "igual"
    assert_forbidden(member.connection)
    assert team.operations.add_member("person-a", TEAM_A, "reader") == "atualizado"
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A


def test_deactivated_person_stops_reading_at_the_next_call(team):
    member = PostgresTeamInstance(team.connect("a"))
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A
    assert team.operations.deactivate_person("person-a") == "atualizado"
    assert team.operations.deactivate_person("person-a") == "igual"
    assert_forbidden(member.connection)
    assert nothing_visible(member.connection)

    assert team.operations.add_person(team.logins["a"], "person-a") == "atualizado"
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A


def test_operations_are_idempotent_and_refuse_unknown_arguments(team):
    operations, invalid = team.operations, "memory.query.invalid"
    assert operations.add_person(team.logins["a"], "person-a") == "igual"
    assert operations.add_member("person-a", TEAM_A, "builder") == "igual"
    assert operations.add_member("person-a", TEAM_A, "architect") == "atualizado"

    # O login de uma pessoa não passa para outra, nem o vínculo dela para outro login.
    refused(invalid, operations.add_person, team.logins["a"], "person-new")
    refused(invalid, operations.add_person, team.logins["unknown"], "person-a")
    refused(invalid, operations.add_person, "okm_test_missing", "person-new")
    refused(invalid, operations.add_person, team.logins["unknown"], "not an identifier")
    refused(invalid, operations.add_member, "person-missing", TEAM_A, "builder")
    refused(invalid, operations.add_member, "person-a", TEAM_A, "owner")
    refused(invalid, operations.add_member, "person-a", "", "builder")
    refused(invalid, operations.revoke_member, "person-a", TEAM_B)
    refused(invalid, operations.deactivate_person, "person-missing")


# Teste com banco 9, para o vínculo.
@pytest.mark.parametrize(
    ("attributes", "role"),
    [
        ("SUPERUSER", None),
        ("BYPASSRLS", None),
        ("NOINHERIT", "operator"),
        ("INHERIT", "operator"),
        ("NOINHERIT", "bypass"),
    ],
    ids=["superuser", "bypassrls", "owner without inherit", "owner", "bypassrls by role"],
)
def test_login_outside_row_security_is_not_registered(team, databases, attributes, role):
    unrestricted, operations = "memory.login.unrestricted", team.operations
    roles = {"operator": team.operator, "bypass": databases.login("bypass", "BYPASSRLS")}
    login = databases.login("candidate", attributes)
    if role:
        databases.admin("GRANT {} TO {}", roles[role], login)
    refused(unrestricted, operations.add_person, login, "person-candidate")

    # O login que muda depois do cadastro é recusado no vínculo.
    later = databases.login("later", "NOINHERIT" if role else "")
    assert operations.add_person(later, "person-later") == "criado"
    if role:
        databases.admin("GRANT {} TO {}", roles[role], later)
    else:
        databases.admin(f"ALTER ROLE {{}} {attributes}", later)
    refused(unrestricted, operations.add_member, "person-later", TEAM_A, "builder")

    people = visible(team.connection, "team_memory_people", "person_id")
    assert people == ["person-a", "person-b", "person-later", "person-teamless"]
    assert visible(team.connection, "team_memory_members", "person_id") == ["person-a", "person-b"]


def test_operator_login_is_not_registered_as_a_member(team):
    refused(
        "memory.login.unrestricted", team.operations.add_person, team.operator, "person-operator"
    )


class OtherKindOperations(InstanceOperations):
    """O que os dois tipos têm em comum, declarado como Organização."""

    kind = ORGANIZATION
    scripts = ("team_memory_instance_v1.sql",)
    tables = ("team_memory_instance", "team_memory_people")
    tenant_tables = ()


def test_declaration_is_kept_and_required(team, databases):
    assert team.operations.declare() == "igual"
    refused("memory.instance.conflict", TeamOperations(team.connection, "another").declare)
    refused("memory.instance.conflict", OtherKindOperations(team.connection, TENANT).declare)
    member = PostgresTeamInstance(team.connect("a"))
    assert member.declaration() == InstanceDeclaration(TEAM, TENANT)
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A

    add_person = (team.logins["unknown"], "person-new")
    other_tenant = TeamOperations(team.connection, "another")
    refused("memory.instance.tenant-mismatch", other_tenant.add_person, *add_person)

    connection = databases.connect(databases.database("empty", team.operator), team.operator)
    empty = TeamOperations(connection, TENANT)
    refused("memory.instance.undeclared", empty.add_person, *add_person)
    refused("memory.instance.undeclared", require_instance, empty, TEAM, TENANT)

    # Declaração e pessoas valem para os dois tipos; o vínculo com um time, só para o Time.
    organization = OtherKindOperations(connection, TENANT)
    assert organization.declare() == "criado"
    assert organization.add_person(*add_person) == "criado"
    refused("memory.instance.kind-mismatch", empty.add_member, "person-new", TEAM_A, "reader")


def test_declaration_over_the_records_of_the_previous_version(databases):
    operator, reader = databases.login("operator"), databases.login("reader")
    connection = databases.connect(databases.database("previous", operator), operator)
    store = TeamMemoryStore(connection)
    store.initialize()
    store.put_catalog(CATALOG)
    store.put_record(RECORD_A)
    connection.execute(f'GRANT SELECT ON team_memory_records TO "{reader}"')
    direct = databases.connect(connection.info.dbname, reader)
    assert visible(direct, "team_memory_records", "id") == [RECORD_A["id"]]

    # A recusa desfaz também as tabelas novas e a regra por linha.
    refused("memory.instance.conflict", TeamOperations(connection, "another").declare)
    assert TeamOperations(connection, "another").declaration() is None
    assert visible(direct, "team_memory_records", "id") == [RECORD_A["id"]]

    assert TeamOperations(connection, TENANT).declare() == "criado"
    assert store.list_records(TENANT, TEAM_A) == [RECORD_A]
    # A permissão antiga não basta: a regra consulta tabelas que esse login não lê.
    with pytest.raises(InsufficientPrivilege):
        visible(direct, "team_memory_records", "id")


def test_only_the_operator_sees_every_row(team):
    assert PostgresTeamInstance(team.connection).sees_every_row()
    assert not PostgresTeamInstance(team.connect("a")).sees_every_row()


def test_consistent_read_does_not_see_later_writes(team, databases):
    source = PostgresTeamInstance(databases.connect(team.name, team.operator))
    with source.consistent_read():
        assert source.list_records(TENANT, TEAM_A) == [RECORD_A]
        TeamMemoryStore(team.connection).put_record({**RECORD_A, "id": "mem-later"})
        assert source.list_records(TENANT, TEAM_A) == [RECORD_A]
    assert len(source.list_records(TENANT, TEAM_A)) == 2
