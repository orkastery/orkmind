"""RM-121 F4 (orkastery): a instância do Time com PostgreSQL responde `catalog.read`.

Cada pessoa usa o próprio login, e o pedido entra pelo comando `request`. A resposta, ou o código da
recusa, é comparada com a da instância em memória na mesma situação. As regras do contrato, na ordem
dele, ficam em `tests/unit/test_team_catalog_read.py`. As bases, as pessoas e os comandos são os de
`tests/integration/test_team_identity.py`.

`bash tests/integration/run_with_postgres.sh <teste>` sobe um PostgreSQL descartável e roda o teste.
"""

import json
import subprocess
import sys

import pytest

from orkmind.core import team_identity_access
from orkmind.core.team_identity_access import operation_line
from orkmind.core.team_memory_access import TEAM
from orkmind.store.team_identity import PostgresRequestInstance
from orkmind.store.team_memory import TeamMemoryStore
from tests.integration import test_team_identity as identity_cases
from tests.integration.test_team_identity import (
    F2_TABLES,
    IDENTITY_TABLES,
    NEW_ID,
    OLD_ID,
    OTHER_TEAM,
    Commands,
)
from tests.unit import test_team_catalog_read as catalog_cases
from tests.unit import test_team_identity_service as service_cases
from tests.unit.test_team_catalog_read import (
    CORPUS,
    LIMIT,
    READ,
    RESPONSE,
    answered,
    catalog_for,
    corpus_database,
    read_of,
)
from tests.unit.test_team_identity_machines import REGISTRATION, registration_of, signed
from tests.unit.test_team_identity_service import (
    OTHER_PERSON,
    PERSON,
    TEAM_ID,
    Sender,
    received,
    team_database,
)

pytestmark = pytest.mark.integration

databases = identity_cases.databases
team = identity_cases.team
previous = identity_cases.previous
legacy = identity_cases.legacy
postgres_copy = identity_cases.postgres_copy

FORBIDDEN = "memory.access.forbidden"


class BothInstances:
    """O mesmo pedido, com o mesmo login, à instância em memória e à do PostgreSQL."""

    def __init__(self, commands, memory):
        self.commands, self.memory = commands, memory

    def read(self, login, request):
        """A resposta, ou o código da recusa, que tem de ser igual nas duas."""
        try:
            expected = service_cases.send(self.memory, request, login)
        except ValueError as refusal:
            expected = str(refusal)
        assert self.commands.request(login, request) == expected
        return expected


@pytest.fixture
def both(team, databases, monkeypatch):
    """A base com pessoas em cada situação de vínculo e a cópia dela em memória."""
    logins = {**team.logins, "operator": team.operator}
    memory = team_database()
    for name, sender in team.senders.items():
        memory.add_person(name, sender.person_id)
        memory.put_machine(sender.machine)
    for name, team_id, profile in team.memberships():
        memory.add_member(team.senders[name].person_id, team_id, profile)
    return BothInstances(Commands(databases, monkeypatch, team.name, logins), memory)


# Cenário 1.
def test_exit_criterion_through_the_request_command(databases, monkeypatch):
    """Tudo pelos comandos, com o exemplo assinado do contrato e um login por pessoa."""
    logins = {name: databases.login(name) for name in ("operator", "a", "b")}
    name = databases.database("catalog", logins["operator"])
    commands = Commands(databases, monkeypatch, name, logins)
    request, operate = commands.request, commands.operate
    assert request("a", READ) == "memory.instance.undeclared"
    assert operate("declare", "--instance", TEAM) == "criado"
    TeamMemoryStore(databases.connect(name, logins["operator"])).put_catalog(RESPONSE["catalog"])
    assert request("a", READ) == "memory.identity.person-unknown"

    other = Sender(OTHER_PERSON)
    memory = corpus_database()
    memory.logins = {"a": PERSON, "b": OTHER_PERSON}
    memory.active_people = {PERSON, OTHER_PERSON}
    memory.add_member(OTHER_PERSON, TEAM_ID, "leadership")
    memory.put_machine(other.machine)
    for login, person_id, profile, registration in (
        ("a", PERSON, "builder", REGISTRATION),
        ("b", OTHER_PERSON, "leadership", registration_of(signed(other))),
    ):
        person = ("--person", person_id)
        assert operate("add-person", "--login", logins[login], *person) == "criado"
        membership = ("--team", TEAM_ID, "--profile", profile)
        assert operate("add-member", *person, *membership) == "criado"
        assert operate("add-machine", document=registration) == "criado"

    both = BothInstances(commands, memory)
    fields = {k: v for k, v in RESPONSE.items() if k not in ("schema", "state")}
    assert both.read("a", READ) == fields
    own = read_of(other)
    assert both.read("b", own) == answered(own, "leadership", RESPONSE["catalog"])
    # Cada login só responde pela própria pessoa.
    assert both.read("b", READ) == "memory.identity.person-mismatch"
    assert both.read("a", own) == "memory.identity.person-mismatch"


# Cenário 2.
def test_membership_decides_who_reads(team, both):
    senders = team.senders
    request = read_of(senders["reader"])
    assert both.read("reader", request) == answered(request, "reader")
    assert both.read("teamless", read_of(senders["teamless"])) == FORBIDDEN

    # Quem só tem vínculo em outro time lê por ele, e não por este.
    assert both.read("b", read_of(senders["b"])) == FORBIDDEN
    request = read_of(senders["b"], team_id=OTHER_TEAM)
    assert both.read("b", request) == answered(request, "leadership")

    # O vínculo vale a partir de quando é incluído, e só até ser revogado.
    person_id, request = senders["teamless"].person_id, read_of(senders["teamless"])
    membership = ("--person", person_id, "--team", TEAM_ID)
    assert both.commands.operate("add-member", *membership, "--profile", "reader") == "criado"
    both.memory.add_member(person_id, TEAM_ID, "reader")
    assert both.read("teamless", request) == answered(request, "reader")
    assert both.commands.operate("revoke-member", *membership) == "atualizado"
    both.memory.revoke_member(person_id, TEAM_ID)
    assert both.read("teamless", request) == FORBIDDEN


# Cenário 3.
def test_login_and_machine_decide_the_refusal(team, both):
    sender = team.senders["a"]
    request = read_of(sender)
    assert both.read("a", request) == answered(request)
    assert both.read("unknown", request) == "memory.identity.person-unknown"
    assert both.read("b", request) == "memory.identity.person-mismatch"

    # Uma máquina que ninguém cadastrou e a de outra pessoa.
    another = Sender(PERSON)
    assert both.read("a", read_of(another)) == "memory.identity.machine-unknown"
    taken = read_of(team.senders["b"], person_id=PERSON)
    assert both.read("a", taken) == "memory.identity.machine-unknown"

    # A máquina revogada não volta a ler, e a pessoa lê com outra.
    revocation = ("revoke-machine", "--machine", sender.machine["machine_id"])
    assert both.commands.operate(*revocation) == "atualizado"
    both.memory.revoke_machine(sender.machine["machine_id"])
    assert both.read("a", request) == "memory.identity.machine-revoked"
    registration = registration_of(signed(another))
    assert both.commands.operate("add-machine", document=registration) == "criado"
    both.memory.put_machine(another.machine)
    assert both.read("a", read_of(another)) == answered(read_of(another))


# Cenário 4.
def test_reading_changes_no_table(team, both, monkeypatch):
    sender, request = team.senders["a"], read_of(team.senders["a"])
    # Um pedido já recebido com o mesmo id da leitura.
    submit = sender.submit(request_id=request["request_id"])
    assert both.commands.request("a", submit) == received(submit)
    before = team.rows()
    assert len(before) == len({*F2_TABLES, *IDENTITY_TABLES}) == 7 and all(before)

    for _ in range(2):
        assert both.read("a", request) == answered(request)
    for name, profile, team_id in (("reader", "reader", TEAM_ID), ("b", "leadership", OTHER_TEAM)):
        accepted = read_of(team.senders[name], team_id=team_id)
        assert both.read(name, accepted) == answered(accepted, profile)
    assert team.rows() == before

    changed = {**request, "created_at": "2026-12-28T23:59:59Z"}
    for name, refused_request, reason in (
        ("a", {**request, "payload": {}}, "memory.identity.request-invalid"),
        ("unknown", request, "memory.identity.person-unknown"),
        ("b", request, "memory.identity.person-mismatch"),
        ("a", read_of(Sender(PERSON)), "memory.identity.machine-unknown"),
        ("a", changed, "memory.identity.signature-invalid"),
        ("teamless", read_of(team.senders["teamless"]), FORBIDDEN),
    ):
        assert both.read(name, refused_request) == reason
    monkeypatch.setattr(team_identity_access, "MAX_ANSWER_BYTES", 1)
    assert both.read("a", request) == "memory.catalog.too-large"
    assert team.rows() == before


# Cenário 5.
def test_empty_catalog_is_an_empty_list(team, both):
    request = read_of(team.senders["a"])
    assert both.read("a", request) == answered(request)
    team.connection.execute("DELETE FROM team_memory_catalog")
    both.memory.put_catalog([])
    assert both.read("a", request) == answered(request, catalog=[])
    # Sem vínculo, o catálogo vazio continua sendo recusa.
    assert both.read("teamless", read_of(team.senders["teamless"])) == FORBIDDEN


@pytest.mark.parametrize("change", ["membership", "person"])
@pytest.mark.parametrize("step", ["active_profile", "list_catalog"])
def test_access_lost_during_the_reading_is_a_refusal(team, both, step, change, monkeypatch):
    """O cadastro muda logo antes da consulta do vínculo ou da do catálogo."""
    request = read_of(team.senders["a"])
    assert both.read("a", request) == answered(request)
    original, interrupted = getattr(PostgresRequestInstance, step), []

    def change_first(self, *args):
        if change == "membership":
            interrupted.append(team.operations.revoke_member(PERSON, TEAM_ID))
        else:
            interrupted.append(team.operations.deactivate_person(PERSON))
        return original(self, *args)

    monkeypatch.setattr(PostgresRequestInstance, step, change_first)
    # `Commands` confere que a recusa só traz o código.
    assert both.commands.request("a", request) == FORBIDDEN
    assert interrupted == ["atualizado"]


# Cenário 6.
def test_previous_version_answers_after_the_update(legacy, databases, monkeypatch):
    """Quem já era membro na 0.6.0 lê o que já estava guardado, sem novo cadastro da pessoa."""
    logins = {**legacy.logins, "operator": legacy.operator}
    commands = Commands(databases, monkeypatch, legacy.name, logins)
    request, operate = commands.request, commands.operate
    before = legacy.rows(F2_TABLES)
    assert all(before)
    members = [
        ("a", "builder", legacy.senders["a"]),
        ("reader", "reader", legacy.senders["reader"]),
    ]
    for name, _, sender in members:
        assert request(name, read_of(sender)) == "memory.instance.undeclared"
    assert operate("declare", "--instance", TEAM) == "atualizado"
    for name, profile, sender in members:
        sent = read_of(sender)
        assert request(name, sent) == "memory.identity.machine-unknown"
        assert operate("add-machine", document=registration_of(signed(sender))) == "criado"
        assert request(name, sent) == answered(sent, profile)
    assert legacy.rows(F2_TABLES) == before

    # Quem tem um id antigo lê depois da troca, com o perfil que já tinha.
    renamed = Sender(NEW_ID)
    sent = read_of(renamed)
    assert request("unknown", sent) == "memory.identity.person-mismatch"
    ids = ("--person", OLD_ID, "--new-person", NEW_ID)
    assert operate("rename-person", *ids) == "atualizado"
    assert operate("add-machine", document=registration_of(signed(renamed))) == "criado"
    assert request("unknown", sent) == answered(sent, "maintainer")


# Cenário 7.
def test_process_output_is_whole_up_to_the_limit(team, both):
    """Um processo de verdade, com o limite de verdade, nos bytes que ele escreve."""
    request = read_of(team.senders["a"])
    assert both.read("a", request) == answered(request)  # Deixa o ambiente na conexão de `a`.
    team.connection.execute("DELETE FROM team_memory_catalog")
    store = TeamMemoryStore(team.connection)

    def output(catalog):
        store.put_catalog(catalog)
        result = subprocess.run(
            [sys.executable, "-m", "orkmind.cli.main", "team-memory", "request"],
            input=json.dumps(request).encode(),
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert result.stderr == b""
        return result.returncode, result.stdout

    whole = catalog_for(request, LIMIT)
    code, written = output(whole)
    assert (code, len(written)) == (0, LIMIT)
    assert written.count(b"\n") == 1 and written.endswith(b"}\n")
    assert json.loads(written) == {
        "schema": "orkmind.team-memory-operation/v1",
        "state": "ok",
        **answered(request, catalog=whole),
    }

    refusal = operation_line("refused", error="memory.catalog.too-large").encode()
    assert output(catalog_for(request, LIMIT + 1)) == (1, refusal)


@pytest.fixture
def repeated(postgres_copy, monkeypatch):
    """Todo envio dos testes em memória da F4 é repetido com PostgreSQL e tem de dar o mesmo."""
    monkeypatch.setattr(catalog_cases, "send", postgres_copy.send)


@pytest.mark.parametrize("case", CORPUS["cases"], ids=[c["name"] for c in CORPUS["cases"]])
def test_corpus_is_answered_as_in_memory(repeated, case):
    catalog_cases.test_corpus_shared_with_ork(case)


@pytest.mark.parametrize(
    "scenario",
    [
        catalog_cases.test_only_identified_member_reads_the_catalog,
        catalog_cases.test_signed_example_of_the_contract,
        catalog_cases.test_reading_stores_nothing_and_can_be_repeated,
    ],
    ids=lambda scenario: scenario.__name__.removeprefix("test_"),
)
def test_scenarios_in_memory_are_repeated(repeated, scenario):
    scenario()


@pytest.mark.parametrize(
    "first",
    range(len(catalog_cases.RULES) + 1),
    ids=[*(name for name, _ in catalog_cases.RULES), "none"],
)
def test_refused_by_the_same_rule_as_in_memory(repeated, first, monkeypatch):
    catalog_cases.test_first_failing_rule_decides_the_refusal(first, monkeypatch)
