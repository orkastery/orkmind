"""RM-121 F5 (orkastery): a revisão das memórias do time com PostgreSQL.

O que só o banco prova: a forma dos pedidos guardados, quem lê pedido, decisão e chave por conexão
direta, quem decide, grava memória e troca perfil por ela, a atualização de uma instância que ainda
não tem a revisão, e as leituras e gravações que o serviço usa. Também as decisões ao mesmo tempo, a
falha no meio da gravação e a memória aprovada nas ferramentas e no índice da F2. O critério de
saída, no fim deste arquivo, repete pelo comando `request` os casos de
`tests/unit/test_team_review.py`.
"""

import copy
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import count, product
from threading import Barrier

import pytest
from mcp.types import CallToolRequestParams
from psycopg import OperationalError
from psycopg.errors import CheckViolation, InsufficientPrivilege, UniqueViolation
from psycopg.types.json import Jsonb

from orkmind.core.company_brain import digest
from orkmind.core.team_identity import REQUEST_ADAPTER, request_hash
from orkmind.core.team_identity_access import MAX_LISTED, Decision, RegisteredMachine
from orkmind.core.team_memory import IMPORTANCES, PROFILES, RECORD_ADAPTER
from orkmind.core.team_memory_access import list_team_records
from orkmind.core.team_memory_index import index_entry_from_record
from orkmind.mcp import server
from orkmind.store.team_identity import PostgresRequestInstance
from orkmind.store.team_memory import TeamMemoryStore
from orkmind.store.team_memory_instance import PostgresTeamInstance, TeamOperations
from orkmind.store.team_memory_organization import OrganizationOperations
from tests.integration.team_memory_databases import disposable_databases
from tests.integration.test_team_identity import (
    F2_TABLES,
    IDENTITY_TABLES,
    OTHER_TEAM,
    PERMISSION,
    READER,
    RECORD,
    ROW_SECURITY,
    Commands,
    IdentityDatabase,
    PreviousDatabase,
    exists,
    insert,
    insert_machine,
    refused,
    second_waits,
    visible,
    wait_until_blocked,
)
from tests.integration.test_team_identity import answer as answer_request
from tests.unit import test_team_identity_service as service_cases
from tests.unit import test_team_review as review_cases
from tests.unit.test_team_identity_machines import registration_of
from tests.unit.test_team_identity_machines import signed as signed_machine
from tests.unit.test_team_identity_service import (
    PERSON,
    TEAM_ID,
    TENANT,
    Sender,
    login_of,
    received,
)
from tests.unit.test_team_review import REVIEWERS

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
        insert_decision(
            self.connection, decided, by, self.senders[name].person_id, status, reason, evidence
        )

    def approve(self, connection, name, number, request, evidence=None):
        """A pessoa aprova o pedido pela conexão dela: guarda o pedido assinado e a decisão."""
        payload = {"request_hash": request_hash(request), "evidence": evidence}
        approval = self.senders[name].submit(
            request_id=request_id(number), operation="review.approve", payload=payload
        )
        assert insert(connection, approval) == 1
        assert insert_decision(
            connection,
            request["request_id"],
            approval["request_id"],
            self.senders[name].person_id,
            evidence=evidence and Jsonb(evidence),
        ) == 1


class OperationsWithoutReview(TeamOperations):
    """O `declare` numa base nova e o cadastro da versão que tem a F3 e a F4, sem a revisão."""

    # Para antes do SQL da revisão, que não é o último.
    scripts = TeamOperations.scripts[: TeamOperations.scripts.index("team_memory_review_v1.sql")]

    def _has_review(self):
        """Essa versão não a procura, e não dá as permissões dela mesmo quando existe."""
        return False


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
        (
            "SELECT table_name, column_name, data_type, is_nullable, column_default"
            " FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2"
        ),
        (
            "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
            " FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2"
        ),
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1",
        "SELECT tablename, policyname, cmd, qual, with_check FROM pg_policies ORDER BY 1, 2",
        (
            "SELECT relname, relrowsecurity, ARRAY(SELECT x::text FROM unnest(relacl) x ORDER BY 1)"
            " FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
            " ORDER BY 1"
        ),
        (
            "SELECT attrelid::regclass::text, attname,"
            " ARRAY(SELECT x::text FROM unnest(attacl) x ORDER BY 1)"
            " FROM pg_attribute WHERE attacl IS NOT NULL"
            " AND attrelid::regclass::text LIKE 'team_memory_%' ORDER BY 1, 2"
        ),
        (
            "SELECT pg_get_functiondef(oid), ARRAY(SELECT x::text FROM unnest(proacl) x ORDER BY 1)"
            " FROM pg_proc WHERE pronamespace = 'public'::regnamespace ORDER BY 1"
        ),
    )
    return [connection.execute(query).fetchall() for query in queries]


def conforms(adapter, document):
    try:
        adapter.validate_python(document)
    except ValueError:
        return False
    return True


def answer(connection, function, *values):
    marks = ", ".join(["%s"] * len(values))
    [row] = connection.execute(f"SELECT {function}({marks}) AS found", values).fetchall()
    return row["found"] if isinstance(row, dict) else row[0]


def reviews(connection, machine_id):
    return answer(connection, "team_memory_reviews_machine", machine_id)


def record_exists(connection, record_id):
    return answer(connection, "team_memory_record_exists", record_id)


def change_profile(connection, person_id, profile, team_id=TEAM_ID):
    return answer(connection, "team_memory_change_profile", team_id, person_id, profile)


def insert_decision(
    connection, decided, by, person_id, status="approved", reason=None, evidence=None, **columns
):
    """Grava a decisão sem passar pelo serviço."""
    values = {
        "request_id": decided,
        "decision_request_id": by,
        "status": status,
        "person_id": person_id,
        "reason": reason,
        "evidence": evidence,
        **columns,
    }
    return _insert(connection, "team_memory_decisions", values)


def insert_record(connection, record, /, on_conflict="", **columns):
    """Grava a memória sem passar pelo serviço. `columns` muda a linha sem mudar o registro."""
    values = {
        **{key: record[key] for key in ("tenant_id", "id", "team_id", "importance")},
        "record": Jsonb(record),
        "content_hash": digest(record),
        **columns,
    }
    return _insert(connection, "team_memory_records", values, on_conflict)


def _insert(connection, table, values, on_conflict=""):
    names, marks = ", ".join(values), ", ".join(f"%({name})s" for name in values)
    return connection.execute(
        f"INSERT INTO {table} ({names}) VALUES ({marks}) {on_conflict}", values
    ).rowcount


@contextmanager
def refused_by_the_database(team, reason=ROW_SECURITY):
    """O banco recusa o comando, e nada do que está guardado muda."""
    before = team.rows(REVIEW_TABLES)
    with pytest.raises(InsufficientPrivilege, match=reason):
        yield
    assert team.rows(REVIEW_TABLES) == before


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


def test_direct_connection_refuses_a_reason_with_only_spaces(team):
    """Os espaços são os que o `str.strip()` do Python remove, a regra de `Refusal`."""
    sender, member = team.senders["architect"], team.connect("architect")
    number = iter(range(1, 1000))
    spaces = [char for char in map(chr, range(1, sys.maxunicode + 1)) if not char.strip()]

    def refusal(reason):
        return sender.submit(
            request_id=request_id(next(number)),
            operation="review.refuse",
            payload={"request_hash": HASH, "reason": reason},
        )

    # Espaço em volta do texto entra, e também o que parece espaço e o Python não remove.
    for reason in (" a ", "\u2003a\n", "\u200b", "\ufeff"):
        request = refusal(reason)
        assert conforms(REQUEST_ADAPTER, request), ascii(reason)
        assert insert(member, request) == 1

    decided = team.store("a", next(number))
    by = team.store(
        "architect",
        next(number),
        "review.refuse",
        payload={"request_hash": HASH, "reason": "a"},
    )
    before = team.rows(REVIEW_TABLES)
    for reason in (*spaces, "   ", " \t\n ", "\u00a0\u2003", " " * 500, "".join(spaces)):
        request = refusal(reason)
        assert not conforms(REQUEST_ADAPTER, request), ascii(reason)
        # Quem opera a base também não passa da restrição, nem na tabela de decisões.
        for connection in (member, team.connection):
            with pytest.raises(CheckViolation, match="team_memory_requests_document"):
                insert(connection, request)
        with pytest.raises(CheckViolation, match="team_memory_decisions_reason_check"):
            team.decide(decided, by, "architect", reason=reason)
    assert team.rows(REVIEW_TABLES) == before

    # O conjunto do banco é o do Python, caractere por caractere. Substitutos não são texto.
    refused_by_the_function = team.connection.execute(
        "SELECT chr(n) AS char FROM (SELECT generate_series(1, 55295) AS n"
        " UNION ALL SELECT generate_series(57344, 1114111)) AS points"
        " WHERE NOT team_memory_is_reason(chr(n)) ORDER BY n"
    ).fetchall()
    assert [row["char"] for row in refused_by_the_function] == spaces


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


GRANTED = pytest.mark.parametrize(
    "granted", [False, True], ids=["as registered", "with ALL granted"]
)
NOT_REVIEWERS = ("a", "maintainer", "reader", "teamless", "b")
OTHER_NAME = "github:github.com/9000000000000099"


def assert_nothing_changes_or_disappears(team, connection, granted):
    """Nenhuma linha guardada pode ser alterada ou apagada, nem com toda permissão."""
    before = team.rows(REVIEW_TABLES)
    for statement in (
        "UPDATE team_memory_requests SET request_hash = repeat('0', 64)",
        "DELETE FROM team_memory_requests",
        "UPDATE team_memory_decisions SET status = 'approved', reason = NULL",
        "DELETE FROM team_memory_decisions",
        "UPDATE team_memory_records SET content_hash = repeat('0', 64)",
        "DELETE FROM team_memory_records",
        "UPDATE team_memory_members SET profile = 'leadership'",
        "UPDATE team_memory_members SET active = true",
        "DELETE FROM team_memory_members",
    ):
        if granted:
            # Sem regra de alteração, o PostgreSQL não acha linha para alterar.
            assert connection.execute(statement).rowcount == 0
        else:
            with pytest.raises(InsufficientPrivilege, match=PERMISSION):
                connection.execute(statement)
    assert team.rows(REVIEW_TABLES) == before


@GRANTED
def test_direct_connection_decides_only_as_reviewer(team, granted):
    connections = {name: team.connect(name) for name in (*team.senders, "unknown")}
    if granted:
        for name in connections:
            team.grant_all(name)
    number = iter(range(1, 1000))
    memory = [team.senders["a"].submit(request_id=request_id(next(number))) for _ in range(3)]
    for request in memory:
        assert insert(team.connection, request) == 1
    first, second, third = memory
    elsewhere = team.senders["b"].submit(request_id=request_id(next(number)), team_id=OTHER_TEAM)
    assert insert(team.connection, elsewhere) == 1

    def decision_of(name, request, operation="review.refuse", **changes):
        payload = {"request_hash": request_hash(request)}
        payload |= {"reason": "a"} if operation == "review.refuse" else {"evidence": None}
        return team.senders[name].submit(
            request_id=request_id(next(number)),
            **{"operation": operation, "payload": payload, **changes},
        )

    def decide(name, request, by, status="refused", reason="a", login=None, **columns):
        person_id = team.senders[name].person_id
        return insert_decision(
            connections[login or name],
            request["request_id"],
            by["request_id"],
            **{"person_id": person_id, "status": status, "reason": reason, **columns},
        )

    # Quem não revisa o time não guarda o pedido de decisão. Se ele já estiver guardado, não decide.
    outcomes = (("review.refuse", "refused", "a"), ("review.approve", "approved", None))
    for name in NOT_REVIEWERS:
        for operation, status, reason in outcomes:
            by = decision_of(name, first, operation)
            with refused_by_the_database(team):
                insert(connections[name], by)
            assert insert(team.connection, by) == 1
            with refused_by_the_database(team):
                decide(name, first, by, status, reason)
    # Quem lidera outro time e é só Builder neste também não.
    team.operations.add_member(team.senders["b"].person_id, TEAM_ID, "builder")
    for operation, status, reason in outcomes:
        by = decision_of("b", first, operation)
        with refused_by_the_database(team):
            insert(connections["b"], by)
        assert insert(team.connection, by) == 1
        with refused_by_the_database(team):
            decide("b", first, by, status, reason)
    team.operations.revoke_member(team.senders["b"].person_id, TEAM_ID)
    # O login sem cadastro, com o pedido de quem revisa.
    by = decision_of("architect", first)
    with refused_by_the_database(team, ROW_SECURITY if granted else PERMISSION):
        insert(connections["unknown"], by)
    assert insert(connections["architect"], by) == 1
    with refused_by_the_database(team, ROW_SECURITY if granted else PERMISSION):
        decide("architect", first, by, login="unknown")

    # Só em nome próprio, com o próprio pedido.
    with refused_by_the_database(team):
        insert(connections["leadership"], decision_of("architect", first))
    for person in ("architect", "leadership"):
        with refused_by_the_database(team):
            decide(person, first, by, login="leadership")
    with refused_by_the_database(team):
        decide("leadership", first, by, login="architect")

    # A decisão diz o que o pedido assinado diz, sobre o pedido que ele cita.
    approval = decision_of("architect", first, "review.approve")
    assert insert(connections["architect"], approval) == 1
    for request, signed, columns in (
        (first, by, {"status": "approved", "reason": None}),
        (first, by, {"reason": "Outro motivo."}),
        (second, by, {}),
        (first, approval, {}),
        (second, approval, {"status": "approved", "reason": None}),
        (first, approval, {"status": "approved", "reason": None, "evidence": Jsonb(MERGE)}),
    ):
        with refused_by_the_database(team):
            decide("architect", request, signed, **columns)
    # Outro pedido guardado da mesma pessoa não serve de decisão.
    for operation, payload in (
        ("memory.submit", None),
        ("memory.write", None),
        ("profile.change", {"person_id": PERSON, "profile": "reader"}),
    ):
        changes = {"payload": payload} if payload else {}
        other = team.senders["leadership"].submit(
            request_id=request_id(next(number)), operation=operation, **changes
        )
        assert insert(connections["leadership"], other) == 1
        for status, reason in (("refused", "a"), ("approved", None)):
            with refused_by_the_database(team):
                decide("leadership", first, other, status, reason)
        # `memory.write` decide só o próprio pedido, e só para aprovar.
        with refused_by_the_database(team):
            decide("leadership", other, other)
    # Só pedido de memória recebe decisão.
    about_decision = decision_of("architect", by)
    assert insert(connections["architect"], about_decision) == 1
    with refused_by_the_database(team):
        decide("architect", by, about_decision)

    # O pedido de outro time, mesmo citado por quem revisa este e por quem revisa os dois.
    crossed = decision_of("architect", elsewhere)
    assert insert(connections["architect"], crossed) == 1
    with refused_by_the_database(team):
        decide("architect", elsewhere, crossed)
    team.operations.add_member(ARCHITECT, OTHER_TEAM, "architect")
    with refused_by_the_database(team):
        decide("architect", elsewhere, crossed)
    team.operations.revoke_member(ARCHITECT, OTHER_TEAM)

    # A mesma conexão deixa de decidir assim que o cadastro muda, e volta quando ele volta.
    machine = "UPDATE team_memory_machines SET active = %s WHERE person_id = %s"
    operations, login = team.operations, team.logins["architect"]
    for end, restore in (
        (
            lambda: team.connection.execute(machine, (False, ARCHITECT)),
            lambda: team.connection.execute(machine, (True, ARCHITECT)),
        ),
        (
            lambda: operations.add_member(ARCHITECT, TEAM_ID, "maintainer"),
            lambda: operations.add_member(ARCHITECT, TEAM_ID, "architect"),
        ),
        (
            lambda: operations.revoke_member(ARCHITECT, TEAM_ID),
            lambda: operations.add_member(ARCHITECT, TEAM_ID, "architect"),
        ),
        (
            lambda: operations.deactivate_person(ARCHITECT),
            lambda: operations.add_person(login, ARCHITECT),
        ),
    ):
        end()
        with refused_by_the_database(team):
            insert(connections["architect"], decision_of("architect", first))
        with refused_by_the_database(team):
            decide("architect", first, by)
        restore()

    if not granted:
        # Quem decide também não escolhe a data.
        with refused_by_the_database(team, PERMISSION):
            decide("architect", first, by, decided_at="2020-01-01T00:00:00Z")

    # Arquiteto e Liderança decidem, uma vez por pedido.
    assert decide("architect", first, by) == 1
    accepted = decision_of("leadership", second, "review.approve")
    assert insert(connections["leadership"], accepted) == 1
    assert decide("leadership", second, accepted, "approved", None) == 1
    # Quem tem o perfil decide sobre o próprio pedido.
    own = team.senders["leadership"].submit(request_id=request_id(next(number)))
    approved_own = decision_of("leadership", own, "review.approve")
    for request in (own, approved_own):
        assert insert(connections["leadership"], request) == 1
    assert decide("leadership", own, approved_own, "approved", None) == 1

    stored = team.rows(["team_memory_decisions"])
    for name, request in (("architect", second), ("leadership", first), ("architect", first)):
        for operation, status, reason in outcomes:
            again = decision_of(name, request, operation)
            assert insert(connections[name], again) == 1
            with pytest.raises(UniqueViolation):
                decide(name, request, again, status, reason)
    # O mesmo pedido de decisão também não decide outro.
    with refused_by_the_database(team):
        decide("architect", third, by)
    assert team.rows(["team_memory_decisions"]) == stored
    for name in ("a", "architect", "leadership"):
        assert_nothing_changes_or_disappears(team, connections[name], granted)


@GRANTED
def test_direct_connection_stores_only_the_approved_record(team, granted):
    connections = {name: team.connect(name) for name in (*team.senders, "unknown")}
    if granted:
        for name in connections:
            team.grant_all(name)
    architect, leadership = connections["architect"], connections["leadership"]
    sender = team.senders["a"]

    def send(number, record_id, **changes):
        request = sender.submit({"id": record_id}, request_id=request_id(number), **changes)
        assert insert(team.connection, request) == 1
        return request

    request = send(1, "aprovada")
    record = request["payload"]
    # Sem decisão, a memória não entra por ninguém.
    for name in team.senders:
        with refused_by_the_database(team):
            insert_record(connections[name], record)
    with refused_by_the_database(team, ROW_SECURITY if granted else PERMISSION):
        insert_record(connections["unknown"], record)

    # Recusada, também não.
    turned_down = send(2, "recusada")
    refusal = team.store(
        "architect",
        3,
        "review.refuse",
        payload={"request_hash": request_hash(turned_down), "reason": "a"},
    )
    team.decide(turned_down["request_id"], refusal, "architect")
    with refused_by_the_database(team):
        insert_record(architect, turned_down["payload"])

    # Aprovada, só entra por quem aprovou, igual à do pedido, e com as colunas do registro.
    team.approve(architect, "architect", 4, request)
    for name in (*NOT_REVIEWERS, "leadership"):
        with refused_by_the_database(team):
            insert_record(connections[name], record)
    for change in (
        {"content": "Outro conteúdo."},
        {"title": "Outro título"},
        {"id": "outro-id"},
        {"importance": "low" if record["importance"] != "low" else "medium"},
        {"layer_tags": [TAG]},
        {"author": {**record["author"], "profile": "leadership"}},
        {"extra": "a"},
    ):
        with refused_by_the_database(team):
            insert_record(architect, {**record, **change})
    for columns in (
        {"tenant_id": "outra-empresa"},
        {"team_id": OTHER_TEAM},
        {"id": "outro-id"},
        {"importance": "mandatory"},
        {"content_hash": "a" * 1000},
    ):
        with refused_by_the_database(team):
            insert_record(architect, record, **columns)
    if not granted:
        with refused_by_the_database(team, PERMISSION):
            insert_record(architect, record, updated_at="2020-01-01T00:00:00Z")
    # Quem aprovou e deixou de revisar também não grava.
    for end, restore in (
        (
            lambda: team.operations.add_member(ARCHITECT, TEAM_ID, "maintainer"),
            lambda: team.operations.add_member(ARCHITECT, TEAM_ID, "architect"),
        ),
        (
            lambda: team.operations.revoke_member(ARCHITECT, TEAM_ID),
            lambda: team.operations.add_member(ARCHITECT, TEAM_ID, "architect"),
        ),
        (
            lambda: team.operations.deactivate_person(ARCHITECT),
            lambda: team.operations.add_person(team.logins["architect"], ARCHITECT),
        ),
    ):
        end()
        with refused_by_the_database(team):
            insert_record(architect, record)
        restore()
    assert record_exists(architect, "aprovada") is False
    assert insert_record(architect, record) == 1
    assert visible(connections["reader"], "team_memory_records", "id") == sorted(
        [record["id"], sender.submit()["payload"]["id"]]
    )

    # Nunca no lugar de outra: do mesmo time, de outro time, nem com ON CONFLICT.
    replacement = send(5, "aprovada", payload={**record, "content": "Outro conteúdo."})
    team.approve(architect, "architect", 6, replacement)
    foreign = {**record, "id": "de-outro-time", "team_id": OTHER_TEAM}
    assert insert_record(team.connection, foreign) == 1
    hidden = send(7, "de-outro-time")
    team.approve(architect, "architect", 8, hidden)
    before = team.rows(REVIEW_TABLES)
    for wanted in (replacement["payload"], hidden["payload"]):
        with pytest.raises(UniqueViolation):
            insert_record(architect, wanted)
        assert insert_record(architect, wanted, "ON CONFLICT DO NOTHING") == 0
        with pytest.raises(InsufficientPrivilege):
            insert_record(
                architect,
                wanted,
                "ON CONFLICT (tenant_id, id) DO UPDATE SET record = EXCLUDED.record",
            )
    assert team.rows(REVIEW_TABLES) == before

    # O `id` ocupado é informado só a quem revisa, também quando a memória é de outro time.
    for name, connection in connections.items():
        told = name in ("architect", "leadership", "b")
        for wanted in ("aprovada", "de-outro-time"):
            assert record_exists(connection, wanted) is told, name
        assert record_exists(connection, "livre") is False
    assert "de-outro-time" not in visible(architect, "team_memory_records", "id")

    # `memory.write` vale na hora, numa transação, só para Arquiteto e Liderança.
    for number, name in enumerate(NOT_REVIEWERS, 20):
        write = team.senders[name].submit(
            {"id": f"direta-{name}"}, request_id=request_id(number), operation="memory.write"
        )
        with refused_by_the_database(team):
            insert(connections[name], write)
        assert insert(team.connection, write) == 1
        with refused_by_the_database(team):
            insert_decision(
                connections[name], write["request_id"], write["request_id"], write["person_id"]
            )
        with refused_by_the_database(team):
            insert_record(connections[name], write["payload"])
    for number, name in enumerate(("architect", "leadership"), 30):
        write = team.senders[name].submit(
            {"id": f"direta-{name}"}, request_id=request_id(number), operation="memory.write"
        )
        with connections[name].transaction():
            assert insert(connections[name], write) == 1
            decided = (write["request_id"], write["request_id"], write["person_id"])
            assert insert_decision(connections[name], *decided) == 1
            assert insert_record(connections[name], write["payload"]) == 1
        [same_date] = team.connection.execute(
            "SELECT d.decided_at = r.received_at AS same FROM team_memory_decisions d"
            " JOIN team_memory_requests r USING (request_id) WHERE r.request_id = %s",
            (write["request_id"],),
        ).fetchall()
        assert same_date["same"] is True

    # Quem aprovou o próprio pedido continua a lê-lo, mas sem o perfil não grava mais a memória.
    late = team.senders["architect"].submit(
        {"id": "tardia"}, request_id=request_id(40), operation="memory.write"
    )
    assert insert(architect, late) == 1
    assert insert_decision(architect, late["request_id"], late["request_id"], ARCHITECT) == 1
    for profile in ("maintainer", "builder", "reader"):
        team.operations.add_member(ARCHITECT, TEAM_ID, profile)
        assert late["request_id"] in visible(architect, "team_memory_decisions", "request_id")
        with refused_by_the_database(team):
            insert_record(architect, late["payload"])
    team.operations.add_member(ARCHITECT, TEAM_ID, "architect")
    assert insert_record(architect, late["payload"]) == 1

    for connection in (architect, leadership, connections["a"]):
        assert_nothing_changes_or_disappears(team, connection, granted)


@GRANTED
def test_direct_connection_mandatory_needs_evidence(team, granted):
    connections = {name: team.connect(name) for name in ("architect", "leadership")}
    if granted:
        for name in connections:
            team.grant_all(name)
    number = iter(range(1, 1000))

    def send(name, record_id, importance, operation="memory.submit"):
        return team.senders[name].submit(
            {"id": record_id, "importance": importance},
            request_id=request_id(next(number)),
            operation=operation,
        )

    def approval(name, request, evidence):
        """O pedido de aprovação guardado pela conexão de quem aprova."""
        by = team.senders[name].submit(
            request_id=request_id(next(number)),
            operation="review.approve",
            payload={"request_hash": request_hash(request), "evidence": evidence},
        )
        assert insert(connections[name], by) == 1
        return by["request_id"]

    for name, connection in connections.items():
        person_id = team.senders[name].person_id

        def decide(request, by, evidence=None, connection=connection, person_id=person_id):
            document = evidence and Jsonb(evidence)
            return insert_decision(
                connection, request["request_id"], by, person_id, evidence=document
            )

        # `memory.write` nunca leva uma obrigatória, nem com evidência ou com o pedido já guardado.
        write = send(name, f"direta-{name}", "mandatory", "memory.write")
        with refused_by_the_database(team):
            insert(connection, write)
        assert insert(team.connection, write) == 1
        for evidence in (None, MERGE):
            with refused_by_the_database(team):
                decide(write, write["request_id"], evidence)
            by = approval(name, write, evidence)
            with refused_by_the_database(team):
                decide(write, by, evidence)
        with refused_by_the_database(team):
            insert_record(connection, write["payload"])

        # `memory.submit` só é aprovado com a evidência que está no pedido de aprovação.
        request = send("a", f"obrigatoria-{name}", "mandatory")
        assert insert(team.connection, request) == 1
        without = approval(name, request, None)
        for evidence in (None, MERGE):
            with refused_by_the_database(team):
                decide(request, without, evidence)
        proved = approval(name, request, MERGE)
        for evidence in (None, {**MERGE, "commit": "0" * 40}):
            with refused_by_the_database(team):
                decide(request, proved, evidence)
        with refused_by_the_database(team):
            insert_record(connection, request["payload"])
        assert decide(request, proved, MERGE) == 1
        # O registro continua obrigatório na coluna que as leituras usam.
        with refused_by_the_database(team):
            insert_record(connection, request["payload"], importance="low")
        assert insert_record(connection, request["payload"]) == 1

        # As outras importâncias valem sem evidência, e só sem ela.
        for importance in ("low", "medium", "important"):
            request = send("a", f"{importance}-{name}", importance)
            assert insert(team.connection, request) == 1
            by = approval(name, request, MERGE)
            with refused_by_the_database(team):
                decide(request, by, MERGE)
            assert decide(request, approval(name, request, None)) == 1
            write = send(name, f"{importance}-direta-{name}", importance, "memory.write")
            assert insert(connection, write) == 1
            assert decide(write, write["request_id"]) == 1
            for approved in (request, write):
                assert insert_record(connection, approved["payload"]) == 1


def memberships_of(team):
    """Os vínculos sem a data, com o perfil por pessoa e time."""
    rows = team.connection.execute(
        "SELECT person_id, team_id, active, profile FROM team_memory_members"
    ).fetchall()
    return {(row["person_id"], row["team_id"]): (row["profile"], row["active"]) for row in rows}


@GRANTED
def test_direct_connection_changes_only_the_profile(team, granted):
    connections = {name: team.connect(name) for name in (*team.senders, "unknown")}
    if granted:
        for name in connections:
            team.grant_all(name)
    leadership = connections["leadership"]
    number = iter(range(1, 1000))

    def request_of(name, team_id=TEAM_ID):
        return team.senders[name].submit(
            request_id=request_id(next(number)),
            team_id=team_id,
            operation="profile.change",
            payload={"person_id": PERSON, "profile": "maintainer"},
        )

    def assert_changes_nothing(name, person_id, profile, team_id=TEAM_ID):
        before = team.rows(REVIEW_TABLES)
        assert change_profile(connections[name], person_id, profile, team_id) is False
        assert team.rows(REVIEW_TABLES) == before

    # Só a Liderança do time guarda o pedido e troca, de outra pessoa ou o próprio perfil.
    for name in (*NOT_REVIEWERS, "architect"):
        with refused_by_the_database(team):
            insert(connections[name], request_of(name))
        assert_changes_nothing(name, PERSON, "maintainer")
        assert_changes_nothing(name, team.senders[name].person_id, "leadership")
    assert_changes_nothing("unknown", PERSON, "maintainer")
    with refused_by_the_database(team):
        insert(leadership, request_of("leadership", OTHER_TEAM))
    assert insert(leadership, request_of("leadership")) == 1

    # Fora do próprio time, sem vínculo ativo ou sem cadastro, nada muda.
    other_person = team.senders["b"].person_id
    assert_changes_nothing("leadership", other_person, "reader", OTHER_TEAM)
    assert_changes_nothing("leadership", other_person, "reader")
    assert_changes_nothing("leadership", team.senders["teamless"].person_id, "reader")
    assert_changes_nothing("leadership", OTHER_NAME, "reader")
    assert_changes_nothing("leadership", PERSON, "maintainer", "time-que-nao-existe")
    team.operations.revoke_member(MAINTAINER, TEAM_ID)
    assert_changes_nothing("leadership", MAINTAINER, "builder")
    before = team.rows(REVIEW_TABLES)
    with pytest.raises(CheckViolation):
        change_profile(leadership, PERSON, "owner")
    assert team.rows(REVIEW_TABLES) == before

    # A pessoa também está em outro time. Muda só o perfil do vínculo pedido, e a data dele.
    team.operations.add_member(PERSON, OTHER_TEAM, "builder")
    expected = memberships_of(team)
    others = [table for table in REVIEW_TABLES if table != "team_memory_members"]
    untouched = team.rows(others)
    dates = "SELECT person_id, team_id, updated_at FROM team_memory_members ORDER BY 1, 2"
    earlier_dates = team.connection.execute(dates).fetchall()
    for profile in (*PROFILES, PROFILES[-1]):
        assert change_profile(leadership, PERSON, profile) is True
        expected[PERSON, TEAM_ID] = (profile, True)
        assert memberships_of(team) == expected
    assert team.rows(others) == untouched
    changed = [
        (new["person_id"], new["team_id"])
        for old, new in zip(earlier_dates, team.connection.execute(dates).fetchall(), strict=True)
        if old != new
    ]
    assert changed == [(PERSON, TEAM_ID)]

    # Uma tabela temporária com o mesmo nome não engana a função.
    connections["reader"].execute(
        "CREATE TEMP TABLE team_memory_members AS SELECT %s AS person_id, %s AS team_id,"
        " 'leadership' AS profile, true AS active, now() AS updated_at",
        (team.senders["reader"].person_id, TEAM_ID),
    )
    assert_changes_nothing("reader", PERSON, "reader")

    # Sem a função, ninguém muda, cria nem encerra vínculo.
    for name in ("leadership", "architect", "a"):
        assert_nothing_changes_or_disappears(team, connections[name], granted)
        with refused_by_the_database(team, ROW_SECURITY if granted else PERMISSION):
            connections[name].execute(
                "INSERT INTO team_memory_members (person_id, team_id, profile)"
                " VALUES (%s, %s, 'leadership')",
                (team.senders["teamless"].person_id, TEAM_ID),
            )

    # Quem deixa de ser Liderança deixa de trocar, na mesma conexão.
    operations = team.operations
    for end, restore in (
        (
            lambda: operations.revoke_member(LEADERSHIP, TEAM_ID),
            lambda: operations.add_member(LEADERSHIP, TEAM_ID, "leadership"),
        ),
        (
            lambda: operations.deactivate_person(LEADERSHIP),
            lambda: operations.add_person(team.logins["leadership"], LEADERSHIP),
        ),
    ):
        end()
        assert_changes_nothing("leadership", PERSON, "reader")
        restore()
    assert change_profile(leadership, LEADERSHIP, "architect") is True
    assert_changes_nothing("leadership", LEADERSHIP, "leadership")
    assert_changes_nothing("leadership", PERSON, "reader")


CONTRADICTIONS = {
    "tenant": lambda team: {"tenant_id": "outra-empresa"},
    "team": lambda team: {"team_id": OTHER_TEAM},
    "person": lambda team: {"author": _author(team.senders["a"], person_id=ARCHITECT)},
    "machine": lambda team: {
        "author": _author(team.senders["a"], machine_id=team.machine_id("architect"))
    },
}


@pytest.mark.parametrize("field", CONTRADICTIONS)
def test_direct_connection_refuses_the_record_of_a_contradictory_request(team, field):
    """O autor consegue guardar o pedido por conexão direta. Quem revisa os dois times o aprova, e
    mesmo assim a memória não entra."""
    member, architect = team.connect("a"), team.connect("architect")
    team.operations.add_member(ARCHITECT, OTHER_TEAM, "architect")
    team.grant_all("architect")
    change = CONTRADICTIONS[field](team)
    request = team.senders["a"].submit({"id": "contraditoria", **change}, request_id=request_id(1))
    assert insert(member, request) == 1
    team.approve(architect, "architect", 2, request)
    record = request["payload"]
    for columns in ({}, {"tenant_id": request["tenant_id"], "team_id": request["team_id"]}):
        with refused_by_the_database(team):
            insert_record(architect, record, **columns)

    # O mesmo registro sem a contradição entra.
    coherent = team.senders["a"].submit({"id": "contraditoria"}, request_id=request_id(3))
    assert insert(member, coherent) == 1
    team.approve(architect, "architect", 4, coherent)
    assert insert_record(architect, coherent["payload"]) == 1


def test_profile_function_ignores_a_deactivated_person(team):
    leadership = team.connect("leadership")
    team.operations.deactivate_person(PERSON)
    before = team.rows(REVIEW_TABLES)
    for profile in PROFILES:
        assert change_profile(leadership, PERSON, profile) is False
    assert team.rows(REVIEW_TABLES) == before
    # O vínculo não foi encerrado: a pessoa volta com o perfil que tinha, e a troca funciona.
    team.operations.add_person(team.logins["a"], PERSON)
    assert memberships_of(team)[PERSON, TEAM_ID] == ("builder", True)
    assert change_profile(leadership, PERSON, "maintainer") is True
    assert memberships_of(team)[PERSON, TEAM_ID] == ("maintainer", True)


def test_list_order_and_total(team):
    """Datas iguais seguem o `request_id`, e `total` e itens são sempre do mesmo momento."""
    architect = PostgresRequestInstance(team.connect("architect"))
    author = PostgresRequestInstance(team.connect("a"))

    def store(number, day, name="a", **changes):
        request = team.senders[name].submit(request_id=request_id(number), **changes)
        date = f"2026-12-{day:02d}T12:00:00.{number:06d}Z" if day != 20 else "2026-12-20T12:00:00Z"
        assert insert(team.connection, request, received_at=date) == 1
        return request["request_id"]

    def listed(instance, person_id, profile, scope):
        total, requests = instance.list_memory_requests(person_id, TEAM_ID, profile, scope)
        return total, [found.request["request_id"] for found in requests]

    def of_the_team():
        return listed(architect, ARCHITECT, "architect", "team")

    def of_the_author():
        return listed(author, PERSON, "builder", "own")

    assert of_the_team() == of_the_author() == (0, [])

    # Gravados fora de ordem: 40 com a mesma data, 10 antes e 10 depois.
    same_date = [store(number, 20) for number in sorted(range(200, 240), key=lambda n: n * 7 % 41)]
    later = [store(number, 21) for number in range(100, 110)]
    earlier = [store(number, 19) for number in range(300, 310)]
    in_order = [*earlier, *sorted(same_date), *later]
    assert same_date != sorted(same_date)
    # O que não é pedido de memória deste time não entra em nenhuma das duas listas.
    store(400, 18, team_id=OTHER_TEAM)
    payload = {"request_hash": HASH, "reason": "a"}
    refusal = store(401, 18, "architect", operation="review.refuse", payload=payload)
    total = len(in_order)
    assert total > MAX_LISTED == 50
    for _ in range(3):
        assert of_the_team() == (total, in_order[:MAX_LISTED])
        assert of_the_author() == (total, in_order[::-1][:MAX_LISTED])

    # O pedido de outra pessoa só aparece para quem revisa, e o decidido só para o autor.
    other = store(1, 20, "maintainer")
    team.decide(in_order[0], refusal, "architect")
    pending = sorted([*in_order[1:], other], key=lambda i: (i in later, i not in earlier, i))
    assert of_the_team() == (total, pending[:MAX_LISTED])
    assert of_the_author() == (total, in_order[::-1][:MAX_LISTED])

    # A leitura para no meio, com o pedido novo gravado antes de ela terminar. Ele seria o primeiro
    # das duas listas: se `total` ou os itens fossem lidos depois, a resposta mudaria.
    team.connection.execute(
        "CREATE FUNCTION pause() RETURNS boolean LANGUAGE plpgsql AS $$ BEGIN"
        " PERFORM pg_advisory_lock_shared(5); PERFORM pg_advisory_unlock_shared(5);"
        " RETURN true; END $$"
    )
    team.connection.execute(
        "CREATE POLICY pause ON team_memory_requests AS RESTRICTIVE FOR SELECT USING (pause())"
    )
    for number, day, instance, read in (
        (500, 1, architect, of_the_team),
        (501, 31, author, of_the_author),
    ):
        before = read()
        with ThreadPoolExecutor(1) as pool:
            team.connection.execute("SELECT pg_advisory_lock(5)")
            try:
                during = pool.submit(read)
                wait_until_blocked(team, instance.connection)
                new = store(number, day)
            finally:
                team.connection.execute("SELECT pg_advisory_unlock(5)")
            assert during.result(timeout=30) == before
        assert read() == (before[0] + 1, [new, *before[1][:-1]])


def test_requests_come_with_their_state_and_decision(team):
    """Os campos que as respostas usam, o hash repetido e quem deixou de poder ler."""
    architect = PostgresRequestInstance(team.connect("architect"))
    author = PostgresRequestInstance(team.connect("a"))
    sender, sent = team.senders["a"], "2026-12-20T23:59:59.999999-03:00"
    request = sender.submit(request_id=request_id(2))
    assert insert(team.connection, request, received_at=sent) == 1
    wanted = request_hash(request)
    # O hash falso, gravado antes, e o mesmo hash em outro time.
    false = sender.submit(request_id=request_id(1))
    early = {"request_hash": wanted, "received_at": "2026-12-01T00:00:00Z"}
    assert insert(team.connection, false, **early) == 1
    elsewhere = sender.submit(request_id=request_id(3), team_id=OTHER_TEAM)
    assert insert(team.connection, elsewhere, request_hash=wanted) == 1

    def find(instance, person_id, profile, wanted=wanted):
        return instance.find_memory_requests(person_id, TEAM_ID, profile, wanted)

    # Todos os que têm o hash, do mais antigo para o mais novo, inteiros e no relógio UTC.
    for found in (find(architect, ARCHITECT, "architect"), find(author, PERSON, "builder")):
        assert [stored.request for stored in found] == [false, request]
        assert {stored.request_hash for stored in found} == {wanted}
        assert found[1].received_at == "2026-12-21T02:59:59Z"
        assert (found[1].status, found[1].decision) == ("pending", None)
    assert find(architect, ARCHITECT, "architect", HASH) == []
    # Quem não revisa não acha o pedido de outra pessoa.
    maintainer = PostgresRequestInstance(team.connect("maintainer"))
    assert find(maintainer, MAINTAINER, "maintainer") == []
    # A lista traz o mesmo, sem o conteúdo.
    _, [_, listed] = architect.list_memory_requests(ARCHITECT, TEAM_ID, "architect", "team")
    payload = {key: value for key, value in request["payload"].items() if key != "content"}
    assert listed.request == {**request, "payload": payload}

    # A chave que assinou, também depois de revogada.
    machine = sender.machine
    assert architect.machine(PERSON, machine["machine_id"]).active is True
    team.connection.execute("UPDATE team_memory_machines SET active = false")
    revoked = RegisteredMachine(machine["public_key"], active=False)
    assert architect.machine(PERSON, machine["machine_id"]) == revoked

    # A decisão, com o motivo ou com a evidência.
    for number, decided, status, reason, evidence in (
        (10, false, "refused", "Repetida.", None),
        (11, request, "approved", None, MERGE),
    ):
        payload = {"request_hash": wanted, "evidence": None}
        by = team.store("architect", number, "review.approve", payload=payload)
        document = evidence and Jsonb(evidence)
        team.decide(decided["request_id"], by, "architect", status, reason, document)
        team.connection.execute(
            "UPDATE team_memory_decisions SET decided_at = '2026-12-22T00:00:00.5Z'"
        )
        [stored] = [s for s in find(author, PERSON, "builder") if s.request == decided]
        assert stored.status == status
        assert stored.decision == {
            "person_id": ARCHITECT,
            "decided_at": "2026-12-22T00:00:00Z",
            "reason": reason,
            "evidence": evidence,
        }

    # O perfil mudou depois de conferido: a pessoa tenta de novo, e nada parece não existir.
    def assert_forbidden(instance, person_id, profile, scope):
        refused("memory.access.forbidden", find, instance, person_id, profile)
        listing = (person_id, TEAM_ID, profile, scope)
        refused("memory.access.forbidden", instance.list_memory_requests, *listing)

    team.operations.add_member(ARCHITECT, TEAM_ID, "builder")
    assert_forbidden(architect, ARCHITECT, "architect", "team")
    team.operations.revoke_member(ARCHITECT, TEAM_ID)
    assert_forbidden(architect, ARCHITECT, "builder", "own")
    team.operations.deactivate_person(PERSON)
    assert_forbidden(author, PERSON, "builder", "own")


def test_review_writes_together_or_not_at_all(team):
    architect = PostgresRequestInstance(team.connect("architect"))
    leadership = PostgresRequestInstance(team.connect("leadership"))
    request = team.senders["a"].submit({"id": "aprovada"}, request_id=request_id(1))
    assert insert(team.connection, request) == 1
    record = request["payload"]

    def approval(name, number, decided=request):
        payload = {"request_hash": request_hash(decided), "evidence": None}
        return team.senders[name].submit(
            request_id=request_id(number), operation="review.approve", payload=payload
        )

    def write(instance, by, decided=request):
        """O que uma aprovação grava, na ordem do serviço."""
        assert instance.store_request(by, request_hash(by)) is True
        decision = Decision(decided["request_id"], by["request_id"], "approved", by["person_id"])
        return instance.store_decision(decision), instance.store_record(decided["payload"])

    # Uma recusa depois de gravar desfaz tudo e não ocupa o `request_id`.
    by = approval("architect", 2)
    before = team.rows(REVIEW_TABLES)

    def undone():
        with architect.review_transaction(by["request_id"]):
            assert write(architect, by) == (True, True)
            raise ValueError("memory.review.record-exists")

    refused("memory.review.record-exists", undone)
    assert team.rows(REVIEW_TABLES) == before

    # O mesmo `request_id` espera a primeira transação terminar, e então encontra o pedido.
    second = PostgresRequestInstance(team.connect("architect"))

    def repeated():
        with second.review_transaction(by["request_id"]):
            return second.received_hash(ARCHITECT, by["request_id"])

    assert architect.record_exists("aprovada") is False
    with ThreadPoolExecutor(1) as pool:
        with architect.review_transaction(by["request_id"]):
            waiting = pool.submit(repeated)
            wait_until_blocked(team, second.connection)
            # Outro `request_id` não espera.
            with leadership.review_transaction(request_id(3)):
                assert leadership.request_exists(request_id(3)) is False
            assert write(architect, by) == (True, True)
        assert waiting.result(timeout=30) == request_hash(by)
    [stored] = team.connection.execute(
        "SELECT record, content_hash FROM team_memory_records WHERE id = 'aprovada'"
    ).fetchall()
    assert stored == {"record": record, "content_hash": digest(record)}

    # Depois da primeira decisão, a segunda não grava, e a memória não toma o lugar de outra.
    assert leadership.record_exists("aprovada") is True
    late = approval("leadership", 4)
    assert leadership.store_request(late, request_hash(late)) is True
    decision = Decision(request["request_id"], late["request_id"], "approved", LEADERSHIP)
    assert leadership.store_decision(decision) is False
    taken = team.senders["a"].submit(
        {"id": "aprovada", "content": "Outro conteúdo."}, request_id=request_id(5)
    )
    assert insert(team.connection, taken) == 1
    assert write(leadership, approval("leadership", 6, taken), taken) == (True, False)

    # Quem perdeu o perfil no meio do pedido tenta de novo.
    team.operations.add_member(ARCHITECT, TEAM_ID, "builder")
    for call, value in (
        (architect.store_decision, Decision(request_id(5), request_id(2), "approved", ARCHITECT)),
        (architect.store_record, {**record, "id": "outra"}),
    ):
        refused("memory.access.forbidden", call, value)

    # A troca de perfil muda um vínculo ativo do time, só por quem ainda é Liderança.
    assert leadership.change_profile(TEAM_ID, ARCHITECT, "maintainer") is True
    assert memberships_of(team)[ARCHITECT, TEAM_ID] == ("maintainer", True)
    assert leadership.change_profile(TEAM_ID, OTHER_NAME, "maintainer") is False
    assert architect.change_profile(TEAM_ID, PERSON, "reader") is False


def test_instance_says_whether_it_has_the_review(earlier):
    """Também a um login sem cadastro, que não lê nada."""
    instances = [PostgresRequestInstance(earlier.connect(name)) for name in ("a", "unknown")]
    assert [instance.has_review() for instance in instances] == [False, False]
    assert earlier.operations.declare() == "atualizado"
    assert [instance.has_review() for instance in instances] == [True, True]


# Simultaneidade, falha no meio da gravação, leitura pela F2 e atualização, pelo serviço.
DECIDED = "memory.review.already-decided"
RECORD_EXISTS = "memory.review.record-exists"
UNDECLARED = "memory.instance.undeclared"


def approval_by(sender, number, request, evidence=None):
    payload = {"request_hash": request_hash(request), "evidence": evidence}
    return sender.check(request_id=request_id(number), operation="review.approve", payload=payload)


def refusal_by(sender, number, request):
    payload = {"request_hash": request_hash(request), "reason": "Repetida."}
    return sender.check(request_id=request_id(number), operation="review.refuse", payload=payload)


def write_by(sender, number, profile, **record):
    record = {"id": f"memoria-{number}", **record}
    return sender.submit(
        record, {"profile": profile}, request_id=request_id(number), operation="memory.write"
    )


def asked_by(sender, operation, **payload):
    return sender.check(operation=operation, payload=payload)


def decisions_of(team):
    """O estado e o pedido que decidiu, de cada pedido de memória decidido."""
    rows = team.connection.execute("SELECT * FROM team_memory_decisions").fetchall()
    return {
        str(row["request_id"]): (row["status"], str(row["decision_request_id"])) for row in rows
    }


def records_of(team):
    rows = team.connection.execute("SELECT id, record FROM team_memory_records").fetchall()
    return {row["id"]: row["record"] for row in rows}


def test_decisions_at_the_same_time(team):
    """A segunda espera a primeira, e só vale se a primeira for desfeita."""
    a, maintainer = team.senders["a"], team.senders["maintainer"]
    architect, leadership = team.senders["architect"], team.senders["leadership"]
    first, second = team.connect("architect"), team.connect("leadership")
    same_login = {"architect": team.connect("architect"), "leadership": team.connect("leadership")}
    # Nesse nível, a segunda não veria o que foi gravado enquanto ela esperava.
    for connection in (second, *same_login.values()):
        connection.execute("SET default_transaction_isolation = 'repeatable read'")
    member = team.connect("a")
    numbers = count(1)

    def sent(sender=a, connection=member, profile="builder", **record):
        number = next(numbers)
        record = {"id": f"memoria-{number}", **record}
        request = sender.submit(record, {"profile": profile}, request_id=request_id(number))
        assert answer_request(connection, request) == received(request)
        return request

    # Duas pessoas decidem o mesmo pedido.
    results = {approval_by: ("aprovado", "approved"), refusal_by: ("recusado", "refused")}
    for decide, decide_later, undo in product(results, results, (False, True)):
        request = sent()
        documents = [
            decide(architect, next(numbers), request),
            decide_later(leadership, next(numbers), request),
        ]
        later = received(documents[1], results[decide_later][0]) if undo else DECIDED
        assert second_waits(team, first, second, answer_request, documents, undo) == [
            received(documents[0], results[decide][0]),
            later,
        ]
        kept, lost = (documents[1], documents[0]) if undo else documents
        status = results[decide_later if undo else decide][1]
        assert decisions_of(team)[request["request_id"]] == (status, kept["request_id"])
        assert exists(team.connection, kept["request_id"]) is True
        assert exists(team.connection, lost["request_id"]) is False
        assert (request["payload"]["id"] in records_of(team)) is (status == "approved")

    # O mesmo pedido enviado duas vezes, nas quatro operações que gravam.
    for undo in (False, True):
        for name, repeated, result in (
            ("architect", approval_by(architect, next(numbers), sent()), "aprovado"),
            ("architect", refusal_by(architect, next(numbers), sent()), "recusado"),
            ("architect", write_by(architect, next(numbers), "architect"), "gravado"),
            (
                "leadership",
                leadership.check(
                    request_id=request_id(next(numbers)),
                    operation="profile.change",
                    payload={"person_id": READER, "profile": "reader"},
                ),
                "atualizado",
            ),
        ):
            before = len(decisions_of(team))
            earlier = first if name == "architect" else team.connect(name)
            assert second_waits(
                team, earlier, same_login[name], answer_request, [repeated, repeated], undo
            ) == [received(repeated, result), received(repeated, result if undo else "igual")]
            assert exists(team.connection, repeated["request_id"]) is True
            assert len(decisions_of(team)) == before + (name == "architect")

    # A cópia espera na trava do `request_id`, antes da regra 15. Se esperasse só ao gravar, a
    # primeira poderia terminar entre duas leituras dela, e a resposta seria a de pedido decidido.
    repeated, copy_of_it = approval_by(architect, next(numbers), sent()), same_login["architect"]
    with ThreadPoolExecutor(1) as pool:
        with first.transaction():
            assert answer_request(first, repeated) == received(repeated, "aprovado")
            pending = pool.submit(answer_request, copy_of_it, repeated)
            wait_until_blocked(team, copy_of_it)
            query = "SELECT locktype FROM pg_locks WHERE pid = %s AND NOT granted"
            pid = copy_of_it.info.backend_pid
            assert team.connection.execute(query, (pid,)).fetchall() == [{"locktype": "advisory"}]
        assert pending.result(timeout=30) == received(repeated, "igual")

    # Duas memórias com o mesmo `id`: a segunda não entra, e o pedido dela continua em `pending`.
    other = team.connect("maintainer")
    for undo in (False, True):
        for direct in (False, True):
            taken = {"id": f"disputada-{undo}-{direct}"}
            mine = sent(**taken)
            if direct:
                later = write_by(leadership, next(numbers), "leadership", **taken)
                theirs, result = later, "gravado"
            else:
                theirs = sent(maintainer, other, "maintainer", **taken)
                later, result = approval_by(leadership, next(numbers), theirs), "aprovado"
            documents = [approval_by(architect, next(numbers), mine), later]
            assert second_waits(team, first, second, answer_request, documents, undo) == [
                received(documents[0], "aprovado"),
                received(later, result) if undo else RECORD_EXISTS,
            ]
            winner, loser = (theirs, mine) if undo else (mine, theirs)
            assert records_of(team)[taken["id"]] == winner["payload"]
            assert winner["request_id"] in decisions_of(team)
            assert loser["request_id"] not in decisions_of(team)

    # Muitas ao mesmo tempo: aprovações diferentes do mesmo pedido, e a mesma repetida.
    connections = [team.connect("architect") for _ in range(6)]
    for same in (False, True):
        request = sent()
        documents = [approval_by(architect, next(numbers), request) for _ in connections]
        if same:
            documents = documents[:1] * len(connections)
        together = Barrier(len(connections))

        def decide_together(connection, document, together=together):
            together.wait(timeout=20)
            try:
                return answer_request(connection, document)["result"]
            except ValueError as refusal:
                return str(refusal)

        with ThreadPoolExecutor(len(connections)) as pool:
            answers = sorted(pool.map(decide_together, connections, documents))
        assert answers == sorted(["aprovado", *["igual" if same else DECIDED] * 5])
        assert records_of(team)[request["payload"]["id"]] == request["payload"]


def test_decision_and_memory_are_stored_together(team, databases, monkeypatch):
    """O banco falha em cada gravação, no fim da transação e com a conexão derrubada."""
    commands = Commands(databases, monkeypatch, team.name, team.logins)
    execute = team.connection.execute
    a, architect = team.senders["a"], team.senders["architect"]
    execute(
        "CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'fail'; END $$"
    )
    waiting = {}
    for number, importance in enumerate(("important", "mandatory", "low", "medium"), 1):
        request = a.submit(
            {"id": f"memoria-{number}", "importance": importance}, request_id=request_id(number)
        )
        assert commands.request("a", request) == received(request)
        waiting[importance] = request
    mandatory = waiting["mandatory"]
    evidence = review_cases.merge_of(mandatory)
    all_tables = ("team_memory_requests", "team_memory_decisions", "team_memory_records")
    for sent, result, tables, record_id in (
        (approval_by(architect, 11, waiting["important"]), "aprovado", all_tables, "memoria-1"),
        (approval_by(architect, 12, mandatory, evidence), "aprovado", all_tables, "memoria-2"),
        (write_by(architect, 13, "architect"), "gravado", all_tables, "memoria-13"),
        (refusal_by(architect, 14, waiting["low"]), "recusado", all_tables[:2], "memoria-3"),
    ):
        before = team.rows(REVIEW_TABLES)
        at_the_end = "AFTER INSERT ON {} DEFERRABLE INITIALLY DEFERRED"
        for kind, moment in (
            *(("TRIGGER", f"BEFORE INSERT ON {table}") for table in tables),
            ("CONSTRAINT TRIGGER", at_the_end.format(tables[-1])),
        ):
            execute(f"CREATE {kind} fail {moment} FOR EACH ROW EXECUTE FUNCTION fail()")
            assert commands.request("architect", sent) == "memory.instance.unavailable"
            assert team.rows(REVIEW_TABLES) == before
            for table in tables:
                execute(f"DROP TRIGGER IF EXISTS fail ON {table}")
        # A recusa não ocupou o `request_id`, e as linhas são todas da mesma transação.
        assert commands.request("architect", sent) == received(sent, result)
        written = execute(
            "SELECT xmin::text AS written FROM team_memory_requests WHERE request_id = %(by)s"
            " UNION ALL SELECT xmin::text FROM team_memory_decisions"
            " WHERE decision_request_id = %(by)s"
            " UNION ALL SELECT xmin::text FROM team_memory_records WHERE id = %(record)s",
            {"by": sent["request_id"], "record": record_id},
        ).fetchall()
        assert len(written) == len(tables)
        assert len({row["written"] for row in written}) == 1

    # Parada antes de gravar a memória, com o pedido e a decisão já gravados na transação dela.
    request = waiting["medium"]
    approval = approval_by(architect, 15, request)
    execute(
        "CREATE FUNCTION pause() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN PERFORM pg_advisory_xact_lock_shared(5); RETURN NEW; END $$"
    )
    execute(
        "CREATE TRIGGER pause BEFORE INSERT ON team_memory_records"
        " FOR EACH ROW EXECUTE FUNCTION pause()"
    )
    reviewer = team.connect("leadership")
    reading = asked_by(
        team.senders["leadership"], "review.read", request_hash=request_hash(request)
    )

    def seen():
        """O estado do pedido e se a memória dele é lida, por outra pessoa."""
        _, records = list_team_records(PostgresTeamInstance(reviewer), TENANT, TEAM_ID)
        found = request["payload"] in records
        return answer_request(reviewer, reading)["status"], found

    before = team.rows(REVIEW_TABLES)
    for killed in (True, False):
        connection = team.connect("architect")
        with ThreadPoolExecutor(1) as pool:
            execute("SELECT pg_advisory_lock(5)")
            try:
                pending = pool.submit(answer_request, connection, approval)
                wait_until_blocked(team, connection)
                assert seen() == ("pending", False)
                if killed:
                    databases.admin(f"SELECT pg_terminate_backend({connection.info.backend_pid})")
                    with pytest.raises(OperationalError):
                        pending.result(timeout=30)
            finally:
                execute("SELECT pg_advisory_unlock(5)")
            if killed:
                assert team.rows(REVIEW_TABLES) == before
                assert seen() == ("pending", False)
            else:
                assert pending.result(timeout=30) == received(approval, "aprovado")
    assert seen() == ("approved", True)


@pytest.mark.asyncio
async def test_approved_memory_is_read_and_published(team, databases, monkeypatch):
    """Do pedido às ferramentas da F2 e ao índice da Organização, pelos comandos."""
    commands = Commands(
        databases, monkeypatch, team.name, {**team.logins, "operator": team.operator}
    )
    logins = {name: databases.login(f"org_{name}") for name in ("operator", "reader", "publisher")}
    organization = databases.database("organization", logins["operator"])
    stored = databases.connect(organization, logins["operator"])
    operations = OrganizationOperations(stored, TENANT)
    assert operations.declare() == "criado"
    assert operations.add_reader(logins["reader"], "leitor-da-organizacao") == "criado"
    assert operations.add_publisher(logins["publisher"], TEAM_ID) == "criado"

    def organization_as(name):
        conninfo = databases.conninfo(organization, logins[name])
        monkeypatch.setenv("ORKMIND_ORGANIZATION_DATABASE_URL", conninfo)

    async def tool(name, **arguments):
        params = CallToolRequestParams(name=f"orkmind_team_memory_{name}", arguments=arguments)
        result = await server._call_tool_handler(None, params)
        [content] = result.content
        return content.text if result.is_error else json.loads(content.text)

    async def assert_read(records):
        """Todo membro do time lê estas memórias, e ninguém de fora."""
        records = {record["id"]: record for record in records}
        for name in ("a", "reader", "maintainer", "architect", "leadership", "b"):
            conninfo = databases.conninfo(team.name, team.logins[name])
            monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", conninfo)
            listed = await tool("list", team_id=TEAM_ID)
            found = {
                record_id: await tool("get", team_id=TEAM_ID, id=record_id)
                for record_id in every_id
            }
            if name == "b":
                assert {listed, *found.values()} == {"memory.access.forbidden"}
                continue
            assert len(listed["records"]) == len(records)
            assert {record["id"]: record for record in listed["records"]} == records
            assert found == {
                record_id: records.get(record_id, "memory.record.not-found")
                for record_id in every_id
            }

    async def assert_published(records, **changed):
        organization_as("publisher")
        counts = {"created": 0, "updated": 0, "removed": 0, "kept": 0, **changed}
        assert commands.run("operator", "publish", "--team", TEAM_ID) == counts
        organization_as("reader")
        [group] = (await tool("index"))["teams"]
        entries = {entry["id"]: entry for entry in group["entries"]}
        assert len(group["entries"]) == len(records)
        assert entries == {record["id"]: index_entry_from_record(record) for record in records}

    # Um pedido por importância para aprovar, um para recusar e um que fica à espera.
    names = (*IMPORTANCES, "recusada", "pendente")
    sent = {}
    for number, name in enumerate(names, 1):
        record = {
            "id": f"memoria-{name}",
            "importance": name if name in IMPORTANCES else "important",
            "content": f"Conteúdo da memória {name}.",
        }
        sent[name] = team.senders["a"].submit(record, request_id=request_id(number))
        assert commands.request("a", sent[name]) == received(sent[name])
    direct = write_by(
        team.senders["leadership"], 30, "leadership", content="Conteúdo da memória direta."
    )
    every_id = [RECORD["id"], *(request["payload"]["id"] for request in (*sent.values(), direct))]
    # Antes das decisões, só a memória que já valia.
    await assert_read([RECORD])
    await assert_published([RECORD], created=1)

    architect = team.senders["architect"]
    for number, importance in enumerate(IMPORTANCES, 11):
        request = sent[importance]
        evidence = review_cases.merge_of(request) if importance == "mandatory" else None
        approval = approval_by(architect, number, request, evidence)
        assert commands.request("architect", approval) == received(approval, "aprovado")
    refusal = refusal_by(architect, 20, sent["recusada"])
    assert commands.request("architect", refusal) == received(refusal, "recusado")
    assert commands.request("leadership", direct) == received(direct, "gravado")

    approved = [sent[importance]["payload"] for importance in IMPORTANCES]
    records = [RECORD, *approved, direct["payload"]]
    await assert_read(records)
    await assert_published(records, created=5, kept=1)
    await assert_published(records, kept=6)
    # A Organização não recebe conteúdo, autor nem o que não foi aprovado.
    index = json.dumps(
        [
            stored.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("team_memory_index", "team_memory_index_catalog")
        ],
        default=str,
        ensure_ascii=False,
    )
    assert all(record["id"] in index for record in records)
    for absent in ("Conteúdo da memória", RECORD["content"], PERSON, "recusada", "pendente"):
        assert absent not in index


class DatabaseOfTheF2(ReviewDatabase, PreviousDatabase):
    """As mesmas pessoas numa base como a 0.6.0 a deixa, sem máquinas nem pedidos."""


@pytest.mark.parametrize(
    "version", [DatabaseOfTheF2, DatabaseWithoutReview], ids=["0.6.0", "main with the F4"]
)
def test_declared_instances_receive_the_review(databases, monkeypatch, version):
    earlier = version(databases)
    has_requests = version is DatabaseWithoutReview
    commands = Commands(
        databases, monkeypatch, earlier.name, {**earlier.logins, "operator": earlier.operator}
    )
    a, architect = earlier.senders["a"], earlier.senders["architect"]
    leadership = earlier.senders["leadership"]
    sent = {
        importance: a.submit(
            {"id": f"memoria-{importance}", "importance": importance},
            request_id=request_id(number),
        )
        for number, importance in enumerate(IMPORTANCES, 1)
    }

    def receive():
        for request in sent.values():
            assert commands.request("a", request) == received(request)

    def read_by(name):
        reading = PostgresTeamInstance(earlier.connect(name))
        _, records = list_team_records(reading, TENANT, TEAM_ID)
        return {record["id"]: record for record in records}

    # Antes: a versão com a F4 recebe pedidos, a 0.6.0 não, e nenhuma das duas tem a revisão.
    mandatory = sent["mandatory"]
    decisions = {
        "low": approval_by(architect, 11, sent["low"]),
        "medium": approval_by(leadership, 12, sent["medium"]),
        "important": refusal_by(architect, 13, sent["important"]),
        "mandatory": approval_by(leadership, 14, mandatory, review_cases.merge_of(mandatory)),
    }
    listing = asked_by(architect, "review.list", scope="team")
    reading = asked_by(architect, "review.read", request_hash=request_hash(mandatory))
    direct = write_by(architect, 15, "architect")
    change = leadership.check(
        request_id=request_id(16),
        operation="profile.change",
        payload={"person_id": PERSON, "profile": "maintainer"},
    )
    if has_requests:
        receive()
    else:
        assert commands.request("a", sent["low"]) == UNDECLARED
    for name, request in (
        *(("architect", asked) for asked in (listing, reading, direct)),
        ("architect", decisions["low"]),
        ("architect", decisions["important"]),
        ("leadership", change),
    ):
        assert commands.request(name, request) == UNDECLARED
    tables = (*F2_TABLES, *IDENTITY_TABLES) if has_requests else F2_TABLES
    before = earlier.rows(tables)
    assert read_by("reader") == {RECORD["id"]: RECORD}

    assert commands.operate("declare", "--instance", "team") == "atualizado"
    assert commands.operate("declare", "--instance", "team") == "igual"
    assert earlier.rows(tables) == before
    assert decisions_of(earlier) == {}
    assert read_by("reader") == {RECORD["id"]: RECORD}

    if not has_requests:
        # A pessoa e o vínculo continuam valendo. Falta só a máquina, que a 0.6.0 não tinha.
        assert commands.request("a", sent["low"]) == "memory.identity.machine-unknown"
        for sender in earlier.senders.values():
            registration = registration_of(signed_machine(sender))
            assert commands.operate("add-machine", document=registration) == "criado"
        receive()
    received_before = earlier.rows(("team_memory_requests",))[0]

    # Os pedidos estão à espera, na ordem em que chegaram, e são decididos.
    listed = commands.request("architect", listing)
    assert (listed["result"], listed["total"]) == ("listado", len(sent))
    assert [(item["request_hash"], item["status"]) for item in listed["items"]] == [
        (request_hash(request), "pending") for request in sent.values()
    ]
    for importance, by in decisions.items():
        name = "architect" if by["person_id"] == ARCHITECT else "leadership"
        result = "recusado" if importance == "important" else "aprovado"
        assert commands.request(name, by) == received(by, result)
    assert commands.request("architect", reading)["status"] == "approved"
    assert commands.request("architect", direct) == received(direct, "gravado")
    assert commands.request("leadership", change) == received(change, "atualizado")

    kept = [sent[importance]["payload"] for importance in ("low", "medium", "mandatory")]
    expected = {record["id"]: record for record in (RECORD, *kept, direct["payload"])}
    for name in ("a", "reader", "maintainer", "architect", "leadership"):
        assert read_by(name) == expected
    assert decisions_of(earlier) == {
        **{
            sent[importance]["request_id"]: (
                "refused" if importance == "important" else "approved",
                by["request_id"],
            )
            for importance, by in decisions.items()
        },
        direct["request_id"]: ("approved", direct["request_id"]),
    }
    # O pedido decidido fica como chegou, com a mesma data.
    [requests] = earlier.rows(("team_memory_requests",))
    assert [row for row in requests if row in received_before] == received_before


def test_repeated_hash_does_not_divert_the_decision(team):
    """D5: a linha falsa é gravada por outro membro, pela conexão dele."""
    a, maintainer = team.senders["a"], team.senders["maintainer"]
    architect, leadership = team.senders["architect"], team.senders["leadership"]
    connections = {name: team.connect(name) for name in ("a", "maintainer", *REVIEWERS)}
    numbers = count(1)

    def send(name, request):
        return answer_request(connections[name], request)

    def assert_unchanged(reason, name, request):
        before = team.rows(REVIEW_TABLES)
        refused(reason, send, name, request)
        assert team.rows(REVIEW_TABLES) == before

    for (decide, result, status), order in product(
        ((approval_by, "aprovado", "approved"), (refusal_by, "recusado", "refused")),
        ("before", "refused before", "after"),
    ):
        number = next(numbers)
        true = a.submit({"id": f"verdadeira-{number}"}, request_id=request_id(number))
        wanted = request_hash(true)
        number = next(numbers)
        false = maintainer.submit(
            {"id": f"falsa-{number}"}, {"profile": "maintainer"}, request_id=request_id(number)
        )
        reading = asked_by(architect, "review.read", request_hash=wanted)
        if order == "after":
            assert send("a", true) == received(true)
        assert insert(connections["maintainer"], false, request_hash=wanted) == 1
        if order != "after":
            # Sozinha, a falsa é a que se lê, e ela não é aprovada.
            assert send("architect", reading)["request"] == false
            approval = approval_by(architect, next(numbers), true)
            assert_unchanged("memory.review.request-invalid", "architect", approval)
            if order == "refused before":
                refusal = refusal_by(architect, next(numbers), true)
                assert send("architect", refusal) == received(refusal, "recusado")
            # Ela também não impede o envio do pedido verdadeiro.
            assert send("a", true) == received(true)
        of_the_false = decisions_of(team).get(false["request_id"])
        assert (of_the_false is not None) is (order == "refused before")

        # Quem revisa e o autor leem o verdadeiro, e é ele que a decisão atinge.
        own = asked_by(a, "review.read", request_hash=wanted)
        for name, document in (("architect", reading), ("a", own)):
            answer_read = send(name, document)
            assert (answer_read["request"], answer_read["status"]) == (true, "pending")
        by = decide(leadership, next(numbers), true)
        assert send("leadership", by) == received(by, result)
        decisions = decisions_of(team)
        assert decisions[true["request_id"]] == (status, by["request_id"])
        assert decisions.get(false["request_id"]) == of_the_false
        records = records_of(team)
        assert records.get(true["payload"]["id"]) == (
            true["payload"] if status == "approved" else None
        )
        assert false["payload"]["id"] not in records
        # A próxima decisão com esse hash continua sendo sobre o verdadeiro.
        for again in (approval_by, refusal_by):
            assert_unchanged(DECIDED, "architect", again(architect, next(numbers), true))


@pytest.mark.parametrize("version", ["0.6.0", "main with the F4"])
def test_member_included_by_the_previous_version_keeps_reading(team, version):
    """Um Arquiteto cadastrado, depois do `declare`, por quem ainda usa a versão anterior."""
    login, sender = team.logins["unknown"], Sender(OTHER_NAME)
    if version == "0.6.0":
        team.connection.execute(
            "INSERT INTO team_memory_people (person_id, login) VALUES (%s, %s)", (OTHER_NAME, login)
        )
        team.connection.execute(
            "INSERT INTO team_memory_members (person_id, team_id, profile)"
            " VALUES (%s, %s, 'architect')",
            (OTHER_NAME, TEAM_ID),
        )
        team.connection.execute(f'GRANT USAGE ON SCHEMA public TO "{login}"')
        team.connection.execute(f'GRANT SELECT ON {", ".join(F2_TABLES)} TO "{login}"')
    else:
        previous = OperationsWithoutReview(team.connection, TENANT)
        assert previous.add_person(login, OTHER_NAME) == "criado"
        assert previous.add_member(OTHER_NAME, TEAM_ID, "architect") == "criado"
    team.put_machine(sender.machine)
    connection = team.connect("unknown")
    waiting = team.senders["a"].submit({"id": "memoria-1"}, request_id=request_id(1))
    assert answer_request(team.connect("a"), waiting) == received(waiting)

    def assert_reads(*records):
        reading = PostgresTeamInstance(connection)
        _, found = list_team_records(reading, TENANT, TEAM_ID)
        assert sorted(found, key=lambda r: r["id"]) == sorted(records, key=lambda r: r["id"])
        assert visible(connection, "team_memory_records", "id") == sorted(r["id"] for r in records)

    own = sender.submit({"id": "memoria-2"}, {"profile": "architect"}, request_id=request_id(2))
    listing = asked_by(sender, "review.list", scope="team")
    reading = asked_by(sender, "review.read", request_hash=request_hash(waiting))
    approval = approval_by(sender, 3, waiting)
    direct = write_by(sender, 4, "architect")

    # Tudo o que a versão anterior dá continua valendo.
    assert_reads(RECORD)
    before_review = [listing, reading, approval, direct]
    if version == "0.6.0":
        before_review.append(own)
    else:
        assert answer_request(connection, own) == received(own)
        assert answer_request(connection, own) == received(own, "igual")
        # As regras novas já valem para as tabelas que essa pessoa lê.
        ids = [request_id(1), request_id(2)]
        assert visible(connection, "team_memory_requests", "request_id") == ids
        machines = sorted(s.machine["machine_id"] for s in (team.senders["a"], sender))
        assert visible(connection, "team_memory_machines", "machine_id") == machines
    # A revisão pede um novo cadastro, e a recusa manda tentar de novo.
    before = team.rows(REVIEW_TABLES)
    for request in before_review:
        refused("memory.access.forbidden", answer_request, connection, request)
    assert team.rows(REVIEW_TABLES) == before

    assert team.operations.add_person(login, OTHER_NAME) == "igual"
    assert_reads(RECORD)
    result = "recebido" if version == "0.6.0" else "igual"
    assert answer_request(connection, own) == received(own, result)
    listed = answer_request(connection, listing)
    assert [item["request_hash"] for item in listed["items"]] == [
        request_hash(request) for request in (waiting, own)
    ]
    assert answer_request(connection, reading)["request"] == waiting
    assert answer_request(connection, approval) == received(approval, "aprovado")
    assert answer_request(connection, direct) == received(direct, "gravado")
    assert_reads(RECORD, waiting["payload"], direct["payload"])


# O critério de saída da F5, com os casos em memória repetidos pelo comando `request`.
def in_memory_state(memory):
    """Tudo o que a instância em memória guarda, na forma de `BothInstances.stored`."""
    return copy.deepcopy(
        {
            "people": {
                login: (person_id, person_id in memory.active_people)
                for login, person_id in memory.logins.items()
            },
            "members": memory.members,
            "machines": {
                machine_id: (machine["declaration"], machine["active"])
                for machine_id, machine in memory.machines.items()
            },
            "catalog": sorted(memory.catalog, key=lambda item: (item["kind"], item["id"])),
            "records": memory.records,
            "requests": {
                key: (stored["request"], stored["request_hash"], memory.received_at[key])
                for key, stored in memory.requests.items()
            },
            "decisions": {
                key: (vars(decision), decided_at)
                for key, (decision, decided_at) in memory.decisions.items()
            },
        }
    )


class BothInstances:
    """O `send` dos testes em memória, repetido no PostgreSQL com o login de cada pessoa.

    A resposta, ou o código da recusa, e tudo o que fica guardado têm de ser iguais nos dois. O que
    um pedido grava continua na base para o seguinte. Quem a opera só a reescreve quando o próprio
    teste muda a instância em memória, e acerta a data que o banco deu, para comparar as leituras.
    """

    def __init__(self, databases, monkeypatch):
        self._databases = databases
        self._in_memory = (service_cases.send, review_cases.list_team_records)
        self._logins = {"operator": databases.login("operator")}
        self._name = databases.database("both", self._logins["operator"])
        self._operator = databases.connect(self._name, self._logins["operator"])
        self._operations = TeamOperations(self._operator, TENANT)
        assert self._operations.declare() == "criado"
        self._commands = Commands(databases, monkeypatch, self._name, self._logins)
        self._readers = {}
        # A instância em memória só guarda vínculo ativo. Estes a base guarda desativados.
        self.inactive_members = []
        self.sent = 0

    def send(self, memory, request, login=None):
        login = login or login_of(request["person_id"])
        self.write(memory)
        known = list(memory.requests)
        accepted = True
        try:
            expected = self._in_memory[0](memory, request, login)
        except ValueError as refusal:
            accepted, expected = False, str(refusal)
        assert self._commands.request(login, request) == expected
        self.sent += 1
        if list(memory.requests) != known:
            self.align_dates(memory, request["request_id"])
        assert self.stored() == in_memory_state(memory)
        if not accepted:
            raise ValueError(expected)
        return expected

    def list_team_records(self, instance, tenant_id, team_id):
        """O que a ferramenta da F2 mostra à mesma pessoa, pelo login dela."""
        _, read = self._in_memory
        login, expected = instance._login, read(instance, tenant_id, team_id)
        self.write(instance._database)
        if login not in self._readers:
            connection = self._databases.connect(self._name, self._logins[login])
            self._readers[login] = PostgresTeamInstance(connection)
        assert read(self._readers[login], tenant_id, team_id) == expected
        return expected

    def align_dates(self, memory, request_id):
        """O pedido e a decisão dele têm a mesma data, que passa a ser a da memória."""
        given = self._operator.execute(
            "SELECT d.decided_at = r.received_at AS same FROM team_memory_requests r"
            " JOIN team_memory_decisions d ON d.decision_request_id = r.request_id"
            " WHERE r.request_id = %s",
            (request_id,),
        ).fetchall()
        assert all(row["same"] for row in given)
        for table, key, date in (
            ("team_memory_requests", "request_id", "received_at"),
            ("team_memory_decisions", "decision_request_id", "decided_at"),
        ):
            self._operator.execute(
                f"UPDATE {table} SET {date} = %s WHERE {key} = %s", (memory.now, request_id)
            )

    def stored(self):
        """Tudo o que está na base, lido por quem a opera."""

        def rows(query):
            return self._operator.execute(query).fetchall()

        names = {login: name for name, login in self._logins.items()}
        utc = "to_char({} AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS date"
        decision = "request_id, decision_request_id, status, person_id, reason, evidence"
        return {
            "people": {
                names[row["login"]]: (row["person_id"], row["active"])
                for row in rows("SELECT * FROM team_memory_people")
            },
            "members": {
                (row["person_id"], row["team_id"]): row["profile"]
                for row in rows("SELECT * FROM team_memory_members WHERE active")
            },
            "machines": {
                row["machine_id"]: (row["declaration"], row["active"])
                for row in rows("SELECT * FROM team_memory_machines")
            },
            "catalog": [
                row["item"] for row in rows("SELECT * FROM team_memory_catalog ORDER BY kind, id")
            ],
            "records": {
                row["id"]: row["record"] for row in rows("SELECT * FROM team_memory_records")
            },
            "requests": {
                str(row["request_id"]): (row["request"], row["request_hash"], row["date"])
                for row in rows(f"SELECT *, {utc.format('received_at')} FROM team_memory_requests")
            },
            "decisions": {
                str(row["request_id"]): (
                    {
                        **{key: row[key] for key in decision.split(", ")},
                        "request_id": str(row["request_id"]),
                        "decision_request_id": str(row["decision_request_id"]),
                    },
                    row["date"],
                )
                for row in rows(
                    f"SELECT {decision}, {utc.format('decided_at')} FROM team_memory_decisions"
                )
            },
        }

    def write(self, memory):
        """Deixa a base igual à instância em memória, se o teste a mudou sem enviar um pedido."""
        state = in_memory_state(memory)
        if self.stored() == state:
            return
        # Na ordem das chaves estrangeiras.
        for table in ("decisions", "requests", "records", "catalog", "machines", "members"):
            self._operator.execute(f"DELETE FROM team_memory_{table}")
        self._operator.execute("DELETE FROM team_memory_people")
        TeamMemoryStore(self._operator).put_catalog(state["catalog"])
        for login, (person_id, _) in state["people"].items():
            if login not in self._logins:
                self._logins[login] = self._databases.login(login)
            self._operations.add_person(self._logins[login], person_id)
        for (person_id, team_id), profile in state["members"].items():
            self._operations.add_member(person_id, team_id, profile)
        for person_id, team_id, profile in self.inactive_members:
            self._operations.add_member(person_id, team_id, profile)
            self._operations.revoke_member(person_id, team_id)
        for person_id, active in state["people"].values():
            if not active:
                self._operations.deactivate_person(person_id)
        for declaration, active in state["machines"].values():
            insert_machine(self._operator, declaration, active=active)
        for record in state["records"].values():
            insert_record(self._operator, record)
        for request, stored_hash, date in state["requests"].values():
            insert(self._operator, request, request_hash=stored_hash, received_at=date)
        for decision, date in state["decisions"].values():
            evidence = decision["evidence"] and Jsonb(decision["evidence"])
            by = decision["decision_request_id"]
            columns = {**decision, "evidence": evidence, "decided_at": date}
            insert_decision(self._operator, decision["request_id"], by, **_without_ids(columns))
        assert self.stored() == state


def _without_ids(columns):
    ids = ("request_id", "decision_request_id")
    return {key: value for key, value in columns.items() if key not in ids}


class Review(review_cases.Review):
    """A dos testes em memória, com o pedido de quem decide na forma que o banco exige."""

    def decide(self, request, name, **fields):
        payload = {"request_hash": HASH, "reason": "Repetida."}
        by = self.store(name, operation="review.refuse", payload=payload)
        fields["person_id"] = self.senders[name].person_id
        self.record(Decision(request["request_id"], by["request_id"], **fields))
        return by


@pytest.fixture
def both(databases, monkeypatch):
    """Todo envio e toda leitura dos testes em memória passam também pelo PostgreSQL."""
    instances = BothInstances(databases, monkeypatch)
    for cases in (service_cases, review_cases):
        monkeypatch.setattr(cases, "send", instances.send)
    monkeypatch.setattr(review_cases, "list_team_records", instances.list_team_records)
    monkeypatch.setattr(review_cases, "Review", Review)
    yield instances
    assert instances.sent > 0


def scenarios(*cases):
    return pytest.mark.parametrize(
        "scenario", cases, ids=lambda case: case.__name__.removeprefix("test_")
    )


@scenarios(
    review_cases.test_low_medium_and_important_wait_for_the_approval,
    review_cases.test_mandatory_waits_for_the_merge_evidence,
    review_cases.test_direct_write_by_architect_and_leadership,
    review_cases.test_other_profiles_are_refused,
)
def test_exit_criterion_through_the_request_command(both, scenario):
    """As quatro importâncias e os cinco perfis, do envio à leitura por todo membro do time."""
    scenario(Review())


def test_signed_examples_of_the_contract(both):
    review_cases.test_signed_examples_of_the_contract()


def test_cases_of_the_corpus(both):
    """Todos os casos do corpus comum com o `ork`, com a mesma resposta e a mesma mudança."""
    both.inactive_members = [
        (member["person_id"], member["team_id"], member["profile"])
        for member in review_cases.CORPUS["instance"]["members"]
        if not member["active"]
    ]
    assert both.inactive_members
    for case in review_cases.CORPUS["cases"]:
        review_cases.assert_corpus_case(case)
    assert both.sent == len(review_cases.CORPUS["cases"])


def _rules_in_order(review):
    """As regras 15 a 26, uma instância por caso. `review` não é usada."""
    review_cases.test_first_failing_rule_decides_the_refusal()


@scenarios(
    _rules_in_order,
    review_cases.test_list_and_read_show_what_the_person_may_see,
    review_cases.test_evidence_has_to_match_the_request,
    review_cases.test_contradictory_stored_request_is_not_approved,
    review_cases.test_stored_request_is_checked_again,
    review_cases.test_record_is_checked_again_before_it_enters,
    review_cases.test_decision_is_final_and_can_be_repeated,
    review_cases.test_direct_write_is_refused_by_the_record,
    review_cases.test_direct_write_can_be_repeated,
    review_cases.test_leadership_changes_the_profile,
    review_cases.test_only_an_active_member_of_the_team_has_the_profile_changed,
    review_cases.test_deactivated_person_has_no_active_membership,
    review_cases.test_change_to_the_same_profile_is_stored,
    review_cases.test_repeated_request_is_answered_and_not_stored,
    review_cases.test_refusal_changes_nothing,
)
def test_each_refusal_of_the_review(both, scenario):
    """Cada regra da 15 à 26, sozinha e com todas as seguintes, e os casos de cada motivo."""
    scenario(Review())
