"""RM-121 F3 (orkastery): quem opera a instância do Time cadastra e revoga as máquinas.

As regras 2 a 9 do cadastro e a revogação, com a instância em memória. Cada cadastro entra em bytes
e passa antes pela regra 1. O que o próprio banco aplica fica em
`tests/integration/test_team_identity.py`.
"""

import copy
import json

import pytest

from orkmind.core.company_brain import digest
from orkmind.core.team_identity import read_registration
from orkmind.core.team_identity_access import add_machine, revoke_machine
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from tests.unit.team_memory_in_memory import InMemoryTeamDatabase, InMemoryTeamInstance
from tests.unit.test_team_identity_service import (
    CORPUS,
    MACHINE,
    OTHER_ID,
    OTHER_PERSON,
    PERSON,
    TEAM_ID,
    TENANT,
    Sender,
    assert_refused,
    login_of,
    received,
    refused,
    send,
    team_database,
)

REGISTRATION = CORPUS["examples"]["registration"]
MACHINE_ID = MACHINE["machine_id"]
OPERATOR = "login-operator"


def machines_database(*people, tenant_id=TENANT):
    """Uma instância com quem a opera e as pessoas ativas, sem máquina."""
    database = InMemoryTeamDatabase(InstanceDeclaration(TEAM, tenant_id))
    database.operators.add(OPERATOR)
    for person_id in people:
        database.add_person(login_of(person_id), person_id)
    return database


def registration_of(machine, **evidence):
    """O cadastro da declaração, com a evidência que confere, menos no que `evidence` mudar."""
    forge, _, rest = machine["person_id"].partition(":")
    matching = {
        **REGISTRATION["evidence"],
        "forge": forge,
        "host": rest.rpartition("/")[0],
        "sha256": digest(machine),
    }
    return {**REGISTRATION, "machine": machine, "evidence": {**matching, **evidence}}


def signed(sender, **changes):
    """A declaração desta máquina, com as mudanças, assinada por ela."""
    return sender.sign({**sender.machine, **changes})


def add(database, registration, login=OPERATOR, tenant_id=TENANT):
    """O caminho do comando: os bytes, a regra 1 e o serviço com a conexão do login."""
    document = read_registration(json.dumps(registration, ensure_ascii=True).encode())
    return add_machine(database.connect(login), tenant_id, document)


def revoke(database, machine_id, login=OPERATOR, tenant_id=TENANT):
    return revoke_machine(database.connect(login), tenant_id, machine_id)


def assert_unchanged(reason, call, database, *args):
    """A recusa tem só o código e não muda nada na instância."""
    before = copy.deepcopy(vars(database))
    refused(reason, call, database, *args)
    assert vars(database) == before


def stored(registration, active=True):
    return {
        "declaration": registration["machine"],
        "evidence": registration["evidence"],
        "active": active,
    }


def test_registered_machine_submits_until_it_is_revoked():
    sender = Sender()
    registration = registration_of(signed(sender))
    database = team_database()
    database.operators.add(OPERATOR)
    database.add_person(login_of(PERSON), PERSON)
    database.add_member(PERSON, TEAM_ID, "builder")
    request = sender.submit()

    assert_refused("memory.identity.machine-unknown", database, request)
    assert add(database, registration) == "criado"
    assert database.machines == {sender.machine["machine_id"]: stored(registration)}
    assert send(database, request) == received(request)

    assert revoke(database, sender.machine["machine_id"]) == "atualizado"
    another = sender.submit(request_id=OTHER_ID)
    assert_refused("memory.identity.machine-revoked", database, another)


# As regras 2 a 9, na ordem do contrato: (o que está errado, motivo).
RULES = [
    ("undeclared", "memory.instance.undeclared"),
    ("kind", "memory.instance.kind-mismatch"),
    ("instance tenant", "memory.instance.tenant-mismatch"),
    ("not the operator", "memory.access.forbidden"),
    ("declaration tenant", "memory.instance.tenant-mismatch"),
    ("signature", "memory.identity.signature-invalid"),
    ("evidence", "memory.identity.evidence-mismatch"),
    ("person", "memory.identity.person-unknown"),
    ("other owner", "memory.identity.machine-conflict"),
    ("revoked", "memory.identity.machine-revoked"),
]


def attempt(wrong):
    """A instância, o cadastro e o login em que falham só as regras de `wrong`."""
    sender = Sender()
    kind = ORGANIZATION if "kind" in wrong else TEAM
    tenant = "outra-empresa" if "instance tenant" in wrong else TENANT
    database = machines_database(*([] if "person" in wrong else [PERSON]))
    database.declaration = None if "undeclared" in wrong else InstanceDeclaration(kind, tenant)
    if "other owner" in wrong or "revoked" in wrong:
        owner = OTHER_PERSON if "other owner" in wrong else PERSON
        database.put_machine({**sender.machine, "person_id": owner})
    if "revoked" in wrong:
        database.revoke_machine(sender.machine["machine_id"])

    declared = "empresa-da-maquina" if "declaration tenant" in wrong else TENANT
    machine = signed(sender, tenant_id=declared)
    if "signature" in wrong:
        machine["issued_at"] = "2026-12-28T23:59:59Z"
    registration = registration_of(machine, **({"id": 1002} if "evidence" in wrong else {}))
    login = login_of(PERSON) if "not the operator" in wrong else OPERATOR
    return database, registration, login


@pytest.mark.parametrize("first", range(len(RULES)), ids=[name for name, _ in RULES])
def test_first_failing_rule_decides_the_refusal(first):
    """A regra sozinha, junto de cada uma das seguintes e com todas elas."""
    name, reason = RULES[first]
    later = [other for other, _ in RULES[first + 1 :]]
    for wrong in ({name}, *({name, other} for other in later), {name, *later}):
        assert_unchanged(reason, add, *attempt(wrong))


def test_registration_without_any_failure_is_created():
    database, registration, login = attempt(set())
    assert add(database, registration, login) == "criado"
    assert list(database.machines.values()) == [stored(registration)]


CORPUS_REGISTRATIONS = [c for c in CORPUS["cases"] if c["name"].startswith("registration")]


@pytest.mark.parametrize(
    "case", CORPUS_REGISTRATIONS, ids=[c["name"] for c in CORPUS_REGISTRATIONS]
)
def test_registrations_of_the_corpus(case):
    """Cada caso usa uma instância do tenant da declaração, com a pessoa dela ativa."""
    registration = case["value"]
    machine = registration["machine"]
    tenant_id = machine["tenant_id"]
    database = machines_database(machine["person_id"], tenant_id=tenant_id)
    if case["reason"] is not None:
        assert_unchanged(case["reason"], add, database, registration, OPERATOR, tenant_id)
    else:
        assert add(database, registration, OPERATOR, tenant_id) == "criado"
        assert database.machines == {machine["machine_id"]: stored(registration)}


@pytest.mark.parametrize(
    "evidence",
    [
        {"forge": "gitlab"},
        {"host": "github.com:8443"},
        {"id": 1002},
        # O id do endpoint só termina igual ao da evidência.
        {"id": 1},
        {"endpoint": "repos/empresa-exemplo/rede/issues/comments/11001"},
        {"endpoint": "projects/empresa-exemplo%2Frede/issues/5/notes/1001"},
        {"sha256": digest({k: v for k, v in MACHINE.items() if k != "signature"})},
    ],
    ids=lambda evidence: "-".join(evidence),
)
def test_evidence_is_the_comment_of_this_declaration(evidence):
    database = machines_database(PERSON)
    reason = "memory.identity.evidence-mismatch"
    assert_unchanged(reason, add, database, registration_of(MACHINE, **evidence))


def test_repeated_registration_keeps_the_first_evidence():
    sender = Sender()
    first = registration_of(signed(sender))
    database = machines_database(PERSON, OTHER_PERSON)
    assert add(database, first) == "criado"
    before = copy.deepcopy(database.machines)

    # O mesmo cadastro, outro comentário e outra declaração da mesma máquina.
    other_comment = {"id": 1002, "endpoint": "repos/empresa-exemplo/rede/issues/comments/1002"}
    newer = signed(sender, issued_at="2026-12-29T12:00:00Z")
    for again in (
        first,
        registration_of(first["machine"], **other_comment),
        registration_of(newer, **other_comment),
    ):
        assert add(database, again) == "igual"
        assert database.machines == before

    # A pessoa pode ter outra máquina, e a máquina não passa para outra pessoa.
    assert add(database, registration_of(signed(Sender()))) == "criado"
    taken = registration_of(signed(sender, person_id=OTHER_PERSON))
    assert_unchanged("memory.identity.machine-conflict", add, database, taken)


def test_revocation_is_final():
    sender = Sender()
    machine_id = sender.machine["machine_id"]
    registration = registration_of(signed(sender))
    database = machines_database(PERSON, OTHER_PERSON)
    add(database, registration)

    assert revoke(database, machine_id) == "atualizado"
    assert database.machines == {machine_id: stored(registration, active=False)}
    assert revoke(database, machine_id) == "igual"
    assert database.machines == {machine_id: stored(registration, active=False)}

    # Nem com outra declaração a máquina volta. Para outra pessoa, continua sendo conflito.
    newer = registration_of(signed(sender, issued_at="2026-12-29T12:00:00Z"))
    for again in (registration, newer):
        assert_unchanged("memory.identity.machine-revoked", add, database, again)
    taken = registration_of(signed(sender, person_id=OTHER_PERSON))
    assert_unchanged("memory.identity.machine-conflict", add, database, taken)

    # Para voltar, a pessoa cadastra outra chave.
    assert add(database, registration_of(signed(Sender()))) == "criado"


def test_inactive_person_registers_no_machine_but_one_can_be_revoked():
    database = machines_database(PERSON)
    add(database, REGISTRATION)
    database.deactivate_person(PERSON)
    for registration in (REGISTRATION, registration_of(signed(Sender()))):
        assert_unchanged("memory.identity.person-unknown", add, database, registration)
    assert revoke(database, MACHINE_ID) == "atualizado"


def test_first_failing_rule_decides_the_refusal_of_a_revocation():
    database = machines_database(PERSON)
    add(database, REGISTRATION)
    unknown = Sender().machine["machine_id"]

    # Fora do formato, o id é recusado antes da instância, mesmo para quem não a opera.
    database.declaration = None
    for malformed in ("", MACHINE_ID.upper(), MACHINE_ID + "\n", MACHINE_ID[:-1], "\0", "\ud800"):
        assert_unchanged("memory.query.invalid", revoke, database, malformed, login_of(PERSON))

    assert_unchanged("memory.instance.undeclared", revoke, database, unknown, login_of(PERSON))
    database.declaration = InstanceDeclaration(ORGANIZATION, TENANT)
    assert_unchanged("memory.instance.kind-mismatch", revoke, database, unknown, login_of(PERSON))
    database.declaration = InstanceDeclaration(TEAM, "outra-empresa")
    assert_unchanged("memory.instance.tenant-mismatch", revoke, database, unknown, login_of(PERSON))
    database.declaration = InstanceDeclaration(TEAM, TENANT)

    # Quem não opera não descobre se a máquina existe, nem revoga a própria.
    for machine_id in (unknown, MACHINE_ID):
        assert_unchanged("memory.access.forbidden", revoke, database, machine_id, login_of(PERSON))
    assert_unchanged("memory.identity.machine-unknown", revoke, database, unknown)


@pytest.mark.parametrize(
    ("rival", "expected"),
    [
        ("same person", "igual"),
        ("other person", "memory.identity.machine-conflict"),
        ("revoked", "memory.identity.machine-revoked"),
    ],
)
def test_simultaneous_registration_is_stored_once(rival, expected, monkeypatch):
    """Outra conexão grava a mesma máquina entre a conferência e a gravação."""
    sender = Sender()
    owner = OTHER_PERSON if rival == "other person" else PERSON
    first = registration_of(signed(sender, person_id=owner, issued_at="2026-12-28T00:00:00Z"))
    database = machines_database(PERSON, OTHER_PERSON)
    store = InMemoryTeamInstance.store_machine

    def interrupted(self, registration):
        assert store(database.connect("login-rival"), first)
        if rival == "revoked":
            database.revoke_machine(sender.machine["machine_id"])
        return store(self, registration)

    monkeypatch.setattr(InMemoryTeamInstance, "store_machine", interrupted)
    registration = registration_of(signed(sender))
    if expected == "igual":
        assert add(database, registration) == expected
    else:
        refused(expected, add, database, registration)
    assert list(database.machines.values()) == [stored(first, active=rival != "revoked")]


def test_machine_neither_stored_nor_found_is_not_reported_as_registered(monkeypatch):
    monkeypatch.setattr(InMemoryTeamInstance, "store_machine", lambda *_args: False)
    database = machines_database(PERSON)
    assert_unchanged("memory.instance.unavailable", add, database, REGISTRATION)
