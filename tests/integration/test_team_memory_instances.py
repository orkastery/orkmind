"""RM-121 F2 (orkastery): as instâncias da memória do time no PostgreSQL.

O que só o banco prova: a regra por linha, as permissões de cada login e o cadastro. As regras do
serviço, iguais nas duas versões, ficam em `tests/unit/test_team_memory_instances.py`.
"""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Event

import pytest
from click.testing import CliRunner
from mcp.types import CallToolRequestParams
from psycopg.errors import (
    CheckViolation,
    InsufficientPrivilege,
    LockNotAvailable,
    RaiseException,
    UndefinedTable,
)
from psycopg.types.json import Jsonb

from orkmind.cli.main import cli
from orkmind.core.models import MemoryEntry
from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    InstanceDeclaration,
    list_team_index,
    list_team_records,
    open_team_record,
    require_instance,
)
from orkmind.core.team_memory_index import index_entry_from_record, validate_index_entry
from orkmind.core.team_memory_publish import PublishResult, publish_team_index
from orkmind.mcp import server
from orkmind.mcp.tools import (
    orkmind_team_memory_get,
    orkmind_team_memory_index,
    orkmind_team_memory_list,
)
from orkmind.store.postgres_adapter import PostgresAdapter
from orkmind.store.team_memory import TeamMemoryStore
from orkmind.store.team_memory_instance import PostgresTeamInstance, TeamOperations
from orkmind.store.team_memory_organization import (
    OrganizationOperations,
    PostgresOrganizationInstance,
)
from tests.integration.team_memory_databases import disposable_databases
from tests.unit.test_team_memory_instances import (
    RECORD_A_MANDATORY,
    index_entry,
    organization_database,
    team_database,
)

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
INDEX_TABLES = ("team_memory_index", "team_memory_index_catalog")
ORGANIZATION_TABLES = (
    "team_memory_instance",
    "team_memory_people",
    "team_memory_publishers",
    *INDEX_TABLES,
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


class OrganizationDatabase:
    """Uma base da Organização com um leitor e um login de publicação para cada time.

    Os logins de publicação não são pessoas da instância.
    """

    def __init__(self, databases):
        self.databases = databases
        self.operator = databases.login("org_operator")
        self.name = databases.database("organization", self.operator)
        self.connection = databases.connect(self.name, self.operator)
        self.operations = OrganizationOperations(self.connection, TENANT)
        assert self.operations.declare() == "criado"
        self.logins = {
            name: databases.login(f"org_{name}")
            for name in ("reader", "publisher_a", "publisher_b", "unknown")
        }
        assert self.operations.add_reader(self.logins["reader"], "person-reader") == "criado"
        for name, team_id in (("publisher_a", TEAM_A), ("publisher_b", TEAM_B)):
            assert self.operations.add_publisher(self.logins[name], team_id) == "criado"

    def connect(self, name):
        return self.databases.connect(self.name, self.logins[name])

    def instance(self, name):
        return PostgresOrganizationInstance(self.connect(name))

    def publish(self, team, name="publisher_a", team_id=TEAM_A):
        source = PostgresTeamInstance(team.connection)
        return publish_team_index(source, self.instance(name), TENANT, team_id)

    def rows(self):
        """Tudo o que está no índice, com a data de gravação, lido por quem opera a base."""
        return [
            self.connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4").fetchall()
            for table in INDEX_TABLES
        ]


@pytest.fixture
def databases():
    with disposable_databases() as created:
        yield created


@pytest.fixture
def team(databases):
    return TeamDatabase(databases)


@pytest.fixture
def organization(databases):
    return OrganizationDatabase(databases)


@pytest.fixture(scope="module")
def organization_rules():
    """A conexão de quem opera a base: a regra por linha não vale para ela, só o CHECK."""
    with disposable_databases() as created:
        yield OrganizationDatabase(created).connection


@pytest.fixture
def published(organization, team):
    """A Organização com o índice dos dois times já publicado."""
    first = PublishResult(created=1, updated=0, removed=0, kept=0)
    assert organization.publish(team) == first
    assert organization.publish(team, "publisher_b", TEAM_B) == first
    return organization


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


def test_declaration_is_kept_and_required(team, databases):
    assert team.operations.declare() == "igual"
    refused("memory.instance.conflict", TeamOperations(team.connection, "another").declare)
    refused("memory.instance.conflict", OrganizationOperations(team.connection, TENANT).declare)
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
    organization = OrganizationOperations(connection, TENANT)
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


# Teste com banco 3.
def test_publisher_writes_only_the_index_of_its_team(published):
    before = published.rows()
    publisher = published.connect("publisher_a")
    entry, item = index_entry_from_record({**RECORD_B, "id": "mem-new"}), CATALOG[0]
    new_entry = "INSERT INTO team_memory_index (tenant_id, team_id, id, entry) VALUES (%s,%s,%s,%s)"
    new_item = (
        "INSERT INTO team_memory_index_catalog (tenant_id, team_id, kind, id, item)"
        " VALUES (%s, %s, 'component', %s, %s)"
    )
    component = {**item, "kind": "component", "id": "comp-new"}
    for tenant, team_id in ((TENANT, TEAM_B), ("another", TEAM_A)):
        values = {"tenant_id": tenant, "team_id": team_id}
        with pytest.raises(InsufficientPrivilege):
            publisher.execute(new_entry, (tenant, team_id, "mem-new", Jsonb({**entry, **values})))
        moved = Jsonb({**component, "tenant_id": tenant})
        with pytest.raises(InsufficientPrivilege):
            publisher.execute(new_item, (tenant, team_id, "comp-new", moved))

    for table in INDEX_TABLES:
        assert set(visible(publisher, table, "team_id")) == {TEAM_A}
        # A regra não dá erro na linha de outro time: ela só não é alterada.
        for change in ("UPDATE {} SET updated_at = now()", "DELETE FROM {}"):
            statement = f"{change.format(table)} WHERE team_id = %s"
            assert publisher.execute(statement, (TEAM_B,)).rowcount == 0
        # Nem a linha do próprio time passa para outro.
        with pytest.raises((InsufficientPrivilege, CheckViolation)):
            publisher.execute(f"UPDATE {table} SET team_id = %s", (TEAM_B,))
    for statement in (
        f"INSERT INTO team_memory_publishers (login, team_id) VALUES (session_user, '{TEAM_B}')",
        f"UPDATE team_memory_publishers SET team_id = '{TEAM_B}'",
        "INSERT INTO team_memory_people (person_id, login) VALUES ('person-new', session_user)",
        "UPDATE team_memory_instance SET tenant_id = 'another'",
    ):
        with pytest.raises(InsufficientPrivilege):
            publisher.execute(statement)

    instance = PostgresOrganizationInstance(publisher)
    refused("memory.access.forbidden", list_team_index, instance, TENANT)
    assert published.rows() == before


def test_publication_of_another_team_is_refused(published, team):
    before = published.rows()
    TeamMemoryStore(team.connection).put_record({**RECORD_B, "title": "Changed decision"})
    for name in ("publisher_a", "reader"):
        refused("memory.publish.forbidden", published.publish, team, name, TEAM_B)
    # Login sem cadastro não lê nem a declaração.
    refused("memory.access.forbidden", published.publish, team, "unknown", TEAM_B)
    assert published.rows() == before


# Teste com banco 4.
def test_organization_login_does_not_reach_the_team_tables(published, team):
    for name in ("reader", "publisher_a"):
        inside = published.connect(name)
        for table in TEAM_TABLES[2:]:
            with pytest.raises(UndefinedTable):
                inside.execute(f"SELECT 1 FROM {table}")
        # O mesmo login, na base do Time.
        outside = team.databases.connect(team.name, published.logins[name])
        for table in TEAM_TABLES:
            with pytest.raises(InsufficientPrivilege):
                outside.execute(f"SELECT 1 FROM {table}")
        assert_forbidden(outside)
    stored = json.dumps(published.rows(), default=str)
    assert RECORD_A["title"] in stored
    assert RECORD_A["content"] not in stored and RECORD_B["content"] not in stored


# Teste com banco 6.
def test_publisher_creates_updates_and_removes_the_entries_of_its_team(published, team):
    reader = published.instance("reader")
    [_, group_b] = list_team_index(reader, TENANT)
    before = published.rows()
    assert published.publish(team) == PublishResult(created=0, updated=0, removed=0, kept=1)
    assert published.rows() == before

    store = TeamMemoryStore(team.connection)
    changed = {**RECORD_A, "title": "Changed decision", "layer_tags": RECORD_A["layer_tags"][:1]}
    new = {**changed, "id": "mem-new", "importance": "mandatory"}
    store.put_record(changed)
    store.put_record(new)
    assert published.publish(team) == PublishResult(created=1, updated=1, removed=0, kept=0)
    [group_a, other] = list_team_index(reader, TENANT)
    assert group_a["entries"] == [index_entry_from_record(r) for r in (new, changed)]
    assert [(i["kind"], i["id"]) for i in group_a["catalog"]] == [
        ("platform", "plat-example"),
        ("system", "prod-example"),
        ("team", TEAM_A),
    ]
    assert other == group_b
    assert list_team_index(reader, TENANT, TEAM_A) == [group_a]
    assert list_team_index(reader, TENANT, "team-missing") == []

    renamed = {**CATALOG[0], "title": "New name"}
    store.put_catalog([renamed])
    assert published.publish(team) == PublishResult(created=0, updated=0, removed=0, kept=2)
    assert renamed in list_team_index(reader, TENANT, TEAM_A)[0]["catalog"]

    team.connection.execute("DELETE FROM team_memory_records WHERE team_id = %s", (TEAM_A,))
    assert published.publish(team) == PublishResult(created=0, updated=0, removed=2, kept=0)
    assert list_team_index(reader, TENANT) == [group_b]
    assert visible(published.connection, "team_memory_people", "person_id") == ["person-reader"]


# Teste com banco 7.
@pytest.mark.parametrize("table", INDEX_TABLES)
def test_failure_during_the_writing_keeps_the_previous_index(published, team, table):
    """A última gravação de cada tabela falha depois de outras já terem sido feitas."""
    store = TeamMemoryStore(team.connection)
    store.put_record({**RECORD_A, "id": "mem-new", "layer_tags": RECORD_A["layer_tags"][:1]})
    team.connection.execute("DELETE FROM team_memory_records WHERE id = %s", (RECORD_A["id"],))
    before = published.rows()
    published.connection.execute(
        "CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'provoked failure'; END $$"
    )
    published.connection.execute(
        f"CREATE TRIGGER fail BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION fail()"
    )
    with pytest.raises(RaiseException):
        published.publish(team)
    assert published.rows() == before

    published.connection.execute(f"DROP TRIGGER fail ON {table}")
    assert published.publish(team) == PublishResult(created=1, updated=0, removed=1, kept=0)


def test_reader_sees_the_index_but_no_publisher_and_does_not_write(published):
    before = published.rows()
    reader = published.connect("reader")
    instance = PostgresOrganizationInstance(reader)
    groups = list_team_index(instance, TENANT)
    assert [group["team_id"] for group in groups] == [TEAM_A, TEAM_B]
    assert [e for g in groups for e in g["entries"]] == [
        index_entry_from_record(record) for record in (RECORD_A, RECORD_B)
    ]
    assert visible(reader, "team_memory_publishers", "login") == []
    assert visible(published.connect("publisher_a"), "team_memory_publishers", "team_id") == [
        TEAM_A
    ]
    for table in ORGANIZATION_TABLES:
        with pytest.raises(InsufficientPrivilege):
            reader.execute(f"DELETE FROM {table}")
        # Com a permissão, sobra só a regra por linha, que também não deixa gravar.
        published.connection.execute(f'GRANT ALL ON {table} TO "{published.logins["reader"]}"')
        assert reader.execute(f"DELETE FROM {table}").rowcount == 0
    with pytest.raises(InsufficientPrivilege):
        reader.execute(
            "INSERT INTO team_memory_index (tenant_id, team_id, id, entry)"
            " SELECT tenant_id, team_id, 'mem-new', jsonb_set(entry, '{id}', '\"mem-new\"')"
            " FROM team_memory_index"
        )
    assert published.rows() == before

    assert published.operations.deactivate_person("person-reader") == "atualizado"
    refused("memory.access.forbidden", list_team_index, instance, TENANT)
    for table in ORGANIZATION_TABLES[1:]:
        assert visible(reader, table, "1") == []


def test_revoked_publisher_stops_reading_and_writing(published, team):
    login, operations = published.logins["publisher_a"], published.operations
    publisher = published.connect("publisher_a")
    source = PostgresTeamInstance(team.connection)
    destination = PostgresOrganizationInstance(publisher)
    before = published.rows()

    # A revogação no meio da publicação desfaz o que já foi gravado.
    [group] = destination.list_index(TENANT, TEAM_A)
    changed = [{**group["entries"][0], "title": "Changed decision"}]
    with (
        pytest.raises(ValueError, match="^memory.publish.forbidden$"),
        destination.publication(TENANT, TEAM_A),
    ):
        destination.put_index_entries(TENANT, TEAM_A, changed)
        assert operations.revoke_publisher(login, TEAM_A) == "atualizado"
        destination.delete_index_entries(TENANT, TEAM_A, [RECORD_A["id"]])
    assert published.rows() == before
    assert operations.revoke_publisher(login, TEAM_A) == "igual"

    TeamMemoryStore(team.connection).put_record({**RECORD_A, "title": "Changed decision"})
    refused("memory.publish.forbidden", publish_team_index, source, destination, TENANT, TEAM_A)
    for table in ("team_memory_publishers", *INDEX_TABLES):
        assert visible(publisher, table, "1") == []
    refused("memory.publish.forbidden", destination.put_index_entries, TENANT, TEAM_A, changed)
    assert published.rows() == before

    assert operations.add_publisher(login, TEAM_A) == "atualizado"
    updated = PublishResult(created=0, updated=1, removed=0, kept=0)
    assert publish_team_index(source, destination, TENANT, TEAM_A) == updated


def test_source_opened_by_a_member_is_refused(published, team):
    """Mesmo quem lê o time não vê os outros times nem publica a partir da própria leitura."""
    TeamMemoryStore(team.connection).put_record({**RECORD_A, "title": "Changed decision"})
    before = published.rows()
    source, destination = PostgresTeamInstance(team.connect("a")), published.instance("publisher_a")
    refused(
        "memory.publish.source-forbidden", publish_team_index, source, destination, TENANT, TEAM_A
    )
    assert published.rows() == before


def test_publication_holds_the_lock_of_the_team(published):
    first, second = published.instance("publisher_a"), published.instance("publisher_a")
    second.connection.execute("SET default_transaction_isolation = 'repeatable read'")
    second.connection.execute("SET lock_timeout = '200ms'")
    with first.publication(TENANT, TEAM_A):
        with pytest.raises(LockNotAvailable), second.publication(TENANT, TEAM_A):
            pass
        with second.publication(TENANT, TEAM_B):
            pass
    with second.publication(TENANT, TEAM_A):
        [level] = second.connection.execute("SHOW transaction_isolation").fetchone().values()
        assert level == "read committed"


ENTRY = index_entry_from_record(RECORD_A)
TAG = ENTRY["layer_tags"][0]
FREE_TEXT = "Content sent by mistake."
# Todo caractere que o serviço trata como espaço no título.
WHITE_SPACE = "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace())


@pytest.mark.parametrize(
    "change",
    [
        {"content": FREE_TEXT},
        {"author": RECORD_A["author"]},
        {"content_hash": "0" * 64},
        {"schema": "orkmind.team-memory-record/v1"},
        {"id": "mem-different"},
        {"team_id": TEAM_B},
        {"tenant_id": "another"},
        {"importance": "critical"},
        {"title": ""},
        {"title": " "},
        {"title": WHITE_SPACE},
        {"title": "x" * 161},
        {"title": {"content": FREE_TEXT}},
        {"title": None},
        {"context": None},
        {"context": FREE_TEXT},
        {"context": [ENTRY["context"]]},
        {"context": {"kind": "system"}},
        {"context": {**ENTRY["context"], "kind": "project"}},
        {"context": {**ENTRY["context"], "content": "text"}},
        {"context": {**ENTRY["context"], "id": FREE_TEXT}},
        {"context": {**ENTRY["context"], "id": "x" * 161}},
        {"context": {**ENTRY["context"], "id": {FREE_TEXT: "text"}}},
        {"layer_tags": []},
        {"layer_tags": [TAG, TAG]},
        {"layer_tags": [TAG] * 31},
        {"layer_tags": TAG},
        {"layer_tags": [TAG, FREE_TEXT]},
        {"layer_tags": [TAG, {"layer": "factory"}]},
        {"layer_tags": [TAG, {**TAG, "content": "text"}]},
        {"layer_tags": [TAG, {**TAG, "layer": 1}]},
        {"layer_tags": [{**TAG, "layer": "security"}]},
        {"layer_tags": [TAG, {**TAG, "context": {**TAG["context"], "kind": "project"}}]},
        {"layer_tags": [TAG, {**TAG, "context": {"kind": "system"}}]},
        {"layer_tags": [TAG, {**TAG, "context": {**TAG["context"], "content": "text"}}]},
        {"layer_tags": [TAG, {**TAG, "context": {**TAG["context"], "id": FREE_TEXT}}]},
    ],
    ids=lambda change: json.dumps(change)[:60],
)
def test_database_accepts_only_the_fields_of_the_contract(organization_rules, change):
    write = "INSERT INTO team_memory_index (tenant_id, team_id, id, entry) VALUES (%s, %s, %s, %s)"
    key = (TENANT, TEAM_A, ENTRY["id"])
    with pytest.raises(CheckViolation):
        organization_rules.execute(write, (*key, Jsonb({**ENTRY, **change})))


def test_database_accepts_the_limits_of_the_contract(organization_rules):
    """O banco não recusa o que o contrato aceita."""
    longest = "a" + ":/-._Z9" * 22 + "x" * 5
    assert len(longest) == 160
    ref = {"kind": "environment", "id": longest}
    entry = validate_index_entry(
        {
            **ENTRY,
            "id": longest,
            "title": "ç\n" * 80,
            "context": ref,
            "layer_tags": [
                {"layer": "factory", "context": {**ref, "id": f"env-{n}"}} for n in range(30)
            ],
        }
    )
    organization_rules.execute(
        "INSERT INTO team_memory_index (tenant_id, team_id, id, entry) VALUES (%s, %s, %s, %s)",
        (TENANT, TEAM_A, longest, Jsonb(entry)),
    )


@pytest.mark.parametrize("field", list(ENTRY))
def test_database_requires_every_field_of_the_contract(organization_rules, field):
    write = "INSERT INTO team_memory_index (tenant_id, team_id, id, entry) VALUES (%s, %s, %s, %s)"
    partial = {name: value for name, value in ENTRY.items() if name != field}
    with pytest.raises(CheckViolation):
        organization_rules.execute(write, (TENANT, TEAM_A, ENTRY["id"], Jsonb(partial)))


@pytest.mark.parametrize(
    "change",
    [
        {"content": FREE_TEXT},
        {"schema": "another"},
        {"tenant_id": "another"},
        {"kind": "platform"},
        {"id": "prod-different"},
        {"title": "x" * 161},
        {"title": [FREE_TEXT]},
    ],
    ids=lambda change: json.dumps(change)[:60],
)
def test_database_accepts_only_the_fields_of_a_catalog_item(organization_rules, change):
    item = CATALOG[0]
    with pytest.raises(CheckViolation):
        organization_rules.execute(
            "INSERT INTO team_memory_index_catalog (tenant_id, team_id, kind, id, item)"
            " VALUES (%s, %s, %s, %s, %s)",
            (TENANT, TEAM_A, item["kind"], item["id"], Jsonb({**item, **change})),
        )


# Teste com banco 9, para publicador e leitor.
@pytest.mark.parametrize(
    ("attributes", "role"),
    [
        ("SUPERUSER", None),
        ("BYPASSRLS", None),
        ("NOINHERIT", "operator"),
        ("INHERIT", "operator"),
    ],
    ids=["superuser", "bypassrls", "owner without inherit", "owner"],
)
def test_login_outside_row_security_neither_reads_nor_publishes(
    organization, databases, attributes, role
):
    unrestricted, operations = "memory.login.unrestricted", organization.operations
    login = databases.login("candidate", attributes)
    if role:
        databases.admin("GRANT {} TO {}", organization.operator, login)
    for candidate in (login, organization.operator):
        refused(unrestricted, operations.add_reader, candidate, "person-candidate")
        refused(unrestricted, operations.add_publisher, candidate, TEAM_A)
    people = visible(organization.connection, "team_memory_people", "person_id")
    assert people == ["person-reader"]
    logins = visible(organization.connection, "team_memory_publishers", "login")
    assert logins == sorted(organization.logins[n] for n in ("publisher_a", "publisher_b"))


def test_organization_operations_are_idempotent_and_refuse_unknown_arguments(organization, team):
    operations, logins = organization.operations, organization.logins
    invalid, forbidden = "memory.query.invalid", "memory.access.forbidden"
    assert operations.declare() == "igual"
    assert operations.add_reader(logins["reader"], "person-reader") == "igual"
    assert operations.add_publisher(logins["publisher_a"], TEAM_A) == "igual"
    refused(invalid, operations.add_reader, logins["reader"], "person-new")
    refused(invalid, operations.add_publisher, "okm_test_missing", TEAM_A)
    refused(invalid, operations.add_publisher, logins["publisher_a"], "not an identifier")
    refused(invalid, operations.revoke_publisher, logins["publisher_a"], TEAM_B)

    for name in ("reader", "publisher_a", "unknown"):
        other = OrganizationOperations(organization.connect(name), TENANT)
        refused(forbidden, other.add_publisher, logins[name], TEAM_B)
        refused(forbidden, other.add_reader, logins["unknown"], "person-new")
        refused(forbidden, other.revoke_publisher, logins["publisher_a"], TEAM_A)

    on_team = OrganizationOperations(team.connection, TENANT)
    mismatch = "memory.instance.kind-mismatch"
    refused(mismatch, on_team.add_reader, logins["reader"], "person-reader")
    refused(mismatch, on_team.add_publisher, logins["publisher_a"], TEAM_A)


# Teste com banco 5.
BUILDER = "builder"
ORGANIZATION_OPERATOR = "org-operator"
# Os logins têm os nomes do teste em memória. Os três últimos não têm cadastro nele.
LOGINS = (
    "login-a",
    "login-b",
    "login-teamless",
    "login-reader",
    "login-publisher",
    "login-operator",
    "login-unknown",
    ORGANIZATION_OPERATOR,
    BUILDER,
)
LIST, GET, INDEX = (f"orkmind_team_memory_{name}" for name in ("list", "get", "index"))
OPEN_A = (GET, TEAM_A, RECORD_A["id"])
READINGS = (
    OPEN_A,
    (GET, TEAM_A, RECORD_B["id"]),
    (GET, TEAM_A, "mem-missing"),
    (GET, TEAM_B, RECORD_B["id"]),
    (LIST, TEAM_A),
    (LIST, TEAM_B),
    (INDEX,),
    (INDEX, TEAM_A),
)


class InMemoryInstances:
    """As bases do critério de saída em memória, pelas mesmas funções que as tools chamam."""

    def __init__(self):
        self.team, self.organization = team_database(), organization_database()

    def publish(self, team_id):
        source = self.team.connect("login-operator")
        destination = self.organization.connect("login-publisher")
        return {"state": "ok", **asdict(publish_team_index(source, destination, TENANT, team_id))}

    async def read(self, login, tool, *arguments):
        function, database = {
            LIST: (orkmind_team_memory_list, self.team),
            GET: (orkmind_team_memory_get, self.team),
            INDEX: (orkmind_team_memory_index, self.organization),
        }[tool]
        try:
            return function(database.connect(login), TENANT, *arguments)
        except ValueError as refusal:
            return str(refusal)


class ThreeInstances:
    """As três bases, cada uma com o seu dono, operadas pelos comandos e lidas pelas tools.

    A única configuração é a do ambiente: a conexão de quem chama e o tenant.
    """

    def __init__(self, databases, monkeypatch):
        self._databases, self._monkeypatch = databases, monkeypatch
        self.logins = {name: databases.login(name) for name in LOGINS}
        owners = {TEAM: "login-operator", ORGANIZATION: ORGANIZATION_OPERATOR, BUILDER: BUILDER}
        self.names = {
            kind: databases.database(kind, self.logins[owner]) for kind, owner in owners.items()
        }
        databases.install_vector(self.names[BUILDER])
        self.builder = PostgresAdapter(self.conninfo(BUILDER, BUILDER))
        monkeypatch.setenv("ORKMIND_TEAM_TENANT", TENANT)
        monkeypatch.setenv("ORKMIND_DATABASE_URL", self.conninfo(BUILDER, BUILDER))

    def conninfo(self, kind, login):
        return self._databases.conninfo(self.names[kind], self.logins[login])

    def connect(self, kind, login):
        return self._databases.connect(self.names[kind], self.logins[login])

    def _configure(self, team, organization):
        self._monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", self.conninfo(TEAM, team))
        self._monkeypatch.setenv(
            "ORKMIND_ORGANIZATION_DATABASE_URL", self.conninfo(ORGANIZATION, organization)
        )

    def run(self, *arguments, organization=ORGANIZATION_OPERATOR):
        self._configure("login-operator", organization)
        result = CliRunner().invoke(cli, ["team-memory", *arguments])
        answer = json.loads(result.stdout)
        assert answer.pop("schema") == "orkmind.team-memory-operation/v1"
        assert result.exit_code == (0 if answer["state"] == "ok" else 1)
        return answer

    def operate(self, *arguments):
        """Uma operação que muda a base."""
        answer = self.run(*arguments)
        assert answer["state"] == "ok" and answer["result"] in ("criado", "atualizado")

    def publish(self, team_id):
        return self.run("publish", "--team", team_id, organization="login-publisher")

    async def read(self, login, tool, *arguments):
        self._configure(login, login)
        names = ("team_id", "id")[: len(arguments)]
        result = await server._call_tool_handler(
            None,
            CallToolRequestParams(name=tool, arguments=dict(zip(names, arguments, strict=True))),
        )
        [content] = result.content
        return content.text if result.is_error else json.loads(content.text)

    def stored(self, kind, tables):
        """Tudo o que está nas tabelas, como texto, lido pelo dono da base."""
        connection = self.connect(kind, "login-operator" if kind == TEAM else ORGANIZATION_OPERATOR)
        rows = [connection.execute(f"SELECT * FROM {table}").fetchall() for table in tables]
        assert all(rows)
        return json.dumps(rows, default=str)


async def read_all(instances):
    """A resposta de cada leitura para cada login."""
    return {
        (login, *reading): await instances.read(login, *reading)
        for login in LOGINS
        for reading in READINGS
    }


def who_reads(answers, *reading):
    """Os logins que receberam uma resposta no lugar de uma recusa."""
    return {login for login in LOGINS if not isinstance(answers[(login, *reading)], str)}


@pytest.mark.asyncio
async def test_exit_criterion_with_three_databases(databases, monkeypatch):
    """A Organização devolve o índice sem o conteúdo, e só o membro do time abre o conteúdo.

    A cada etapa, as respostas são iguais às das instâncias em memória.
    """
    postgres, in_memory = ThreeInstances(databases, monkeypatch), InMemoryInstances()
    private = "The builder keeps this private note."
    await postgres.builder.initialize()
    await postgres.builder.store(MemoryEntry(id="mem-private", collection="docs", content=private))

    for kind in (TEAM, ORGANIZATION):
        postgres.operate("declare", "--instance", kind)
    for name in ("a", "b", "teamless"):
        login = postgres.logins[f"login-{name}"]
        postgres.operate("add-person", "--login", login, "--person", f"person-{name}")
    for person, team_id, profile in (
        ("person-a", TEAM_A, "builder"),
        ("person-b", TEAM_B, "leadership"),
    ):
        postgres.operate("add-member", "--person", person, "--team", team_id, "--profile", profile)
    reader, publisher = postgres.logins["login-reader"], postgres.logins["login-publisher"]
    postgres.operate("add-reader", "--login", reader, "--person", "person-reader")
    for team_id in (TEAM_A, TEAM_B):
        postgres.operate("add-publisher", "--login", publisher, "--team", team_id)
    team_connection = postgres.connect(TEAM, "login-operator")
    store = TeamMemoryStore(team_connection)
    store.put_catalog(CATALOG)
    for record in (RECORD_A, RECORD_A_MANDATORY, RECORD_B):
        store.put_record(record)

    for team_id, created in ((TEAM_A, 2), (TEAM_B, 1)):
        published = postgres.publish(team_id)
        assert published == in_memory.publish(team_id)
        assert published["created"] == created
    answers = await read_all(postgres)
    assert answers == await read_all(in_memory)

    assert who_reads(answers, *OPEN_A) == who_reads(answers, LIST, TEAM_A) == {"login-a"}
    assert answers[("login-a", *OPEN_A)] == RECORD_A
    assert who_reads(answers, GET, TEAM_B, RECORD_B["id"]) == {"login-b"}
    assert who_reads(answers, INDEX) == {"login-reader"}
    group_a, group_b = answers[("login-reader", INDEX)]["teams"]
    assert group_a["entries"] == [index_entry(RECORD_A_MANDATORY), index_entry(RECORD_A)]
    assert group_b["entries"] == [index_entry(RECORD_B)]

    index = postgres.stored(ORGANIZATION, ORGANIZATION_TABLES)
    assert RECORD_A["title"] in index
    for absent in (RECORD_A["content"], RECORD_B["content"], '"content"', '"author"', "person-a"):
        assert absent not in index
    # A memória privada continua só na base do Builder.
    assert (await postgres.builder.retrieve("mem-private")).content == private
    await postgres.builder.close()
    for text in (index, postgres.stored(TEAM, TEAM_TABLES)):
        assert "mem-private" not in text and private not in text

    # A mudança do Time chega ao índice, e a revogação vale na chamada seguinte.
    changed = {**RECORD_A, "title": "Changed decision"}
    store.put_record(changed)
    team_connection.execute(
        "DELETE FROM team_memory_records WHERE id = %s", (RECORD_A_MANDATORY["id"],)
    )
    in_memory.team.put_record(changed)
    in_memory.team.remove_record(RECORD_A_MANDATORY["id"])
    counts = {"created": 0, "updated": 1, "removed": 1, "kept": 0}
    assert postgres.publish(TEAM_A) == in_memory.publish(TEAM_A) == {"state": "ok", **counts}
    assert await postgres.read("login-a", *OPEN_A) == changed
    postgres.operate("revoke-member", "--person", "person-a", "--team", TEAM_A)
    assert await postgres.read("login-a", *OPEN_A) == "memory.access.forbidden"
    in_memory.team.revoke_member("person-a", TEAM_A)
    answers = await read_all(postgres)
    assert answers == await read_all(in_memory)
    assert who_reads(answers, *OPEN_A) == set()
    assert who_reads(answers, GET, TEAM_B, RECORD_B["id"]) == {"login-b"}
    [group] = answers[("login-reader", INDEX, TEAM_A)]["teams"]
    assert group["entries"] == [index_entry(changed)]

    postgres.operate("deactivate-person", "--instance", ORGANIZATION, "--person", "person-reader")
    assert await postgres.read("login-reader", INDEX) == "memory.access.forbidden"


def wait_until_blocked(connection, publication):
    """Espera a publicação parar na trava do time, que é a única desta base."""
    blocked = (
        "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    deadline = time.monotonic() + 10
    while connection.execute(blocked).fetchone() is None:
        assert not publication.done(), "a publicação terminou sem esperar a trava do time"
        assert time.monotonic() < deadline, "a publicação não chegou à trava do time"
        time.sleep(0.02)


# Teste com banco 8.
def test_concurrent_publications_end_with_the_newest_source(published, team):
    """A primeira lê o time e para; o time muda com a segunda já esperando a trava."""
    source_was_read, may_write = Event(), Event()

    class PausedSource(PostgresTeamInstance):
        def list_records(self, *arguments):
            records = super().list_records(*arguments)
            source_was_read.set()
            assert may_write.wait(30)
            return records

    store = TeamMemoryStore(team.connection)
    store.put_record({**RECORD_A, "id": "mem-old"})
    [_, group_b] = list_team_index(published.instance("reader"), TENANT)
    paused, plain = (
        source(team.databases.connect(team.name, team.operator))
        for source in (PausedSource, PostgresTeamInstance)
    )
    destinations = [published.instance("publisher_a") for _ in range(2)]
    changed = {**RECORD_A, "title": "Changed decision", "layer_tags": RECORD_A["layer_tags"][:1]}
    new = {**changed, "id": "mem-new", "importance": "mandatory"}
    with ThreadPoolExecutor(2) as pool:
        try:
            first = pool.submit(publish_team_index, paused, destinations[0], TENANT, TEAM_A)
            assert source_was_read.wait(10)
            second = pool.submit(publish_team_index, plain, destinations[1], TENANT, TEAM_A)
            wait_until_blocked(published.connection, second)
            store.put_record(changed)
            store.put_record(new)
            team.connection.execute("DELETE FROM team_memory_records WHERE id = 'mem-old'")
        finally:
            may_write.set()
        assert first.result(30) == PublishResult(created=1, updated=0, removed=0, kept=1)
        assert second.result(30) == PublishResult(created=1, updated=1, removed=1, kept=0)

    [group_a, other] = list_team_index(published.instance("reader"), TENANT)
    assert group_a["entries"] == [index_entry(new), index_entry(changed)]
    assert [(i["kind"], i["id"]) for i in group_a["catalog"]] == [
        ("platform", "plat-example"),
        ("system", "prod-example"),
        ("team", TEAM_A),
    ]
    assert other == group_b
