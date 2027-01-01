"""RM-121 F5 (orkastery): a revisão das memórias do time, com a instância em memória.

Ela não filtra por login: a recusa vem do serviço. O que o próprio banco aplica fica em
`tests/integration/test_team_review.py`.
"""

import copy
import hashlib
import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from orkmind.cli import team_memory as commands
from orkmind.cli.main import cli
from orkmind.core.company_brain import digest
from orkmind.core.team_identity import (
    OPERATIONS,
    REQUEST_ADAPTER,
    machine_id_of,
    mandatory_document,
    read_request,
    request_hash,
    signed_text,
)
from orkmind.core.team_identity_access import Decision, handle_request, operation_line
from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    InstanceDeclaration,
    list_team_records,
)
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
# As seis operações da revisão, na ordem do contrato.
REVIEW_OPERATIONS = (
    "review.list",
    "review.read",
    "review.approve",
    "review.refuse",
    "memory.write",
    "profile.change",
)
UNKNOWN = "memory.review.request-unknown"
DECIDED = "memory.review.already-decided"
INVALID = "memory.review.request-invalid"
MISMATCH = "memory.review.evidence-mismatch"
SIGNATURE = "memory.identity.signature-invalid"
FORBIDDEN = "memory.access.profile-forbidden"
EXISTS = "memory.review.record-exists"
CONFLICT = "memory.identity.request-conflict"
MEMBER_UNKNOWN = "memory.member.unknown"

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

# A aprovação do exemplo, assinada com o par "TEST 2" da RFC 8032, que é público.
APPROVER = "github:github.com/9000000000000002"
APPROVER_KEY = "MCowBQYDK2VwAyEAPUAXw+hDiVqStwqnTRt+vJyYLM8uxJaMwM1V8Sr0Zgw="  # gitleaks:allow
APPROVER_SEED = "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"  # gitleaks:allow
APPROVAL = {
    "schema": "orkmind.team-identity-request/v1",
    "request_id": "55555555-5555-4555-8555-555555555555",
    "tenant_id": TENANT,
    "team_id": TEAM_ID,
    "person_id": APPROVER,
    "machine_id": "ed25519:deb2ded39dc26fce0e6085b6fc34bf6b5941913bbfe2ea614113cff9e004c170",
    "operation": "review.approve",
    "created_at": "2026-12-29T15:00:00Z",
    "payload": {
        "request_hash": EXAMPLE_ITEM["request_hash"],
        "evidence": {
            "forge": "github",
            "host": "github.com",
            "id": 42,
            "endpoint": "repos/empresa-exemplo/rede/pulls/42",
            "commit": "1f0e2d3c4b5a69788796a5b4c3d2e1f001234567",
            "merged_by": APPROVER,
            "sha256": "5c35709a89a26610377502c5f4f2da922bec2e61d7a1cd47c351bb31311a4505",
        },
    },
    "signature": (
        "mvkakYGGWzDe2NO3XFyfYkCBNMTI6Lvjk8ac+sHgdFEuGua+RyQxMBfA7P+Rw2VALg4+7LESuHZz4ZXW/vsuDg=="
    ),
}


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/team-review-v1.json"
CORPUS = json.loads(FIXTURE.read_text(encoding="utf-8"))
# sha256 de core/test/fixtures/team-review-v1.json do orkastery (commit 03c1a1c56):
# o corpus é comum.
ORK_CORPUS_SHA256 = "1797d060491dc51e18b44b633808122a1c0f0d0c22585213dd950a14839cced0"


def merge_of(request, **changes):
    """A evidência do merge do PR deste pedido, com as mudanças."""
    evidence = APPROVAL["payload"]["evidence"]
    return {**evidence, "sha256": digest(mandatory_document(request)), **changes}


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

    def submit(self, name, **record):
        """Um pedido novo, enviado pelo serviço, com um `id` de memória só dele."""
        number = next(self._numbers)
        record = {"id": f"memoria-{number}", **record}
        profile = self.database.members[(PEOPLE[name], TEAM_ID)]
        request = self.senders[name].submit(
            record, {"profile": profile}, request_id=request_id(number)
        )
        assert send(self.database, request) == received(request)
        return request

    def write(self, name, record=None, author=None, **changes):
        """Uma gravação direta, ainda não enviada, com um `id` de memória só dela."""
        number = next(self._numbers)
        profile = self.database.members[(PEOPLE[name], TEAM_ID)]
        return self.senders[name].submit(
            {"id": f"direta-{number}", **(record or {})},
            {"profile": profile, **(author or {})},
            **{"operation": "memory.write", "request_id": request_id(number), **changes},
        )

    def approval(self, name, request, evidence=None, **changes):
        wanted = request if isinstance(request, str) else request_hash(request)
        return self.senders[name].check(
            operation="review.approve",
            payload={"request_hash": wanted, "evidence": evidence},
            **{"request_id": request_id(next(self._numbers)), **changes},
        )

    def refusal(self, name, request, reason="Repetida.", **changes):
        wanted = request if isinstance(request, str) else request_hash(request)
        return self.senders[name].check(
            operation="review.refuse",
            payload={"request_hash": wanted, "reason": reason},
            **{"request_id": request_id(next(self._numbers)), **changes},
        )

    def change(self, name, person, profile, **changes):
        """Uma troca de perfil, ainda não enviada. `person` é um nome ou um `person_id`."""
        return self.senders[name].check(
            operation="profile.change",
            payload={"person_id": PEOPLE.get(person, person), "profile": profile},
            **{"request_id": request_id(next(self._numbers)), **changes},
        )

    def answers(self, result, request):
        assert send(self.database, request) == received(request, result)

    def refuses(self, reason, request):
        """A recusa não muda nada do que está guardado."""
        before = copy.deepcopy(vars(self.database))
        refused(reason, send, self.database, request)
        assert vars(self.database) == before

    def memories(self, name="builder"):
        """As memórias do time, pela ferramenta da F2."""
        instance = self.database.connect(login_of(PEOPLE[name]))
        _, records = list_team_records(instance, TENANT, TEAM_ID)
        return {record["id"]: record for record in records}

    def status(self, request):
        decision = self.database.decisions.get(request["request_id"])
        return decision[0].status if decision else "pending"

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
        ("review.approve", {"request_hash": "0" * 64, "evidence": None}),
        ("review.refuse", {"request_hash": "0" * 64, "reason": "Repetida."}),
        ("memory.write", {}),
        ("profile.change", {"person_id": PERSON, "profile": "reader"}),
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


def test_low_medium_and_important_wait_for_the_approval(review):
    expected = {}
    for importance in ("low", "medium", "important"):
        # Quem revisa também pode enviar por `memory.submit` e aprovar a própria memória.
        for author in ("builder", "maintainer", "architect", "leadership"):
            for reviewer in REVIEWERS:
                request = review.submit(author, importance=importance)
                unwanted = review.submit(author, importance=importance)
                assert review.memories() == expected
                for name in set(PROFILES) - set(REVIEWERS):
                    for decision in (review.approval, review.refusal):
                        review.refuses("memory.access.profile-forbidden", decision(name, request))
                review.answers("recusado", review.refusal(reviewer, unwanted))
                assert review.memories() == expected
                review.answers("aprovado", review.approval(reviewer, request))
                # Entra sem mudança, e todo membro do time a lê.
                expected[request["payload"]["id"]] = request["payload"]
                assert all(review.memories(name) == expected for name in PROFILES)
                assert (review.status(request), review.status(unwanted)) == ("approved", "refused")
    assert len(expected) == 3 * 4 * 2


def test_mandatory_waits_for_the_merge_evidence(review):
    expected = {}
    for author in ("builder", "maintainer", "architect", "leadership"):
        for reviewer in REVIEWERS:
            # O merge pode ser de outra conta da mesma forja.
            for merged_by in (PEOPLE[reviewer], "github:github.com/77"):
                request = review.submit(author, importance="mandatory")
                evidence = merge_of(request, merged_by=merged_by)
                review.refuses("memory.review.merge-required", review.approval(reviewer, request))
                for name in set(PROFILES) - set(REVIEWERS):
                    review.refuses(
                        "memory.access.profile-forbidden", review.approval(name, request, evidence)
                    )
                assert review.memories() == expected
                review.answers("aprovado", review.approval(reviewer, request, evidence))
                expected[request["payload"]["id"]] = request["payload"]
                assert review.memories() == expected
                # A evidência fica guardada para conferência, e o autor a lê.
                assert review.read(author, request)["decision"] == {
                    "person_id": PEOPLE[reviewer],
                    "decided_at": review.database.now,
                    "reason": None,
                    "evidence": evidence,
                }
    # Recusar não depende do merge.
    request = review.submit("builder", importance="mandatory")
    review.answers("recusado", review.refusal("architect", request, "Não vale mais."))
    assert review.memories() == expected
    assert review.read("builder", request)["decision"]["reason"] == "Não vale mais."


def test_signed_examples_of_the_contract():
    """Tudo o que a página do contrato escreve sobre os exemplos dela."""
    approver = Sender(APPROVER)
    approver._private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(APPROVER_SEED))
    machine_id = machine_id_of(APPROVER_KEY)
    assert machine_id == APPROVAL["machine_id"]
    approver.machine = {
        **MACHINE,
        "person_id": APPROVER,
        "machine_id": machine_id,
        "public_key": APPROVER_KEY,
    }
    database = team_database(MACHINE, approver.machine)
    database.add_member(APPROVER, TEAM_ID, "leadership")
    reader = database.connect(login_of(PERSON))

    assert approver.sign(APPROVAL) == APPROVAL
    contract, document = signed_text(APPROVAL).decode().split("\n")
    assert contract == "orkmind.team-identity/v1"
    assert json.loads(document) == {k: v for k, v in APPROVAL.items() if k != "signature"}
    assert mandatory_document(EXAMPLE) == {
        "schema": "orkmind.team-memory-mandatory/v1",
        "tenant_id": TENANT,
        "team_id": TEAM_ID,
        **{k: EXAMPLE_ITEM[k] for k in ("title", "importance", "context", "layer_tags")},
        "request_hash": EXAMPLE_ITEM["request_hash"],
    }
    evidence = APPROVAL["payload"]["evidence"]
    assert digest(mandatory_document(EXAMPLE)) == evidence["sha256"]

    assert send(database, EXAMPLE) == received(EXAMPLE)
    before = copy.deepcopy(vars(database))
    # Outro valor de forma válida em cada campo, sem assinar de novo.
    changes = [{"request_hash": "0" * 64}] + [
        {"evidence": {**evidence, **change}}
        for change in (
            {"forge": "gitlab"},
            {"host": "outro.example.com"},
            {"id": 43},
            {"endpoint": "repos/empresa-exemplo/rede/pulls/43"},
            {"commit": "0" * 40},
            {"merged_by": PERSON},
            {"sha256": "0" * 64},
        )
    ]
    assert len(changes) == 1 + len(evidence)
    for change in changes:
        changed = {**APPROVAL, "payload": {**APPROVAL["payload"], **change}}
        assert_refused(SIGNATURE, database, changed)
    without = {**APPROVAL, "payload": {**APPROVAL["payload"], "evidence": None}}
    assert_refused(SIGNATURE, database, without)
    assert_refused("memory.review.merge-required", database, approver.sign(without))
    assert vars(database) == before
    assert list_team_records(reader, TENANT, TEAM_ID)[1] == []

    assert json.loads(operation_line("ok", **send(database, APPROVAL))) == {
        "schema": "orkmind.team-memory-operation/v1",
        "state": "ok",
        "result": "aprovado",
        "request_id": "55555555-5555-4555-8555-555555555555",
        "request_hash": "e0c278291660a90da53c7a2f3e9f2be6dff2f0a573b57ce7da836a2c34478dfc",
    }
    assert list_team_records(reader, TENANT, TEAM_ID)[1] == [EXAMPLE["payload"]]


def corpus_database(changes=None, corpus=CORPUS):
    """A instância do corpus, com o que um caso muda nela."""
    base, changes = corpus["instance"], changes or {}
    assert set(changes) <= {"requests", "decisions", "memories", "members"}
    database = team_database()
    database.put_catalog(base["catalog"])
    database.now = corpus["now"]
    # O vínculo que um caso muda vem depois do que já existe, e vale o último.
    members = base["members"] + changes.get("members", [])
    for member in members:
        database.add_person(login_of(member["person_id"]), member["person_id"])
        key = (member["person_id"], member["team_id"])
        if member["active"]:
            database.add_member(*key, member["profile"])
        else:
            database.members.pop(key, None)
    for machine in base["machines"]:
        # O corpus só tem a chave. A declaração não é conferida de novo quando chega um pedido.
        fields = {key: machine[key] for key in ("person_id", "machine_id", "public_key")}
        database.put_machine({**MACHINE, **fields})
        if machine["revoked"]:
            database.revoke_machine(machine["machine_id"])

    by_hash, decided_by = {}, {}
    for stored in base["requests"] + changes.get("requests", []):
        request = stored["request"]
        database.requests[request["request_id"]] = {
            "request": request,
            "request_hash": stored["request_hash"],
        }
        database.received_at[request["request_id"]] = stored["received_at"]
        by_hash[stored["request_hash"]] = request["request_id"]
        if request["operation"] == "memory.write":
            decided_by[stored["request_hash"]] = request["request_id"]
        elif request["operation"] in ("review.approve", "review.refuse"):
            decided_by[request["payload"]["request_hash"]] = request["request_id"]
    for stored in base["decisions"] + changes.get("decisions", []):
        decision = Decision(
            by_hash[stored["request_hash"]],
            decided_by[stored["request_hash"]],
            "approved" if stored["reason"] is None else "refused",
            stored["person_id"],
            stored["reason"],
            stored["evidence"],
        )
        database.decisions[decision.request_id] = (decision, stored["decided_at"])
    for memory in base["memories"] + changes.get("memories", []):
        database.records[memory["record"]["id"]] = memory["record"]
    return copy.deepcopy(database)


def test_corpus_is_the_same_as_in_the_ork():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == ORK_CORPUS_SHA256
    assert CORPUS["instance"]["tenant_id"] == TENANT
    # Os exemplos do corpus são os da página do contrato.
    assert CORPUS["examples"] == {
        "memory_submit": EXAMPLE,
        "review_item": EXAMPLE_ITEM,
        "pull_request_document": mandatory_document(EXAMPLE),
        "review_approve": APPROVAL,
        "approve_response": json.loads(operation_line("ok", **received(APPROVAL, "aprovado"))),
    }
    assert {case["request"]["operation"] for case in CORPUS["cases"]} == {
        *("review.list", "review.read", "review.approve", "review.refuse"),
        *("memory.submit", "memory.write", "profile.change"),
    }


def assert_corpus_case(case, corpus=CORPUS):
    """A resposta do corpus, e na instância só a mudança que ele diz."""
    database, request = corpus_database(corpus=corpus), case["request"]
    # Sem `person_id` no pedido, a conexão é a do autor dos exemplos.
    login = login_of(request.get("person_id", PERSON))
    if case["response"]["state"] == "refused":
        with pytest.raises(ValueError) as caught:
            send(database, request, login)
        answer = operation_line("refused", error=str(caught.value))
    else:
        answer = operation_line("ok", **send(database, request, login))
    assert json.loads(answer) == case["response"], case["name"]
    assert vars(database) == vars(corpus_database(case["changes"], corpus)), case["name"]


@pytest.mark.parametrize("case", CORPUS["cases"], ids=lambda case: case["name"])
def test_cases_of_the_corpus(case):
    assert_corpus_case(case)


def test_evidence_has_to_match_the_request(review):
    gitlab = {"forge": "gitlab", "endpoint": "projects/empresa-exemplo%2Frede/merge_requests/42"}
    elsewhere = "outro.example.com"
    request = review.submit("builder", importance="mandatory")
    another = review.submit("builder", importance="mandatory")
    mismatches = [
        # Uma evidência coerente, só que de outra forja ou de outro host.
        {**gitlab, "merged_by": "gitlab:github.com/77"},
        {"host": elsewhere, "merged_by": f"github:{elsewhere}/77"},
        # Um campo de cada vez.
        {"forge": "gitlab"},
        {"host": elsewhere},
        {"merged_by": f"github:{elsewhere}/77"},
        {"merged_by": "gitlab:github.com/77"},
        {"id": 43},
        {"id": 2},
        {"endpoint": "repos/empresa-exemplo/rede/pulls/43"},
        {"endpoint": "repos/empresa-exemplo/rede/pulls/142"},
        {"endpoint": gitlab["endpoint"]},
        {"sha256": digest(mandatory_document(another))},
        {"sha256": request_hash(request)},
    ]
    for change in mismatches:
        review.refuses(MISMATCH, review.approval("architect", request, merge_of(request, **change)))
    # Só a obrigatória tem evidência, mesmo que ela confira com o pedido.
    for importance in ("low", "medium", "important"):
        other = review.submit("builder", importance=importance)
        review.refuses(MISMATCH, review.approval("architect", other, merge_of(other)))
    assert review.memories() == {}
    review.answers("aprovado", review.approval("architect", request, merge_of(request)))

    # No GitLab, a conta de quem assina e a de quem fez o merge são do host dele.
    host = "gitlab.example.com:8443"
    signer = review.senders["gitlab"] = Sender(f"gitlab:{host}/12")
    review.database.add_person(login_of(signer.person_id), signer.person_id)
    review.database.add_member(signer.person_id, TEAM_ID, "architect")
    review.database.put_machine(signer.machine)
    evidence = merge_of(another, **gitlab, host=host, merged_by=f"gitlab:{host}/13")
    review.refuses(MISMATCH, review.approval("gitlab", another, merge_of(another)))
    review.refuses(MISMATCH, review.approval("architect", another, evidence))
    review.answers("aprovado", review.approval("gitlab", another, evidence))


def test_repeated_hash_does_not_divert_the_decision(review):
    """D5: uma linha gravada sem o serviço repete o hash de um pedido que ainda vai chegar."""
    for number, decision in enumerate(("aprovado", "recusado")):
        for already_refused in (False, True):
            record = {"id": f"verdadeira-{number}-{already_refused}"}
            true = review.senders["builder"].submit(
                record, request_id=request_id(2000 + 2 * number + already_refused)
            )
            early = "2026-12-01T00:00:00Z"
            false = review.store("maintainer", early, stored_hash=request_hash(true))
            # Sozinha, a falsa não é aprovada. Recusada, ela também não atrapalha a verdadeira.
            review.refuses(INVALID, review.approval("architect", true))
            if already_refused:
                review.answers("recusado", review.refusal("architect", true))
            before = review.status(false)

            assert send(review.database, true) == received(true)
            decide = review.approval if decision == "aprovado" else review.refusal
            review.answers(decision, decide("leadership", true))
            assert review.status(true) == ("approved" if decision == "aprovado" else "refused")
            assert review.status(false) == before
            assert (record["id"] in review.memories()) is (decision == "aprovado")
            # A próxima decisão com esse hash continua sendo sobre a verdadeira.
            for again in (review.approval, review.refusal):
                review.refuses(DECIDED, again("architect", true))
    assert all(name.startswith("verdadeira-0-") for name in review.memories())


def test_contradictory_stored_request_is_not_approved(review):
    """D9: assinado e com o hash certo, só que o registro diz outra coisa que o pedido."""
    other = review.senders["maintainer"]
    contradictions = {
        "tenant": ({"tenant_id": "outra-empresa"}, {}),
        "team": ({"team_id": OTHER_TEAM}, {}),
        "person": ({}, {"person_id": other.person_id}),
        "machine": ({}, {"machine_id": other.machine["machine_id"]}),
    }
    for importance in ("low", "mandatory"):
        for field, (record, author) in contradictions.items():
            record = {"id": f"{field}-{importance}", "importance": importance, **record}
            request = review.store("builder", record=record, author=author)
            # `memory.submit` a recusa. Só uma gravação sem o serviço a deixa guardada.
            again = {**request, "request_id": request_id(3000)}
            refused_by_submit = (
                "memory.record.tenant-mismatch"
                if field == "tenant"
                else "memory.identity.author-mismatch"
            )
            review.refuses(refused_by_submit, review.senders["builder"].sign(again))

            evidence = merge_of(request) if importance == "mandatory" else None
            for name in REVIEWERS:
                review.refuses(INVALID, review.approval(name, request, evidence))
            assert review.status(request) == "pending"
            # Quem revisa ainda a tira da lista.
            review.answers("recusado", review.refusal("architect", request))
    assert review.memories() == {}


def test_stored_request_is_checked_again(review):
    """Regra 19: a assinatura e o hash do que ficou guardado, com a chave cadastrada."""
    signed = review.senders["builder"].submit(request_id=request_id(4000))
    changed = {**signed, "payload": {**signed["payload"], "content": "Mudado sem assinar."}}
    instance = review.database.connect(login_of(PERSON))
    assert instance.store_request(changed, request_hash(changed))
    review.refuses(INVALID, review.approval("architect", changed))
    wrong_hash = review.store("builder", stored_hash="1" * 64)
    review.refuses(INVALID, review.approval("architect", "1" * 64))
    for request, wanted in ((changed, changed), (wrong_hash, "1" * 64)):
        review.answers("recusado", review.refusal("architect", wanted))
        assert review.status(request) == "refused"

    # Revogar a máquina ou desativar o autor depois do envio não muda o pedido.
    request = review.submit("builder")
    review.database.revoke_machine(request["machine_id"])
    review.database.deactivate_person(PERSON)
    review.answers("aprovado", review.approval("architect", request))
    assert review.memories("reader") == {request["payload"]["id"]: request["payload"]}


def test_record_is_checked_again_before_it_enters(review):
    """Regras 20 e 23: o catálogo é o de agora, e nenhuma memória toma o lugar de outra.

    A obrigatória vai sem evidência, que é a regra seguinte.
    """
    request = review.submit("builder", importance="mandatory")
    catalog = review.database.catalog
    review.database.catalog = [item for item in catalog if item["kind"] != "component"]
    review.refuses("memory.record.context-not-in-catalog", review.approval("architect", request))
    review.database.catalog = catalog
    # O `id` ocupado, inclusive por uma memória de outro time, que quem aprova não lê.
    for team_id in (TEAM_ID, OTHER_TEAM):
        other = {**request["payload"], "team_id": team_id, "title": "A que já valia"}
        review.database.put_record(other)
        review.refuses("memory.review.record-exists", review.approval("architect", request))
        assert review.database.records == {other["id"]: other}
        review.database.remove_record(other["id"])
    review.answers("aprovado", review.approval("architect", request, merge_of(request)))


def test_decision_is_final_and_can_be_repeated(review):
    for decide, result in ((review.approval, "aprovado"), (review.refusal, "recusado")):
        request = review.submit("builder")
        decision = decide("architect", request)
        review.answers(result, decision)
        # A repetição não grava nada, nem depois de a pessoa perder o perfil.
        after = copy.deepcopy(vars(review.database))
        review.answers("igual", decision)
        assert vars(review.database) == after
        review.database.add_member(PEOPLE["architect"], TEAM_ID, "reader")
        review.answers("igual", decision)
        review.database.add_member(PEOPLE["architect"], TEAM_ID, "architect")
        for again in (review.approval, review.refusal):
            review.refuses(DECIDED, again("leadership", request))
        # O mesmo `request_id` com outro pedido, e o de outra pessoa.
        for name in ("architect", "leadership"):
            other = review.refusal(name, request, "Outra.", request_id=decision["request_id"])
            review.refuses("memory.identity.request-conflict", other)


@pytest.mark.parametrize(
    ("method", "reason"),
    [
        ("store_request", "memory.instance.unavailable"),
        ("store_decision", DECIDED),
        ("store_record", "memory.review.record-exists"),
    ],
)
def test_write_that_loses_the_race_undoes_everything(review, method, reason, monkeypatch):
    """Outra gravação chega depois das regras. Nada do que esta já gravou fica."""
    request = review.submit("builder")
    approval = review.approval("architect", request)
    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, method, lambda self, *args: False)
        review.refuses(reason, approval)
    # O `request_id` continua livre.
    review.answers("aprovado", approval)


def test_direct_write_by_architect_and_leadership(review):
    expected = {}
    written = {name: [] for name in REVIEWERS}
    for minute, importance in enumerate(("low", "medium", "important")):
        for name in REVIEWERS:
            review.database.now = f"2026-12-29T12:{minute:02}:05Z"
            request = review.write(name, {"importance": importance})
            assert review.memories() == expected
            review.answers("gravado", request)
            # Vale na hora, sem mudança, e todo membro do time a lê.
            expected[request["payload"]["id"]] = request["payload"]
            assert all(review.memories(member) == expected for member in PROFILES)

            # Fica guardada como pedido já aprovado pelo autor, na data em que chegou.
            written[name].insert(0, request)
            assert review.listed(name, "own") == hashes(*written[name])
            question = review.ask(name, "review.list", scope="own")
            item = send(review.database, question)["items"][0]
            for answer in (item, review.read(name, request)):
                assert (answer["received_at"], answer["status"]) == (
                    review.database.now,
                    "approved",
                )
                assert answer["decision"] == {
                    "person_id": PEOPLE[name],
                    "decided_at": answer["received_at"],
                    "reason": None,
                    "evidence": None,
                }
            assert review.read(name, request)["request"] == request
            # Não espera ninguém, e a decisão é final.
            assert review.listed(name, "team") == []
            for decide in (review.approval, review.refusal):
                review.refuses(DECIDED, decide("leadership", request))
    assert len(expected) == 3 * 2

    for name in PROFILES:
        # A obrigatória depende do merge, também quando quem grava poderia aprová-la.
        reason = "memory.review.merge-required" if name in REVIEWERS else FORBIDDEN
        review.refuses(reason, review.write(name, {"importance": "mandatory"}))
        if name not in REVIEWERS:
            for importance in ("low", "medium", "important"):
                review.refuses(FORBIDDEN, review.write(name, {"importance": importance}))
    assert review.memories() == expected


def test_direct_write_is_refused_by_the_record(review):
    """Regras 20 a 24. As recusadas são obrigatórias, então a última regra sempre falha também."""
    author_mismatch = "memory.identity.author-mismatch"
    maintainer = review.senders["maintainer"]
    # O `id` ocupado, inclusive por uma memória de outro time, que quem grava não lê.
    for team_id in (TEAM_ID, OTHER_TEAM):
        taken = {
            **review.write("architect")["payload"],
            "id": f"ocupada-{team_id}",
            "team_id": team_id,
        }
        review.database.put_record(taken)
        for record, author, reason in (
            ({"title": " "}, {"profile": "leadership"}, "memory.record.invalid"),
            ({"tenant_id": "outra-empresa"}, {}, "memory.record.tenant-mismatch"),
            ({"team_id": "time-ausente"}, {}, "memory.record.team-not-in-catalog"),
            ({}, {"profile": "reader"}, "memory.record.author-cannot-write"),
            ({"team_id": OTHER_TEAM}, {"profile": "leadership"}, author_mismatch),
            (
                {},
                {"person_id": maintainer.person_id, "profile": "leadership"},
                author_mismatch,
            ),
            (
                {},
                {"machine_id": maintainer.machine["machine_id"], "profile": "leadership"},
                author_mismatch,
            ),
            ({}, {"profile": "leadership"}, "memory.identity.profile-mismatch"),
            ({}, {}, "memory.review.record-exists"),
        ):
            record = {"id": taken["id"], "importance": "mandatory", **record}
            review.refuses(reason, review.write("architect", record, author))
        assert review.database.records[taken["id"]] == taken

    # Um pedido à espera não ocupa o `id`. Quem o aprovar depois encontra a memória gravada.
    waiting = review.submit("builder")
    review.answers("gravado", review.write("architect", {"id": waiting["payload"]["id"]}))
    review.refuses("memory.review.record-exists", review.approval("architect", waiting))
    # Recusada, a gravação não ocupa o `request_id`.
    refused_write = review.write("architect", {"importance": "mandatory"})
    review.refuses("memory.review.merge-required", refused_write)
    review.answers("gravado", review.write("architect", request_id=refused_write["request_id"]))


def test_direct_write_can_be_repeated(review):
    request = review.write("architect")
    review.answers("gravado", request)
    after = copy.deepcopy(vars(review.database))
    review.answers("igual", request)
    assert vars(review.database) == after
    # Nem o perfil nem o catálogo de agora recusam o que já foi gravado.
    review.database.add_member(PEOPLE["architect"], TEAM_ID, "reader")
    review.database.catalog = []
    review.answers("igual", request)
    # O mesmo `request_id` com outro pedido, e o de outra pessoa, antes do perfil.
    for name in ("architect", "leadership"):
        other = review.write(name, request_id=request["request_id"])
        review.refuses("memory.identity.request-conflict", other)


@pytest.mark.parametrize(
    ("method", "reason"),
    [
        ("store_request", "memory.instance.unavailable"),
        ("store_decision", "memory.instance.unavailable"),
        ("store_record", "memory.review.record-exists"),
    ],
)
def test_direct_write_that_fails_undoes_everything(review, method, reason, monkeypatch):
    request = review.write("leadership")
    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, method, lambda self, *args: False)
        review.refuses(reason, request)
    review.answers("gravado", request)


def test_leadership_changes_the_profile(review):
    members = review.database.members
    others = {key: profile for key, profile in members.items() if key != (PERSON, TEAM_ID)}
    for profile in PROFILES:
        request = review.change("leadership", "builder", profile)
        review.answers("atualizado", request)
        # Só o perfil desta pessoa muda, e o pedido assinado fica guardado inteiro.
        assert members == {**others, (PERSON, TEAM_ID): profile}
        stored = review.database.requests[request["request_id"]]
        assert stored == {"request": request, "request_hash": request_hash(request)}
        # O pedido seguinte da pessoa já segue o perfil novo.
        assert send(review.database, review.senders["builder"].check())["profile"] == profile
    # A troca não é pedido de memória: não espera decisão, e ninguém a lê pela revisão.
    assert review.listed("leadership", "team") == review.listed("leadership", "own") == []
    refused(UNKNOWN, review.read, "leadership", request)

    # A Liderança troca o próprio perfil, e o time pode ficar sem ela.
    own = review.change("leadership", "leadership", "architect")
    review.answers("atualizado", own)
    review.refuses(FORBIDDEN, review.change("leadership", "leadership", "leadership"))
    assert review.listed("leadership", "team") == []
    review.answers("igual", own)
    assert members[(PEOPLE["leadership"], TEAM_ID)] == "architect"


def test_only_an_active_member_of_the_team_has_the_profile_changed(review):
    before = dict(review.database.members)
    for person in ("other architect", "github:github.com/77"):
        review.refuses(MEMBER_UNKNOWN, review.change("leadership", person, "reader"))
    # A Liderança de um time não troca perfil em outro.
    elsewhere = review.change("leadership", "other architect", "reader", team_id=OTHER_TEAM)
    review.refuses("memory.access.forbidden", elsewhere)
    review.database.revoke_member(PERSON, TEAM_ID)
    review.refuses(MEMBER_UNKNOWN, review.change("leadership", "builder", "reader"))
    # A troca não cria nem encerra vínculo.
    review.database.add_member(PERSON, TEAM_ID, "builder")
    assert review.database.members == before


def test_deactivated_person_has_no_active_membership(review):
    """D10: `deactivate-person` não encerra o vínculo, mas ele deixa de contar."""
    review.database.deactivate_person(PERSON)
    assert review.database.members[(PERSON, TEAM_ID)] == "builder"
    for profile in PROFILES:
        review.refuses(MEMBER_UNKNOWN, review.change("leadership", "builder", profile))
    assert review.database.members[(PERSON, TEAM_ID)] == "builder"
    # Ativada de novo, volta com o perfil que tinha, e a troca passa a valer.
    review.database.add_person(login_of(PERSON), PERSON)
    assert send(review.database, review.senders["builder"].check())["profile"] == "builder"
    review.answers("atualizado", review.change("leadership", "builder", "maintainer"))


def test_change_to_the_same_profile_is_stored(review):
    """D11: `igual` significa sempre que nada foi gravado."""
    before = dict(review.database.members)
    for name in PROFILES:
        request = review.change("leadership", name, name)
        review.answers("atualizado", request)
        stored = review.database.requests[request["request_id"]]
        assert stored == {"request": request, "request_hash": request_hash(request)}
        assert review.database.members == before
        after = copy.deepcopy(vars(review.database))
        review.answers("igual", request)
        assert vars(review.database) == after


def test_profile_change_that_fails_undoes_everything(review, monkeypatch):
    request = review.change("leadership", "builder", "architect")
    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, "store_request", lambda self, *args: False)
        review.refuses("memory.instance.unavailable", request)

    # D10: quem pede deixa de ser Liderança depois da regra 16, e a base não troca nada.
    profiles = iter(("leadership", "architect", "leadership", None))
    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, "change_profile", lambda self, *args: False)
        patch.setattr(InMemoryTeamInstance, "active_profile", lambda self, *args: next(profiles))
        for _ in range(2):
            review.refuses("memory.access.forbidden", request)
    assert next(profiles, "nenhum") == "nenhum"
    review.answers("atualizado", request)


# Quem pode cada operação, e o que ela responde, como na tabela do contrato.
ALLOWED = {
    "review.list": (REVIEWERS, "listado"),
    "review.approve": (REVIEWERS, "aprovado"),
    "review.refuse": (REVIEWERS, "recusado"),
    "memory.write": (REVIEWERS, "gravado"),
    "profile.change": (("leadership",), "atualizado"),
}


def test_other_profiles_are_refused(review):
    # As operações da revisão são as do contrato. `review.read` está no fim, com outro motivo.
    assert {*ALLOWED, "review.read"} == set(REVIEW_OPERATIONS)
    waiting = review.submit("builder")

    def asked(operation, name, **changes):
        if operation == "memory.write":
            return review.write(name, **changes)
        if operation == "profile.change":
            return review.change(name, "reader", "builder", **changes)
        if operation == "review.list":
            return review.senders[name].check(
                operation=operation, payload={"scope": "team"}, **changes
            )
        decide = review.approval if operation == "review.approve" else review.refusal
        return decide(name, waiting, **changes)

    for operation, (allowed, result) in ALLOWED.items():
        for name in PROFILES:
            request = asked(operation, name)
            if name not in allowed:
                review.refuses(FORBIDDEN, request)
                continue
            before = copy.deepcopy(vars(review.database))
            assert send(review.database, request)["result"] == result
            vars(review.database).update(before)
        # O perfil é o do time do pedido: o de outro time não serve, nem para a Liderança.
        for name in REVIEWERS:
            elsewhere = asked(operation, name, team_id=OTHER_TEAM)
            review.refuses("memory.access.forbidden", elsewhere)

    # As duas leituras abertas a todos: `own`, e o próprio pedido. O de outra pessoa não existe.
    for name in PROFILES:
        assert review.listed(name, "own") == (hashes(waiting) if name == "builder" else [])
        if name in (*REVIEWERS, "builder"):
            assert review.read(name, waiting)["request"] == waiting
        else:
            refused(UNKNOWN, review.read, name, waiting)


# As regras 15 a 26 que se aplicam a cada operação: (número, motivo). A 24 e a 25 não falham
# juntas, porque uma é a falta da evidência e a outra é a evidência errada.
APPROVE_RULES = [
    (15, CONFLICT),
    (16, FORBIDDEN),
    (17, UNKNOWN),
    (18, DECIDED),
    (19, INVALID),
    (20, "memory.record.context-not-in-catalog"),
    (23, EXISTS),
]
REVIEW_RULES = {
    "review.list": [(16, FORBIDDEN)],
    "review.read": [(17, UNKNOWN)],
    "review.approve": [*APPROVE_RULES, (24, "memory.review.merge-required")],
    "review.approve, evidence": [*APPROVE_RULES, (25, MISMATCH)],
    "review.refuse": [(15, CONFLICT), (16, FORBIDDEN), (17, UNKNOWN), (18, DECIDED)],
    "memory.write": [
        (15, CONFLICT),
        (16, FORBIDDEN),
        (20, "memory.record.context-not-in-catalog"),
        (21, "memory.identity.author-mismatch"),
        (22, "memory.identity.profile-mismatch"),
        (23, EXISTS),
        (24, "memory.review.merge-required"),
    ],
    "profile.change": [(15, CONFLICT), (16, FORBIDDEN), (26, MEMBER_UNKNOWN)],
}


def failing_request(review, operation, wrong):
    """Prepara a instância e devolve um pedido em que falham todas as regras de `wrong`."""
    database = review.database
    name = "leadership" if operation == "profile.change" else "architect"
    used = review.store("builder")
    changes = {"request_id": used["request_id"]} if 15 in wrong else {}
    if 16 in wrong:
        database.add_member(PEOPLE[name], TEAM_ID, "maintainer")

    if operation == "review.list":
        return review.ask(name, operation, scope="team")
    if operation == "profile.change":
        person = "other architect" if 26 in wrong else "builder"
        return review.change(name, person, "reader", **changes)

    payload = {"id": "memoria-da-regra", "importance": "low"}
    if 24 in wrong or operation == "review.approve, evidence":
        payload["importance"] = "mandatory"
    if operation == "memory.write":
        author = {"profile": database.members[(PEOPLE[name], TEAM_ID)]}
        if 21 in wrong:
            author["person_id"] = PEOPLE["leadership"]
        if 22 in wrong:
            author["profile"] = "builder"
        request = review.write(name, payload, author, **changes)
        record = request["payload"]
    else:
        # Regra 17: o pedido existe, com todos os outros defeitos, só que em outro time.
        team = {"team_id": OTHER_TEAM} if 17 in wrong else {}
        cited = review.senders["builder"].submit(
            {**payload, **team}, request_id=request_id(5000), **team
        )
        if 19 in wrong:
            cited["payload"]["content"] = "Mudado sem assinar."
        connected = database.connect(login_of(PERSON))
        assert connected.store_request(cited, request_hash(cited))
        if 18 in wrong:
            review.decide(cited, "leadership", status="refused", reason="Repetida.")
        record = cited["payload"]
        if operation == "review.read":
            # Quem não revisa: o pedido citado é de outra pessoa.
            reader = "maintainer" if 17 in wrong else name
            return review.ask(reader, operation, request_hash=request_hash(cited))
        if operation == "review.refuse":
            request = review.refusal(name, cited, **changes)
        else:
            evidence = None
            if operation == "review.approve, evidence":
                evidence = merge_of(cited, **({"id": 43} if 25 in wrong else {}))
            request = review.approval(name, cited, evidence, **changes)
    if 23 in wrong:
        database.records[record["id"]] = {**record, "title": "A que já valia"}
    if 20 in wrong:
        database.catalog = [i for i in database.catalog if i["kind"] != "component"]
    return request


def test_first_failing_rule_decides_the_refusal():
    """Em cada caso, a regra e todas as seguintes da operação falham ao mesmo tempo."""
    covered = set()
    for operation, rules in REVIEW_RULES.items():
        numbers = [number for number, _ in rules]
        assert numbers == sorted(numbers)
        for first, (number, reason) in enumerate(rules):
            review = Review()
            request = failing_request(review, operation, set(numbers[first:]))
            review.refuses(reason, request)
            covered.add(number)
            # Sozinha, a regra também recusa: nenhuma das outras depende do defeito dela.
            review = Review()
            review.refuses(reason, failing_request(review, operation, {number}))
        # Sem nenhum defeito, o mesmo pedido é aceito.
        review = Review()
        assert send(review.database, failing_request(review, operation, set()))["result"]
    assert covered == set(range(15, 27))


def writes_of(review):
    """Um pedido aceito de cada operação que grava, com a resposta dela."""
    return [
        ("aprovado", review.approval("leadership", review.submit("builder"))),
        ("recusado", review.refusal("leadership", review.submit("builder"))),
        ("gravado", review.write("leadership")),
        ("atualizado", review.change("leadership", "builder", "maintainer")),
    ]


def test_repeated_request_is_answered_and_not_stored(review):
    writes = writes_of(review)
    for result, request in writes:
        review.answers(result, request)

    def again():
        before = copy.deepcopy(vars(review.database))
        for _, request in writes:
            review.answers("igual", request)
        assert vars(review.database) == before

    again()
    # Uma troca mais nova não é desfeita pelo reenvio da antiga.
    review.answers("atualizado", review.change("leadership", "builder", "reader"))
    again()
    assert review.database.members[(PERSON, TEAM_ID)] == "reader"
    # Nem o catálogo nem o perfil de agora recusam o que já foi gravado.
    review.database.catalog = []
    again()
    for profile in PROFILES:
        review.database.add_member(PEOPLE["leadership"], TEAM_ID, profile)
        again()
    # O mesmo `request_id` com outro pedido, e o de outra pessoa, continuam recusados.
    for _, request in writes:
        for name in ("leadership", "architect"):
            other = review.change(name, "builder", "builder", request_id=request["request_id"])
            review.refuses(CONFLICT, other)


def test_refusal_changes_nothing(review):
    """`refuses` compara tudo o que está guardado. Depois, o mesmo `request_id` é aceito."""
    waiting = review.submit("builder", importance="mandatory")
    unwanted = review.submit("builder")
    accepted = [
        ("aprovado", review.approval("architect", waiting, merge_of(waiting))),
        ("recusado", review.refusal("architect", unwanted)),
        ("gravado", review.write("architect")),
        ("atualizado", review.change("leadership", "builder", "maintainer")),
    ]
    ids = [{"request_id": request["request_id"]} for _, request in accepted]
    for reason, request in (
        (FORBIDDEN, review.approval("maintainer", waiting, merge_of(waiting), **ids[0])),
        ("memory.review.merge-required", review.approval("architect", waiting, **ids[0])),
        (MISMATCH, review.approval("architect", waiting, merge_of(unwanted), **ids[0])),
        (FORBIDDEN, review.refusal("builder", unwanted, **ids[1])),
        (UNKNOWN, review.refusal("architect", "0" * 64, **ids[1])),
        (FORBIDDEN, review.write("builder", **ids[2])),
        (
            "memory.review.merge-required",
            review.write("architect", {"importance": "mandatory"}, **ids[2]),
        ),
        (FORBIDDEN, review.change("architect", "builder", "maintainer", **ids[3])),
        (MEMBER_UNKNOWN, review.change("leadership", "other architect", "reader", **ids[3])),
    ):
        review.refuses(reason, request)
    assert (review.status(waiting), review.status(unwanted)) == ("pending", "pending")
    assert review.listed("architect", "team") == hashes(waiting, unwanted)
    assert review.memories() == {}
    for result, request in accepted:
        review.answers(result, request)


def test_instance_without_review_keeps_the_other_operations(review, monkeypatch):
    database = review.database
    sender = review.senders["builder"]
    requests = {
        "identity.check": sender.check(),
        "memory.submit": sender.submit(request_id=request_id(6000)),
        "catalog.read": sender.check(operation="catalog.read"),
        "review.list": review.ask("leadership", "review.list", scope="own"),
        "review.read": review.ask("leadership", "review.read", request_hash="0" * 64),
        "review.approve": review.approval("leadership", "0" * 64),
        "review.refuse": review.refusal("leadership", "0" * 64),
        "memory.write": review.write("leadership"),
        "profile.change": review.change("leadership", "builder", "reader"),
    }
    assert tuple(requests) == (*OPERATIONS[:3], *REVIEW_OPERATIONS)
    database.has_review = False
    for operation in REVIEW_OPERATIONS:
        review.refuses("memory.instance.undeclared", requests[operation])

    # As três da F3 e da F4 respondem, e nem perguntam pela revisão (D8).
    def not_asked(self):
        raise AssertionError("esta operação não depende da revisão")

    monkeypatch.setattr(InMemoryTeamInstance, "has_review", not_asked)
    results = [send(database, requests[operation])["result"] for operation in OPERATIONS[:3]]
    assert results == ["identificado", "recebido", "lido"]
    review.answers("igual", requests["memory.submit"])
    monkeypatch.undo()

    # Com `declare` de novo, as seis passam a responder, e o pedido recebido antes é aprovado.
    database.has_review = True
    review.answers("atualizado", requests["profile.change"])
    review.answers("aprovado", review.approval("leadership", requests["memory.submit"]))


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
