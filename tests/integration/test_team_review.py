"""RM-121 F5 (orkastery): a revisão das memórias do time com PostgreSQL.

O que só o banco prova: a forma dos pedidos guardados, quem lê pedido, decisão e chave por conexão
direta, e a atualização de uma instância que ainda não tem a revisão.
"""

import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, UniqueViolation
from psycopg.types.json import Jsonb

from orkmind.core.team_identity import REQUEST_ADAPTER
from orkmind.core.team_memory import IMPORTANCES, PROFILES, RECORD_ADAPTER
from orkmind.store.team_memory_instance import TeamOperations
from tests.integration.team_memory_databases import disposable_databases
from tests.integration.test_team_identity import (
    F2_TABLES,
    IDENTITY_TABLES,
    OTHER_TEAM,
    PERMISSION,
    Commands,
    IdentityDatabase,
    exists,
    insert,
    visible,
)
from tests.unit.test_team_identity_service import PERSON, TEAM_ID, TENANT, Sender

pytestmark = pytest.mark.integration

MAINTAINER = "github:github.com/9000000000000005"
ARCHITECT = "github:github.com/9000000000000006"
LEADERSHIP = "github:github.com/9000000000000007"
REVIEW_TABLES = (*F2_TABLES, *IDENTITY_TABLES, "team_memory_decisions")
HASH = "0" * 64
MERGE = {
    "forge": "github",
    "host": "github.com",
    "id": 42,
    "endpoint": "repos/empresa-exemplo/rede/pulls/42",
    "commit": "1f0e2d3c4b5a69788796a5b4c3d2e1f001234567",
    "merged_by": ARCHITECT,
    "sha256": HASH,
}


@pytest.fixture
def databases():
    with disposable_databases() as created:
        yield created


class ReviewDatabase(IdentityDatabase):
    """A base da F3 com Mantenedor, Arquiteto e Liderança do mesmo time, cada um com a máquina."""

    def register(self):
        for name, person_id in (
            ("maintainer", MAINTAINER),
            ("architect", ARCHITECT),
            ("leadership", LEADERSHIP),
        ):
            self.senders[name] = Sender(person_id)
            self.logins[name] = self.databases.login(name)
        super().register()

    @staticmethod
    def memberships():
        return (
            *IdentityDatabase.memberships(),
            ("maintainer", TEAM_ID, "maintainer"),
            ("architect", TEAM_ID, "architect"),
            ("leadership", TEAM_ID, "leadership"),
        )

    def grant_all(self, name):
        for table in REVIEW_TABLES:
            self.connection.execute(f'GRANT ALL ON {table} TO "{self.logins[name]}"')

    def machine_id(self, name):
        return self.senders[name].machine["machine_id"]

    def store(self, name, number, operation="memory.submit", **changes):
        """Guarda um pedido da pessoa como quem opera a base e devolve o `request_id`."""
        request = self.senders[name].submit(
            request_id=request_id(number), operation=operation, **changes
        )
        assert insert(self.connection, request) == 1
        return request["request_id"]

    def decide(self, decided, by, name, status="refused", reason="Repetida.", evidence=None):
        self.connection.execute(
            "INSERT INTO team_memory_decisions"
            " (request_id, decision_request_id, status, person_id, reason, evidence)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (decided, by, status, self.senders[name].person_id, reason, evidence),
        )


class OperationsWithoutReview(TeamOperations):
    """O `declare` da versão que tem a F3 e a F4, e não tem a revisão."""

    scripts = TeamOperations.scripts[:-1]


class DatabaseWithoutReview(ReviewDatabase):
    """A mesma base como a versão com a F4 a deixa."""

    def prepare(self):
        assert OperationsWithoutReview(self.connection, TENANT).declare() == "criado"


@pytest.fixture
def team(databases):
    return ReviewDatabase(databases)


@pytest.fixture
def earlier(databases):
    return DatabaseWithoutReview(databases)


def request_id(number):
    return f"{number:08d}-3333-4333-8333-333333333333"


def structure(connection):
    """Tabelas, restrições, índices, regras por linha, funções e permissões."""
    queries = (
        "SELECT table_name, column_name, data_type, is_nullable, column_default"
        " FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2",
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
        " FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1",
        "SELECT tablename, policyname, cmd, qual, with_check FROM pg_policies ORDER BY 1, 2",
        "SELECT relname, relrowsecurity, ARRAY(SELECT x::text FROM unnest(relacl) x ORDER BY 1)"
        " FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY 1",
        "SELECT attrelid::regclass::text, attname,"
        " ARRAY(SELECT x::text FROM unnest(attacl) x ORDER BY 1)"
        " FROM pg_attribute WHERE attacl IS NOT NULL"
        " AND attrelid = 'team_memory_requests'::regclass ORDER BY 1, 2",
        "SELECT pg_get_functiondef(oid), ARRAY(SELECT x::text FROM unnest(proacl) x ORDER BY 1)"
        " FROM pg_proc WHERE pronamespace = 'public'::regnamespace ORDER BY 1",
    )
    return [connection.execute(query).fetchall() for query in queries]


def conforms(adapter, document):
    try:
        adapter.validate_python(document)
    except ValueError:
        return False
    return True


def reviews(connection, machine_id):
    query = "SELECT team_memory_reviews_machine(%s)::text AS found"
    [row] = connection.execute(query, (machine_id,)).fetchall()
    return (row["found"] if isinstance(row, dict) else row[0]) == "true"


@pytest.mark.parametrize("granted", [False, True], ids=["as registered", "with ALL granted"])
def test_direct_connection_reads_only_what_the_profile_allows(team, granted):
    """Cada perfil do time, o autor, a Liderança de outro time, quem não tem vínculo e um login sem
    cadastro. Com toda permissão dada, sobra só a regra por linha."""
    refused_one = team.store("a", 1)
    pending = team.store("maintainer", 2)
    decision = team.store(
        "architect", 3, "review.refuse", payload={"request_hash": HASH, "reason": "Repetida."}
    )
    team.decide(refused_one, decision, "architect")
    elsewhere = team.store("b", 4, team_id=OTHER_TEAM)
    team.decide(elsewhere, elsewhere, "b", status="approved", reason=None)

    received = [refused_one, pending, decision]
    signers = ["a", "maintainer", "architect"]
    expected = {
        # pedidos, decisões e donos das máquinas que cada login lê
        "a": ([refused_one], [refused_one], ["a"]),
        "maintainer": ([pending], [], ["maintainer"]),
        "architect": (received, [refused_one], signers),
        "leadership": (received, [refused_one], [*signers, "leadership"]),
        "reader": ([], [], ["reader"]),
        "teamless": ([], [], ["teamless"]),
        "b": ([elsewhere], [elsewhere], ["b"]),
    }
    connections = {name: team.connect(name) for name in (*expected, "unknown")}
    if granted:
        for name in connections:
            team.grant_all(name)

    def assert_reads(name, requests, decisions, machines):
        connection = connections[name]
        assert visible(connection, "team_memory_requests", "request_id") == sorted(requests)
        assert visible(connection, "team_memory_decisions", "request_id") == sorted(decisions)
        keys = sorted(map(team.machine_id, machines))
        assert visible(connection, "team_memory_machines", "machine_id") == keys

    for name, rows in expected.items():
        assert_reads(name, *rows)
        # A função usada na regra não conta nada a mais do que as linhas acima.
        reviewed = name in ("architect", "leadership")
        assert reviews(connections[name], team.machine_id("maintainer")) is reviewed
        assert reviews(connections[name], team.machine_id("reader")) is False

    # O autor lê o motivo e quem decidiu, sem ler o pedido de quem decidiu.
    [row] = connections["a"].execute(
        "SELECT status, reason, person_id FROM team_memory_decisions"
    ).fetchall()
    assert row == ("refused", "Repetida.", ARCHITECT)

    # Um login sem cadastro não lê nada, nem com toda permissão.
    for table in REVIEW_TABLES[-3:]:
        if granted:
            assert visible(connections["unknown"], table, "1") == []
        else:
            with pytest.raises(InsufficientPrivilege, match=PERMISSION):
                visible(connections["unknown"], table, "1")

    # Um pedido do mesmo autor em outro time mostra a chave dele a quem revisa lá, e só esse pedido.
    team.operations.add_member(PERSON, OTHER_TEAM, "builder")
    another = team.store("a", 5, team_id=OTHER_TEAM)
    assert_reads("b", [elsewhere, another], [elsewhere], ["a", "b"])
    assert_reads("architect", *expected["architect"])
    assert_reads("a", [refused_one, another], [refused_one], ["a"])

    # Quem deixa de revisar deixa de ler, na mesma conexão, e fica só com o que é seu.
    for change in (
        lambda: team.operations.add_member(ARCHITECT, TEAM_ID, "maintainer"),
        lambda: team.operations.add_member(ARCHITECT, TEAM_ID, "reader"),
        lambda: team.operations.revoke_member(ARCHITECT, TEAM_ID),
    ):
        change()
        assert_reads("architect", [decision], [], ["architect"])
        assert reviews(connections["architect"], team.machine_id("a")) is False
        team.operations.add_member(ARCHITECT, TEAM_ID, "architect")
        assert_reads("architect", *expected["architect"])
    team.operations.deactivate_person(LEADERSHIP)
    assert_reads("leadership", [], [], [])
    # O autor sem vínculo ativo continua lendo o que enviou e a decisão.
    team.operations.revoke_member(PERSON, TEAM_ID)
    assert_reads("a", [refused_one, another], [refused_one], ["a"])


TAG = {"layer": "factory", "context": {"kind": "system", "id": "a"}}
LONGEST = "a" * 160


def _author(sender, **changes):
    identity = {"person_id": sender.person_id, "machine_id": sender.machine["machine_id"]}
    return {**identity, "profile": "builder", **changes}


def test_direct_connection_stores_only_well_formed_requests(team):
    sender, member = team.senders["a"], team.connect("a")
    number = iter(range(1, 1000))

    def send(connection, **changes):
        request = sender.submit(request_id=request_id(next(number)), **changes)
        return request, lambda: insert(connection, request)

    def assert_refused(connection, request, store, adapter=REQUEST_ADAPTER, document=None):
        """O banco recusa, e o serviço também recusaria: ele nunca aceita o que o banco recusa."""
        assert not conforms(adapter, request if document is None else document)
        with pytest.raises(CheckViolation, match="team_memory_requests_document"):
            store()

    # Os maiores valores do contrato entram. O tamanho conta caracteres, e não bytes.
    for record in (
        *({"importance": importance} for importance in IMPORTANCES),
        *({"author": _author(sender, profile=profile)} for profile in PROFILES),
        {
            "id": LONGEST,
            "tenant_id": LONGEST,
            "team_id": LONGEST,
            "title": "\U0001f600" * 160,
            "content": "\U0001f600" * 20000,
            "context": {"kind": "environment", "id": LONGEST},
            "layer_tags": [{**TAG, "context": {"kind": "system", "id": LONGEST}}] * 30,
        },
        {"title": "a", "content": "\n", "id": "A.b_c:d/e-1"},
    ):
        request, store = send(member, record=record)
        assert conforms(RECORD_ADAPTER, request["payload"])
        assert store() == 1

    well_formed = sender.submit()["payload"]
    context = well_formed["context"]
    malformed = [
        *([], [well_formed], "text", 1, None, {}),
        *({key: v for key, v in well_formed.items() if key != field} for field in well_formed),
        *({**well_formed, field: None} for field in well_formed),
        *(
            {**well_formed, **change}
            for change in (
                {"extra": "a"},
                {"schema": "orkmind.team-memory-record/v2"},
                {"title": ""},
                {"title": "a" * 161},
                {"title": 1},
                {"title": ["a"]},
                {"content": ""},
                {"content": "a" * 20001},
                {"content": {"text": "a"}},
                {"importance": "critical"},
                {"importance": ["low"]},
                {"id": ""},
                {"id": "a" * 161},
                {"id": "com espaço"},
                {"id": "a\n"},
                {"id": "-a"},
                {"id": 1},
                {"tenant_id": "a" * 161},
                {"team_id": "a" * 161},
                {"context": "component"},
                {"context": [context]},
                {"context": {**context, "extra": 1}},
                {"context": {**context, "kind": "team/x"}},
                {"context": {**context, "id": "a" * 161}},
                {"context": {"kind": context["kind"]}},
                {"layer_tags": []},
                {"layer_tags": [TAG] * 31},
                {"layer_tags": TAG},
                {"layer_tags": [TAG, "text"]},
                {"layer_tags": [TAG, None]},
                {"layer_tags": [[TAG]]},
                {"layer_tags": [{**TAG, "extra": 1}]},
                {"layer_tags": [{**TAG, "layer": "outra"}]},
                {"layer_tags": [{**TAG, "layer": None}]},
                {"layer_tags": [TAG, {"layer": "factory"}]},
                {"layer_tags": [{**TAG, "context": {"kind": "system", "id": "a" * 161}}]},
                {"author": PERSON},
                {"author": _author(sender, extra=1)},
                {"author": _author(sender, profile="owner")},
                {"author": _author(sender, person_id="a" * 161)},
                {"author": _author(sender, machine_id=None)},
            )
        ),
    ]
    before = team.rows(REVIEW_TABLES)
    for payload in malformed:
        for operation in ("memory.submit", "memory.write"):
            # Quem opera a base também não passa da restrição.
            for connection in (member, team.connection)[operation == "memory.write" :]:
                request, store = send(connection, payload=payload, operation=operation)
                assert_refused(connection, request, store, RECORD_ADAPTER, payload)

    # O documento em volta do registro também é fechado.
    for change in (
        {"extra": "a"},
        {"created_at": "2026-12-29"},
        {"created_at": "2026-12-29T12:00:00Z" + " " * 1000},
        {"created_at": 1},
        {"operation": "catalog.read"},
        {"operation": "review.list"},
        {"operation": "memory.delete"},
        {"operation": None},
    ):
        assert_refused(member, *send(member, **change))
    request = sender.submit(request_id=request_id(next(number)))
    for signature in (None, "", request["signature"] + "A" * 1000):
        changed = {**request, "signature": signature}
        assert_refused(member, changed, lambda changed=changed: insert(member, changed))
    for field in ("signature", "created_at", "payload", "operation"):
        changed = {key: value for key, value in request.items() if key != field}
        assert_refused(member, changed, lambda changed=changed: insert(member, changed))
    assert team.rows(REVIEW_TABLES) == before


def test_stored_decisions_have_the_form_of_the_contract(team):
    """Os outros três pedidos que gravam e a tabela de decisões. A restrição vale também para quem
    opera a base, que é quem grava aqui."""
    sender = team.senders["architect"]
    approve = {"request_hash": HASH, "evidence": None}
    refuse = {"request_hash": HASH, "reason": "a"}
    change = {"person_id": PERSON, "profile": "reader"}
    project = {
        "forge": "gitlab",
        "endpoint": "projects/grupo%2Frede/merge_requests/9007199254740991",
        "id": 9007199254740991,
    }
    accepted = [
        ("review.approve", approve),
        ("review.approve", {**approve, "evidence": MERGE}),
        ("review.approve", {**approve, "evidence": {**MERGE, **project}}),
        ("review.refuse", refuse),
        ("review.refuse", {**refuse, "reason": "\U0001f600" * 500}),
        *(("profile.change", {**change, "profile": profile}) for profile in PROFILES),
    ]
    rejected = [
        *(("review.approve", payload) for payload in (None, {}, [approve], refuse)),
        ("review.approve", {"request_hash": HASH}),
        ("review.approve", {**approve, "extra": 1}),
        ("review.approve", {**approve, "request_hash": "A" * 64}),
        *(("review.approve", {**approve, "evidence": e}) for e in ({}, [], "text", False)),
        *(
            ("review.approve", {**approve, "evidence": {**MERGE, **wrong}})
            for wrong in (
                {"extra": 1},
                {"forge": "outra"},
                {"host": "a" * 161},
                {"id": 0},
                {"id": 1.5},
                {"id": "42"},
                {"endpoint": ""},
                {"endpoint": "a" * 1001},
                {"commit": "a" * 39},
                {"merged_by": "a" * 161},
                {"sha256": None},
            )
        ),
        *(
            ("review.approve", {**approve, "evidence": {k: v for k, v in MERGE.items() if k != f}})
            for f in MERGE
        ),
        ("review.refuse", approve),
        ("review.refuse", {**refuse, "evidence": None}),
        *(("review.refuse", {**refuse, "reason": r}) for r in ("", "a" * 501, None, 1)),
        ("profile.change", {**change, "profile": "owner"}),
        ("profile.change", {**change, "person_id": "a" * 161}),
        ("profile.change", {**change, "team_id": TEAM_ID}),
        ("profile.change", {"profile": "reader"}),
    ]
    for number, (operation, payload) in enumerate([*accepted, *rejected]):
        request = sender.submit(
            request_id=request_id(number), operation=operation, payload=payload
        )
        assert conforms(REQUEST_ADAPTER, request) is (number < len(accepted)), payload
        if number < len(accepted):
            assert insert(team.connection, request) == 1
        else:
            with pytest.raises(CheckViolation, match="team_memory_requests_document"):
                insert(team.connection, request)

    first, second, third = (request_id(number) for number in range(3))
    for wrong in (
        {"status": "pending"},
        {"reason": None},
        {"reason": ""},
        {"reason": "a" * 501},
        {"evidence": Jsonb(MERGE)},
        {"status": "approved"},
        {"status": "approved", "reason": None, "evidence": Jsonb({})},
        {"status": "approved", "reason": None, "evidence": Jsonb(None)},
    ):
        with pytest.raises(CheckViolation):
            team.decide(first, second, "architect", **wrong)
    team.decide(first, second, "architect", "approved", None, Jsonb(MERGE))
    # Uma decisão por pedido, e cada pedido de decisão decide um só.
    for decided, by in ((first, third), (third, second)):
        with pytest.raises(UniqueViolation):
            team.decide(decided, by, "architect")


def test_declare_changes_nothing_when_a_stored_request_is_malformed(
    earlier, databases, monkeypatch
):
    """A instância da versão com a F4, com um pedido bom e um que só a conexão direta grava."""
    sender, member = earlier.senders["a"], earlier.connect("a")
    good = sender.submit(request_id=request_id(1))
    malformed = sender.submit({"title": "a" * 161}, request_id=request_id(2))
    assert insert(member, good) == 1
    assert insert(member, malformed) == 1
    tables = (*F2_TABLES, *IDENTITY_TABLES)
    rows, objects = earlier.rows(tables), structure(earlier.connection)
    commands = Commands(
        databases, monkeypatch, earlier.name, {**earlier.logins, "operator": earlier.operator}
    )

    with pytest.raises(CheckViolation, match="team_memory_requests_document"):
        earlier.operations.declare()
    # Pelo comando, a recusa manda olhar o log do banco, que cita a restrição.
    declare = ("operator", "declare", "--instance", "team")
    assert commands.run(*declare) == "memory.instance.unavailable"
    assert earlier.rows(tables) == rows
    assert structure(earlier.connection) == objects
    # A instância continua recebendo pedidos como antes.
    assert insert(member, sender.submit(request_id=request_id(3))) == 1
    assert visible(member, "team_memory_requests", "request_id") == [
        request_id(number) for number in (1, 2, 3)
    ]

    earlier.connection.execute(
        "DELETE FROM team_memory_requests WHERE request_id = %s", (request_id(2),)
    )
    rows = earlier.rows(tables)
    assert commands.run(*declare) == {"result": "atualizado"}
    updated = structure(earlier.connection)
    assert updated != objects
    assert earlier.operations.declare() == "igual"
    assert earlier.rows(REVIEW_TABLES) == [*rows, []]
    assert structure(earlier.connection) == updated

    # Quem já estava cadastrado lê a revisão sem um novo cadastro, e os pedidos antigos estão lá.
    kept = [request_id(1), request_id(3)]
    for name in ("architect", "leadership", "a"):
        connection = earlier.connect(name)
        assert visible(connection, "team_memory_requests", "request_id") == kept
        assert visible(connection, "team_memory_decisions", "request_id") == []
        assert exists(connection, request_id(1)) is True
    with pytest.raises(CheckViolation):
        insert(member, malformed)

    # Uma instância nova, com as mesmas pessoas, fica igual à atualizada.
    connection = databases.connect(databases.database("new", earlier.operator), earlier.operator)
    operations = TeamOperations(connection, TENANT)
    assert operations.declare() == "criado"
    for name, person in earlier.senders.items():
        operations.add_person(earlier.logins[name], person.person_id)
    for name, team_id, profile in earlier.memberships():
        operations.add_member(earlier.senders[name].person_id, team_id, profile)
    assert structure(connection) == updated
