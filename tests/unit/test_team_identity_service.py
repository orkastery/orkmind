"""RM-121 F3 (orkastery): a instância do Time recebe pedidos identificados.

As regras 7 a 18 do contrato, com a instância em memória. Ela não filtra por login, então a recusa
vem do serviço. Cada pedido entra em bytes e passa antes pelas regras 1 a 6. O que o próprio banco
aplica fica em `tests/integration/test_team_identity.py`.
"""

import base64
import copy
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from orkmind.core import team_identity_access
from orkmind.core.team_identity import (
    OPERATIONS,
    machine_id_of,
    read_request,
    request_hash,
    signature_matches,
    signed_text,
)
from orkmind.core.team_identity_access import handle_request
from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    InstanceDeclaration,
    list_team_index,
    list_team_records,
    open_team_record,
)
from orkmind.core.team_memory_publish import publish_team_index
from tests.unit.team_memory_in_memory import (
    InMemoryOrganizationDatabase,
    InMemoryTeamDatabase,
    InMemoryTeamInstance,
)

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-identity-v1.json").read_text(
        encoding="utf-8"
    )
)
MACHINE = CORPUS["examples"]["registration"]["machine"]
CHECK = CORPUS["examples"]["identity_check"]
SUBMIT = CORPUS["examples"]["memory_submit"]
# O hash escrito na página do contrato.
SUBMIT_HASH = "fded90c8e5a1b4bc47bb1b11cf43e8398b87b0ea885e5beda8ed4d578aa38d6a"

TENANT = SUBMIT["tenant_id"]
TEAM_ID = SUBMIT["team_id"]
PERSON = SUBMIT["person_id"]
OTHER_PERSON = "github:github.com/9000000000000002"
OTHER_ID = "33333333-3333-4333-8333-333333333333"
CATALOG = [
    {
        "schema": "orkmind.team-memory-catalog-item/v1",
        "tenant_id": TENANT,
        "id": item_id,
        "kind": kind,
        "title": item_id,
    }
    for kind, item_id in (
        ("team", TEAM_ID),
        ("team", "outro-time"),
        ("component", "componente-exemplo"),
        ("platform", "plataforma-exemplo"),
    )
]


class Sender:
    """Uma pessoa com máquina própria. A chave é criada na hora e só existe durante o teste."""

    def __init__(self, person_id=PERSON):
        self._private = Ed25519PrivateKey.generate()
        spki = self._private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        public_key = base64.b64encode(spki).decode()
        self.person_id = person_id
        self.machine = {
            **MACHINE,
            "person_id": person_id,
            "machine_id": machine_id_of(public_key),
            "public_key": public_key,
        }

    def sign(self, document):
        signature = base64.b64encode(self._private.sign(signed_text(document))).decode()
        return {**document, "signature": signature}

    def submit(self, record=None, author=None, **changes):
        """O exemplo `memory.submit` desta pessoa e máquina, com as mudanças, assinado de novo."""
        identity = {"person_id": self.person_id, "machine_id": self.machine["machine_id"]}
        payload = {
            **SUBMIT["payload"],
            "author": {**identity, "profile": "builder", **(author or {})},
            **(record or {}),
        }
        return self.sign({**SUBMIT, **identity, "payload": payload, **changes})

    def check(self, **changes):
        identity = {"person_id": self.person_id, "machine_id": self.machine["machine_id"]}
        return self.sign({**CHECK, **identity, **changes})


def team_database(*machines, declaration=InstanceDeclaration(TEAM, TENANT), profile="builder"):
    """Uma instância com o catálogo e, para cada máquina, a pessoa dela com vínculo no time."""
    database = InMemoryTeamDatabase(declaration)
    database.put_catalog(CATALOG)
    for machine in machines:
        database.add_person(login_of(machine["person_id"]), machine["person_id"])
        database.add_member(machine["person_id"], TEAM_ID, profile)
        database.put_machine(machine)
    return database


def login_of(person_id):
    return f"login-{person_id.rpartition('/')[2]}"


def send(database, request, login=None):
    """O caminho do comando: os bytes, as regras 1 a 6 e o serviço com a conexão do login."""
    document = read_request(json.dumps(request, ensure_ascii=True).encode())
    instance = database.connect(login or login_of(request["person_id"]))
    return handle_request(instance, TENANT, document)


def refused(reason, call, *args):
    with pytest.raises(ValueError) as caught:
        call(*args)
    assert caught.value.args == (reason,)


def assert_refused(reason, database, request, login=None):
    """A recusa tem só o código e não muda o que está guardado."""
    before = copy.deepcopy(database.requests)
    refused(reason, send, database, request, login)
    assert database.requests == before


def received(request, result="recebido"):
    return {
        "result": result,
        "request_id": request["request_id"],
        "request_hash": request_hash(request),
    }


def test_only_identified_person_and_machine_submit():
    """O critério de saída da F3, com os exemplos assinados do contrato."""
    login = login_of(PERSON)
    database = team_database()
    for field in ("person", "machine"):
        for absent in ({}, {f"{field}_id": None}, {f"{field}_id": ""}):
            request = {k: v for k, v in SUBMIT.items() if k != f"{field}_id"} | absent
            assert_refused(f"memory.identity.{field}-missing", database, request, login)

    # Ninguém cadastrado; depois, só outra pessoa, com o login dela.
    assert_refused("memory.identity.person-unknown", database, SUBMIT)
    database.add_person("login-other", OTHER_PERSON)
    database.add_member(OTHER_PERSON, TEAM_ID, "builder")
    assert_refused("memory.identity.person-unknown", database, SUBMIT)
    assert_refused("memory.identity.person-mismatch", database, SUBMIT, "login-other")

    # A pessoa cadastrada com vínculo, mas sem a máquina; e a máquina cadastrada para outra.
    database.add_person(login, PERSON)
    database.add_member(PERSON, TEAM_ID, "builder")
    assert_refused("memory.identity.machine-unknown", database, SUBMIT)
    database.put_machine({**MACHINE, "person_id": OTHER_PERSON})
    assert_refused("memory.identity.machine-unknown", database, SUBMIT)
    assert database.requests == {}

    database.put_machine(MACHINE)
    assert send(database, SUBMIT) == {
        "result": "recebido",
        "request_id": "22222222-2222-4222-8222-222222222222",
        "request_hash": SUBMIT_HASH,
    }
    assert database.requests == {
        SUBMIT["request_id"]: {"request": SUBMIT, "request_hash": SUBMIT_HASH}
    }

    # Outro pedido, de quem foi desativado ou perdeu a máquina, volta a ser recusado.
    another = {**SUBMIT, "request_id": OTHER_ID}
    database.deactivate_person(PERSON)
    assert_refused("memory.identity.person-unknown", database, another)
    database.add_person(login, PERSON)
    database.revoke_machine(MACHINE["machine_id"])
    assert_refused("memory.identity.machine-revoked", database, another)


# As regras 7 a 18, na ordem do contrato: (o que está errado, motivo).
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
    ("same id", "memory.identity.request-conflict"),
    ("record", "memory.record.importance-missing"),
    ("author", "memory.identity.author-mismatch"),
    ("profile", "memory.identity.profile-mismatch"),
]


@pytest.mark.parametrize("first", range(len(RULES) + 1), ids=[*(r[0] for r in RULES), "none"])
def test_first_failing_rule_decides_the_refusal(first):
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
        database.add_member(PERSON, TEAM_ID, "architect" if "profile" in wrong else "builder")
    if "same id" in wrong:
        earlier = sender.submit(created_at="2026-12-28T00:00:00Z")
        assert database.connect(login).store_request(earlier, request_hash(earlier))

    request = sender.submit(
        record={"importance": None} if "record" in wrong else None,
        author={"person_id": OTHER_PERSON} if "author" in wrong else None,
        tenant_id="empresa-do-pedido" if "request tenant" in wrong else TENANT,
    )
    if "signature" in wrong:
        request["created_at"] = "2026-12-28T23:59:59Z"

    if first == len(RULES):
        assert send(database, request, login) == received(request)
    else:
        assert_refused(RULES[first][1], database, request, login)


CORPUS_REQUESTS = [c for c in CORPUS["cases"] if not c["name"].startswith("registration")]


@pytest.mark.parametrize("case", CORPUS_REQUESTS, ids=[c["name"] for c in CORPUS_REQUESTS])
def test_requests_of_the_corpus(case):
    """Cada caso usa uma instância em que a pessoa e a máquina do pedido estão cadastradas."""
    request = case["value"]
    person_id = request.get("person_id") if isinstance(request, dict) else None
    database = team_database({**MACHINE, "person_id": person_id or PERSON})
    login = login_of(person_id or PERSON)
    if case["reason"] is not None:
        assert_refused(case["reason"], database, request, login)
    elif request["operation"] == "memory.submit":
        assert send(database, request) == received(request)
    else:
        assert send(database, request) == {
            **received(request, "identificado"),
            "profile": "builder",
        }


@pytest.mark.parametrize(
    ("record", "author", "reason"),
    [
        ({"team_id": "outro-time"}, {}, "memory.identity.author-mismatch"),
        ({}, {"person_id": OTHER_PERSON}, "memory.identity.author-mismatch"),
        ({}, {"machine_id": MACHINE["machine_id"]}, "memory.identity.author-mismatch"),
        ({}, {"profile": "maintainer"}, "memory.identity.profile-mismatch"),
        # Regra 16: os motivos da F1, com o catálogo da instância.
        ({"tenant_id": "outra-empresa"}, {}, "memory.record.tenant-mismatch"),
        ({"team_id": "time-ausente"}, {}, "memory.record.team-not-in-catalog"),
        ({"title": " "}, {}, "memory.record.invalid"),
        ({}, {"profile": "reader"}, "memory.record.author-cannot-write"),
    ],
)
def test_record_is_the_one_of_the_request(record, author, reason):
    sender = Sender()
    database = team_database(sender.machine)
    assert_refused(reason, database, sender.submit(record=record, author=author))


def test_membership_is_the_one_of_the_team_of_the_request():
    sender = Sender()
    database = team_database(sender.machine)
    for request in (sender.submit(team_id="outro-time"), sender.check(team_id="outro-time")):
        assert_refused("memory.access.forbidden", database, request)
    database.add_member(PERSON, TEAM_ID, "guest")
    assert_refused("memory.access.forbidden", database, sender.check())


def test_reader_never_submits():
    sender = Sender()
    database = team_database(sender.machine, profile="reader")
    as_reader = sender.submit(author={"profile": "reader"})
    assert_refused("memory.record.author-cannot-write", database, as_reader)
    assert_refused("memory.identity.profile-mismatch", database, sender.submit())


def test_resubmission_is_stored_once():
    sender, other, reader = Sender(), Sender(OTHER_PERSON), Sender("github:github.com/42")
    database = team_database(sender.machine, other.machine)
    database.add_person(login_of(reader.person_id), reader.person_id)
    database.add_member(reader.person_id, TEAM_ID, "reader")
    database.put_machine(reader.machine)

    # Pedido recusado não ocupa o id.
    assert_refused(
        "memory.record.importance-missing", database, sender.submit(record={"importance": ""})
    )
    request = sender.submit()
    assert send(database, request) == received(request)
    stored = copy.deepcopy(database.requests)
    assert list(stored) == [request["request_id"]]

    # A ordem dos campos na entrada não faz outro pedido.
    for same in (request, dict(reversed(request.items()))):
        assert send(database, same) == received(request, "igual")

    # O mesmo id com outro hash, da mesma pessoa ou de outra, inclusive de um Leitor.
    conflict = "memory.identity.request-conflict"
    assert_refused(conflict, database, sender.submit(created_at="2026-12-28T00:00:00Z"))
    assert_refused(conflict, database, other.submit())
    assert_refused(conflict, database, reader.submit())
    assert_refused(conflict, database, reader.submit(author={"profile": "reader"}))

    # O que já foi recebido não depende mais do catálogo nem do perfil; um pedido novo depende.
    database.add_member(PERSON, TEAM_ID, "architect")
    assert send(database, request) == received(request, "igual")
    new = sender.submit(request_id=OTHER_ID)
    assert_refused("memory.identity.profile-mismatch", database, new)
    database.put_catalog([])
    assert send(database, request) == received(request, "igual")
    assert_refused("memory.record.context-not-in-catalog", database, new)
    assert database.requests == stored


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize(
    ("step", "rival_wins"),
    [
        ("request_exists", {"before", "after"}),
        # Só é lido quando o id já existe: aqui o rival nem chega a gravar.
        ("received_hash", set()),
        ("list_catalog", {"before", "after"}),
        ("store_request", {"before"}),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
@pytest.mark.parametrize("rival", ["same request", "another request", "another person"])
def test_simultaneous_submission_is_stored_once(rival, step, rival_wins, when, monkeypatch):
    """Outra conexão grava o mesmo id antes ou depois de cada consulta do serviço."""
    sender = Sender()
    database = team_database(sender.machine)
    request = sender.submit()
    first = {
        "same request": request,
        "another request": sender.submit(created_at="2026-12-28T00:00:00Z"),
        "another person": Sender(OTHER_PERSON).submit(),
    }[rival]
    original = getattr(InMemoryTeamInstance, step)
    store = InMemoryTeamInstance.store_request

    def rival_stores():
        store(database.connect("login-rival"), first, request_hash(first))

    def interrupted(self, *args):
        if when == "before":
            rival_stores()
        answer = original(self, *args)
        if when == "after":
            rival_stores()
        return answer

    monkeypatch.setattr(InMemoryTeamInstance, step, interrupted)
    if when not in rival_wins:
        assert send(database, request) == received(request)
        first = request
    elif rival == "same request":
        assert send(database, request) == received(request, "igual")
    else:
        refused("memory.identity.request-conflict", send, database, request)
    assert database.requests == {
        request["request_id"]: {"request": first, "request_hash": request_hash(first)}
    }


def test_request_neither_stored_nor_found_is_not_reported_as_received(monkeypatch):
    sender = Sender()
    monkeypatch.setattr(InMemoryTeamInstance, "store_request", lambda *_args: False)
    database = team_database(sender.machine)
    assert_refused("memory.instance.unavailable", database, sender.submit())


def test_received_request_is_not_team_memory():
    database = team_database(MACHINE)
    database.operators.add("login-operator")
    known = {**SUBMIT["payload"], "id": "memoria-aprovada", "title": "Decisão já aprovada"}
    database.put_record(known)
    organization = InMemoryOrganizationDatabase(InstanceDeclaration(ORGANIZATION, TENANT))
    organization.add_person("login-reader", "person-reader")
    organization.add_publisher("login-publisher", TENANT, TEAM_ID)

    assert send(database, SUBMIT)["result"] == "recebido"

    member = database.connect(login_of(PERSON))
    assert list_team_records(member, TENANT, TEAM_ID)[1] == [known]
    record_id = SUBMIT["payload"]["id"]
    refused("memory.record.not-found", open_team_record, member, TENANT, TEAM_ID, record_id)
    publish_team_index(
        database.connect("login-operator"),
        organization.connect("login-publisher"),
        TENANT,
        TEAM_ID,
    )
    [group] = list_team_index(organization.connect("login-reader"), TENANT)
    assert [entry["id"] for entry in group["entries"]] == ["memoria-aprovada"]


def test_identity_check_returns_the_profile_and_stores_nothing():
    database = team_database(MACHINE)
    expected = {
        "result": "identificado",
        "request_id": "11111111-1111-4111-8111-111111111111",
        "request_hash": "8cc23c1327eb1ec12b2ad02958cff8132311817c917ac8c0851172fca2c07b4f",
    }
    for profile in PROFILES:
        database.add_member(PERSON, TEAM_ID, profile)
        before = copy.deepcopy(vars(database))
        assert send(database, CHECK) == {**expected, "profile": profile}
        assert vars(database) == before

    # As regras 15 a 18 não valem aqui: um id já recebido não muda a resposta.
    sender = Sender()
    database = team_database(sender.machine)
    send(database, sender.submit())
    stored = copy.deepcopy(database.requests)
    assert send(database, sender.check(request_id=SUBMIT["request_id"]))["profile"] == "builder"
    assert database.requests == stored


def test_stored_request_can_be_verified_again():
    """O que a F5 vai conferir antes de aprovar: a assinatura e o hash do que ficou guardado."""
    database = team_database(MACHINE)
    # Fora da ordem canônica e com espaços, como o contrato permite.
    raw = json.dumps(dict(reversed(SUBMIT.items())), indent=2, ensure_ascii=False).encode()
    document = read_request(raw)
    handle_request(database.connect(login_of(PERSON)), TENANT, document)
    document["payload"]["content"] = "Mudado depois do envio"

    [stored] = json.loads(json.dumps(list(database.requests.values())))
    assert stored["request"] == SUBMIT
    assert stored["request"]["signature"] == SUBMIT["signature"]
    assert signature_matches(stored["request"], MACHINE["public_key"])
    assert request_hash(stored["request"]) == stored["request_hash"] == SUBMIT_HASH


def test_every_operation_of_the_contract_has_one_entry():
    assert tuple(team_identity_access._OPERATIONS) == OPERATIONS
