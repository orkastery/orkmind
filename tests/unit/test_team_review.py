"""RM-121 F5 (orkastery): a revisão das memórias do time, com a instância em memória.

Ela não filtra por login: a recusa vem do serviço. O que o próprio banco aplica fica em
`tests/integration/test_team_review.py`.
"""

import copy
import json
from contextlib import nullcontext

import pytest
from click.testing import CliRunner

from orkmind.cli import team_memory as commands
from orkmind.cli.main import cli
from orkmind.core.team_identity import REQUEST_ADAPTER, read_request, request_hash
from orkmind.core.team_identity_access import Decision, handle_request
from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from tests.unit.team_memory_in_memory import InMemoryTeamDatabase, InMemoryTeamInstance
from tests.unit.test_team_identity_service import (
    CATALOG,
    MACHINE,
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

OTHER_TEAM = "outro-time"
# Uma pessoa por perfil e um Arquiteto de outro time.
PEOPLE = {
    "builder": PERSON,
    **{
        name: f"github:github.com/900000000000001{number}"
        for number, name in enumerate(
            ("reader", "maintainer", "architect", "leadership", "other architect")
        )
    },
}
REVIEWERS = ("architect", "leadership")
UNKNOWN = "memory.review.request-unknown"

# O exemplo da página do contrato: a memória obrigatória do autor e o item dela na lista.
EXAMPLE = {
    "schema": "orkmind.team-identity-request/v1",
    "request_id": "44444444-4444-4444-8444-444444444444",
    "tenant_id": TENANT,
    "team_id": TEAM_ID,
    "person_id": PERSON,
    "machine_id": MACHINE["machine_id"],
    "operation": "memory.submit",
    "created_at": "2026-12-29T12:00:00Z",
    "payload": {
        "schema": "orkmind.team-memory-record/v1",
        "tenant_id": TENANT,
        "id": "memoria-exemplo-2",
        "title": "Migração de esquema antes do serviço",
        "content": (
            "Toda mudança de esquema entra antes da versão do serviço que a usa.\n"
            "Sem ela, o serviço falha na primeira consulta."
        ),
        "importance": "mandatory",
        "context": {"kind": "component", "id": "componente-exemplo"},
        "layer_tags": [
            {
                "layer": "architecture",
                "context": {"kind": "platform", "id": "plataforma-exemplo"},
            }
        ],
        "team_id": TEAM_ID,
        "author": {
            "person_id": PERSON,
            "machine_id": MACHINE["machine_id"],
            "profile": "builder",
        },
    },
    "signature": (
        "udKH0ydbt3wzTG+UZgi1Glc8oQcxH5OwS5KVEVTogtlpyhrbjbKGiWlEPKANKsis/r0NTlNtLn5Rxjz8CngRAQ=="
    ),
}
EXAMPLE_ITEM = {
    "request_hash": "5b43ba8a98cc51ed11f81947f4fab256c299992fcf0e6b2187d48f28f8cd0348",
    "received_at": "2026-12-29T12:00:05Z",
    "status": "pending",
    "person_id": PERSON,
    "title": "Migração de esquema antes do serviço",
    "importance": "mandatory",
    "context": {"kind": "component", "id": "componente-exemplo"},
    "layer_tags": [
        {"layer": "architecture", "context": {"kind": "platform", "id": "plataforma-exemplo"}}
    ],
    "decision": None,
}


def request_id(number):
    return f"00000000-0000-4000-8000-{number:012}"


class Review:
    """Uma instância com a revisão e uma pessoa por perfil, cada uma com a máquina dela."""

    def __init__(self):
        self.senders = {name: Sender(person_id) for name, person_id in PEOPLE.items()}
        self.database = team_database(*(sender.machine for sender in self.senders.values()))
        for name, person_id in PEOPLE.items():
            if name == "other architect":
                self.database.revoke_member(person_id, TEAM_ID)
                self.database.add_member(person_id, OTHER_TEAM, "architect")
            else:
                self.database.add_member(person_id, TEAM_ID, name)
        self._numbers = iter(range(1, 1000))

    def store(self, name, at="2026-12-29T12:00:05Z", stored_hash=None, **changes):
        """Guarda um pedido sem passar pelo serviço, como uma gravação por conexão direta."""
        changes.setdefault("request_id", request_id(next(self._numbers)))
        request = self.senders[name].submit(**changes)
        self.database.now = at
        instance = self.database.connect(login_of(PEOPLE[name]))
        assert instance.store_request(request, stored_hash or request_hash(request))
        return request

    def decide(self, request, name, **fields):
        by = self.store(name, operation="review.refuse", payload={"request_hash": "0" * 64})
        self.record(
            Decision(request["request_id"], by["request_id"], person_id=PEOPLE[name], **fields)
        )
        return by

    def record(self, decision):
        with self.database.connect("login-seed").review_transaction(decision.request_id):
            assert self.database.connect("login-seed").store_decision(decision)

    def ask(self, name, operation, team_id=TEAM_ID, **payload):
        return self.senders[name].check(operation=operation, team_id=team_id, payload=payload)

    def listed(self, name, scope, **changes):
        """Os `request_hash` que a pessoa recebe, na ordem, depois de conferir o total."""
        answer = send(self.database, self.ask(name, "review.list", scope=scope, **changes))
        assert answer["total"] == len(answer["items"])
        return [item["request_hash"] for item in answer["items"]]

    def read(self, name, wanted, **changes):
        wanted = wanted if isinstance(wanted, str) else request_hash(wanted)
        return send(self.database, self.ask(name, "review.read", request_hash=wanted, **changes))


@pytest.fixture
def review():
    return Review()


def hashes(*requests):
    return [request_hash(request) for request in requests]


def test_list_and_read_show_what_the_person_may_see(review):
    waiting = review.store("builder", "2026-12-29T09:00:00Z")
    refusal = review.store("builder", "2026-12-29T09:01:00Z")
    approved = review.store("builder", "2026-12-29T09:02:00Z")
    of_maintainer = review.store("maintainer", "2026-12-29T09:03:00Z")
    of_architect = review.store("architect", "2026-12-29T09:04:00Z")
    direct = review.store("architect", "2026-12-29T09:05:00Z", operation="memory.write")
    elsewhere = review.store("builder", "2026-12-29T09:06:00Z", team_id=OTHER_TEAM)
    decision = review.decide(refusal, "architect", status="refused", reason="Repetida.")
    review.decide(approved, "leadership", status="approved")
    review.record(
        Decision(direct["request_id"], direct["request_id"], "approved", PEOPLE["architect"])
    )
    review.database.add_member(PERSON, OTHER_TEAM, "builder")

    # `team` tem só o que espera decisão, e só para quem decide.
    for name in PROFILES:
        if name in REVIEWERS:
            assert review.listed(name, "team") == hashes(waiting, of_maintainer, of_architect)
        else:
            assert_refused(
                "memory.access.profile-forbidden",
                review.database,
                review.ask(name, "review.list", scope="team"),
            )
    # `own` tem os da pessoa neste time, em qualquer estado, para todos os perfis.
    own = {
        "reader": [],
        "builder": hashes(approved, refusal, waiting),
        "maintainer": hashes(of_maintainer),
        "architect": hashes(direct, of_architect),
        "leadership": [],
    }
    assert set(own) == set(PROFILES)
    for name, expected in own.items():
        assert review.listed(name, "own") == expected, name

    # Quem não revisa lê só o próprio pedido, e o de outra pessoa parece não existir.
    requests = (waiting, refusal, approved, of_maintainer, of_architect, direct)
    for name in PROFILES:
        for request in requests:
            if name in REVIEWERS or request["person_id"] == PEOPLE[name]:
                assert review.read(name, request)["request"] == request
            else:
                refused(UNKNOWN, review.read, name, request)
        # De outro time, inclusive o próprio; uma decisão, que não é pedido de memória; e nenhum.
        for absent in (elsewhere, decision, "0" * 64):
            refused(UNKNOWN, review.read, name, absent)

    # Em outro time, cada um vê o que o vínculo de lá permite.
    assert review.listed("other architect", "team", team_id=OTHER_TEAM) == hashes(elsewhere)
    assert review.read("other architect", elsewhere, team_id=OTHER_TEAM)["request"] == elsewhere
    assert review.listed("builder", "own", team_id=OTHER_TEAM) == hashes(elsewhere)
    refused(UNKNOWN, lambda: review.read("other architect", waiting, team_id=OTHER_TEAM))
    forbidden = "memory.access.forbidden"
    refused(forbidden, review.read, "other architect", waiting)
    refused(forbidden, lambda: review.listed("architect", "team", team_id=OTHER_TEAM))

    # O perfil é o de agora: quem o perde deixa de ver, e quem o ganha passa a ver.
    review.database.add_member(PEOPLE["architect"], TEAM_ID, "builder")
    review.database.add_member(PEOPLE["reader"], TEAM_ID, "leadership")
    refused("memory.access.profile-forbidden", review.listed, "architect", "team")
    refused(UNKNOWN, review.read, "architect", waiting)
    assert review.read("architect", direct)["request"] == direct
    assert review.listed("reader", "team") == hashes(waiting, of_maintainer, of_architect)


def test_answers_have_the_fields_of_the_contract(review):
    """O exemplo do contrato, em cada estado, com o autor e com quem revisa."""
    database = review.database
    database.put_machine(MACHINE)
    # Enviado pelo serviço, como qualquer pedido da F3.
    assert send(database, EXAMPLE) == received(EXAMPLE)
    wanted = EXAMPLE_ITEM["request_hash"]
    assert request_hash(EXAMPLE) == wanted

    def assert_answers(item):
        scopes = [("builder", "own")]
        if item["status"] == "pending":
            scopes += [(name, "team") for name in REVIEWERS]
        for name, scope in scopes:
            request = review.ask(name, "review.list", scope=scope)
            expected = {**received(request, "listado"), "total": 1, "items": [item]}
            assert send(database, request) == expected
        for name in ("builder", *REVIEWERS):
            request = review.ask(name, "review.read", request_hash=wanted)
            assert send(database, request) == {
                **received(request, "lido"),
                **{field: item[field] for field in ("received_at", "status", "decision")},
                "request": EXAMPLE,
                "public_key": MACHINE["public_key"],
            }

    assert_answers(EXAMPLE_ITEM)
    # A máquina revogada e o autor sem vínculo não mudam o que quem revisa lê.
    database.revoke_machine(MACHINE["machine_id"])
    assert_answers(EXAMPLE_ITEM)
    database.revoke_member(PERSON, TEAM_ID)
    assert review.read("architect", wanted)["public_key"] == MACHINE["public_key"]
    database.add_member(PERSON, TEAM_ID, "builder")

    evidence = {"forge": "github", "id": 42}
    for status, reason, proof in (("refused", "Repetida.", None), ("approved", None, evidence)):
        database.decisions.clear()
        review.decide(EXAMPLE, "leadership", status=status, reason=reason, evidence=proof)
        decision = {
            "person_id": PEOPLE["leadership"],
            "decided_at": database.now,
            "reason": reason,
            "evidence": proof,
        }
        assert_answers({**EXAMPLE_ITEM, "status": status, "decision": decision})
        assert review.listed("architect", "team") == []


def test_list_shows_the_first_fifty_and_counts_all(review):
    """`team` do mais antigo para o mais novo, `own` ao contrário, com o `request_id` no empate."""
    order = sorted(range(60), key=lambda number: number * 7 % 61)
    assert order != sorted(order)
    for number in order:
        at = f"2026-12-{20 + number // 30}T12:00:00Z"
        review.store("builder", at, request_id=request_id(number))
    in_order = [
        request_hash(review.database.requests[request_id(number)]["request"])
        for number in range(60)
    ]
    for name, scope, expected in (
        ("architect", "team", in_order[:50]),
        ("builder", "own", in_order[::-1][:50]),
    ):
        answer = send(review.database, review.ask(name, "review.list", scope=scope))
        assert answer["total"] == 60
        assert [item["request_hash"] for item in answer["items"]] == expected


def test_reading_stores_nothing_and_can_be_repeated(review):
    stored = review.store("builder")
    before = copy.deepcopy(vars(review.database))
    reads = [
        review.ask("architect", "review.list", scope="team"),
        review.ask("architect", "review.read", request_hash=request_hash(stored)),
    ]
    for request in reads:
        # As duas têm o mesmo `request_id`, que não é conflito numa leitura.
        assert request["request_id"] == reads[0]["request_id"]
        first = send(review.database, request)
        assert send(review.database, request) == first
    # Um `request_id` já recebido também não impede a leitura.
    same_id = review.senders["builder"].check(
        operation="review.list", payload={"scope": "own"}, request_id=stored["request_id"]
    )
    assert send(review.database, same_id)["total"] == 1
    assert vars(review.database) == before


def test_false_hash_does_not_hide_the_true_request(review):
    """Uma linha gravada sem o serviço pode repetir o hash de outra."""
    true = review.senders["builder"].submit(request_id=request_id(900))
    wanted = request_hash(true)
    early = "2026-12-01T00:00:00Z"
    false = review.store("maintainer", early, stored_hash=wanted)
    # Só a falsa: é ela que aparece, para quem pode lê-la.
    assert review.read("architect", wanted)["request"] == false
    refused(UNKNOWN, review.read, "builder", wanted)

    review.store("builder", request_id=true["request_id"])
    for name in ("architect", "leadership", "builder"):
        assert review.read(name, wanted)["request"] == true
    assert review.read("maintainer", wanted)["request"] == false

    # Se nenhuma confere, vale a mais antiga.
    review.store("builder", "2026-12-02T00:00:00Z", stored_hash="1" * 64)
    oldest = review.store("maintainer", early, stored_hash="1" * 64)
    assert review.read("architect", "1" * 64)["request"] == oldest


@pytest.mark.parametrize("operation", ["review.list", "review.read"])
def test_profile_lost_during_the_reading_is_tried_again(review, operation, monkeypatch):
    """O perfil muda depois de conferido: nada parece não existir."""
    stored = review.store("builder")
    payload = (
        {"scope": "team"} if operation == "review.list" else {"request_hash": request_hash(stored)}
    )
    request = review.ask("architect", operation, **payload)
    original = InMemoryTeamInstance.active_profile

    def changed(self, person_id, team_id):
        profile = original(self, person_id, team_id)
        self._database.add_member(person_id, team_id, "builder")
        return profile

    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, "active_profile", changed)
        assert_refused("memory.access.forbidden", review.database, request)

    # No PostgreSQL, a chave de outra pessoa também some para quem deixou de revisar.
    review.database.add_member(PEOPLE["architect"], TEAM_ID, "architect")
    machine = InMemoryTeamInstance.machine
    monkeypatch.setattr(
        InMemoryTeamInstance,
        "machine",
        lambda self, person, wanted: None if person == PERSON else machine(self, person, wanted),
    )
    if operation == "review.read":
        assert_refused("memory.access.forbidden", review.database, request)


def test_missing_review_is_refused_with_the_declaration(review):
    """Regra 7: depois do tipo e do tenant da instância e antes de tudo o que é do pedido."""
    database = review.database
    database.has_review = False
    undeclared = "memory.instance.undeclared"
    for operation, payload in (
        ("review.list", {"scope": "own"}),
        ("review.read", {"request_hash": "0" * 64}),
    ):
        request = review.ask("builder", operation, **payload)
        assert_refused(undeclared, database, request)
        # Também para quem não tem cadastro e para um pedido de outro tenant.
        assert_refused(undeclared, database, request, "login-unknown")
        other_tenant = review.senders["builder"].check(
            operation=operation, payload=payload, tenant_id="outra-empresa"
        )
        assert_refused(undeclared, database, other_tenant)
        for declared, reason in (
            (InstanceDeclaration(ORGANIZATION, TENANT), "memory.instance.kind-mismatch"),
            (InstanceDeclaration(TEAM, "outra-empresa"), "memory.instance.tenant-mismatch"),
        ):
            database.declaration, before = declared, database.declaration
            assert_refused(reason, database, request)
            database.declaration = before


LIMIT = 1_048_576
# O caractere que mais cresce na saída, que é só ASCII: 12 bytes.
WIDE = "\N{GRINNING FACE}"


def longest(prefix, size=160):
    return prefix + "x" * (size - len(prefix))


def largest_answer(monkeypatch, operation, decided):
    """A maior resposta possível, em bytes, pelo comando `request`.

    Todo texto e toda lista tem o tamanho máximo do contrato.
    """
    tenant, team = longest("empresa-"), longest("time-")
    host = longest("h", 160 - len("github:/") - 16)
    author, reviewer = (f"github:{host}/900000000000000{digit}" for digit in (1, 2))
    assert len(author) == len(tenant) == len(team) == 160
    contexts = [{"kind": "environment", "id": longest(f"ambiente-{n:02}-")} for n in range(30)]
    database = InMemoryTeamDatabase(InstanceDeclaration(TEAM, tenant))
    database.put_catalog(
        [
            {**CATALOG[0], "tenant_id": tenant, **ref}
            for ref in ({"kind": "team", "id": team}, *contexts)
        ]
    )
    senders = [Sender(author), Sender(reviewer)]
    for sender in senders:
        database.add_person(login_of(sender.person_id), sender.person_id)
        database.add_member(sender.person_id, team, "leadership")
        database.put_machine({**sender.machine, "tenant_id": tenant})
    connected = database.connect(login_of(author))

    # O primeiro entra pelo serviço, que prova que o pedido é válido. Um caractere a mais, não.
    record = {
        "tenant_id": tenant,
        "id": longest("memoria-"),
        "title": WIDE * 160,
        "content": WIDE * 20_000,
        "importance": "mandatory",
        "context": contexts[0],
        "layer_tags": [{"layer": "architecture", "context": ref} for ref in contexts],
        "team_id": team,
    }
    sent = [
        senders[0].submit(
            record,
            {"profile": "leadership"},
            tenant_id=tenant,
            team_id=team,
            request_id=request_id(number),
        )
        for number in range(51 if operation == "review.list" else 1)
    ]

    def submit(request):
        return handle_request(connected, tenant, read_request(json.dumps(request).encode()))

    for field in ("id", "title", "content"):
        longer = {**record, field: record[field] + record[field][-1]}
        larger = senders[0].submit(
            longer, {"profile": "leadership"}, tenant_id=tenant, team_id=team
        )
        refused("memory.record.invalid", submit, larger)
    assert submit(sent[0])["result"] == "recebido"
    for request in sent[1:]:
        assert connected.store_request(request, request_hash(request))

    evidence = {
        "forge": "github",
        "host": host,
        "id": 9_007_199_254_740_991,
        "endpoint": longest("repos/d/", 1000 - len("/pulls/9007199254740991"))
        + "/pulls/9007199254740991",
        "commit": "a" * 40,
        "merged_by": reviewer,
        "sha256": "a" * 64,
    }
    # A forma da decisão é a do contrato, conferida no pedido que a traria.
    decision_of, fields = {
        "refused": ("review.refuse", {"reason": WIDE * 500}),
        "approved": ("review.approve", {"evidence": evidence}),
    }[decided]
    payload = {"request_hash": "0" * 64, **fields}
    by = senders[1].check(operation=decision_of, payload=payload, tenant_id=tenant, team_id=team)
    REQUEST_ADAPTER.validate_python(by)
    for request in sent:
        with connected.review_transaction(request["request_id"]):
            assert connected.store_decision(
                Decision(request["request_id"], by["request_id"], decided, reviewer, **fields)
            )

    wanted = (
        {"scope": "own"} if operation == "review.list" else {"request_hash": request_hash(sent[0])}
    )
    question = senders[0].check(operation=operation, payload=wanted, tenant_id=tenant, team_id=team)
    monkeypatch.setattr(commands, "configured_tenant", lambda: tenant)
    monkeypatch.setattr(commands, "team_connection", nullcontext)
    monkeypatch.setattr(commands, "PostgresRequestInstance", lambda _: connected)
    result = CliRunner().invoke(cli, ["team-memory", "request"], input=json.dumps(question))
    assert (result.exit_code, result.stderr) == (0, "")
    answer = json.loads(result.stdout_bytes)
    if operation == "review.list":
        assert (answer["total"], len(answer["items"])) == (51, 50)
        assert {item["status"] for item in answer["items"]} == {decided}
    else:
        assert (answer["request"], answer["status"]) == (sent[0], decided)
    assert result.stdout_bytes.endswith(b"}\n") and result.stdout_bytes.count(b"\n") == 1
    return len(result.stdout_bytes)


def test_largest_answers_fit_the_limit(monkeypatch):
    """Medido na linha que o comando escreve, com um byte a mais para a quebra do Windows."""
    for operation in ("review.list", "review.read"):
        sizes = {
            decided: largest_answer(monkeypatch, operation, decided)
            for decided in ("refused", "approved")
        }
        # O motivo da recusa ocupa mais que a evidência.
        assert sizes["approved"] < sizes["refused"] < LIMIT, (operation, sizes)
