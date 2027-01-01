"""RM-121 F6a (orkastery): `memory.list` com a instância em memória.

Ela não filtra por login: o que entra na lista e a recusa vêm da consulta e do serviço. O que o
próprio banco aplica fica em `tests/integration/test_team_list.py`.
"""

import copy
import hashlib
import itertools
import json
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from orkmind.cli import team_memory as commands
from orkmind.cli.main import cli
from orkmind.core import team_identity_access
from orkmind.core.company_brain import digest
from orkmind.core.team_identity import (
    OPERATIONS,
    machine_id_of,
    mandatory_document,
    request_hash,
    signed_text,
)
from orkmind.core.team_identity_access import operation_line
from orkmind.core.team_memory import IMPORTANCES, PROFILES
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from tests.unit.team_memory_in_memory import InMemoryTeamInstance
from tests.unit.test_team_identity_service import (
    MACHINE,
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
from tests.unit.test_team_review import (
    OTHER_TEAM,
    PEOPLE,
    REVIEWERS,
    SIGNATURE,
    UNKNOWN,
    Review,
    assert_corpus_case,
    merge_of,
    request_id,
)

UNDECLARED = "memory.instance.undeclared"

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/team-list-v1.json"
CORPUS = json.loads(FIXTURE.read_text(encoding="utf-8"))
# sha256 de core/test/fixtures/team-list-v1.json do orkastery: o corpus é comum.
ORK_CORPUS_SHA256 = "077b785afb7df77b1156e730ce2270ce124596e3e017c8c06eeb1ed9e7628928"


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


LIMIT = 1_048_576
# O maior conteúdo da F1 com o caractere que mais ocupa na resposta: 12 bytes cada um.
LARGEST = "\U0001f600" * 20_000


@pytest.mark.parametrize("line_break", ["\n", "\r\n"], ids=["one byte", "two bytes"])
def test_line_fits_the_limit_without_cutting_a_memory(team, monkeypatch, line_break):
    """Pelo comando `request`, com o limite de verdade, nos bytes que saem."""
    monkeypatch.setattr(team_identity_access.os, "linesep", line_break)
    monkeypatch.setattr(commands, "configured_tenant", lambda: TENANT)
    monkeypatch.setattr(commands, "team_connection", nullcontext)
    monkeypatch.setattr(
        commands,
        "PostgresRequestInstance",
        lambda _: team.database.connect(login_of(PEOPLE["reader"])),
    )
    request = team.list_request()

    def as_written(line):
        assert line.count(b"\n") == 1 and line.endswith(b"}\n")
        return line.replace(b"\n", line_break.encode())

    def output():
        """Quantos bytes o sistema escreve e a resposta que está neles."""
        result = CliRunner().invoke(cli, ["team-memory", "request"], input=json.dumps(request))
        assert (result.exit_code, result.stderr) == (0, "")
        return len(as_written(result.stdout_bytes)), json.loads(result.stdout_bytes)

    def size_with(answer, items):
        return len(as_written(operation_line(**{**answer, "items": items}).encode()))

    # Da mais nova para a mais antiga: quatro das maiores, a que muda de tamanho e uma pequena.
    small = team.approved(at_second(0), content="x")
    largest = [team.approved(at_second(10 + number), content=LARGEST) for number in range(4)]
    largest.reverse()

    def with_content(content):
        """Troca a quinta memória por outra que só difere no conteúdo."""
        if "memoria-ajustada" in team.database.records:
            team.database.remove_record("memoria-ajustada")
        return team.approved(at_second(5), id="memoria-ajustada", content=content)

    # Com espaço, vêm as seis.
    shortest = with_content("x")
    written, answer = output()
    whole = answer.pop("items")
    assert [item["request"] for item in whole] == [*largest, shortest, small]
    assert (answer["total"], written <= LIMIT) == (6, True)
    del answer["schema"]

    # Falta isto para que as cinco primeiras ocupem o limite inteiro.
    missing = LIMIT - size_with(answer, whole[:5])
    emojis, letters = divmod(missing, 12)
    exact = "x" + LARGEST[:emojis] + "x" * letters

    fifth = with_content(exact)
    written, answer = output()
    assert written == LIMIT
    assert [item["request"] for item in answer["items"]] == [*largest, fifth]
    assert answer["total"] == 6

    # Um byte a mais: ela não vem, nem a pequena depois dela, que caberia.
    with_content(exact + "x")
    written, answer = output()
    assert answer["items"] == whole[:4]
    assert answer["total"] == 6
    del answer["schema"]
    assert written == size_with(answer, whole[:4])
    assert size_with(answer, [*whole[:4], whole[5]]) <= LIMIT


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


# As regras 1 a 14, na ordem do contrato: (regra, o que está errado, motivo).
RULES = [
    (1, "schema", "memory.identity.request-invalid"),
    (2, "person missing", "memory.identity.person-missing"),
    (3, "machine missing", "memory.identity.machine-missing"),
    (4, "signature missing", "memory.identity.signature-missing"),
    (5, "operation", "memory.identity.operation-unsupported"),
    (6, "payload", "memory.identity.request-invalid"),
    (7, "undeclared", UNDECLARED),
    (7, "kind", "memory.instance.kind-mismatch"),
    (7, "instance tenant", "memory.instance.tenant-mismatch"),
    (7, "no list", UNDECLARED),
    (8, "request tenant", "memory.instance.tenant-mismatch"),
    (9, "no person", "memory.identity.person-unknown"),
    (10, "other person", "memory.identity.person-mismatch"),
    (11, "no machine", "memory.identity.machine-unknown"),
    (12, "revoked", "memory.identity.machine-revoked"),
    (13, "signature", "memory.identity.signature-invalid"),
    (14, "no membership", "memory.access.forbidden"),
]


@pytest.mark.parametrize(
    "first", range(len(RULES) + 1), ids=[*(f"{rule} {name}" for rule, name, _ in RULES), "none"]
)
def test_first_failing_rule_decides_the_refusal(team, monkeypatch, first):
    """Em cada caso, a regra e todas as seguintes que se aplicam falham ao mesmo tempo."""
    stored = team.approved(at_second(0))
    wrong = {name for _, name, _ in RULES[first:]}
    database, sender = team.database, team.senders["reader"]
    login, machine_id = login_of(sender.person_id), sender.machine["machine_id"]

    database.has_list = "no list" not in wrong
    kind = ORGANIZATION if "kind" in wrong else TEAM
    tenant = "outra-empresa" if "instance tenant" in wrong else TENANT
    database.declaration = None if "undeclared" in wrong else InstanceDeclaration(kind, tenant)
    if "no person" in wrong:
        del database.logins[login]
    elif "other person" in wrong:
        database.logins[login] = PEOPLE["builder"]
    if "no machine" in wrong:
        # Cadastrada, mas para outra pessoa.
        database.put_machine({**sender.machine, "person_id": PEOPLE["builder"]})
    if "revoked" in wrong:
        database.revoke_machine(machine_id)
    if "no membership" in wrong:
        database.revoke_member(sender.person_id, TEAM_ID)

    request = sender.check(
        operation="memory.forget" if "operation" in wrong else "memory.list",
        payload={"importance": [] if "payload" in wrong else list(IMPORTANCES)},
        tenant_id="empresa-do-pedido" if "request tenant" in wrong else TENANT,
    )
    if "signature" in wrong:
        request["created_at"] = "2026-12-28T23:59:59Z"
    for field, name in (
        ("person_id", "person missing"),
        ("machine_id", "machine missing"),
        ("signature", "signature missing"),
    ):
        if name in wrong:
            del request[field]
    if "schema" in wrong:
        request["schema"] = "orkmind.team-identity-request/v2"

    if first == len(RULES):
        answer = send(database, request, login)
        assert (answer["total"], answer["items"][0]["request"]) == (1, stored)
        return

    def not_read(self, *args):
        raise AssertionError("a recusa vem antes de ler qualquer memória")

    monkeypatch.setattr(InMemoryTeamInstance, "list_approved_memories", not_read)
    before = copy.deepcopy(vars(database))
    refused(RULES[first][2], send, database, request, login)
    assert vars(database) == before


def test_review_read_stays_as_it_was(team):
    """`memory.list` mostra a memória a todos. `review.read`, só ao autor e a quem revisa."""
    in_force = [
        team.written(at_second(30), "architect"),
        team.approved(at_second(20), "maintainer"),
        team.approved(at_second(10), "builder"),
    ]
    waiting, unwanted = team.submit("builder"), team.submit("maintainer")
    team.answers("recusado", team.refusal("architect", unwanted))

    def assert_reads(name, reviews=False):
        items = send(team.database, team.list_request(name))["items"]
        assert [item["request"] for item in items] == in_force, name
        for request in (*in_force, waiting, unwanted):
            if not reviews and request["person_id"] != PEOPLE[name]:
                refused(UNKNOWN, team.read, name, request)
                continue
            answer = team.read(name, request)
            assert answer["request"] == request
            if request in in_force:
                # O item da lista tem os mesmos campos desta resposta.
                item = items[in_force.index(request)]
                assert {field: answer[field] for field in item} == item

    for name in PROFILES:
        assert_reads(name, reviews=name in REVIEWERS)
    # O perfil é o de agora: quem passa a Leitor continua lendo só o que enviou.
    for name in ("builder", "architect"):
        team.database.add_member(PEOPLE[name], TEAM_ID, "reader")
        assert_reads(name)


def example_sender(person_id):
    """Quem assina os exemplos, com o par público da RFC 8032 que o corpus dá a essa pessoa."""
    key = next(key for key in CORPUS["keys"] if key["person_id"] == person_id)
    sender = Sender(person_id)
    sender._private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key["seed"]))
    assert key["machine_id"] == machine_id_of(key["public_key"])
    fields = {name: key[name] for name in ("person_id", "machine_id", "public_key")}
    sender.machine = {**MACHINE, **fields}
    return sender


def test_signed_examples_of_the_contract():
    """Tudo o que a página do contrato escreve sobre os exemplos dela, do envio à leitura."""
    example, response = CORPUS["examples"]["memory_list"], CORPUS["examples"]["list_response"]
    (item,) = response["items"]
    memory, decision = item["request"], item["decision"]
    people = (memory["person_id"], decision["person_id"], example["person_id"])
    author, approver, reader = map(example_sender, people)

    # As assinaturas, o texto assinado e os três hashes da tabela.
    for sender, request in ((author, memory), (reader, example)):
        assert sender.sign(request) == request
    contract, document = signed_text(example).decode().split("\n")
    assert contract == "orkmind.team-identity/v1"
    assert json.loads(document) == {k: v for k, v in example.items() if k != "signature"}
    assert (request_hash(example), request_hash(memory), digest(mandatory_document(memory))) == (
        "b61bd2e29e784a1e6ddadd3d4d00102ccbcb1a1e00da7ac5a0351b9fb359dacf",
        "7ab5f63aed872feec39a608166d6b064ed67131b620e0d4c84a5b8fd25664c8e",
        "5b0679f7d1593816da4785fe8090c40523cdfbb02a23cdef3d752f0428dd42a2",
    )
    assert decision["evidence"]["sha256"] == digest(mandatory_document(memory))

    database = team_database(author.machine, approver.machine, reader.machine)
    database.add_member(approver.person_id, TEAM_ID, "leadership")
    database.add_member(reader.person_id, TEAM_ID, "reader")

    def answer():
        return json.loads(operation_line("ok", **send(database, example)))

    # À espera, ela não aparece. Aprovada com o merge do exemplo, a resposta é a da página.
    database.now = item["received_at"]
    assert send(database, memory) == received(memory)
    assert answer() == {**response, "total": 0, "items": []}
    payload = {"request_hash": request_hash(memory), "evidence": decision["evidence"]}
    approval = approver.check(operation="review.approve", payload=payload, request_id=request_id(1))
    database.now = decision["decided_at"]
    assert send(database, approval) == received(approval, "aprovado")
    assert answer() == response

    # Outra lista válida, sem assinar de novo.
    before = copy.deepcopy(vars(database))
    for size in range(1, 5):
        for importance in itertools.permutations(IMPORTANCES, size):
            changed = {**example, "payload": {"importance": list(importance)}}
            if changed != example:
                assert_refused(SIGNATURE, database, changed)
    assert vars(database) == before


def test_corpus_is_the_same_as_in_the_ork():
    """Os bytes do `ork` e o que os casos cobrem: nenhum deixa de rodar sem aviso."""
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == ORK_CORPUS_SHA256
    assert CORPUS["instance"]["tenant_id"] == TENANT
    cases = CORPUS["cases"]
    assert len({case["name"] for case in cases}) == len(cases) == 29
    assert Counter(case["request"]["operation"] for case in cases) == {
        "memory.list": 28,
        "memory.search": 1,
    }
    # `None` são as respostas aceitas. As regras 7 e 10 dependem da conexão e ficam fora.
    assert Counter(case["response"].get("error") for case in cases) == {
        None: 13,
        "memory.identity.person-missing": 1,
        "memory.identity.machine-missing": 1,
        "memory.identity.signature-missing": 1,
        "memory.identity.operation-unsupported": 1,
        "memory.identity.request-invalid": 5,
        "memory.instance.tenant-mismatch": 1,
        "memory.identity.person-unknown": 1,
        "memory.identity.machine-unknown": 1,
        "memory.identity.machine-revoked": 1,
        SIGNATURE: 1,
        "memory.access.forbidden": 2,
    }
    # A leitura não grava nada.
    assert all(case["changes"] is None for case in cases)


@pytest.mark.parametrize("case", CORPUS["cases"], ids=lambda case: case["name"])
def test_cases_of_the_corpus(case):
    assert_corpus_case(case, CORPUS)
