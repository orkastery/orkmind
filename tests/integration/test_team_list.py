"""RM-121 F6a (orkastery): a leitura das memórias aprovadas do time com PostgreSQL.

O que só o banco prova: quem lê, por conexão direta, o pedido de uma memória que vale, a decisão
dele e a chave de quem o assinou, e o que o `declare` muda numa instância da 0.7.0.
"""

import pytest
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from orkmind.core.team_identity import request_hash
from orkmind.store.team_memory_instance import TeamOperations
from tests.integration.team_memory_databases import disposable_databases
from tests.integration.test_team_identity import (
    OTHER_TEAM,
    PERMISSION,
    READER,
    RECORD,
    ROW_SECURITY,
    insert,
    visible,
)
from tests.integration.test_team_review import (
    ARCHITECT,
    GRANTED,
    REVIEW_TABLES,
    ReviewDatabase,
    answer,
    assert_nothing_changes_or_disappears,
    insert_decision,
    insert_record,
    refused_by_the_database,
    request_id,
    structure,
)
from tests.unit.test_team_identity_service import OTHER_PERSON, PERSON, TEAM_ID, TENANT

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
