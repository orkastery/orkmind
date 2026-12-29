"""RM-121 F3 (orkastery): a identidade de pessoa e máquina na instância do Time com PostgreSQL.

O que só o banco prova: as tabelas de máquinas e de pedidos, a regra por linha para quem grava sem o
serviço, a atualização de uma instância da 0.6.0 e o serviço com logins e envios simultâneos reais.
As regras do contrato, na ordem dele, ficam em `tests/unit/test_team_identity_service.py` e
`tests/unit/test_team_identity_machines.py`. O critério de saída, no fim deste arquivo, usa os
comandos e repete com banco os casos de recusa do primeiro.
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from threading import Barrier

import pytest
from click.testing import CliRunner
from psycopg.errors import CheckViolation, ForeignKeyViolation, InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.cli.main import cli
from orkmind.core.team_identity import (
    MAX_INPUT_BYTES,
    MAX_SAFE_INTEGER,
    read_registration,
    read_request,
    request_hash,
    signature_matches,
)
from orkmind.core.team_identity_access import handle_request
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, open_team_record
from orkmind.store.team_identity import PostgresMachineRegistry, PostgresRequestInstance
from orkmind.store.team_memory import TeamMemoryStore
from orkmind.store.team_memory_instance import PostgresTeamInstance, TeamOperations
from orkmind.store.team_memory_organization import OrganizationOperations
from tests.integration.team_memory_databases import disposable_databases
from tests.unit import test_team_identity_service as service_cases
from tests.unit.test_team_identity_machines import REGISTRATION, registration_of, signed
from tests.unit.test_team_identity_service import (
    CATALOG,
    CHECK,
    MACHINE,
    OTHER_ID,
    OTHER_PERSON,
    PERSON,
    SUBMIT,
    SUBMIT_HASH,
    TEAM_ID,
    TENANT,
    Sender,
    login_of,
    received,
    refused,
)

pytestmark = pytest.mark.integration

OTHER_TEAM = "outro-time"
TEAMLESS = "github:github.com/9000000000000003"
READER = "github:github.com/9000000000000004"
RECORD = SUBMIT["payload"]
EVIDENCE = {"id": 1001}
F2_SCRIPTS = ("team_memory_v1.sql", "team_memory_instance_v1.sql", "team_memory_team_v1.sql")
F2_TABLES = (
    "team_memory_instance",
    "team_memory_people",
    "team_memory_members",
    "team_memory_catalog",
    "team_memory_records",
)
IDENTITY_TABLES = ("team_memory_machines", "team_memory_requests")
COLUMNS = (
    "request_id",
    "tenant_id",
    "team_id",
    "person_id",
    "machine_id",
    "request",
    "request_hash",
)
ROW_SECURITY = "row-level security"
PERMISSION = "permission denied"


@pytest.fixture
def databases():
    with disposable_databases() as created:
        yield created


class IdentityDatabase:
    """Uma base do Time com pessoas nas situações que a regra por linha distingue.

    `a` é Builder do time, `b` lidera outro time, `reader` é Leitor do time e `teamless` não tem
    vínculo. Cada uma tem a própria máquina. `unknown` é um login sem cadastro.
    """

    def __init__(self, databases):
        self.databases = databases
        self.operator = databases.login("operator")
        self.name = databases.database("identity", self.operator)
        self.connection = databases.connect(self.name, self.operator)
        self.operations = TeamOperations(self.connection, TENANT)
        self.prepare()
        store = TeamMemoryStore(self.connection)
        store.put_catalog(CATALOG)
        store.put_record(RECORD)
        self.senders = {
            "a": Sender(PERSON),
            "b": Sender(OTHER_PERSON),
            "teamless": Sender(TEAMLESS),
            "reader": Sender(READER),
        }
        self.logins = {name: databases.login(name) for name in (*self.senders, "unknown")}
        self.register()

    def prepare(self):
        assert self.operations.declare() == "criado"

    def register(self):
        for name, sender in self.senders.items():
            assert self.operations.add_person(self.logins[name], sender.person_id) == "criado"
        for name, team_id, profile in self.memberships():
            person_id = self.senders[name].person_id
            assert self.operations.add_member(person_id, team_id, profile) == "criado"
        for sender in self.senders.values():
            self.put_machine(sender.machine)

    @staticmethod
    def memberships():
        return (
            ("a", TEAM_ID, "builder"),
            ("b", OTHER_TEAM, "leadership"),
            ("reader", TEAM_ID, "reader"),
        )

    def connect(self, name):
        return self.databases.connect(self.name, self.logins[name])

    def put_machine(self, declaration, **columns):
        insert_machine(self.connection, declaration, **columns)

    def grant_all(self, name):
        """Dá toda permissão nas tabelas, para sobrar só a regra por linha."""
        for table in (*F2_TABLES, *IDENTITY_TABLES):
            self.connection.execute(f'GRANT ALL ON {table} TO "{self.logins[name]}"')

    def rows(self, tables=(*F2_TABLES, *IDENTITY_TABLES)):
        """Tudo o que está guardado, lido por quem opera a base."""
        return [
            self.connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in tables
        ]


class PreviousDatabase(IdentityDatabase):
    """A mesma base como a 0.6.0 a deixa: os três SQL da F2 e leitura dada só no vínculo."""

    def prepare(self):
        for script in F2_SCRIPTS:
            text = resources.files("orkmind.store").joinpath(script).read_text("utf-8")
            self.connection.execute(text)
        self.connection.execute(
            "INSERT INTO team_memory_instance (kind, tenant_id) VALUES ('team', %s)", (TENANT,)
        )

    def register(self):
        for name, sender in self.senders.items():
            self.connection.execute(
                "INSERT INTO team_memory_people (person_id, login) VALUES (%s, %s)",
                (sender.person_id, self.logins[name]),
            )
        for name, team_id, profile in self.memberships():
            self.connection.execute(
                "INSERT INTO team_memory_members (person_id, team_id, profile) VALUES (%s, %s, %s)",
                (self.senders[name].person_id, team_id, profile),
            )
            login = self.logins[name]
            self.connection.execute(f'GRANT USAGE ON SCHEMA public TO "{login}"')
            self.connection.execute(f'GRANT SELECT ON {", ".join(F2_TABLES)} TO "{login}"')

    def has_identity(self):
        found = self.connection.execute(
            "SELECT count(*) AS total FROM unnest(%s::text[]) AS name"
            " WHERE to_regclass(name) IS NOT NULL",
            (list(IDENTITY_TABLES),),
        ).fetchone()
        return found["total"] == len(IDENTITY_TABLES)


@pytest.fixture
def team(databases):
    return IdentityDatabase(databases)


@pytest.fixture
def previous(databases):
    return PreviousDatabase(databases)


def insert_machine(connection, declaration, **columns):
    """Grava a máquina sem passar pelo serviço. `columns` muda a linha sem mudar a declaração."""
    values = {
        **{key: declaration[key] for key in ("machine_id", "tenant_id", "person_id")},
        "declaration": Jsonb(declaration),
        "evidence": Jsonb(EVIDENCE),
        **columns,
    }
    names = ", ".join(values)
    marks = ", ".join(f"%({name})s" for name in values)
    connection.execute(f"INSERT INTO team_memory_machines ({names}) VALUES ({marks})", values)


def insert(connection, request, /, on_conflict="", **columns):
    """Grava o pedido sem passar pelo serviço. `columns` muda a linha sem mudar o documento."""
    values = {
        **{key: request.get(key) for key in COLUMNS},
        "request": Jsonb(request),
        "request_hash": request_hash(request),
        **columns,
    }
    names = ", ".join(values)
    marks = ", ".join(f"%({name})s" for name in values)
    return connection.execute(
        f"INSERT INTO team_memory_requests ({names}) VALUES ({marks}) {on_conflict}", values
    ).rowcount


def exists(connection, request_id):
    query = "SELECT team_memory_request_exists(%s) AS found"
    [found] = _values(connection.execute(query, (request_id,)).fetchall())
    return found


def visible(connection, table, column):
    return sorted(_values(connection.execute(f"SELECT {column}::text FROM {table}").fetchall()))


def _values(rows):
    return [next(iter(row.values())) if isinstance(row, dict) else row[0] for row in rows]


# Teste com banco 2.
def test_identified_member_writes_a_request(team):
    sender = team.senders["a"]
    request = sender.submit()
    assert insert(team.connect("a"), request) == 1
    [stored] = team.connection.execute("SELECT * FROM team_memory_requests").fetchall()
    assert stored["request"] == request
    assert (str(stored["request_id"]), stored["person_id"]) == (request["request_id"], PERSON)
    # O pedido não vira memória do time.
    assert visible(team.connection, "team_memory_records", "id") == [RECORD["id"]]


@pytest.mark.parametrize("granted", [False, True], ids=["as registered", "with ALL granted"])
@pytest.mark.parametrize("name", ["teamless", "reader", "b"])
def test_person_without_a_writing_membership_does_not_write(team, name, granted):
    """Sem vínculo, Leitor do time e pessoa de outro time, cada um com a própria máquina."""
    if granted:
        team.grant_all(name)
    with pytest.raises(InsufficientPrivilege, match=ROW_SECURITY):
        insert(team.connect(name), team.senders[name].submit())
    assert team.rows(IDENTITY_TABLES)[1] == []


def test_login_without_registration_does_not_write(team):
    request = team.senders["a"].submit()
    with pytest.raises(InsufficientPrivilege, match=PERMISSION):
        insert(team.connect("unknown"), request)
    team.grant_all("unknown")
    with pytest.raises(InsufficientPrivilege, match=ROW_SECURITY):
        insert(team.connect("unknown"), request)
    assert team.rows(IDENTITY_TABLES)[1] == []


def test_only_an_own_active_machine_and_membership_write(team):
    sender, member = team.senders["a"], team.connect("a")
    team.grant_all("a")
    another = Sender(PERSON)
    other = team.senders["b"].machine["machine_id"]
    for request in (
        another.submit(),  # máquina sem cadastro
        sender.submit(machine_id=other),  # máquina de outra pessoa
        team.senders["b"].submit(),  # pessoa e máquina de outro login
        sender.submit(person_id=OTHER_PERSON),
        sender.submit(team_id=OTHER_TEAM),
        sender.submit(tenant_id="outra-empresa"),
    ):
        with pytest.raises(InsufficientPrivilege, match=ROW_SECURITY):
            insert(member, request)

    # A mesma conexão deixa de gravar assim que o cadastro muda, e volta quando ele volta.
    machine = "UPDATE team_memory_machines SET active = %s WHERE person_id = %s"
    operations, login = team.operations, team.logins["a"]
    for end, restore in (
        (
            lambda: team.connection.execute(machine, (False, PERSON)),
            lambda: team.connection.execute(machine, (True, PERSON)),
        ),
        (
            lambda: operations.revoke_member(PERSON, TEAM_ID),
            lambda: operations.add_member(PERSON, TEAM_ID, "builder"),
        ),
        (
            lambda: operations.add_member(PERSON, TEAM_ID, "reader"),
            lambda: operations.add_member(PERSON, TEAM_ID, "builder"),
        ),
        (
            lambda: operations.deactivate_person(PERSON),
            lambda: operations.add_person(login, PERSON),
        ),
    ):
        end()
        with pytest.raises(InsufficientPrivilege, match=ROW_SECURITY):
            insert(member, sender.submit())
        restore()
    assert team.rows(IDENTITY_TABLES)[1] == []
    assert insert(member, sender.submit()) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"person_id": OTHER_PERSON},
        {"machine_id": MACHINE["machine_id"]},
        {"team_id": OTHER_TEAM},
        {"tenant_id": "outra-empresa"},
        {"request_id": OTHER_ID},
        {"operation": "identity.check"},
        {"schema": "orkmind.team-identity-request/v2"},
        {"person_id": None},
        {"machine_id": [MACHINE["machine_id"]]},
    ],
    ids=lambda change: json.dumps(change)[:60],
)
def test_document_has_to_be_the_one_of_the_row(team, change):
    request = team.senders["a"].submit()
    columns = {key: request[key] for key in COLUMNS[:5]}
    member = team.connect("a")
    with pytest.raises(CheckViolation):
        insert(member, {**request, **change}, **columns)
    missing = {key: value for key, value in request.items() if key not in change}
    with pytest.raises(CheckViolation):
        insert(member, missing, **columns)
    assert team.rows(IDENTITY_TABLES)[1] == []


def test_row_without_a_document_or_a_hash_is_refused(team):
    request, member = team.senders["a"].submit(), team.connect("a")
    for document in ([request], "text", None):
        with pytest.raises(CheckViolation):
            insert(member, request, request=Jsonb(document))
    for wrong in ("", "0" * 63, "A" * 64):
        with pytest.raises(CheckViolation):
            insert(member, request, request_hash=wrong)
    assert team.rows(IDENTITY_TABLES)[1] == []


# Teste com banco 3.
def test_person_reads_only_its_own_requests_and_machines(team):
    team.operations.add_member(OTHER_PERSON, TEAM_ID, "builder")
    request = team.senders["a"].submit()
    other_request = team.senders["b"].submit(request_id=OTHER_ID)
    first, second = team.connect("a"), team.connect("b")
    assert insert(first, request) == 1
    assert insert(second, other_request) == 1

    for connection, name, sent in ((first, "a", request), (second, "b", other_request)):
        assert visible(connection, "team_memory_requests", "request_id") == [sent["request_id"]]
        machine_id = team.senders[name].machine["machine_id"]
        assert visible(connection, "team_memory_machines", "machine_id") == [machine_id]
    # O Leitor do mesmo time também não lê pedido de ninguém.
    assert visible(team.connect("reader"), "team_memory_requests", "request_id") == []
    team.grant_all("unknown")
    for table in IDENTITY_TABLES:
        assert visible(team.connect("unknown"), table, "1") == []

    # A máquina revogada continua visível, para a pessoa saber que foi revogada.
    team.connection.execute("UPDATE team_memory_machines SET active = false")
    assert visible(first, "team_memory_machines", "active") == ["false"]
    team.operations.deactivate_person(PERSON)
    for table in IDENTITY_TABLES:
        assert visible(first, table, "1") == []


@pytest.mark.parametrize("granted", [False, True], ids=["as registered", "with ALL granted"])
def test_person_changes_neither_requests_nor_machines(team, granted):
    sender, member = team.senders["a"], team.connect("a")
    assert insert(member, sender.submit()) == 1
    if granted:
        team.grant_all("a")
    before = team.rows()
    for statement in (
        "UPDATE team_memory_requests SET request_hash = repeat('0', 64)",
        "DELETE FROM team_memory_requests",
        "UPDATE team_memory_machines SET active = true",
        "DELETE FROM team_memory_machines",
    ):
        if granted:
            # Sem regra de alteração, o PostgreSQL não acha linha para alterar.
            assert member.execute(statement).rowcount == 0
        else:
            with pytest.raises(InsufficientPrivilege, match=PERMISSION):
                member.execute(statement)
    machine = Sender(PERSON).machine
    with pytest.raises(InsufficientPrivilege, match=ROW_SECURITY if granted else PERMISSION):
        member.execute(
            "INSERT INTO team_memory_machines"
            " (machine_id, tenant_id, person_id, declaration, evidence)"
            " VALUES (%s, %s, %s, %s, '{}')",
            (machine["machine_id"], TENANT, PERSON, Jsonb(machine)),
        )
    assert team.rows() == before


def test_person_does_not_choose_the_date_of_receipt(team):
    member, request = team.connect("a"), team.senders["a"].submit()
    with pytest.raises(InsufficientPrivilege, match=PERMISSION):
        insert(member, request, received_at="2020-01-01T00:00:00Z")
    assert insert(member, request) == 1
    recent = "SELECT received_at > now() - interval '1 minute' FROM team_memory_requests"
    assert _values(team.connection.execute(recent).fetchall()) == [True]


def test_received_id_is_known_without_showing_the_request(team):
    request = team.senders["a"].submit()
    assert insert(team.connect("a"), request) == 1
    for name in ("a", "b", "reader", "teamless"):
        connection = team.connect(name)
        assert exists(connection, request["request_id"]) is True
        assert exists(connection, OTHER_ID) is False
        # Uma tabela temporária de mesmo nome não muda a resposta.
        connection.execute("CREATE TEMP TABLE team_memory_requests (request_id uuid)")
        connection.execute("INSERT INTO pg_temp.team_memory_requests VALUES (%s)", (OTHER_ID,))
        assert exists(connection, request["request_id"]) is True
        assert exists(connection, OTHER_ID) is False
    with pytest.raises(InsufficientPrivilege, match=PERMISSION):
        exists(team.connect("unknown"), request["request_id"])

    # O id de outra pessoa não é gravado de novo nem substitui o pedido dela.
    team.operations.add_member(OTHER_PERSON, TEAM_ID, "builder")
    before = team.rows(IDENTITY_TABLES)
    other = team.senders["b"].submit()
    assert other["request_id"] == request["request_id"]
    assert insert(team.connect("b"), other, "ON CONFLICT DO NOTHING") == 0
    assert team.rows(IDENTITY_TABLES) == before


def test_machine_belongs_to_a_registered_person_and_matches_its_declaration(team):
    machine = Sender(PERSON).machine
    for column, value in (("person_id", OTHER_PERSON), ("tenant_id", "outra-empresa")):
        with pytest.raises(CheckViolation):
            team.put_machine(machine, **{column: value})
    with pytest.raises(ForeignKeyViolation):
        team.put_machine(Sender("github:github.com/42").machine)
    # Uma máquina com pedido recebido não some da base.
    assert insert(team.connect("a"), team.senders["a"].submit()) == 1
    with pytest.raises(ForeignKeyViolation):
        team.connection.execute("DELETE FROM team_memory_machines")


# Teste com banco 6, a parte de `declare`.
def test_declare_updates_an_instance_of_the_previous_version(previous):
    # O login dessa pessoa já foi removido do servidor.
    previous.connection.execute(
        "INSERT INTO team_memory_people (person_id, login)"
        " VALUES ('person-dropped', 'okm_test_missing')"
    )
    before = previous.rows(F2_TABLES)
    member = previous.connect("a")
    reading = PostgresTeamInstance(previous.connect("a"))
    assert open_team_record(reading, TENANT, TEAM_ID, RECORD["id"]) == RECORD
    teamless = PostgresTeamInstance(previous.connect("teamless"))
    refused("memory.access.forbidden", teamless.declaration)
    assert not previous.has_identity()

    assert previous.operations.declare() == "atualizado"
    assert previous.has_identity()
    assert previous.rows(F2_TABLES) == before
    assert previous.operations.declare() == "igual"
    assert previous.rows() == [*before, [], []]
    owners = previous.connection.execute(
        "SELECT DISTINCT tableowner FROM pg_tables WHERE tablename LIKE 'team_memory_%'"
    ).fetchall()
    assert _values(owners) == [previous.operator]

    # Quem já tinha vínculo continua lendo e envia depois do cadastro da máquina.
    assert open_team_record(reading, TENANT, TEAM_ID, RECORD["id"]) == RECORD
    sender = previous.senders["a"]
    with pytest.raises(InsufficientPrivilege, match=ROW_SECURITY):
        insert(member, sender.submit())
    previous.put_machine(sender.machine)
    assert insert(member, sender.submit()) == 1
    assert exists(member, SUBMIT["request_id"]) is True

    # Quem só tinha o cadastro passa a ser reconhecido, sem ler catálogo nem memória.
    assert teamless.declaration() is not None
    assert teamless.active_person() == TEAMLESS
    for table in ("team_memory_catalog", "team_memory_records"):
        with pytest.raises(InsufficientPrivilege, match=PERMISSION):
            visible(teamless.connection, table, "1")
    refused(
        "memory.access.forbidden", PostgresTeamInstance(previous.connect("unknown")).declaration
    )


def test_new_and_updated_instances_are_equal(previous, databases):
    """Colunas, restrições, regras por linha, função e permissões das pessoas."""
    assert previous.operations.declare() == "atualizado"
    name = databases.database("new", previous.operator)
    connection = databases.connect(name, previous.operator)
    operations = TeamOperations(connection, TENANT)
    assert operations.declare() == "criado"
    for person, sender in previous.senders.items():
        operations.add_person(previous.logins[person], sender.person_id)
    for person, team_id, profile in previous.memberships():
        operations.add_member(previous.senders[person].person_id, team_id, profile)

    def structure(of):
        queries = (
            "SELECT table_name, column_name, data_type, is_nullable, column_default"
            " FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2",
            "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
            " FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
            "SELECT tablename, policyname, cmd, qual, with_check FROM pg_policies ORDER BY 1, 2",
            "SELECT relname, relrowsecurity, ARRAY(SELECT x::text FROM unnest(relacl) x ORDER BY 1)"
            " FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
            " ORDER BY 1",
            "SELECT attrelid::regclass::text, attname,"
            " ARRAY(SELECT x::text FROM unnest(attacl) x ORDER BY 1)"
            " FROM pg_attribute WHERE attacl IS NOT NULL"
            " AND attrelid = 'team_memory_requests'::regclass ORDER BY 1, 2",
            "SELECT pg_get_functiondef(oid), ARRAY(SELECT x::text FROM unnest(proacl) x ORDER BY 1)"
            " FROM pg_proc WHERE pronamespace = 'public'::regnamespace ORDER BY 1",
        )
        return [of.execute(query).fetchall() for query in queries]

    updated = structure(previous.connection)
    assert all(updated)
    assert structure(connection) == updated


def test_only_the_owner_updates_the_instance(previous, databases):
    forbidden = "memory.access.forbidden"
    databases.admin("GRANT {} TO {}", previous.operator, previous.logins["unknown"])
    others = [previous.connect(name) for name in ("a", "teamless", "unknown")]
    others.append(databases.connect(previous.name, databases.login("super", "SUPERUSER")))
    for connection in others:
        refused(forbidden, TeamOperations(connection, TENANT).declare)
        assert not previous.has_identity()
    refused("memory.instance.conflict", TeamOperations(previous.connection, "outra").declare)
    assert not previous.has_identity()
    assert previous.operations.declare() == "atualizado"


def test_operations_of_the_previous_version_work_before_the_update(previous):
    operations, login = previous.operations, previous.logins["unknown"]
    person = "github:github.com/42"
    assert operations.add_person(login, person) == "criado"
    assert operations.add_member(person, TEAM_ID, "reader") == "criado"
    member = PostgresTeamInstance(previous.connect("unknown"))
    assert open_team_record(member, TENANT, TEAM_ID, RECORD["id"]) == RECORD
    assert operations.revoke_member(person, TEAM_ID) == "atualizado"
    assert operations.deactivate_person(person) == "atualizado"
    assert not previous.has_identity()

    # A pessoa desativada recebe a permissão na atualização, mas só envia se voltar.
    assert operations.declare() == "atualizado"
    assert member.active_person() is None
    assert operations.add_person(login, person) == "atualizado"
    assert member.active_person() == person


def test_repeated_registration_gives_what_the_previous_version_did_not(team):
    """A CLI 0.6.0 usada depois da atualização cadastra a pessoa sem as permissões novas."""
    person, login = "github:github.com/42", team.logins["unknown"]
    team.connection.execute(
        "INSERT INTO team_memory_people (person_id, login) VALUES (%s, %s)", (person, login)
    )
    instance = PostgresTeamInstance(team.connect("unknown"))
    refused("memory.access.forbidden", instance.declaration)
    assert team.operations.add_person(login, person) == "igual"
    assert instance.active_person() == person
    assert exists(instance.connection, OTHER_ID) is False


# Teste com banco 6, a parte da troca de id.
OLD_ID = "maria.exemplo"
NEW_ID = "github:github.com/9000000000000005"
OLD_RECORD = {
    **RECORD,
    "id": "memoria-antiga",
    "author": {**RECORD["author"], "person_id": OLD_ID},
}


@pytest.fixture
def legacy(previous):
    """A base da 0.6.0 com uma pessoa de id antigo, um vínculo ativo, um revogado e uma memória."""
    execute = previous.connection.execute
    login = previous.logins["unknown"]
    execute(
        "INSERT INTO team_memory_people (person_id, login, updated_at)"
        " VALUES (%s, %s, '2026-01-01')",
        (OLD_ID, login),
    )
    for team_id, profile, active in (
        (TEAM_ID, "maintainer", True),
        (OTHER_TEAM, "architect", False),
    ):
        execute(
            "INSERT INTO team_memory_members (person_id, team_id, profile, active, updated_at)"
            " VALUES (%s, %s, %s, %s, '2026-01-02')",
            (OLD_ID, team_id, profile, active),
        )
    execute(f'GRANT USAGE ON SCHEMA public TO "{login}"')
    execute(f'GRANT SELECT ON {", ".join(F2_TABLES)} TO "{login}"')
    TeamMemoryStore(previous.connection).put_record(OLD_RECORD)
    return previous


def person_rows(team, person_id):
    """Login, situação e vínculos de uma pessoa, com a data de cada vínculo."""
    return [
        team.connection.execute(query, (person_id,)).fetchall()
        for query in (
            "SELECT login, active FROM team_memory_people WHERE person_id = %s",
            "SELECT team_id, profile, active, updated_at FROM team_memory_members"
            " WHERE person_id = %s ORDER BY team_id",
        )
    ]


@pytest.mark.parametrize("active", [True, False], ids=["active", "deactivated"])
def test_rename_person_keeps_login_memberships_and_authors(legacy, active):
    operations, login = legacy.operations, legacy.logins["unknown"]
    assert operations.declare() == "atualizado"
    if not active:
        assert operations.deactivate_person(OLD_ID) == "atualizado"
    member = legacy.connect("unknown")
    before = person_rows(legacy, OLD_ID)
    [people, members] = before
    assert [(row["login"], row["active"]) for row in people] == [(login, active)]
    assert {(m["team_id"], m["profile"], m["active"]) for m in members} == {
        (TEAM_ID, "maintainer", True),
        (OTHER_TEAM, "architect", False),
    }
    others = [person_rows(legacy, sender.person_id) for sender in legacy.senders.values()]
    untouched = ("team_memory_instance", "team_memory_catalog", "team_memory_records")
    stored = legacy.rows((*untouched, *IDENTITY_TABLES))

    assert operations.rename_person(OLD_ID, NEW_ID) == "atualizado"
    assert person_rows(legacy, NEW_ID) == before
    assert person_rows(legacy, OLD_ID) == [[], []]
    assert [person_rows(legacy, s.person_id) for s in legacy.senders.values()] == others
    assert legacy.rows((*untouched, *IDENTITY_TABLES)) == stored
    query = "SELECT record FROM team_memory_records WHERE id = %s"
    [record] = _values(legacy.connection.execute(query, (OLD_RECORD["id"],)).fetchall())
    assert record == OLD_RECORD

    # A troca já feita não se repete nem se desfaz, porque o id antigo não existe mais.
    for ids in ((OLD_ID, NEW_ID), (NEW_ID, OLD_ID)):
        assert_refused(legacy, "memory.query.invalid", operations.rename_person, *ids)

    if not active:
        assert PostgresTeamInstance(member).active_person() is None
        assert operations.add_person(login, NEW_ID) == "atualizado"
    # O mesmo login continua lendo o time e passa a enviar com o id novo.
    instance = PostgresTeamInstance(member)
    assert instance.active_person() == NEW_ID
    assert open_team_record(instance, TENANT, TEAM_ID, OLD_RECORD["id"]) == OLD_RECORD
    sender = Sender(NEW_ID)
    assert add(legacy.connection, registration_of(signed(sender))) == "criado"
    assert answer(member, sender.check())["profile"] == "maintainer"
    request = sender.submit(author={"profile": "maintainer"})
    assert answer(member, request) == received(request)
    revoked = sender.submit(request_id=OTHER_ID, team_id=OTHER_TEAM)
    assert_refused(legacy, "memory.access.forbidden", answer, member, revoked)


def test_rename_person_refuses_other_ids(legacy):
    operations = legacy.operations
    assert operations.declare() == "atualizado"
    assert operations.deactivate_person(TEAMLESS) == "atualizado"
    for person_id, new_person_id in (
        (PERSON, NEW_ID),  # o id atual já tem o formato do contrato
        (PERSON, PERSON),
        (OLD_ID, "maria.nova"),  # o id novo não tem
        (OLD_ID, OLD_ID),
        (OLD_ID, "github:github.com/0"),
        (OLD_ID, f"github:github.com/{MAX_SAFE_INTEGER + 1}"),
        (OLD_ID, f"{NEW_ID}\n"),
        (OLD_ID, ""),
        (OLD_ID, None),
        (OLD_ID, OTHER_PERSON),  # o id novo já é de alguém, com vínculo
        (OLD_ID, TEAMLESS),  # também sem vínculo e desativado
        ("joao.exemplo", NEW_ID),  # a pessoa não existe
        ("joao\x00exemplo", NEW_ID),
        ("", NEW_ID),
    ):
        assert_refused(
            legacy, "memory.query.invalid", operations.rename_person, person_id, new_person_id
        )
    assert operations.rename_person(OLD_ID, NEW_ID) == "atualizado"


def test_rename_person_belongs_to_the_operator_of_an_updated_instance(legacy):
    # Como os outros comandos novos, só depois de `declare`.
    undeclared = "memory.instance.undeclared"
    before = legacy.rows(F2_TABLES)
    refused(undeclared, legacy.operations.rename_person, OLD_ID, NEW_ID)
    assert legacy.rows(F2_TABLES) == before
    assert legacy.operations.declare() == "atualizado"
    for name in ("a", "teamless", "unknown"):
        operations = TeamOperations(legacy.connect(name), TENANT)
        assert_refused(legacy, "memory.access.forbidden", operations.rename_person, OLD_ID, NEW_ID)
    other = TeamOperations(legacy.connection, "outra-empresa")
    assert_refused(legacy, "memory.instance.tenant-mismatch", other.rename_person, OLD_ID, NEW_ID)


def test_rename_person_waits_for_a_simultaneous_change(legacy):
    """O vínculo incluído durante a troca vai junto, e o id tomado durante a troca é recusado."""
    assert legacy.operations.declare() == "atualizado"
    first = legacy.connection
    second = legacy.databases.connect(legacy.name, legacy.operator)
    renaming = TeamOperations(second, TENANT)

    def during(change):
        with ThreadPoolExecutor(1) as pool:
            with first.transaction():
                change()
                pending = pool.submit(renaming.rename_person, OLD_ID, NEW_ID)
                wait_until_blocked(legacy, second)
            return pending.result(timeout=30)

    # Outra pessoa de id antigo recebe o mesmo id novo primeiro.
    first.execute("INSERT INTO team_memory_people (person_id, login) VALUES ('joao', 'joao')")
    before = person_rows(legacy, OLD_ID)
    refused("memory.query.invalid", during, lambda: legacy.operations.rename_person("joao", NEW_ID))
    assert person_rows(legacy, OLD_ID) == before

    first.execute("DELETE FROM team_memory_people WHERE person_id = %s", (NEW_ID,))
    result = during(lambda: legacy.operations.add_member(OLD_ID, "terceiro-time", "reader"))
    assert result == "atualizado"
    [_, members] = person_rows(legacy, NEW_ID)
    assert {m["team_id"] for m in members} == {TEAM_ID, OTHER_TEAM, "terceiro-time"}
    assert person_rows(legacy, OLD_ID) == [[], []]


def answer(connection, request, tenant_id=TENANT):
    """O caminho do comando: os bytes, as regras 1 a 6 e o serviço com a conexão do login."""
    document = read_request(json.dumps(request, ensure_ascii=True).encode())
    return handle_request(PostgresRequestInstance(connection), tenant_id, document)


def add(connection, registration, tenant_id=TENANT):
    document = read_registration(json.dumps(registration, ensure_ascii=True).encode())
    return PostgresMachineRegistry(connection).add(tenant_id, document)


def revoke(connection, machine_id, tenant_id=TENANT):
    return PostgresMachineRegistry(connection).revoke(tenant_id, machine_id)


def assert_refused(team, reason, call, *args):
    """A recusa tem só o código e não muda nada na base."""
    before = team.rows()
    refused(reason, call, *args)
    assert team.rows() == before


def stored_requests(team):
    return received_requests(team.connection)


def received_requests(connection):
    query = "SELECT request, request_hash FROM team_memory_requests ORDER BY request_id"
    return [(r["request"], r["request_hash"]) for r in connection.execute(query).fetchall()]


# Teste com banco 4.
def test_first_failing_rule_decides_the_refusal_for_each_login(team):
    """As regras 9 a 14, nas duas operações. Em cada caso falham também as seguintes."""
    a, other = team.senders["a"], team.senders["b"]
    member, stranger = team.connect("a"), Sender(PERSON)
    for make in ("submit", "check"):
        sent = getattr(a, make)()
        broken = {**sent, "created_at": "2026-12-28T23:59:59Z", "team_id": OTHER_TEAM}

        # Regra 9: login sem cadastro e quem opera a base, que não é uma pessoa.
        for connection in (team.connect("unknown"), team.connection):
            for request in (sent, broken):
                assert_refused(team, "memory.identity.person-unknown", answer, connection, request)
        # Regra 10: login de outra pessoa, com ou sem vínculo.
        for name in ("b", "teamless", "reader"):
            assert_refused(
                team, "memory.identity.person-mismatch", answer, team.connect(name), broken
            )
        # Regra 11: máquina sem cadastro e máquina de outra pessoa.
        for request in (
            getattr(stranger, make)(team_id=OTHER_TEAM),
            {**broken, "machine_id": other.machine["machine_id"]},
        ):
            assert_refused(team, "memory.identity.machine-unknown", answer, member, request)
        # Regra 13.
        assert_refused(team, "memory.identity.signature-invalid", answer, member, broken)
        # Regra 14: sem vínculo nenhum e com vínculo só em outro time.
        for name, team_id in (("teamless", TEAM_ID), ("b", TEAM_ID), ("a", OTHER_TEAM)):
            request = getattr(team.senders[name], make)(team_id=team_id)
            assert_refused(team, "memory.access.forbidden", answer, team.connect(name), request)

    # Regra 12, antes da assinatura; e a pessoa desativada volta à regra 9, na mesma conexão.
    assert revoke(team.connection, a.machine["machine_id"]) == "atualizado"
    for request in (a.submit(), a.check(), {**a.check(), "team_id": OTHER_TEAM}):
        assert_refused(team, "memory.identity.machine-revoked", answer, member, request)
    team.operations.deactivate_person(PERSON)
    assert_refused(team, "memory.identity.person-unknown", answer, member, a.submit())
    assert stored_requests(team) == []


def test_identified_member_is_answered_through_the_service(team):
    for name, profile in (("a", "builder"), ("reader", "reader")):
        request = team.senders[name].check()
        before = team.rows()
        assert answer(team.connect(name), request) == {
            **received(request, "identificado"),
            "profile": profile,
        }
        assert team.rows() == before
    request = team.senders["a"].submit()
    before = team.rows(F2_TABLES)
    assert answer(team.connect("a"), request) == received(request)
    assert stored_requests(team) == [(request, request_hash(request))]
    # O pedido recebido não muda o catálogo nem as memórias.
    assert team.rows(F2_TABLES) == before


def test_instance_without_the_identity_tables_is_undeclared(previous, databases):
    undeclared = "memory.instance.undeclared"
    sender = previous.senders["a"]
    registration = registration_of(signed(sender))
    empty = databases.connect(databases.database("empty", previous.operator), previous.operator)
    for connection in (empty, previous.connection, *map(previous.connect, previous.logins)):
        refused(undeclared, answer, connection, sender.submit())
        refused(undeclared, add, connection, registration)
        refused(undeclared, revoke, connection, sender.machine["machine_id"])

    assert previous.operations.declare() == "atualizado"
    member = previous.connect("a")
    refused("memory.identity.machine-unknown", answer, member, sender.submit())
    assert add(previous.connection, registration) == "criado"
    assert answer(member, sender.submit()) == received(sender.submit())


def test_instance_of_another_kind_or_tenant_is_refused(team, databases):
    organization = databases.connect(
        databases.database("organization", team.operator), team.operator
    )
    operations = OrganizationOperations(organization, TENANT)
    assert operations.declare() == "criado"
    machine_id = MACHINE["machine_id"]
    for connection, tenant_id, reason in (
        (organization, TENANT, "memory.instance.kind-mismatch"),
        (team.connection, "outra-empresa", "memory.instance.tenant-mismatch"),
    ):
        refused(reason, answer, connection, SUBMIT, tenant_id)
        refused(reason, add, connection, REGISTRATION, tenant_id)
        refused(reason, revoke, connection, machine_id, tenant_id)


def test_member_included_by_the_previous_version_after_the_update_tries_again(team):
    """A CLI 0.6.0 dá a leitura das tabelas da F2, e não a das máquinas."""
    person, login = "github:github.com/42", team.logins["unknown"]
    sender = Sender(person)
    team.connection.execute(
        "INSERT INTO team_memory_people (person_id, login) VALUES (%s, %s)", (person, login)
    )
    team.connection.execute(f'GRANT SELECT ON {", ".join(F2_TABLES)} TO "{login}"')
    team.put_machine(sender.machine)
    member = team.connect("unknown")
    assert_refused(team, "memory.access.forbidden", answer, member, sender.submit())
    assert team.operations.add_member(person, TEAM_ID, "builder") == "criado"
    assert answer(member, sender.submit()) == received(sender.submit())


# Teste com banco 5.
def wait_until_blocked(team, connection):
    deadline = time.monotonic() + 20
    query = "SELECT cardinality(pg_blocking_pids(%s))"
    while _values(team.connection.execute(query, (connection.info.backend_pid,)).fetchall()) == [0]:
        assert time.monotonic() < deadline, "a segunda gravação não esperou a primeira"
        time.sleep(0.02)


def second_waits(team, first, second, call, documents, undo=False):
    """A segunda gravação começa com a primeira ainda aberta e termina depois dela."""
    with ThreadPoolExecutor(1) as pool:
        with first.transaction(force_rollback=undo):
            answers = [call(first, documents[0])]
            pending = pool.submit(call, second, documents[1])
            wait_until_blocked(team, second)
        try:
            answers.append(pending.result(timeout=30))
        except ValueError as refusal:
            answers.append(str(refusal))
    return answers


def test_simultaneous_submissions_store_one_request(team):
    team.operations.add_member(OTHER_PERSON, TEAM_ID, "builder")
    a, b = team.senders["a"], team.senders["b"]
    first, second, other = team.connect("a"), team.connect("a"), team.connect("b")
    conflict = "memory.identity.request-conflict"

    def ids(number):
        return {"request_id": f"{number:08d}-3333-4333-8333-333333333333"}

    same = a.submit(**ids(1))
    assert second_waits(team, first, second, answer, [same, same]) == [
        received(same),
        received(same, "igual"),
    ]
    earlier, later = a.submit(**ids(2)), a.submit(**ids(2), created_at="2026-12-28T00:00:00Z")
    assert second_waits(team, first, second, answer, [earlier, later]) == [
        received(earlier),
        conflict,
    ]
    mine, theirs = a.submit(**ids(3)), b.submit(**ids(3))
    assert second_waits(team, first, other, answer, [mine, theirs]) == [received(mine), conflict]
    # O primeiro envio não terminou: o id continua livre para o segundo.
    lost, kept = a.submit(**ids(4)), b.submit(**ids(4))
    assert second_waits(team, first, other, answer, [lost, kept], undo=True) == [
        received(lost),
        received(kept),
    ]
    stored = [(r, request_hash(r)) for r in (same, earlier, mine, kept)]
    assert stored_requests(team) == stored


def test_many_submissions_at_once_store_one_request(team):
    request = team.senders["a"].submit()
    connections = [team.connect("a") for _ in range(6)]
    together = Barrier(len(connections))

    def submit(connection):
        together.wait(timeout=20)
        return answer(connection, request)["result"]

    with ThreadPoolExecutor(len(connections)) as pool:
        results = sorted(pool.map(submit, connections))
    assert results == [*["igual"] * 5, "recebido"]
    assert stored_requests(team) == [(request, request_hash(request))]


def test_id_received_from_another_person_is_a_conflict(team):
    team.operations.add_member(OTHER_PERSON, TEAM_ID, "builder")
    request = team.senders["a"].submit()
    assert answer(team.connect("a"), request) == received(request)
    reader = team.senders["reader"]
    for name, sent in (
        ("a", team.senders["a"].submit(created_at="2026-12-28T00:00:00Z")),
        ("b", team.senders["b"].submit()),
        ("reader", reader.submit()),
        ("reader", reader.submit(author={"profile": "reader"})),
        # A regra 15 vem antes do registro.
        ("b", team.senders["b"].submit(record={"importance": None})),
    ):
        assert_refused(team, "memory.identity.request-conflict", answer, team.connect(name), sent)
    # O que já foi recebido não depende mais do catálogo nem do perfil.
    team.operations.add_member(PERSON, TEAM_ID, "architect")
    team.connection.execute("DELETE FROM team_memory_catalog")
    assert answer(team.connect("a"), request) == received(request, "igual")
    new = team.senders["a"].submit(request_id=OTHER_ID)
    assert_refused(team, "memory.record.context-not-in-catalog", answer, team.connect("a"), new)


@pytest.mark.parametrize("change", ["machine", "membership", "profile", "person"])
@pytest.mark.parametrize(
    "step", ["request_exists", "received_hash", "list_catalog", "store_request"]
)
def test_registration_changed_during_the_request_is_tried_again(team, step, change, monkeypatch):
    """O cadastro muda logo antes de cada consulta. A recusa nunca é uma que para a fila."""
    sender, member = team.senders["a"], team.connect("a")
    request = sender.submit()
    if step == "received_hash":  # Só é lido quando o id já existe.
        assert answer(member, request) == received(request)
    before = stored_requests(team)
    original = getattr(PostgresRequestInstance, step)

    def interrupted(self, *args):
        if change == "machine":
            revoke(team.connection, sender.machine["machine_id"])
        elif change == "membership":
            team.operations.revoke_member(PERSON, TEAM_ID)
        elif change == "profile":
            team.operations.add_member(PERSON, TEAM_ID, "reader")
        else:
            team.operations.deactivate_person(PERSON)
        return original(self, *args)

    monkeypatch.setattr(PostgresRequestInstance, step, interrupted)
    if step == "received_hash" and change != "person":
        # Já recebido: só a pessoa desativada deixa de ler o próprio pedido.
        assert answer(member, request) == received(request, "igual")
    else:
        refused("memory.access.forbidden", answer, member, request)
    assert stored_requests(team) == before


# Teste com banco 7.
@pytest.mark.parametrize("granted", [False, True], ids=["as registered", "with ALL granted"])
def test_member_does_not_operate_the_machines(team, granted):
    """A recusa vem antes das regras 4 a 9, que falham em cada cadastro da lista."""
    sender = team.senders["a"]
    own = signed(Sender(PERSON))
    revoked = signed(Sender(PERSON))
    assert add(team.connection, registration_of(revoked)) == "criado"
    assert revoke(team.connection, revoked["machine_id"]) == "atualizado"
    registrations = [
        registration_of(own),
        registration_of(signed(Sender(PERSON), tenant_id="outra-empresa")),
        registration_of({**own, "issued_at": "2026-12-28T23:59:59Z"}),
        registration_of(own, id=1002),
        registration_of(signed(Sender("github:github.com/42"))),
        registration_of(signed(team.senders["b"], person_id=PERSON)),
        registration_of(revoked),
    ]
    for name in ("a", "reader", "teamless", "unknown"):
        if granted:
            team.grant_all(name)
        connection = team.connect(name)
        for registration in registrations:
            assert_refused(team, "memory.access.forbidden", add, connection, registration)
        for machine_id in (sender.machine["machine_id"], own["machine_id"]):
            assert_refused(team, "memory.access.forbidden", revoke, connection, machine_id)


def test_operator_registers_and_revokes_machines(team, databases):
    sender = Sender(PERSON)
    first = registration_of(signed(sender))
    machine_id = sender.machine["machine_id"]
    member, operator = team.connect("a"), team.connection
    query = (
        "SELECT tenant_id, person_id, declaration, evidence, active"
        " FROM team_memory_machines WHERE machine_id = %s"
    )

    def stored():
        [row] = operator.execute(query, (machine_id,)).fetchall()
        return row

    expected = {
        "tenant_id": TENANT,
        "person_id": PERSON,
        "declaration": first["machine"],
        "evidence": first["evidence"],
        "active": True,
    }
    assert add(operator, first) == "criado"
    assert stored() == expected
    assert answer(member, sender.check())["profile"] == "builder"

    # A repetição mantém a primeira evidência, também por outro login do mesmo grupo.
    databases.admin("GRANT {} TO {}", team.operator, team.logins["unknown"])
    colleague = team.connect("unknown")
    other_comment = {"id": 1002, "endpoint": "repos/empresa-exemplo/rede/issues/comments/1002"}
    newer = registration_of(signed(sender, issued_at="2026-12-29T12:00:00Z"), **other_comment)
    for connection in (operator, colleague):
        assert add(connection, newer) == "igual"
        assert stored() == expected

    # As regras 4 a 8, cada uma com as seguintes também quebradas.
    unknown = "github:github.com/42"
    taken = signed(sender, person_id=OTHER_PERSON)
    for reason, registration in (
        (
            "memory.instance.tenant-mismatch",
            registration_of({**first["machine"], "tenant_id": "outra-empresa"}, id=1002),
        ),
        (
            "memory.identity.signature-invalid",
            registration_of({**first["machine"], "person_id": unknown}, id=1002),
        ),
        (
            "memory.identity.evidence-mismatch",
            registration_of(signed(sender, person_id=unknown), id=1002),
        ),
        ("memory.identity.person-unknown", registration_of(signed(sender, person_id=unknown))),
        ("memory.identity.machine-conflict", registration_of(taken)),
    ):
        assert_refused(team, reason, add, operator, registration)

    assert_refused(
        team, "memory.identity.machine-unknown", revoke, operator, Sender().machine["machine_id"]
    )
    assert revoke(colleague, machine_id) == "atualizado"
    assert stored() == {**expected, "active": False}
    assert_refused(team, "memory.identity.machine-revoked", answer, member, sender.check())
    before = team.rows()
    assert revoke(operator, machine_id) == "igual"
    assert team.rows() == before
    assert_refused(team, "memory.identity.machine-revoked", add, operator, newer)
    assert_refused(team, "memory.identity.machine-conflict", add, operator, registration_of(taken))
    team.operations.deactivate_person(PERSON)
    assert_refused(team, "memory.identity.person-unknown", add, operator, first)


def test_simultaneous_registrations_store_one_machine(team):
    first, second = team.connection, team.databases.connect(team.name, team.operator)
    # Nesse nível, a segunda não veria a máquina gravada enquanto ela esperava.
    second.execute("SET default_transaction_isolation = 'repeatable read'")
    for rival, expected in ((PERSON, "igual"), (OTHER_PERSON, "memory.identity.machine-conflict")):
        sender = Sender(PERSON)
        documents = [
            registration_of(signed(sender, person_id=rival, issued_at="2026-12-28T00:00:00Z")),
            registration_of(signed(sender)),
        ]
        assert second_waits(team, first, second, add, documents) == ["criado", expected]
        query = "SELECT declaration FROM team_memory_machines WHERE machine_id = %s"
        rows = first.execute(query, (sender.machine["machine_id"],)).fetchall()
        assert _values(rows) == [documents[0]["machine"]]


# Testes com banco 8 e 9.
def longest(prefix, limit=160):
    return prefix + "x" * (limit - len(prefix))


def test_limits_of_the_form_are_accepted_by_the_database(databases):
    """Nenhuma restrição da tabela recusa o que as regras do pedido e do cadastro aceitam."""
    operator, login = databases.login("operator"), databases.login("a")
    name = databases.database("limits", operator)
    connection = databases.connect(name, operator)
    tenant_id, team_id = longest("empresa-"), longest("time-")
    account = f"/{MAX_SAFE_INTEGER}"
    host = longest("forja-", 160 - len("gitlab:") - len(account))
    sender = Sender(f"gitlab:{host}{account}")
    assert len(sender.person_id) == 160

    operations = TeamOperations(connection, tenant_id)
    assert operations.declare() == "criado"
    context = {"kind": "component", "id": longest("componente-")}
    TeamMemoryStore(connection).put_catalog(
        [
            {**CATALOG[0], "tenant_id": tenant_id, "title": "\U0001f642" * 160, **reference}
            for reference in ({"kind": "team", "id": team_id}, context)
        ]
    )
    operations.add_person(login, sender.person_id)
    operations.add_member(sender.person_id, team_id, "builder")
    head, tail = "projects/grupo%2F", f"/issues/1/notes/{MAX_SAFE_INTEGER}"
    registration = registration_of(
        signed(sender, tenant_id=tenant_id),
        id=MAX_SAFE_INTEGER,
        endpoint=head + "p" * (1000 - len(head + tail)) + tail,
    )
    assert add(connection, registration, tenant_id) == "criado"

    request = sender.submit(
        tenant_id=tenant_id,
        team_id=team_id,
        record={
            "tenant_id": tenant_id,
            "team_id": team_id,
            "id": longest("memoria-"),
            "title": "\U0001f642" * 160,
            "content": "\U0001f642" * 20_000,
            "context": context,
            "layer_tags": [{"layer": "engineering", "context": context}],
        },
    )
    assert 240_000 < len(json.dumps(request).encode()) <= MAX_INPUT_BYTES
    member = databases.connect(name, login)
    assert answer(member, request, tenant_id) == received(request)
    assert answer(member, request, tenant_id) == received(request, "igual")
    [stored] = connection.execute(
        "SELECT request, request_hash FROM team_memory_requests"
    ).fetchall()
    assert (stored["request"], stored["request_hash"]) == (request, request_hash(request))
    assert signature_matches(stored["request"], sender.machine["public_key"])


def test_request_read_back_has_the_same_signature_and_hash(team):
    """O que a F5 confere antes de aprovar, com o exemplo assinado do contrato."""
    team.connection.execute("DELETE FROM team_memory_machines WHERE person_id = %s", (PERSON,))
    assert add(team.connection, REGISTRATION) == "criado"
    member = team.connect("a")
    assert answer(member, CHECK)["profile"] == "builder"
    # Fora da ordem canônica: o jsonb também não guarda a ordem dos campos.
    assert answer(member, dict(reversed(SUBMIT.items()))) == received(SUBMIT)
    [row] = team.connection.execute(
        "SELECT r.request, r.request_hash, m.declaration, m.evidence"
        " FROM team_memory_requests r JOIN team_memory_machines m USING (machine_id)"
    ).fetchall()
    assert row["request"] == SUBMIT
    assert signature_matches(row["request"], row["declaration"]["public_key"])
    assert request_hash(row["request"]) == row["request_hash"] == request_hash(SUBMIT)
    assert (row["declaration"], row["evidence"]) == (MACHINE, REGISTRATION["evidence"])
    assert signature_matches(row["declaration"], MACHINE["public_key"])
    changed = {**row["request"], "created_at": "2026-12-28T00:00:00Z"}
    assert not signature_matches(changed, MACHINE["public_key"])


# Testes com banco 1 e 6, pelos comandos: o critério de saída da F3.
class Commands:
    """Os comandos numa base, cada um com a conexão de um login. A configuração é só o ambiente."""

    def __init__(self, databases, monkeypatch, name, logins):
        self._databases, self._monkeypatch = databases, monkeypatch
        self.name, self.logins = name, logins
        monkeypatch.delenv("ORKMIND_DATABASE_URL", raising=False)
        monkeypatch.delenv("ORKMIND_ORGANIZATION_DATABASE_URL", raising=False)
        monkeypatch.setenv("ORKMIND_TEAM_TENANT", TENANT)

    def run(self, login, *arguments, document=None):
        """Os campos da resposta, ou só o código quando o comando recusa."""
        conninfo = self._databases.conninfo(self.name, self.logins[login])
        self._monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", conninfo)
        raw = None if document is None else json.dumps(document, ensure_ascii=True).encode()
        result = CliRunner().invoke(cli, ["team-memory", *arguments], input=raw)
        assert (result.stdout.count("\n"), result.stderr) == (1, "")
        answer = json.loads(result.stdout)
        assert answer.pop("schema") == "orkmind.team-memory-operation/v1"
        if answer.pop("state") == "ok":
            assert result.exit_code == 0
            return answer
        assert result.exit_code == 1 and list(answer) == ["error"]
        return answer["error"]

    def operate(self, *arguments, document=None):
        """Um comando de quem opera a instância: só o resultado, ou o código da recusa."""
        answer = self.run("operator", *arguments, document=document)
        return answer if isinstance(answer, str) else answer["result"]

    def request(self, login, document):
        return self.run(login, "request", document=document)


def test_exit_criterion_with_the_signed_examples(databases, monkeypatch):
    """A instância recusa a pessoa ou a máquina não identificada e aceita o envio identificado."""
    logins = {name: databases.login(name) for name in ("operator", "a", "b")}
    name = databases.database("exit", logins["operator"])
    commands = Commands(databases, monkeypatch, name, logins)
    request, operate = commands.request, commands.operate
    assert request("a", SUBMIT) == "memory.instance.undeclared"
    assert operate("declare", "--instance", TEAM) == "criado"
    operator = databases.connect(name, logins["operator"])
    TeamMemoryStore(operator).put_catalog(CATALOG)

    def add_member(login, person_id):
        person = ("--person", person_id)
        assert operate("add-person", "--login", logins[login], *person) == "criado"
        assert operate("add-member", *person, "--team", TEAM_ID, "--profile", "builder") == "criado"

    for field in ("person", "machine"):
        for absent in ({}, {f"{field}_id": None}, {f"{field}_id": ""}):
            document = {k: v for k, v in SUBMIT.items() if k != f"{field}_id"} | absent
            assert request("a", document) == f"memory.identity.{field}-missing"

    # Ninguém cadastrado; depois, só outra pessoa, com o login dela.
    for login in logins:
        assert request(login, SUBMIT) == "memory.identity.person-unknown"
    add_member("b", OTHER_PERSON)
    assert request("a", SUBMIT) == "memory.identity.person-unknown"
    assert request("b", SUBMIT) == "memory.identity.person-mismatch"

    # A pessoa com vínculo, sem a máquina, que ela mesma não cadastra; e a máquina de outra.
    add_member("a", PERSON)
    assert request("a", SUBMIT) == "memory.identity.machine-unknown"
    forbidden = "memory.access.forbidden"
    assert commands.run("a", "add-machine", document=REGISTRATION) == forbidden
    taken = Sender(PERSON)
    registration = registration_of(signed(taken, person_id=OTHER_PERSON))
    assert operate("add-machine", document=registration) == "criado"
    assert request("a", taken.submit()) == "memory.identity.machine-unknown"
    assert received_requests(operator) == []

    assert operate("add-machine", document=REGISTRATION) == "criado"
    assert request("b", SUBMIT) == "memory.identity.person-mismatch"
    assert request("a", CHECK) == {**received(CHECK, "identificado"), "profile": "builder"}
    assert received_requests(operator) == []
    accepted = {"request_id": SUBMIT["request_id"], "request_hash": SUBMIT_HASH}
    assert request("a", SUBMIT) == {"result": "recebido", **accepted}
    assert request("a", SUBMIT) == {"result": "igual", **accepted}
    assert received_requests(operator) == [(SUBMIT, SUBMIT_HASH)]
    assert visible(operator, "team_memory_records", "id") == []

    # Outro pedido, de quem foi desativado ou perdeu a máquina, volta a ser recusado.
    another = {**SUBMIT, "request_id": OTHER_ID}
    person = ("--person", PERSON)
    assert operate("deactivate-person", "--instance", TEAM, *person) == "atualizado"
    assert request("a", another) == "memory.identity.person-unknown"
    assert operate("add-person", "--login", logins["a"], *person) == "atualizado"
    revocation = ("revoke-machine", "--machine", MACHINE["machine_id"])
    assert commands.run("a", *revocation) == forbidden
    assert operate(*revocation) == "atualizado"
    assert request("a", another) == "memory.identity.machine-revoked"
    assert operate("add-machine", document=REGISTRATION) == "memory.identity.machine-revoked"
    assert received_requests(operator) == [(SUBMIT, SUBMIT_HASH)]


def test_exit_criterion_in_an_instance_of_the_previous_version(legacy, databases, monkeypatch):
    """`declare` atualiza a 0.6.0, e quem já era membro envia depois do cadastro da máquina."""
    logins = {**legacy.logins, "operator": legacy.operator}
    commands = Commands(databases, monkeypatch, legacy.name, logins)
    request, operate = commands.request, commands.operate
    member, renamed = legacy.senders["a"], Sender(NEW_ID)
    sent = member.submit()
    registration = registration_of(signed(member))
    before = legacy.rows(F2_TABLES)
    assert request("a", sent) == "memory.instance.undeclared"
    assert operate("add-machine", document=registration) == "memory.instance.undeclared"
    assert operate("declare", "--instance", TEAM) == "atualizado"
    assert operate("declare", "--instance", TEAM) == "igual"
    assert legacy.rows(F2_TABLES) == before

    assert request("a", sent) == "memory.identity.machine-unknown"
    assert operate("add-machine", document=registration) == "criado"
    assert request("a", sent) == received(sent)

    # Quem tem um id antigo só é identificado depois da troca, com o mesmo login e os vínculos.
    kept = person_rows(legacy, OLD_ID)
    registration = registration_of(signed(renamed))
    assert request("unknown", renamed.check()) == "memory.identity.person-mismatch"
    assert operate("add-machine", document=registration) == "memory.identity.person-unknown"
    ids = ("--person", OLD_ID, "--new-person", NEW_ID)
    assert operate("rename-person", *ids) == "atualizado"
    assert person_rows(legacy, NEW_ID) == kept
    assert request("unknown", renamed.check()) == "memory.identity.machine-unknown"
    assert operate("add-machine", document=registration) == "criado"
    other = renamed.submit(request_id=OTHER_ID, author={"profile": "maintainer"})
    assert request("unknown", other) == received(other)
    assert stored_requests(legacy) == [(r, request_hash(r)) for r in (sent, other)]
    assert legacy.rows(("team_memory_records",)) == [before[F2_TABLES.index("team_memory_records")]]


class PostgresCopy:
    """O `send` dos testes em memória, repetido com PostgreSQL pelo comando `request`.

    Cada envio usa uma base nova com o que a instância em memória tem naquele momento. A resposta,
    ou o código da recusa, e o que fica guardado têm de ser iguais.
    """

    INACTIVE = "github:github.com/9000000000000008"
    EARLIER = Sender("github:github.com/9000000000000009")

    def __init__(self, databases, monkeypatch):
        self._databases, self._monkeypatch = databases, monkeypatch
        self._in_memory = service_cases.send
        self._logins = {}
        self.sent = 0

    def login(self, name):
        if name not in self._logins:
            self._logins[name] = self._databases.login(name)
        return self._logins[name]

    def send(self, memory, request, login=None):
        login = login or login_of(request["person_id"])
        self.sent += 1
        commands, operator = self.copy(memory, login)
        before = received_requests(operator) if self.is_team(memory) else []
        known = set(memory.requests)
        try:
            expected = self._in_memory(memory, request, login)
        except ValueError as refusal:
            expected = str(refusal)
        assert commands.request(login, request) == expected
        new = [
            (r["request"], r["request_hash"]) for k, r in memory.requests.items() if k not in known
        ]
        if self.is_team(memory):
            assert received_requests(operator) == sorted(
                before + new, key=lambda stored: stored[0]["request_id"]
            )
        if login not in memory.logins:
            self.assert_never_registered(memory, commands, request, expected)
        if isinstance(expected, str):
            raise ValueError(expected)
        return expected

    def assert_never_registered(self, memory, commands, request, expected):
        """Sem cadastro nenhum, o login não lê a declaração, e a regra 9 vem antes da 7 e da 8."""
        self.login("never-registered")
        form = "memory.identity.person-missing", "memory.identity.machine-missing"
        if memory.declaration is not None and expected not in form:
            expected = "memory.identity.person-unknown"
        assert commands.request("never-registered", request) == expected

    @staticmethod
    def is_team(memory):
        return memory.declaration is not None and memory.declaration.kind == TEAM

    def copy(self, memory, sender_login):
        """A base nova e a conexão de quem a opera."""
        self.login(sender_login)
        operator = self.login("operator")
        name = self._databases.database(f"copy{self.sent}", operator)
        connection = self._databases.connect(name, operator)
        commands = Commands(self._databases, self._monkeypatch, name, self._logins)
        if memory.declaration is None:
            return commands, connection
        tenant_id = memory.declaration.tenant_id
        if memory.declaration.kind == ORGANIZATION:
            assert not memory.logins
            organization = OrganizationOperations(connection, tenant_id)
            organization.declare()
            organization.add_reader(self.login(sender_login), self.INACTIVE)
            organization.deactivate_person(self.INACTIVE)
            return commands, connection

        operations = TeamOperations(connection, tenant_id)
        operations.declare()
        TeamMemoryStore(connection).put_catalog(memory.catalog)
        people = dict(memory.logins)
        # Em memória basta o login não existir. No banco, quem não tem pessoa ativa e ainda lê a
        # declaração é quem foi desativado.
        people.setdefault(sender_login, self.INACTIVE)
        for login, person_id in people.items():
            operations.add_person(self.login(login), person_id)
        for (person_id, team_id), profile in memory.members.items():
            operations.add_member(person_id, team_id, profile)
        for person_id in people.values():
            if person_id not in memory.active_people:
                operations.deactivate_person(person_id)
        for machine in memory.machines.values():
            insert_machine(connection, machine["declaration"], active=machine["active"])
        for received_before in memory.requests.values():
            self.copy_request(connection, memory, received_before["request"])
        return commands, connection

    def copy_request(self, connection, memory, request):
        """Um id já recebido. O banco não guarda pedido de máquina sem cadastro: o id fica com outra
        pessoa, e continua recebido."""
        if request["machine_id"] not in memory.machines:
            connection.execute(
                "INSERT INTO team_memory_people (person_id, login) VALUES (%s, 'earlier')",
                (self.EARLIER.person_id,),
            )
            insert_machine(connection, self.EARLIER.machine)
            request = self.EARLIER.submit(request_id=request["request_id"])
        assert insert(connection, request) == 1


@pytest.fixture
def postgres_copy(databases, monkeypatch):
    copy = PostgresCopy(databases, monkeypatch)
    monkeypatch.setattr(service_cases, "send", copy.send)
    yield copy
    assert copy.sent > 0


@pytest.mark.parametrize(
    "first",
    range(len(service_cases.RULES) + 1),
    ids=[*(name for name, _ in service_cases.RULES), "none"],
)
def test_exit_criterion_refuses_by_the_same_rule_as_in_memory(postgres_copy, first):
    service_cases.test_first_failing_rule_decides_the_refusal(first)


@pytest.mark.parametrize(
    "case", service_cases.CORPUS_REQUESTS, ids=[c["name"] for c in service_cases.CORPUS_REQUESTS]
)
def test_exit_criterion_answers_the_corpus_as_in_memory(postgres_copy, case):
    service_cases.test_requests_of_the_corpus(case)


# Os mesmos casos do teste em memória, lidos da marca dele.
[RECORD_CASES] = service_cases.test_record_is_the_one_of_the_request.pytestmark


@pytest.mark.parametrize(*RECORD_CASES.args)
def test_exit_criterion_refuses_the_same_records_as_in_memory(
    postgres_copy, record, author, reason
):
    service_cases.test_record_is_the_one_of_the_request(record, author, reason)


@pytest.mark.parametrize(
    "scenario",
    [
        service_cases.test_only_identified_person_and_machine_submit,
        service_cases.test_reader_never_submits,
        service_cases.test_resubmission_is_stored_once,
        service_cases.test_identity_check_returns_the_profile_and_stores_nothing,
    ],
    ids=lambda scenario: scenario.__name__.removeprefix("test_"),
)
def test_exit_criterion_repeats_the_scenarios_in_memory(postgres_copy, scenario):
    scenario()


def test_exit_criterion_needs_a_membership_in_the_team_as_in_memory(postgres_copy):
    """O perfil desconhecido do teste em memória não existe aqui: a tabela não o aceita."""
    sender = Sender()
    memory = service_cases.team_database(sender.machine)
    for request in (sender.submit(team_id=OTHER_TEAM), sender.check(team_id=OTHER_TEAM)):
        service_cases.assert_refused("memory.access.forbidden", memory, request)
