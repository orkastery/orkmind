"""RM-121 F3 (orkastery): a identidade de pessoa e máquina na instância do Time com PostgreSQL.

O que só o banco prova: as tabelas de máquinas e de pedidos, a regra por linha para quem grava sem o
serviço e a atualização de uma instância da 0.6.0. As regras do contrato, na ordem dele, ficam em
`tests/unit/test_team_identity_service.py` e `tests/unit/test_team_identity_machines.py`.
"""

import json
from importlib import resources

import pytest
from psycopg.errors import CheckViolation, ForeignKeyViolation, InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.core.team_identity import request_hash
from orkmind.core.team_memory_access import open_team_record
from orkmind.store.team_memory import TeamMemoryStore
from orkmind.store.team_memory_instance import PostgresTeamInstance, TeamOperations
from tests.integration.team_memory_databases import disposable_databases
from tests.unit.test_team_identity_service import (
    CATALOG,
    MACHINE,
    OTHER_ID,
    OTHER_PERSON,
    PERSON,
    SUBMIT,
    TEAM_ID,
    TENANT,
    Sender,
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
        values = {key: declaration[key] for key in ("machine_id", "tenant_id", "person_id")}
        self.connection.execute(
            "INSERT INTO team_memory_machines"
            " (machine_id, tenant_id, person_id, declaration, evidence)"
            " VALUES (%(machine_id)s, %(tenant_id)s, %(person_id)s, %(declaration)s, %(evidence)s)",
            {
                **values,
                "declaration": Jsonb(declaration),
                "evidence": Jsonb(EVIDENCE),
                **columns,
            },
        )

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
