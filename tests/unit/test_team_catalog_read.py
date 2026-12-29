"""RM-121 F4 (orkastery): a instância do Time responde `catalog.read`.

Um membro identificado recebe o próprio perfil e o catálogo do tenant, e nada é gravado. A instância
é a em memória, que não filtra por login: a recusa vem do serviço. O que o próprio banco aplica fica
em `tests/integration/test_team_catalog_read.py`.
"""

import copy
import hashlib
import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from click.testing import CliRunner

from orkmind.cli import team_memory as commands
from orkmind.cli.main import cli
from orkmind.core import team_identity, team_identity_access
from orkmind.core.team_identity import request_hash
from orkmind.core.team_identity_access import operation_line
from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from tests.unit.test_team_identity_service import (
    CATALOG,
    MACHINE,
    OTHER_PERSON,
    PERSON,
    SUBMIT,
    TEAM_ID,
    TENANT,
    Sender,
    assert_refused,
    login_of,
    received,
    send,
    team_database,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/team-catalog-v1.json"
CORPUS = json.loads(FIXTURE.read_text(encoding="utf-8"))
# sha256 de core/test/fixtures/team-catalog-v1.json do orkastery (commit 3a2432818):
# o corpus é comum.
ORK_CORPUS_SHA256 = "f175c3bae5b5786f5de18ac2651cf4575be1efaad4be7f436bdda536927e8cb7"
READ = CORPUS["examples"]["catalog_read"]
RESPONSE = CORPUS["examples"]["catalog_response"]
# O hash escrito na página do contrato.
READ_HASH = "f72655e3f37351fdb2bd69c738ac73b770198380a698ec1d5aa9628ab056fb2e"


def read_of(sender, **changes):
    """O pedido `catalog.read` desta pessoa e máquina, com as mudanças, assinado de novo."""
    return sender.check(operation="catalog.read", **changes)


def answered(request, profile="builder", catalog=CATALOG):
    """O que o serviço devolve. O contrato não promete a ordem dos itens."""
    items = sorted(catalog, key=lambda item: (item["kind"], item["id"]))
    return {**received(request, "lido"), "profile": profile, "catalog": items}


def corpus_database(catalog=RESPONSE["catalog"]):
    """A pessoa e a máquina dos exemplos cadastradas, com o catálogo da resposta do corpus."""
    database = team_database(MACHINE)
    database.put_catalog(catalog)
    return database


def response(database, request):
    """A resposta aceita, lida de volta da linha que o comando escreve."""
    return json.loads(operation_line("ok", **send(database, request)))


def test_only_identified_member_reads_the_catalog():
    """O critério de saída da F4."""
    sender = Sender()
    request = read_of(sender)
    database = team_database()
    login = login_of(PERSON)

    # Sem cadastro, com o login de outra pessoa e com a máquina ainda não cadastrada.
    assert_refused("memory.identity.person-unknown", database, request)
    database.add_person("login-other", OTHER_PERSON)
    assert_refused("memory.identity.person-mismatch", database, request, "login-other")
    database.add_person(login, PERSON)
    assert_refused("memory.identity.machine-unknown", database, request)
    database.put_machine(sender.machine)

    # Identificada, mas sem vínculo; depois, só com vínculo em outro time.
    assert_refused("memory.access.forbidden", database, request)
    database.add_member(PERSON, "outro-time", "maintainer")
    assert_refused("memory.access.forbidden", database, request)

    assert len(PROFILES) == 5
    for profile in PROFILES:
        database.add_member(PERSON, TEAM_ID, profile)
        assert send(database, request) == answered(request, profile)

    # Quem perde o vínculo, o cadastro ou a máquina deixa de ler.
    database.revoke_member(PERSON, TEAM_ID)
    assert_refused("memory.access.forbidden", database, request)
    database.add_member(PERSON, TEAM_ID, "reader")
    database.deactivate_person(PERSON)
    assert_refused("memory.identity.person-unknown", database, request)
    database.add_person(login, PERSON)
    database.revoke_machine(sender.machine["machine_id"])
    assert_refused("memory.identity.machine-revoked", database, request)


def test_signed_example_of_the_contract():
    database = corpus_database()
    assert request_hash(READ) == RESPONSE["request_hash"] == READ_HASH
    assert response(database, READ) == RESPONSE

    database.add_member(PERSON, "outro-time", "builder")
    for change in (
        {"team_id": "outro-time"},
        {"created_at": "2026-12-28T12:15:01Z"},
        {"request_id": "44444444-4444-4444-8444-444444444444"},
        {"operation": "identity.check"},
    ):
        assert READ | change != READ
        assert_refused("memory.identity.signature-invalid", database, READ | change)


@pytest.mark.parametrize("payload", [{}, [], "", 0, False, {"team_id": TEAM_ID}], ids=json.dumps)
def test_payload_is_always_null(payload):
    sender = Sender()
    database = team_database(sender.machine)
    request = read_of(sender, payload=payload)
    assert_refused("memory.identity.request-invalid", database, request)


def test_reading_stores_nothing_and_can_be_repeated():
    sender = Sender()
    database = team_database(sender.machine)
    before = copy.deepcopy(vars(database))
    request = read_of(sender)
    for _ in range(2):
        assert send(database, request) == answered(request)
    # O mesmo id em outra leitura, e uma leitura recusada.
    later = read_of(sender, created_at="2026-12-28T23:59:59Z")
    assert send(database, later) == answered(later)
    assert_refused("memory.access.forbidden", database, read_of(sender, team_id="outro-time"))
    assert vars(database) == before

    # A leitura não ocupa o id para um envio, e um id já recebido não impede a leitura.
    submit = sender.submit(request_id=request["request_id"])
    assert send(database, submit) == received(submit)
    before = copy.deepcopy(vars(database))
    assert send(database, request) == answered(request)
    assert vars(database) == before


# As regras 7 a 15, na ordem do contrato: (o que está errado, motivo).
RULES = [
    ("undeclared", "memory.instance.undeclared"),
    ("kind", "memory.instance.kind-mismatch"),
    ("instance tenant", "memory.instance.tenant-mismatch"),
    ("request tenant", "memory.instance.tenant-mismatch"),
    ("no person", "memory.identity.person-unknown"),
    ("other person", "memory.identity.person-mismatch"),
    ("no machine", "memory.identity.machine-unknown"),
    ("revoked", "memory.identity.machine-revoked"),
    ("signature", "memory.identity.signature-invalid"),
    ("no membership", "memory.access.forbidden"),
    ("too large", "memory.catalog.too-large"),
]


@pytest.mark.parametrize("first", range(len(RULES) + 1), ids=[*(r[0] for r in RULES), "none"])
def test_first_failing_rule_decides_the_refusal(first, monkeypatch):
    """Em cada caso, a regra e todas as seguintes falham ao mesmo tempo."""
    wrong = {name for name, _ in RULES[first:]}
    sender = Sender()

    kind = ORGANIZATION if "kind" in wrong else TEAM
    tenant = "outra-empresa" if "instance tenant" in wrong else TENANT
    declaration = None if "undeclared" in wrong else InstanceDeclaration(kind, tenant)
    database = team_database(declaration=declaration)
    login = login_of(PERSON)
    if "no person" not in wrong:
        database.add_person(login, OTHER_PERSON if "other person" in wrong else PERSON)
    if "no machine" not in wrong:
        database.put_machine(sender.machine)
        if "revoked" in wrong:
            database.revoke_machine(sender.machine["machine_id"])
    if "no membership" not in wrong:
        database.add_member(PERSON, TEAM_ID, "builder")

    request = read_of(
        sender, tenant_id="empresa-do-pedido" if "request tenant" in wrong else TENANT
    )
    if "signature" in wrong:
        request["created_at"] = "2026-12-28T23:59:59Z"

    # O limite é o tamanho da resposta aceita, ou um byte a menos.
    size = len(operation_line("ok", **answered(request)))
    limit = size - 1 if "too large" in wrong else size
    monkeypatch.setattr(team_identity_access, "MAX_ANSWER_BYTES", limit)

    if first == len(RULES):
        assert send(database, request, login) == answered(request)
    else:
        assert_refused(RULES[first][1], database, request, login)


LIMIT = 1_048_576


def catalog_for(request, size):
    """Um catálogo com que a linha da resposta a este pedido tem `size` bytes."""
    catalog = [
        {**CATALOG[0], "kind": "component", "id": f"item-{number:05}", "title": "Peça"}
        for number in range(5_000)
    ]
    missing = size - len(operation_line("ok", **answered(request, catalog=catalog)))
    assert missing > 0
    for item in catalog:
        added = min(missing, 160 - len(item["title"]))
        item["title"] += "x" * added
        missing -= added
    assert missing == 0
    return catalog


def test_answer_is_whole_up_to_the_limit(monkeypatch):
    """Pelo comando `request`, com o limite de verdade, nos bytes que saem."""
    sender = Sender()
    request = read_of(sender)
    database = team_database(sender.machine)
    monkeypatch.setattr(commands, "configured_tenant", lambda: TENANT)
    monkeypatch.setattr(commands, "team_connection", nullcontext)
    monkeypatch.setattr(
        commands, "PostgresRequestInstance", lambda _: database.connect(login_of(PERSON))
    )

    def output(catalog):
        database.put_catalog(catalog)
        result = CliRunner().invoke(cli, ["team-memory", "request"], input=json.dumps(request))
        assert result.stderr == ""
        return result.exit_code, result.stdout_bytes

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


def test_line_break_is_measured_as_the_system_writes_it(monkeypatch):
    """Onde a quebra ocupa dois bytes, a linha que caberia com um só é recusada."""
    sender = Sender()
    request = read_of(sender)
    database = team_database(sender.machine)
    size = len(operation_line("ok", **answered(request)))
    monkeypatch.setattr(team_identity_access.os, "linesep", "\r\n")
    monkeypatch.setattr(team_identity_access, "MAX_ANSWER_BYTES", size)
    assert_refused("memory.catalog.too-large", database, request)
    monkeypatch.setattr(team_identity_access, "MAX_ANSWER_BYTES", size + 1)
    assert send(database, request) == answered(request)


def test_instance_without_the_operation_refuses_it(monkeypatch):
    """A instância da F3: a recusa vem antes da forma e não depende de cadastro."""
    monkeypatch.setattr(team_identity, "OPERATIONS", ("identity.check", "memory.submit"))
    unsupported = "memory.identity.operation-unsupported"
    assert_refused(unsupported, corpus_database(), READ)
    assert_refused(unsupported, team_database(), READ)
    assert_refused(unsupported, corpus_database(), {**READ, "payload": {}})
    # As outras operações continuam respondendo.
    assert send(corpus_database(), SUBMIT) == received(SUBMIT)


def test_fixture_is_the_ork_corpus():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == ORK_CORPUS_SHA256


@pytest.mark.parametrize("case", CORPUS["cases"], ids=[c["name"] for c in CORPUS["cases"]])
def test_corpus_shared_with_ork(case):
    """As respostas recusadas do corpus testam a leitura do `ork` e ficam fora daqui."""
    request = case["value"]
    if case["reason"] is not None:
        assert_refused(case["reason"], corpus_database(), request, login_of(PERSON))
        return
    accepted = [r["value"] for r in CORPUS["responses"] if r["reason"] is None]
    assert [bool(value["catalog"]) for value in accepted] == [True, False]
    for value in accepted:
        assert response(corpus_database(value["catalog"]), request) == value
