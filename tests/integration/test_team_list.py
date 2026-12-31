"""RM-121 F6a (orkastery): a leitura das memórias aprovadas do time com PostgreSQL.

O que só o banco prova: quem lê, por conexão direta, o pedido de uma memória que vale, a decisão
dele e a chave de quem o assinou, o que o `declare` muda numa instância da 0.7.0 e a consulta que
dá a `memory.list` a mesma resposta para todo membro, também sem estatísticas das tabelas.
O critério de saída, a ordem, o vínculo perdido e a atualização, no fim deste arquivo, passam pelo
comando `request`, com um login por pessoa.
"""

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.core.company_brain import digest
from orkmind.core.team_identity import OPERATIONS, request_hash
from orkmind.core.team_identity_access import MAX_LISTED, ApprovedMemory
from orkmind.core.team_memory import IMPORTANCES
from orkmind.core.team_memory_access import TEAM
from orkmind.store.team_identity import PostgresRequestInstance
from orkmind.store.team_memory import TeamMemoryStore
from orkmind.store.team_memory_instance import TeamOperations
from tests.integration.team_memory_databases import disposable_databases
from tests.integration.test_team_identity import (
    COLUMNS,
    F2_TABLES,
    OTHER_TEAM,
    PERMISSION,
    READER,
    RECORD,
    ROW_SECURITY,
    Commands,
    insert,
    visible,
)
from tests.integration.test_team_review import (
    ARCHITECT,
    GRANTED,
    REVIEW_TABLES,
    UNDECLARED,
    BothInstances,
    DatabaseOfTheF2,
    ReviewDatabase,
    answer,
    approval_by,
    asked_by,
    assert_nothing_changes_or_disappears,
    insert_decision,
    insert_record,
    refusal_by,
    refused_by_the_database,
    request_id,
    structure,
    write_by,
)
from tests.unit import test_team_identity_service as service_cases
from tests.unit import test_team_list as list_cases
from tests.unit import test_team_review as review_cases
from tests.unit.test_team_identity_machines import registration_of, signed
from tests.unit.test_team_identity_service import (
    OTHER_PERSON,
    PERSON,
    TEAM_ID,
    TENANT,
    login_of,
    received,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def databases():
    with disposable_databases() as created:
        yield created


class ListDatabase(ReviewDatabase):
    """A base da F5, com pedidos guardados, decididos e gravados por quem opera a base."""

    def send(self, name, number, record=None, **changes):
        """Guarda um pedido de memória, com `id` próprio se `record` não disser outro."""
        record = {"id": f"memoria-{number}", **(record or {})}
        request = self.senders[name].submit(record, request_id=request_id(number), **changes)
        assert insert(self.connection, request) == 1
        return request

    def decided(self, name, number, record=None, by="architect", status="approved", **changes):
        """Um pedido de memória e a decisão dele. O pedido de quem decide tem o número mais 100."""
        request = self.send(name, number, record, **changes)
        self.decide_memory(request, number + 100, by, status)
        return request

    def decide_memory(self, request, number, by="architect", status="approved"):
        payload = {"request_hash": request_hash(request)}
        reason = None if status == "approved" else "Repetida."
        payload |= {"evidence": None} if status == "approved" else {"reason": reason}
        operation = "review.approve" if status == "approved" else "review.refuse"
        decision = self.store(by, number, operation, payload=payload, team_id=request["team_id"])
        self.decide(request["request_id"], decision, by, status, reason)

    def keep(self, request, **columns):
        """Grava a memória do pedido."""
        assert insert_record(self.connection, request["payload"], **columns) == 1


class OperationsWithoutList(TeamOperations):
    """O `declare` numa base nova como a 0.7.0 o faz: com a revisão, sem a leitura."""

    scripts = TeamOperations.scripts[: TeamOperations.scripts.index("team_memory_list_v1.sql")]


class DatabaseWithoutList(ListDatabase):
    """A mesma base como a 0.7.0 a deixa."""

    def prepare(self):
        assert OperationsWithoutList(self.connection, TENANT).declare() == "criado"


@pytest.fixture
def team(databases):
    return ListDatabase(databases)


@pytest.fixture
def earlier(databases):
    return DatabaseWithoutList(databases)


def lists_request(connection, number):
    return answer(connection, "team_memory_lists_request", request_id(number))


def lists_machine(connection, machine_id):
    return answer(connection, "team_memory_lists_machine", machine_id)


@GRANTED
def test_direct_connection_reads_only_what_is_listed(team, granted):
    """Cada perfil, o autor, outro time, quem não tem vínculo e um login sem cadastro. Com toda
    permissão dada, sobra só a regra por linha."""
    # As duas memórias que valem no time: uma aprovada e uma gravada direto por quem revisa.
    approved = team.decided("a", 1)
    team.keep(approved)
    written = team.send("leadership", 2, operation="memory.write")
    team.decide(written["request_id"], written["request_id"], "leadership", "approved", None)
    team.keep(written)
    # O mesmo registro da que vale, à espera e recusado.
    same_record = team.send("a", 3, approved["payload"])
    team.decided("a", 4, approved["payload"], status="refused")
    # Aprovado, mas a memória não existe, tem outro conteúdo, é de outro time ou de outra empresa.
    team.decided("a", 5)
    team.decided("maintainer", 6, {"id": RECORD["id"]})
    team.keep(team.decided("maintainer", 7), team_id=OTHER_TEAM)
    team.keep(team.decided("maintainer", 8, {"tenant_id": "outra"}, tenant_id="outra"))
    # Só à espera.
    team.send("maintainer", 9)
    # A memória que vale no outro time.
    elsewhere = team.decided("b", 10, {"team_id": OTHER_TEAM}, by="b", team_id=OTHER_TEAM)
    team.keep(elsewhere)

    listed = [1, 2]
    signers = ["a", "leadership"]
    # Quem revisa já lia todo pedido do time, também o de quem decide.
    of_the_team = [*range(1, 8), 9, 101, 104, 105, 106, 107, 108]
    reviewed = [1, 2, 4, 5, 6, 7]
    everyone = ["a", "maintainer", "architect", "leadership"]
    expected = {
        # pedidos, decisões e donos das máquinas que cada login lê
        "reader": (listed, listed, [*signers, "reader"]),
        "a": ([1, 2, 3, 4, 5], [1, 2, 4, 5], signers),
        "maintainer": ([*listed, 6, 7, 8, 9], [*listed, 6, 7, 8], [*signers, "maintainer"]),
        "architect": (of_the_team, reviewed, everyone),
        "leadership": (of_the_team, reviewed, everyone),
        "teamless": ([], [], ["teamless"]),
        "b": ([10, 110], [10], ["b"]),
    }
    connections = {name: team.connect(name) for name in (*expected, "unknown")}
    if granted:
        for name in connections:
            team.grant_all(name)

    def assert_reads(name, requests, decisions, machines):
        connection = connections[name]
        found = visible(connection, "team_memory_requests", "request_id")
        assert found == sorted(map(request_id, requests)), name
        found = visible(connection, "team_memory_decisions", "request_id")
        assert found == sorted(map(request_id, decisions)), name
        found = visible(connection, "team_memory_machines", "machine_id")
        assert found == sorted(map(team.machine_id, machines)), name

    def assert_functions(name, requests, machines):
        """As funções da regra respondem só sobre o que está na lista de quem chama."""
        connection = connections[name]
        for number in (*range(1, 11), *of_the_team, 110, 999):
            assert lists_request(connection, number) is (number in requests), (name, number)
        for owner in team.senders:
            found = lists_machine(connection, team.machine_id(owner))
            assert found is (owner in machines), (name, owner)

    for name, rows in expected.items():
        assert_reads(name, *rows)
        if name in ("teamless", "b"):
            continue
        assert_functions(name, listed, signers)
    assert_functions("b", [10], ["b"])
    for name in ("teamless", "unknown"):
        assert_functions(name, [], [])

    # O Leitor lê a linha inteira de cada um, e as quatro tabelas na mesma consulta.
    rows = (
        connections["reader"]
        .execute(
            "SELECT r.request, r.request_hash, d.status, d.person_id,"
            " k.declaration ->> 'public_key'"
            " FROM team_memory_records s"
            " JOIN team_memory_requests r ON r.request -> 'payload' = s.record"
            " JOIN team_memory_decisions d ON d.request_id = r.request_id"
            " JOIN team_memory_machines k ON k.machine_id = r.machine_id ORDER BY r.request_id"
        )
        .fetchall()
    )
    assert rows == [
        (
            request,
            request_hash(request),
            "approved",
            team.senders[by].person_id,
            team.senders[author].machine["public_key"],
        )
        for request, author, by in (
            (approved, "a", "architect"),
            (written, "leadership", "leadership"),
        )
    ]

    # Um login sem cadastro não lê nada, nem com toda permissão.
    for table in REVIEW_TABLES[-3:]:
        if granted:
            assert visible(connections["unknown"], table, "1") == []
        else:
            with pytest.raises(InsufficientPrivilege, match=PERMISSION):
                visible(connections["unknown"], table, "1")

    # Todo perfil com vínculo ativo lê o mesmo, e deixa de ler com ele, na mesma conexão.
    operations, login = team.operations, team.logins["reader"]
    for profile in ("builder", "maintainer", "reader"):
        operations.add_member(READER, TEAM_ID, profile)
        assert_reads("reader", *expected["reader"])
    for end, own in (
        (lambda: operations.revoke_member(READER, TEAM_ID), ["reader"]),
        (lambda: operations.deactivate_person(READER), []),
    ):
        end()
        assert_reads("reader", [], [], own)
        assert_functions("reader", [], [])
        operations.add_person(login, READER)
        operations.add_member(READER, TEAM_ID, "reader")
        assert_reads("reader", *expected["reader"])
    # O vínculo em cada time mostra só o que vale nele.
    operations.add_member(READER, OTHER_TEAM, "reader")
    assert_reads("reader", [*listed, 10], [*listed, 10], [*signers, "reader", "b"])
    operations.revoke_member(READER, OTHER_TEAM)
    operations.add_member(OTHER_PERSON, TEAM_ID, "reader")
    assert_reads("b", [*listed, 10, 110], [*listed, 10], [*signers, "b"])
    operations.revoke_member(OTHER_PERSON, TEAM_ID)

    # A memória vale sem o vínculo, a pessoa ou a máquina de quem a enviou e de quem a aprovou.
    operations.revoke_member(PERSON, TEAM_ID)
    operations.deactivate_person(ARCHITECT)
    team.connection.execute("UPDATE team_memory_machines SET active = false")
    assert_reads("reader", *expected["reader"])
    # Sem vínculo, o autor fica só com o que enviou, com as decisões.
    assert_reads("a", [1, 3, 4, 5], [1, 4, 5], ["a"])
    assert_reads("architect", [], [], [])

    # A memória mudada ou apagada deixa de mostrar o pedido, que volta com ela.
    memory = approved["payload"]
    change = "UPDATE team_memory_records SET record = %s WHERE id = %s"
    team.connection.execute(change, (Jsonb({**memory, "title": "Outro"}), memory["id"]))
    only_the_written = ([2], [2], ["leadership", "reader"])
    assert_reads("reader", *only_the_written)
    team.connection.execute(change, (Jsonb(memory), memory["id"]))
    assert_reads("reader", *expected["reader"])
    team.connection.execute("DELETE FROM team_memory_records WHERE id = %s", (memory["id"],))
    assert_reads("reader", *only_the_written)
    team.keep(approved)
    # O outro pedido com o mesmo registro só aparece depois de aprovado.
    assert_reads("reader", *expected["reader"])
    team.decide_memory(same_record, 103)
    assert_reads("reader", [1, 2, 3], [1, 2, 3], [*signers, "reader"])


def policies(connection):
    """Tudo o que o PostgreSQL diz de cada regra por linha, também a quem ela vale."""
    rows = connection.execute("SELECT * FROM pg_policies").fetchall()
    return {row["policyname"]: row for row in rows}


@GRANTED
def test_write_rules_do_not_change(earlier, granted):
    """Uma instância da 0.7.0 com uma memória aprovada, um pedido à espera e as mesmas pessoas."""
    approved = earlier.decided("a", 1)
    earlier.keep(approved)
    waiting = earlier.send("a", 2)
    names = ("reader", "a", "maintainer", "unknown")
    connections = {name: earlier.connect(name) for name in names}
    if granted:
        for name in names:
            earlier.grant_all(name)
    reader = connections["reader"]
    if granted:
        assert visible(reader, "team_memory_requests", "request_id") == []
    rows, objects = earlier.rows(REVIEW_TABLES), structure(earlier.connection)
    rules = policies(earlier.connection)

    assert earlier.operations.declare() == "atualizado"
    updated, updated_rules = structure(earlier.connection), policies(earlier.connection)
    assert earlier.operations.declare() == "igual"
    assert structure(earlier.connection) == updated
    assert earlier.rows(REVIEW_TABLES) == rows

    # Só entram duas regras de SELECT e duas funções. Colunas, restrições, índices e permissões,
    # nas tabelas e nas colunas, são os mesmos, e nada do que existia mudou.
    policies_at, functions_at = 3, 6
    for position, (before, after) in enumerate(zip(objects, updated, strict=True)):
        added = [row for row in after if row not in before]
        assert [row for row in after if row in before] == before
        if position == policies_at:
            assert {(row["tablename"], row["policyname"], row["cmd"]) for row in added} == {
                ("team_memory_requests", "team_memory_requests_list", "SELECT"),
                ("team_memory_machines", "team_memory_machines_list", "SELECT"),
            }
            assert len(added) == 2 and all(row["with_check"] is None for row in added)
        elif position == functions_at:
            headers = [row["pg_get_functiondef"].splitlines()[0] for row in added]
            assert headers == [
                "CREATE OR REPLACE FUNCTION public.team_memory_lists_machine(wanted text)",
                "CREATE OR REPLACE FUNCTION public.team_memory_lists_request(wanted uuid)",
            ]
        else:
            assert added == []
    assert {name: updated_rules[name] for name in rules} == rules
    assert len(updated_rules) == len(rules) + 2

    # Quem passou a ler o pedido não grava, não altera e não apaga nada com isso.
    assert visible(reader, "team_memory_requests", "request_id") == [request_id(1)]
    for name in ("reader", "maintainer"):
        connection, sender = connections[name], earlier.senders[name]
        assert_nothing_changes_or_disappears(earlier, connection, granted)
        for number, request in ((1, approved), (2, waiting)):
            payload = {"request_hash": request_hash(request), "evidence": None}
            approval = sender.submit(
                request_id=request_id(200 + number), operation="review.approve", payload=payload
            )
            with refused_by_the_database(earlier):
                insert(connection, approval)
            with refused_by_the_database(earlier):
                insert_decision(
                    connection,
                    request["request_id"],
                    approval["request_id"],
                    sender.person_id,
                )
            with refused_by_the_database(earlier):
                insert_record(connection, {**request["payload"], "id": f"outra-{number}"})
    with refused_by_the_database(earlier):
        insert(reader, earlier.senders["reader"].submit(request_id=request_id(301)))
    with refused_by_the_database(earlier, ROW_SECURITY if granted else PERMISSION):
        insert(connections["unknown"], earlier.senders["a"].submit(request_id=request_id(302)))
    # Quem enviava continua enviando.
    for number, name in ((303, "a"), (304, "maintainer")):
        request = earlier.senders[name].submit(request_id=request_id(number))
        assert insert(connections[name], request) == 1


# Quem mais lê pedidos por conexão direta, e o Leitor, que só lê os da lista.
READERS = ("reader", "a", "architect")
APPROVED_AT = datetime(2026, 12, 30, 14, 0, 20, tzinfo=UTC)


def approved_memories(team, name, importance=IMPORTANCES, team_id=TEAM_ID, connection=None):
    """A lista pela conexão da pessoa."""
    instance = PostgresRequestInstance(connection or team.connect(name))
    person_id = team.senders[name].person_id
    return instance.list_approved_memories(person_id, TENANT, team_id, list(importance))


def test_every_login_knows_whether_the_instance_has_the_list(earlier):
    """A pergunta da regra 7 vem antes de saber quem chama."""
    names = ("reader", "teamless", "unknown")
    instances = [PostgresRequestInstance(earlier.connect(name)) for name in names]
    assert [instance.has_list() for instance in instances] == [False] * 3
    assert earlier.operations.declare() == "atualizado"
    assert [instance.has_list() for instance in instances] == [True] * 3


def approve_at(team, request, seconds, microseconds=0):
    """Muda a data da aprovação, contada de `APPROVED_AT`."""
    date = APPROVED_AT + timedelta(seconds=seconds, microseconds=microseconds)
    changed = team.connection.execute(
        "UPDATE team_memory_decisions SET decided_at = %s WHERE request_id = %s",
        (date, request["request_id"]),
    )
    assert changed.rowcount == 1


def test_query_does_not_depend_on_what_the_person_reads(team):
    """Arquiteto e autor leem mais pedidos do que o Leitor e recebem a mesma lista."""
    older = team.decided("a", 1, {"importance": "low"})
    newer = team.decided("a", 2, {"importance": "important"})
    # O mesmo registro, aprovado de novo depois das outras. A memória vale uma vez, por este.
    again = team.decided("a", 3, older["payload"])
    for seconds, request in enumerate((older, newer, again)):
        approve_at(team, request, seconds)
    for request in (older, newer):
        team.keep(request)
    # À espera, recusado, sem a memória, com outro conteúdo, de outro time e de outra empresa.
    team.send("a", 4, older["payload"])
    team.decided("a", 5, older["payload"], status="refused")
    team.decided("a", 6)
    team.decided("a", 7, {"id": RECORD["id"], "title": "Outro"})
    team.keep(team.decided("a", 8), team_id=OTHER_TEAM)
    team.keep(team.decided("a", 9, {"tenant_id": "outra"}, tenant_id="outra"))
    elsewhere = team.decided("b", 10, {"team_id": OTHER_TEAM}, by="b", team_id=OTHER_TEAM)
    team.keep(elsewhere)

    def item(request, seconds):
        [received_at] = team.connection.execute(
            "SELECT to_char(received_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS at"
            " FROM team_memory_requests WHERE request_id = %s",
            (request["request_id"],),
        ).fetchall()
        return ApprovedMemory(
            request_hash=request_hash(request),
            received_at=received_at["at"],
            status="approved",
            request=request,
            decision={
                "person_id": ARCHITECT,
                "decided_at": f"2026-12-30T14:00:{20 + seconds}Z",
                "reason": None,
                "evidence": None,
            },
            public_key=team.senders["a"].machine["public_key"],
        )

    for name in READERS:
        assert approved_memories(team, name) == (2, [item(again, 2), item(newer, 1)]), name
        assert approved_memories(team, name, ["important"]) == (1, [item(newer, 1)]), name
        assert approved_memories(team, name, ["mandatory"]) == (0, []), name
        with pytest.raises(ValueError, match="^memory.access.forbidden$"):
            approved_memories(team, name, team_id=OTHER_TEAM)
    total, [found] = approved_memories(team, "b", team_id=OTHER_TEAM)
    assert (total, found.request) == (1, elsewhere)
    with pytest.raises(ValueError, match="^memory.access.forbidden$"):
        approved_memories(team, "teamless")


def without_statistics(team):
    """Sem o autovacuum, as estatísticas das tabelas não chegam no meio do teste."""
    for table in REVIEW_TABLES:
        team.connection.execute(f"ALTER TABLE {table} SET (autovacuum_enabled = false)")


def store_many(team, requests):
    """Guarda os pedidos de uma vez, como quem opera a base."""
    with team.connection.transaction(), team.connection.cursor() as cursor:
        cursor.executemany(
            f"INSERT INTO team_memory_requests ({', '.join(COLUMNS)})"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    *(request[column] for column in COLUMNS[:-2]),
                    Jsonb(request),
                    request_hash(request),
                )
                for request in requests
            ],
        )


def approve_many(team, requests, approved_at):
    """Decide cada pedido por ele mesmo, como na gravação direta, e grava a memória dele."""
    with team.connection.transaction(), team.connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO team_memory_decisions"
            " (request_id, decision_request_id, status, person_id, decided_at)"
            " VALUES (%s, %s, 'approved', %s, %s)",
            [
                (key, key, request["person_id"], approved_at[key])
                for request in requests
                for key in [request["request_id"]]
            ],
        )
        cursor.executemany(
            "INSERT INTO team_memory_records"
            " (tenant_id, id, team_id, importance, record, content_hash)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [
                (
                    *(record[field] for field in ("tenant_id", "id", "team_id", "importance")),
                    Jsonb(record),
                    digest(record),
                )
                for record in (request["payload"] for request in requests)
            ],
        )


def assert_answers_in_time(team, total, first):
    """O banco interrompe a consulta que passa de 5 segundos."""
    for name in READERS:
        connection = team.connect(name)
        connection.execute("SET statement_timeout = '5s'")
        counted, found = approved_memories(team, name, connection=connection)
        assert counted == total, name
        assert [memory.request["request_id"] for memory in found] == first, name


def test_list_does_not_depend_on_statistics(team):
    """5.000 pedidos aprovados num banco que ainda não os contou."""
    amount = 5_000
    without_statistics(team)
    written = [
        team.senders["leadership"].submit(
            {"id": f"memoria-{number}"}, request_id=request_id(number), operation="memory.write"
        )
        for number in range(amount)
    ]
    # Quatro aprovações em cada segundo, em momentos diferentes dele: a ordem entre elas é do hash.
    approved_at = {
        request["request_id"]: APPROVED_AT + timedelta(milliseconds=250 * number)
        for number, request in enumerate(written)
    }
    store_many(team, written)
    approve_many(team, written, approved_at)
    assert team.connection.execute(
        "SELECT count(*) AS total FROM pg_stats WHERE tablename = ANY(%s)",
        (list(REVIEW_TABLES),),
    ).fetchone() == {"total": 0}

    ordered = sorted(
        written,
        key=lambda request: (
            -int(approved_at[request["request_id"]].timestamp()),
            request_hash(request),
        ),
    )
    first = [request["request_id"] for request in ordered[:MAX_LISTED]]
    assert_answers_in_time(team, amount, first)


def test_waiting_requests_of_the_machine_do_not_delay_the_list(team):
    """10.000 pedidos à espera da máquina que assinou as memórias. A regra que mostra a chave passa
    por eles até achar o aprovado, e passar uma vez para cada memória não caberia no prazo."""
    waiting = 10_000
    without_statistics(team)
    signed = [
        team.senders["leadership"].submit(
            {"id": f"memoria-{number}"}, request_id=request_id(number), operation="memory.write"
        )
        for number in range(waiting + MAX_LISTED)
    ]
    written = signed[waiting:]
    approved_at = {
        request["request_id"]: APPROVED_AT - timedelta(seconds=number)
        for number, request in enumerate(written)
    }
    store_many(team, signed)
    approve_many(team, written, approved_at)
    assert_answers_in_time(team, MAX_LISTED, [request["request_id"] for request in written])


# O critério de saída da F6a, pelo comando `request`.
FORBIDDEN = "memory.access.forbidden"
MEMBERS = ("reader", "a", "maintainer", "architect", "leadership")


@pytest.fixture
def commands(team, databases, monkeypatch):
    return Commands(databases, monkeypatch, team.name, team.logins)


def list_by(sender, importance=IMPORTANCES, **changes):
    payload = {"importance": list(importance)}
    return sender.check(**{"operation": "memory.list", "payload": payload, **changes})


def listed_ids(team, commands, name, **changes):
    """Os `request_id` que a pessoa recebe, depois de conferir o total."""
    found = commands.request(name, list_by(team.senders[name], **changes))
    assert (found["result"], found["total"]) == ("listado", len(found["items"])), name
    return sorted(item["request"]["request_id"] for item in found["items"])


def test_exit_criterion_reader_receives_the_list(databases, monkeypatch):
    """Tudo pelos comandos, do cadastro à leitura, com os exemplos assinados do contrato."""
    examples = list_cases.CORPUS["examples"]
    example, response = examples["memory_list"], examples["list_response"]
    (item,) = response["items"]
    memory, decision = item["request"], item["decision"]
    people = {
        "author": (memory["person_id"], "builder"),
        "approver": (decision["person_id"], "leadership"),
        "reader": (example["person_id"], "reader"),
    }
    logins = {name: databases.login(name) for name in ("operator", *people)}
    name = databases.database("list", logins["operator"])
    commands = Commands(databases, monkeypatch, name, logins)
    request, operate = commands.request, commands.operate
    assert request("reader", example) == "memory.instance.undeclared"
    assert operate("declare", "--instance", TEAM) == "criado"
    operator = databases.connect(name, logins["operator"])
    TeamMemoryStore(operator).put_catalog(list_cases.CORPUS["instance"]["catalog"])
    senders = {}
    for login, (person_id, profile) in people.items():
        senders[login] = list_cases.example_sender(person_id)
        person = ("--person", person_id)
        membership = ("--team", example["team_id"], "--profile", profile)
        assert operate("add-person", "--login", logins[login], *person) == "criado"
        assert operate("add-member", *person, *membership) == "criado"
        registration = registration_of(signed(senders[login]))
        assert operate("add-machine", document=registration) == "criado"

    expected = {key: value for key, value in response.items() if key not in ("schema", "state")}
    empty = {**expected, "total": 0, "items": []}
    assert request("reader", example) == empty
    assert request("author", memory) == received(memory)
    assert request("reader", example) == empty
    approval = approval_by(senders["approver"], 1, memory, decision["evidence"])
    assert request("approver", approval) == received(approval, "aprovado")

    # As datas são da hora do banco. Com as do exemplo, a resposta é a da página, campo a campo.
    for table, column, date in (
        ("team_memory_requests", "received_at", item["received_at"]),
        ("team_memory_decisions", "decided_at", decision["decided_at"]),
    ):
        changed = operator.execute(
            f"UPDATE {table} SET {column} = %s WHERE request_id = %s", (date, memory["request_id"])
        )
        assert changed.rowcount == 1
    assert request("reader", example) == expected
    # O exemplo só vale pelo login de quem o assinou.
    assert request("author", example) == "memory.identity.person-mismatch"


class BothLists(BothInstances):
    """As duas instâncias, também com o login de quem nenhuma delas conhece."""

    def send(self, memory, request, login=None):
        login = login or login_of(request["person_id"])
        if login not in self._logins:
            self._logins[login] = self._databases.login(login)
        return super().send(memory, request, login)


@pytest.fixture
def both(databases, monkeypatch):
    """Todo envio dos testes em memória passa também pelo PostgreSQL."""
    instances = BothLists(databases, monkeypatch)
    for cases in (service_cases, review_cases, list_cases):
        monkeypatch.setattr(cases, "send", instances.send)
    yield instances
    assert instances.sent > 0


def test_cases_of_the_corpus(both):
    """Todos os casos do corpus comum com o `ork`, com a mesma resposta nas duas instâncias."""
    corpus = list_cases.CORPUS
    both.inactive_members = [
        (member["person_id"], member["team_id"], member["profile"])
        for member in corpus["instance"]["members"]
        if not member["active"]
    ]
    assert both.inactive_members
    for case in corpus["cases"]:
        review_cases.assert_corpus_case(case, corpus)
    assert both.sent == len(corpus["cases"])


def test_pending_and_refused_do_not_appear(team, commands):
    approved = team.decided("a", 1)
    team.keep(approved)
    # O mesmo registro da memória que vale, à espera e recusado.
    team.send("a", 2, approved["payload"])
    team.decided("a", 3, approved["payload"], status="refused")
    # Outros dois, com o registro gravado por quem opera a base.
    team.keep(team.send("maintainer", 4))
    team.keep(team.decided("maintainer", 5, status="refused"))
    # E dois sem memória, como o serviço os deixa.
    waiting = team.send("a", 6)
    team.decided("a", 7, status="refused")

    connections = {name: team.connect(name) for name in ("reader", "a", "maintainer")}
    # Por conexão direta, cada pessoa lê a mais só o que ela mesma enviou.
    sent = {"reader": ([], []), "a": ([2, 3, 6, 7], [3, 7]), "maintainer": ([4, 5], [5])}

    def assert_only(*in_force):
        for name in MEMBERS:
            assert listed_ids(team, commands, name) == sorted(map(request_id, in_force)), name
        for name, (requests, decisions) in sent.items():
            for table, own in (
                ("team_memory_requests", requests),
                ("team_memory_decisions", decisions),
            ):
                expected = sorted(map(request_id, {*in_force, *own}))
                assert visible(connections[name], table, "request_id") == expected, (name, table)

    assert_only(1)
    # O que esperava aparece para todos quando é aprovado. Os outros continuam fora.
    approval = approval_by(team.senders["architect"], 8, waiting)
    assert commands.request("architect", approval) == received(approval, "aprovado")
    assert_only(1, 6)


def test_person_without_membership_is_forbidden(team, commands):
    """Nos dois times há memória para ler: a recusa não vem de uma lista vazia."""
    team.keep(team.decided("a", 1))
    elsewhere = team.decided("b", 2, {"team_id": OTHER_TEAM}, by="b", team_id=OTHER_TEAM)
    team.keep(elsewhere)
    here, there = [request_id(1)], [request_id(2)]

    def assert_forbidden(name, **changes):
        # Também na importância que não tem memória: não é uma lista vazia.
        for importance in (IMPORTANCES, ["low"]):
            request = list_by(team.senders[name], importance, **changes)
            assert commands.request(name, request) == FORBIDDEN, name

    # Sem vínculo nenhum, só em outro time e num time que não existe.
    for team_id in (TEAM_ID, OTHER_TEAM):
        assert_forbidden("teamless", team_id=team_id)
    assert_forbidden("b")
    assert listed_ids(team, commands, "b", team_id=OTHER_TEAM) == there
    for name in MEMBERS:
        assert_forbidden(name, team_id=OTHER_TEAM)
        assert_forbidden(name, team_id="time-sem-cadastro")

    # Cada perfil recebe até o vínculo ser revogado, e de novo quando ele volta.
    profiles = {login: profile for login, team_id, profile in team.memberships()}
    for name in MEMBERS:
        person_id = team.senders[name].person_id
        assert listed_ids(team, commands, name) == here, name
        assert team.operations.revoke_member(person_id, TEAM_ID) == "atualizado"
        assert_forbidden(name)
        assert team.operations.add_member(person_id, TEAM_ID, profiles[name]) == "atualizado"
        assert listed_ids(team, commands, name) == here, name


def every_row(connection):
    """Todas as linhas de todas as tabelas da base, com a transação que gravou cada uma."""
    tables = connection.execute(
        "SELECT format('%I.%I', schemaname, tablename) AS name FROM pg_tables"
        " WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
    ).fetchall()
    return {
        table["name"]: connection.execute(
            "SELECT ctid::text AS place, xmin::text AS written, stored::text AS columns"
            f" FROM {table['name']} AS stored ORDER BY 1"
        ).fetchall()
        for table in tables
    }


def test_reading_changes_no_table(team, commands):
    stored = team.decided("a", 1)
    team.keep(stored)
    team.send("a", 2)
    team.connection.execute(
        "UPDATE team_memory_machines SET active = false WHERE machine_id = %s",
        (team.machine_id("maintainer"),),
    )
    before = every_row(team.connection)
    assert set(before) == {f"public.{table}" for table in REVIEW_TABLES}
    assert all(before.values())

    reader = team.senders["reader"]
    accepted = [
        *((name, list_by(team.senders[name]), 1) for name in MEMBERS if name != "maintainer"),
        ("reader", list_by(reader), 1),
        ("reader", list_by(reader, ["low"]), 0),
        # O `request_id` de um pedido já guardado.
        ("a", list_by(team.senders["a"], request_id=stored["request_id"]), 1),
        ("reader", list_by(reader, request_id=stored["request_id"]), 1),
    ]
    for name, request, total in accepted:
        assert commands.request(name, request)["total"] == total, name
        assert every_row(team.connection) == before, name

    request = list_by(reader)

    def without(field):
        return {key: value for key, value in request.items() if key != field}

    refusals = [
        ("reader", without("person_id"), "memory.identity.person-missing"),
        ("reader", without("machine_id"), "memory.identity.machine-missing"),
        ("reader", without("signature"), "memory.identity.signature-missing"),
        (
            "reader",
            list_by(reader, operation="memory.search"),
            "memory.identity.operation-unsupported",
        ),
        ("reader", list_by(reader, []), "memory.identity.request-invalid"),
        (
            "reader",
            list_by(reader, tenant_id="outra-empresa"),
            "memory.instance.tenant-mismatch",
        ),
        ("unknown", request, "memory.identity.person-unknown"),
        ("a", request, "memory.identity.person-mismatch"),
        (
            "reader",
            list_by(reader, machine_id=team.machine_id("a")),
            "memory.identity.machine-unknown",
        ),
        ("maintainer", list_by(team.senders["maintainer"]), "memory.identity.machine-revoked"),
        (
            "reader",
            {**request, "payload": {"importance": ["low"]}},
            "memory.identity.signature-invalid",
        ),
        ("teamless", list_by(team.senders["teamless"]), FORBIDDEN),
    ]
    for name, refused_request, reason in refusals:
        assert commands.request(name, refused_request) == reason
        assert every_row(team.connection) == before, reason

    # A mesma comparação vê um envio, e só na tabela dele.
    submitted = team.senders["a"].submit(request_id=request_id(3))
    assert commands.request("a", submitted) == received(submitted)
    after = every_row(team.connection)
    assert {table for table in before if after[table] != before[table]} == {
        "public.team_memory_requests"
    }


def test_review_read_stays_as_it_was(both):
    """A regra por linha mostra o pedido da lista a todo membro. `review.read`, não."""
    list_cases.test_review_read_stays_as_it_was(list_cases.TeamList())


# Ordem, vínculo perdido durante a leitura e instâncias já declaradas, pelo comando `request`.
def test_order_limit_and_total(team, commands):
    """55 memórias aprovadas fora da ordem de chegada, cinco em cada segundo."""

    def assert_lists(total, expected, importance=IMPORTANCES, names=("reader",)):
        for name in names:
            found = commands.request(name, list_by(team.senders[name], importance))
            requests = [item["request"] for item in found["items"]]
            assert (found["total"], requests) == (total, expected), name

    def approved(number, seconds, microseconds=0, **record):
        request = team.decided("a", number, {"id": f"memoria-{number}", **record})
        approve_at(team, request, seconds, microseconds)
        return request

    important = [approved(number, 0, importance="important") for number in range(55)]
    ordered = []
    for second in reversed(range(11)):
        group = [request for n, request in enumerate(important) if n * 7 % 11 == second]
        group.sort(key=request_hash)
        # Dentro do segundo, a fração diz o contrário do hash. Ela não conta, nem arredonda.
        for request, fraction in zip(group, (0, 1, 499_999, 500_000, 999_999), strict=True):
            approve_at(team, request, second, fraction)
        ordered += group
    newest = approved(55, 11, importance="low")
    oldest = approved(56, -1, importance="low")
    for request in (*important, newest, oldest):
        team.keep(request)

    # As 50 primeiras, e o total de todas, só da importância pedida.
    assert len(ordered) == 55
    assert_lists(57, [newest, *ordered[:49]], names=MEMBERS)
    assert_lists(55, ordered[:50], ["important"], names=MEMBERS)
    assert_lists(2, [newest, oldest], ["low"])
    assert_lists(0, [], ["medium", "mandatory"])

    # O mesmo registro aprovado de novo. A aprovação mais antiga não muda nada.
    approved(57, -10, **ordered[0]["payload"])
    assert_lists(55, ordered[:50], ["important"])
    # A mais nova passa a ser a da memória, que entra na lista e tira dela a última.
    again = approved(58, 20, **ordered[52]["payload"])
    ordered = [again, *ordered[:52], *ordered[53:]]
    assert_lists(55, ordered[:50], ["important"])
    # No mesmo segundo, vale o hash, também contra a fração.
    pair = [approved(number, 30, **again["payload"]) for number in (59, 60)]
    first, second = sorted(pair, key=request_hash)
    approve_at(team, second, 30, 999_999)
    ordered[0] = first
    assert_lists(55, ordered[:50], ["important"])
    assert_lists(57, [first, newest, *ordered[1:49]], names=MEMBERS)

    # Só uma gravação direta na base repete o hash guardado. Entre essas, decide o `request_id`.
    same_hash = sorted(ordered[1:6], key=lambda request: request["request_id"])
    team.connection.execute(
        "UPDATE team_memory_requests SET request_hash = %s WHERE request_id = ANY(%s::uuid[])",
        ("0" * 64, [request["request_id"] for request in same_hash]),
    )
    assert_lists(55, [first, *same_hash, *ordered[6:50]], ["important"])


@pytest.mark.parametrize("lost", ["membership", "person"])
def test_access_lost_during_the_reading_is_a_refusal(team, commands, monkeypatch, lost):
    """O acesso acaba depois da regra 14 e logo antes da consulta, que já não o encontra."""
    team.keep(team.decided("a", 1))
    operations, original = team.operations, PostgresRequestInstance.list_approved_memories
    profiles = {login: profile for login, team_id, profile in team.memberships()}
    interrupted = []

    for name in MEMBERS:
        person_id = team.senders[name].person_id

        def lose_access(self, *args, person_id=person_id):
            if lost == "membership":
                assert operations.revoke_member(person_id, TEAM_ID) == "atualizado"
            else:
                assert operations.deactivate_person(person_id) == "atualizado"
            interrupted.append(person_id)
            return original(self, *args)

        assert listed_ids(team, commands, name) == [request_id(1)]
        # Também na importância sem memória, em que a lista seria vazia de todo modo.
        for importance in (IMPORTANCES, ["low"]):
            request = list_by(team.senders[name], importance)
            before = len(interrupted)
            with monkeypatch.context() as patch:
                patch.setattr(PostgresRequestInstance, "list_approved_memories", lose_access)
                assert commands.request(name, request) == FORBIDDEN, name
            assert interrupted[before:] == [person_id]
            # O pedido seguinte já é recusado pela regra do cadastro.
            unknown = "memory.identity.person-unknown"
            assert commands.request(name, request) == (
                FORBIDDEN if lost == "membership" else unknown
            )
            operations.add_person(team.logins[name], person_id)
            operations.add_member(person_id, TEAM_ID, profiles[name])
            assert listed_ids(team, commands, name) == [request_id(1)]


@pytest.mark.parametrize("version", [DatabaseOfTheF2, DatabaseWithoutList], ids=["0.6.0", "0.7.0"])
def test_declared_instances_receive_the_list(databases, monkeypatch, version):
    earlier = version(databases)
    has_review = version is DatabaseWithoutList
    commands = Commands(
        databases, monkeypatch, earlier.name, {**earlier.logins, "operator": earlier.operator}
    )
    senders = earlier.senders
    a, architect, leadership = senders["a"], senders["architect"], senders["leadership"]

    def assert_undeclared():
        """A mesma recusa para todos, também para quem a instância não conhece."""
        for name in earlier.logins:
            request = list_by(senders.get(name, a))
            assert commands.request(name, request) == UNDECLARED, name

    def submit(number):
        request = a.submit({"id": f"memoria-{number}"}, request_id=request_id(number))
        assert commands.request("a", request) == received(request)
        return request

    def assert_result(name, request, result):
        assert commands.request(name, request)["result"] == result, request["operation"]

    assert_undeclared()
    in_force = {}
    if has_review:
        # As outras nove operações respondem antes do `declare`.
        approved, unwanted, waiting = map(submit, (1, 2, 3))
        written = write_by(architect, 14, "architect")
        change = leadership.check(
            request_id=request_id(15),
            operation="profile.change",
            payload={"person_id": READER, "profile": "reader"},
        )
        others = [
            ("a", a.check(), "identificado"),
            ("a", a.submit({"id": "memoria-4"}, request_id=request_id(4)), "recebido"),
            ("a", a.check(operation="catalog.read"), "lido"),
            ("architect", asked_by(architect, "review.list", scope="team"), "listado"),
            ("architect", approval_by(architect, 11, approved), "aprovado"),
            ("architect", refusal_by(architect, 12, unwanted), "recusado"),
            ("architect", written, "gravado"),
            ("leadership", change, "atualizado"),
        ]
        for name, request, result in others:
            assert_result(name, request, result)
        for request in (approved, written):
            reading = asked_by(architect, "review.read", request_hash=request_hash(request))
            answered = commands.request("architect", reading)
            assert answered["result"] == "lido"
            in_force[request["request_id"]] = answered
        operations = {request["operation"] for _, request, _ in others} | {"review.read"}
        assert operations == {*OPERATIONS} - {"memory.list"}
        assert_undeclared()

    tables = REVIEW_TABLES if has_review else F2_TABLES
    before = earlier.rows(tables)
    assert commands.operate("declare", "--instance", TEAM) == "atualizado"
    assert commands.operate("declare", "--instance", TEAM) == "igual"
    assert earlier.rows(tables) == before

    if not has_review:
        # A 0.6.0 não tinha máquinas. A pessoa e o vínculo continuam valendo.
        for name in MEMBERS:
            refusal = commands.request(name, list_by(senders[name]))
            assert refusal == "memory.identity.machine-unknown", name
        for sender in senders.values():
            registration = registration_of(signed(sender))
            assert commands.operate("add-machine", document=registration) == "criado"
        waiting = submit(3)

    # Todo membro recebe o que já valia, sem cadastro novo, com os campos de `review.read`. A
    # memória gravada por quem opera a base, sem pedido, continua fora.
    for name in MEMBERS:
        assert listed_ids(earlier, commands, name) == sorted(in_force), name
        for item in commands.request(name, list_by(senders[name]))["items"]:
            answered = in_force[item["request"]["request_id"]]
            assert item == {field: answered[field] for field in item}, name
    assert commands.request("teamless", list_by(senders["teamless"])) == FORBIDDEN
    assert commands.request("unknown", list_by(a)) == "memory.identity.person-unknown"

    # O que esperava antes do `declare`, ou chegou depois dele, entra quando é aprovado.
    approval = approval_by(architect, 13, waiting)
    assert commands.request("architect", approval) == received(approval, "aprovado")
    for name in MEMBERS:
        expected = sorted([*in_force, waiting["request_id"]])
        assert listed_ids(earlier, commands, name) == expected, name
