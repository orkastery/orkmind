"""RM-121 F6a (orkastery): `memory.list` com a instância em memória.

Ela não filtra por login: o que entra na lista e a recusa vêm da consulta e do serviço. O que o
próprio banco aplica fica em `tests/integration/test_team_list.py`.
"""

import copy
import itertools

import pytest

from orkmind.core.team_identity import OPERATIONS, request_hash
from orkmind.core.team_memory import IMPORTANCES, PROFILES
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from tests.unit.team_memory_in_memory import InMemoryTeamInstance
from tests.unit.test_team_identity_service import (
    TEAM_ID,
    TENANT,
    assert_refused,
    received,
    send,
)
from tests.unit.test_team_review import OTHER_TEAM, PEOPLE, Review, merge_of, request_id

UNDECLARED = "memory.instance.undeclared"


class TeamList(Review):
    """A instância da revisão, com memórias enviadas e aprovadas pelo serviço."""

    def approve(self, request, at, by="architect"):
        mandatory = request["payload"]["importance"] == "mandatory"
        evidence = merge_of(request) if mandatory else None
        self.database.now = at
        self.answers("aprovado", self.approval(by, request, evidence))

    def approved(self, at, name="builder", by="architect", **record):
        request = self.submit(name, **record)
        self.approve(request, at, by)
        return request

    def written(self, at, name="leadership", **record):
        """Uma gravação direta, aprovada por quem a envia."""
        request = self.write(name, record)
        self.database.now = at
        self.answers("gravado", request)
        return request

    def list_request(self, name="reader", importance=IMPORTANCES, **changes):
        return self.senders[name].check(
            operation="memory.list", payload={"importance": list(importance)}, **changes
        )

    def in_force(self, name="reader", importance=IMPORTANCES, **changes):
        """O total e os pedidos das memórias que a pessoa recebe, na ordem."""
        answer = send(self.database, self.list_request(name, importance, **changes))
        return answer["total"], [item["request"] for item in answer["items"]]


@pytest.fixture
def team():
    return TeamList()


def at_second(number):
    return f"2026-12-30T14:{number // 60:02}:{number % 60:02}Z"


def test_every_profile_receives_the_same_list(team):
    """A resposta inteira, com os campos do contrato, para quem enviou, decidiu ou só lê."""
    team.database.now = at_second(0)
    mandatory = team.submit("builder", importance="mandatory")
    low = team.submit("maintainer", importance="low")
    team.approve(mandatory, at_second(10), by="leadership")
    team.approve(low, at_second(20))
    written = team.written(at_second(30), importance="medium")

    def item(request, received_at, decided_at, author, by, evidence=None):
        return {
            "received_at": received_at,
            "status": "approved",
            "decision": {
                "person_id": PEOPLE[by],
                "decided_at": decided_at,
                "reason": None,
                "evidence": evidence,
            },
            "request": request,
            "public_key": team.senders[author].machine["public_key"],
        }

    items = [
        item(written, at_second(30), at_second(30), "leadership", "leadership"),
        item(low, at_second(0), at_second(20), "maintainer", "architect"),
        item(
            mandatory,
            at_second(0),
            at_second(10),
            "builder",
            "leadership",
            merge_of(mandatory),
        ),
    ]

    def assert_same_list(names):
        for name in names:
            request = team.list_request(name)
            expected = {**received(request, "listado"), "total": 3, "items": items}
            assert send(team.database, request) == expected, name

    assert set(PROFILES) < set(PEOPLE)
    assert_same_list(PROFILES)
    # Um vínculo em outro time não dá a lista deste.
    outsider = team.list_request("other architect")
    assert_refused("memory.access.forbidden", team.database, outsider)

    # A memória continua valendo sem o vínculo e a máquina de quem a enviou e de quem a aprovou.
    team.database.revoke_member(PEOPLE["maintainer"], TEAM_ID)
    team.database.deactivate_person(PEOPLE["leadership"])
    for name in ("maintainer", "leadership"):
        team.database.revoke_machine(team.senders[name].machine["machine_id"])
    assert_same_list(["reader", "builder", "architect"])


def test_only_approved_and_unchanged_memories_enter(team):
    """Para cada condição, uma memória que falha só nela."""
    database = team.database
    valid = {
        importance: team.approved(at_second(number), importance=importance)
        for number, importance in enumerate(IMPORTANCES)
    }

    # Outro time, onde ela vale.
    elsewhere = team.senders["other architect"].submit(
        {"id": "memoria-de-outro-time", "team_id": OTHER_TEAM},
        {"profile": "architect"},
        request_id=request_id(5000),
        team_id=OTHER_TEAM,
        operation="memory.write",
    )
    team.answers("gravado", elsewhere)
    # À espera e recusado, com o registro igual entre as memórias.
    waiting, unwanted = team.submit("builder"), team.submit("builder")
    team.answers("recusado", team.refusal("architect", unwanted))
    for request in (waiting, unwanted):
        database.put_record(request["payload"])
    # Aprovada, mas o registro mudou depois.
    changed = team.approved(at_second(30))
    database.put_record({**changed["payload"], "title": "Outro título"})
    # Gravada por quem opera a base, sem pedido.
    database.put_record({**changed["payload"], "id": "memoria-sem-pedido"})
    # Aprovada e depois apagada.
    removed = team.approved(at_second(31))
    database.remove_record(removed["payload"]["id"])

    # Todas as outras estão de fato entre as memórias, e só as quatro valem neste time.
    assert set(database.records) == {
        *(request["payload"]["id"] for request in valid.values()),
        *(request["payload"]["id"] for request in (elsewhere, waiting, unwanted, changed)),
        "memoria-sem-pedido",
    }
    # Outra importância: cada combinação traz só as dela, em qualquer ordem do pedido.
    for size in range(1, 5):
        for wanted in itertools.permutations(IMPORTANCES, size):
            expected = [valid[name] for name in reversed(IMPORTANCES) if name in wanted]
            assert team.in_force(importance=wanted) == (size, expected), wanted
    in_the_other = team.in_force("other architect", team_id=OTHER_TEAM)
    assert in_the_other == (1, [elsewhere])

    # Sem memória na importância pedida, a lista é vazia, e não uma recusa.
    database.remove_record(valid["low"]["payload"]["id"])
    assert team.in_force(importance=["low"]) == (0, [])
    # O registro de volta, igual ao aprovado, volta a valer. O pedido que esperava, só aprovado.
    for request in (changed, removed):
        database.put_record(request["payload"])
    assert team.in_force(importance=["important"]) == (3, [removed, changed, valid["important"]])
    database.remove_record(waiting["payload"]["id"])
    team.approve(waiting, at_second(40))
    assert team.in_force(importance=["important"])[1][0] == waiting


def test_newest_approval_first_and_hash_in_the_same_second(team):
    # Aprovadas fora da ordem em que chegaram, com oito no mesmo segundo.
    seconds = [30, 10, *[20] * 8, 50, 40]
    sent = []
    for number, _ in enumerate(seconds):
        team.database.now = at_second(number)
        sent.append(team.submit("builder"))
    approved = list(zip(seconds, sent, strict=True))
    for second, request in approved:
        team.approve(request, at_second(second))
    same_second = [request for second, request in approved if second == 20]
    expected = [
        sent[10],
        sent[11],
        sent[0],
        *sorted(same_second, key=request_hash),
        sent[1],
    ]
    assert team.in_force() == (len(sent), expected)


def test_first_fifty_and_the_total(team):
    """`total` conta as que não vieram, mas só as da importância pedida."""
    low = team.approved(at_second(0), importance="low")
    sent = [team.approved(at_second(number)) for number in range(1, 51)]
    newest_first = sent[::-1]
    assert team.in_force(importance=["important"]) == (50, newest_first)
    assert team.in_force() == (51, newest_first)
    newest_first = [team.approved(at_second(60 + number)) for number in range(3)][::-1] + sent[::-1]
    assert team.in_force() == (54, newest_first[:50])
    assert team.in_force(importance=["important"]) == (53, newest_first[:50])
    assert team.in_force(importance=["low"]) == (1, [low])


def test_same_memory_is_listed_once(team):
    """Quem opera a base apaga a memória, e outro pedido com o mesmo registro é aprovado."""
    first, second, third = (team.submit("builder", id="memoria-repetida") for _ in range(3))
    assert first["payload"] == second["payload"] == third["payload"]
    team.approve(second, at_second(10))
    assert team.in_force() == (1, [second])
    other = team.approved(at_second(20))

    # Vale a aprovação mais nova, e não o pedido mais novo. A posição na lista é a dela.
    team.database.remove_record("memoria-repetida")
    team.approve(first, at_second(30))
    assert team.in_force() == (2, [first, other])
    # No mesmo segundo, o hash decide, como na ordem da lista.
    team.database.remove_record("memoria-repetida")
    team.approve(third, at_second(30))
    assert team.in_force() == (2, [min(first, third, key=request_hash), other])


def test_payload_is_closed(team):
    request = team.approved(at_second(0), importance="mandatory")
    mandatory = {"importance": ["mandatory"]}
    for payload in (
        {},
        None,
        [],
        ["mandatory"],
        {"importance": None},
        {"importance": "mandatory"},
        {"importance": []},
        {"importance": ["mandatory", "mandatory"]},
        {"importance": [*IMPORTANCES, "low"]},
        {"importance": ["critical"]},
        {"importance": ["mandatory", "critical"]},
        {"importance": ["Mandatory"]},
        {"importance": [None]},
        {**mandatory, "scope": "team"},
        {**mandatory, "extra": None},
    ):
        wrong = team.senders["reader"].check(operation="memory.list", payload=payload)
        team.refuses("memory.identity.request-invalid", wrong)
    assert team.in_force(importance=["mandatory"]) == (1, [request])


def test_reading_stores_nothing_and_can_be_repeated(team):
    stored = team.approved(at_second(0))
    before = copy.deepcopy(vars(team.database))
    request = team.list_request()
    first = send(team.database, request)
    assert (first["result"], first["total"]) == ("listado", 1)
    assert send(team.database, request) == first
    # O mesmo `request_id` com outro conteúdo, e o de um pedido já recebido, também são lidos.
    another = team.list_request(importance=["low"])
    assert another["request_id"] == request["request_id"]
    assert send(team.database, another)["total"] == 0
    for name in ("reader", "builder"):
        assert team.in_force(name, request_id=stored["request_id"]) == (1, [stored])
    assert vars(team.database) == before


def test_instance_without_the_operation_keeps_the_others(team, monkeypatch):
    """Uma instância declarada pela 0.7.0: tem a revisão, mas ainda não tem a leitura."""
    database = team.database
    kept = team.approved(at_second(0))
    to_approve, to_refuse = team.submit("builder"), team.submit("builder")
    database.has_list = False

    # Regra 7: depois do tipo e do tenant da instância e antes de tudo o que é do pedido.
    request = team.list_request()
    team.refuses(UNDECLARED, request)
    assert_refused(UNDECLARED, database, request, "login-unknown")
    assert_refused(UNDECLARED, database, team.list_request(tenant_id="outra-empresa"))
    for declared, reason in (
        (InstanceDeclaration(ORGANIZATION, TENANT), "memory.instance.kind-mismatch"),
        (InstanceDeclaration(TEAM, "outra-empresa"), "memory.instance.tenant-mismatch"),
    ):
        database.declaration, before = declared, database.declaration
        assert_refused(reason, database, request)
        database.declaration = before

    # As outras nove respondem, e nem perguntam pela leitura.
    def not_asked(self):
        raise AssertionError("esta operação não depende da leitura")

    sender = team.senders["builder"]
    written = team.write("leadership")
    others = {
        "identity.check": ("identificado", sender.check()),
        "memory.submit": ("recebido", sender.submit(request_id=request_id(6000))),
        "catalog.read": ("lido", sender.check(operation="catalog.read")),
        "review.list": ("listado", team.ask("architect", "review.list", scope="team")),
        "review.read": (
            "lido",
            team.ask("architect", "review.read", request_hash=request_hash(kept)),
        ),
        "review.approve": ("aprovado", team.approval("architect", to_approve)),
        "review.refuse": ("recusado", team.refusal("architect", to_refuse)),
        "memory.write": ("gravado", written),
        "profile.change": ("atualizado", team.change("leadership", "maintainer", "reader")),
    }
    assert (*others, "memory.list") == OPERATIONS
    database.now = at_second(10)
    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, "has_list", not_asked)
        for operation, (result, other) in others.items():
            assert send(database, other)["result"] == result, operation
    team.refuses(UNDECLARED, request)

    # Com `declare` de novo, a lista traz também o que foi aprovado antes dele.
    database.has_list = True
    same_second = sorted((to_approve, written), key=request_hash)
    assert team.in_force() == (3, [*same_second, kept])
