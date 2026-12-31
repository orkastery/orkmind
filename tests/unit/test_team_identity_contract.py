"""RM-121 F3 (orkastery): o contrato orkmind.team-identity/v1.

Forma dos três documentos, `machine_id`, assinatura Ed25519 e hash do pedido, com o corpus do `ork`.
"""

import base64
import copy
import hashlib
import itertools
import json
from pathlib import Path
from typing import get_args

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from orkmind.core.company_brain import digest
from orkmind.core.team_identity import (
    ADAPTER,
    MACHINE_ADAPTER,
    MAX_INPUT_BYTES,
    OPERATIONS,
    REFUSALS,
    REGISTRATION_ADAPTER,
    REQUEST_ADAPTER,
    REVIEW_REFUSALS,
    CatalogRead,
    IdentityCheck,
    MemoryList,
    MemorySubmit,
    MemoryWrite,
    ProfileChange,
    ReviewApprove,
    ReviewList,
    ReviewRead,
    ReviewRefuse,
    identity_contract_schema,
    machine_id_of,
    read_registration,
    read_request,
    request_hash,
    signature_matches,
    signed_text,
)
from orkmind.core.team_memory import IMPORTANCES, PROFILES

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/team-identity-v1.json"
CORPUS = json.loads(FIXTURE.read_text(encoding="utf-8"))
# sha256 de core/test/fixtures/team-identity-v1.json do orkastery (commit 8408463d2):
# o corpus é comum.
ORK_CORPUS_SHA256 = "26d1eafcfeecf8c47eede873723afb4ea814787c6ca994507ceca4e513ec72b6"

REGISTRATION = CORPUS["examples"]["registration"]
MACHINE = REGISTRATION["machine"]
CHECK = CORPUS["examples"]["identity_check"]
SUBMIT = CORPUS["examples"]["memory_submit"]
SIGNED = {"machine": MACHINE, "identity_check": CHECK, "memory_submit": SUBMIT}
DOCUMENTS = {
    "machine": (MACHINE_ADAPTER, MACHINE),
    "registration": (REGISTRATION_ADAPTER, REGISTRATION),
    "identity_check": (REQUEST_ADAPTER, CHECK),
    "memory_submit": (REQUEST_ADAPTER, SUBMIT),
}
# Os hashes escritos na página do contrato.
REQUEST_HASHES = {
    "identity_check": "8cc23c1327eb1ec12b2ad02958cff8132311817c917ac8c0851172fca2c07b4f",
    "memory_submit": "fded90c8e5a1b4bc47bb1b11cf43e8398b87b0ea885e5beda8ed4d578aa38d6a",
}

REVIEWED_HASH = "5b43ba8a98cc51ed11f81947f4fab256c299992fcf0e6b2187d48f28f8cd0348"
# A evidência do exemplo de aprovação da página da revisão.
MERGE = {
    "forge": "github",
    "host": "github.com",
    "id": 42,
    "endpoint": "repos/empresa-exemplo/rede/pulls/42",
    "commit": "1f0e2d3c4b5a69788796a5b4c3d2e1f001234567",
    "merged_by": "github:github.com/9000000000000002",
    "sha256": "5c35709a89a26610377502c5f4f2da922bec2e61d7a1cd47c351bb31311a4505",
}
# As seis operações da revisão, na ordem do contrato, com um payload válido de cada uma.
REVIEW_PAYLOADS = {
    "review.list": {"scope": "team"},
    "review.read": {"request_hash": REVIEWED_HASH},
    "review.approve": {"request_hash": REVIEWED_HASH, "evidence": MERGE},
    "review.refuse": {"request_hash": REVIEWED_HASH, "reason": "Já existe uma memória igual."},
    "memory.write": SUBMIT["payload"],
    "profile.change": {"person_id": CHECK["person_id"], "profile": "architect"},
}


def conforms(adapter, value):
    try:
        adapter.validate_python(value)
    except ValidationError:
        return False
    return True


def paths(value, prefix=()):
    """O caminho de cada valor simples do documento, menos o da assinatura."""
    if isinstance(value, (dict, list)) and value:
        items = value.items() if isinstance(value, dict) else enumerate(value)
        return [path for key, item in items for path in paths(item, (*prefix, key))]
    return [] if prefix == ("signature",) else [prefix]


def changed(document, path):
    copied = copy.deepcopy(document)
    target = copied
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = f"{target[path[-1]]}x"
    return copied


def test_fixture_is_the_ork_corpus():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == ORK_CORPUS_SHA256
    assert {c["reason"] for c in CORPUS["cases"]} - {None} <= set(REFUSALS)


def test_signed_examples_of_the_contract():
    key = MACHINE["public_key"]
    assert machine_id_of(key) == MACHINE["machine_id"]
    assert REGISTRATION["evidence"]["sha256"] == digest(MACHINE)
    assert {name: request_hash(SIGNED[name]) for name in REQUEST_HASHES} == REQUEST_HASHES
    for document in SIGNED.values():
        before = copy.deepcopy(document)
        assert document["machine_id"] == machine_id_of(key)
        assert signature_matches(document, key)
        assert document == before
        signed_fields = paths(document)
        assert {path[0] for path in signed_fields} == set(document) - {"signature"}
        for path in signed_fields:
            assert not signature_matches(changed(document, path), key), path
        # Um campo a mais ou a menos também muda o texto assinado.
        assert not signature_matches({**document, "extra": None}, key)
        without_tenant = {k: v for k, v in document.items() if k != "tenant_id"}
        assert not signature_matches(without_tenant, key)
    assert not signature_matches({**CHECK, "signature": SUBMIT["signature"]}, key)


def test_signed_text_is_the_one_of_the_contract():
    first, second = signed_text(CHECK).decode().split("\n")
    assert first == "orkmind.team-identity/v1"
    assert second.startswith('{"created_at":"2026-12-28T12:05:00Z","machine_id":"ed25519:06e3fd8f')
    assert json.loads(second) == {k: v for k, v in CHECK.items() if k != "signature"}
    # A ordem dos campos recebidos não muda o texto, e o que não é ASCII vai em UTF-8.
    assert signed_text(dict(reversed(SUBMIT.items()))) == signed_text(SUBMIT)
    assert "publicação".encode() in signed_text(SUBMIT)


def test_signature_of_another_key_does_not_match():
    private = Ed25519PrivateKey.generate()
    spki = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    key = base64.b64encode(spki).decode()
    signature = base64.b64encode(private.sign(signed_text(CHECK))).decode()
    assert signature_matches({**CHECK, "signature": signature}, key)
    assert not signature_matches({**CHECK, "signature": signature}, MACHINE["public_key"])
    assert not signature_matches(CHECK, key)


@pytest.mark.parametrize("signature", ["", "x", "é", "AAAA", CHECK["signature"][:-2]])
def test_malformed_signature_does_not_match(signature):
    assert not signature_matches({**CHECK, "signature": signature}, MACHINE["public_key"])


@pytest.mark.parametrize("key", ["", "x", "é", "AAAA", MACHINE["public_key"][:-4]])
def test_malformed_key_does_not_match(key):
    assert not signature_matches(CHECK, key)


def test_documents_are_closed():
    text = (ROOT / "src/orkmind/contracts/team-identity.v1.json").read_text(encoding="utf-8")
    stored = json.loads(text)
    assert text == json.dumps(identity_contract_schema(), indent=2, ensure_ascii=False) + "\n"
    assert stored["$id"] == "orkmind.team-identity/v1"
    assert set(stored["$defs"]) == {
        "Approval",
        "CatalogRead",
        "CitedRequest",
        "Evidence",
        "IdentityCheck",
        "ListScope",
        "ListedImportances",
        "Machine",
        "MemoryList",
        "MemorySubmit",
        "MemoryWrite",
        "MergeEvidence",
        "NewProfile",
        "ProfileChange",
        "Refusal",
        "Registration",
        "ReviewApprove",
        "ReviewList",
        "ReviewRead",
        "ReviewRefuse",
    }
    for definition in stored["$defs"].values():
        assert definition["additionalProperties"] is False
        assert set(definition["required"]) == set(definition["properties"])
    for adapter, document in DOCUMENTS.values():
        assert conforms(adapter, document) and conforms(ADAPTER, document)
        assert not conforms(adapter, {**document, "extra": None})
        for field in document:
            assert not conforms(adapter, {k: v for k, v in document.items() if k != field}), field
    for part in ("machine", "evidence"):
        value = REGISTRATION[part]
        assert not conforms(REGISTRATION_ADAPTER, {**REGISTRATION, part: {**value, "extra": None}})
        for field in value:
            shorter = {k: v for k, v in value.items() if k != field}
            assert not conforms(REGISTRATION_ADAPTER, {**REGISTRATION, part: shorter}), field


@pytest.mark.parametrize(
    ("person_id", "valid"),
    [
        ("github:github.com/1", True),
        ("gitlab:gitlab.example.com:8443/42", True),
        ("github:github.com/9007199254740991", True),
        ("github:github.com/9007199254740992", False),
        ("github:github.com/9999999999999999", False),
        ("github:github.com/10000000000000000", False),
        ("github:github.com/0", False),
        ("github:github.com/01", False),
        ("github:github.com/pessoa", False),
        ("github:github.com/٤٢", False),
        ("github:github.com/42\n", False),
        ("github:GitHub.com/42", False),
        ("bitbucket:bitbucket.org/42", False),
        (f"github:{'a' * 150}/42", True),
        (f"github:{'a' * 151}/42", False),
        (42, False),
    ],
)
def test_person_id(person_id, valid):
    assert conforms(MACHINE_ADAPTER, {**MACHINE, "person_id": person_id}) is valid
    assert conforms(REQUEST_ADAPTER, {**CHECK, "person_id": person_id}) is valid


@pytest.mark.parametrize(
    ("number", "valid"),
    [
        (1, True),
        (9007199254740991, True),
        (9007199254740992, False),
        (0, False),
        (-1, False),
        (True, False),
        (1001.0, False),
        ("1001", False),
    ],
)
def test_evidence_id(number, valid):
    evidence = {**REGISTRATION["evidence"], "id": number}
    assert conforms(REGISTRATION_ADAPTER, {**REGISTRATION, "evidence": evidence}) is valid


@pytest.mark.parametrize(
    "time",
    [
        "2026-12-28",
        "2026-12-28T12:00:00",
        "2026-12-28T12:00:00.000Z",
        "2026-12-28T12:00:00+00:00",
        "2026-12-28 12:00:00Z",
        "2026-12-28T12:00:00z",
        "2026-12-28T12:00:00Z\n",
        "٢٠٢٦-12-28T12:00:00Z",
        "",
        None,
        1798459200,
    ],
)
def test_time_outside_the_format_is_refused(time):
    assert not conforms(MACHINE_ADAPTER, {**MACHINE, "issued_at": time})
    assert not conforms(REQUEST_ADAPTER, {**CHECK, "created_at": time})


def test_machine_id_is_the_one_of_the_key():
    other = "ed25519:" + "0" * 64
    assert not conforms(MACHINE_ADAPTER, {**MACHINE, "machine_id": other})
    # O pedido não traz a chave: ali só a forma pode ser conferida.
    assert conforms(REQUEST_ADAPTER, {**CHECK, "machine_id": other})


@pytest.mark.parametrize(
    "change",
    [
        {"operation": "memory.submit"},
        {"operation": "memory.approve"},
        {"operation": ["identity.check"]},
        {"payload": {}},
        {"schema": "orkmind.team-identity-request/v2"},
    ],
    ids=json.dumps,
)
def test_identity_check_outside_the_contract_is_refused(change):
    assert not conforms(REQUEST_ADAPTER, {**CHECK, **change})


@pytest.mark.parametrize("payload", [None, [], "x"], ids=json.dumps)
def test_memory_submit_requires_an_object(payload):
    assert not conforms(REQUEST_ADAPTER, {**SUBMIT, "payload": payload})
    # O conteúdo do registro tem recusas próprias e não é conferido aqui.
    assert conforms(REQUEST_ADAPTER, {**SUBMIT, "payload": {"any": 1}})


FORM_REFUSALS = {
    "memory.identity.registration-invalid",
    "memory.identity.request-invalid",
    "memory.identity.person-missing",
    "memory.identity.machine-missing",
    "memory.identity.signature-missing",
    "memory.identity.operation-unsupported",
}


def raw_of(document, **fields):
    """O documento em bytes. Cada valor de `fields` entra como texto JSON, sem conferência."""
    text = json.dumps({**document, **{name: f"<{name}>" for name in fields}}, ensure_ascii=False)
    for name, value in fields.items():
        text = text.replace(f'"<{name}>"', value)
    return text.encode()


def without(document, *fields):
    return {k: v for k, v in document.items() if k not in fields}


def nested(levels):
    return "[" * levels + "]" * levels


def padded(document, size):
    return raw_of(document).ljust(size)


# Entrada que não é um objeto JSON legível, igual para os dois leitores: (nome, bytes).
def unreadable(document, field):
    return [
        ("empty", b""),
        ("not JSON", b"{"),
        ("two documents", raw_of(document) * 2),
        ("null", b"null"),
        ("text", b'"x"'),
        ("list", b"[" + raw_of(document) + b"]"),
        ("NaN", raw_of(document, **{field: "NaN"})),
        ("Infinity", raw_of(document, **{field: "Infinity"})),
        ("-Infinity", raw_of(document, **{field: '{"x": -Infinity}'})),
        ("1e999", raw_of(document, **{field: '{"x": 1e999}'})),
        ("-1e999", raw_of(document, **{field: '{"x": -1e999}'})),
        ("integer with 5,000 digits", raw_of(document, **{field: '{"x": ' + "9" * 5000 + "}"})),
        ("60,000 levels", raw_of(document, **{field: nested(60_000)})),
        ("60,000 levels never closed", b"[" * 60_000),
        ("invalid UTF-8", raw_of(document, **{field: '"@"'}).replace(b"@", b"\xff")),
        ("surrogate in UTF-8", raw_of(document, **{field: '"@"'}).replace(b"@", b"\xed\xa0\x80")),
        ("UTF-16", raw_of(document).decode().encode("utf-16")),
        ("byte order mark", b"\xef\xbb\xbf" + raw_of(document)),
        ("one byte above the limit", padded(document, 262_145)),
    ]


# Objeto JSON legível que não pode ser guardado, também igual para os dois leitores.
def unstorable(document, field):
    texts = [
        ("33 levels", '{"x": ' + nested(31) + "}"),
        ("300 levels", '{"x": ' + nested(300) + "}"),
        ("U+0000 in a value", '{"x": "a\\u0000"}'),
        ("U+0000 in a key", '{"a\\u0000": 1}'),
        ("lone surrogate in a value", '{"x": ["\\ud83d"]}'),
        ("lone surrogate in a key", '{"x": [{"\\ude42": 1}]}'),
        ("surrogates in the wrong order", '{"x": "\\ude42\\ud83d"}'),
    ]
    return [(name, raw_of(document, **{field: text})) for name, text in texts]


REQUEST_INVALID = "memory.identity.request-invalid"
REGISTRATION_INVALID = "memory.identity.registration-invalid"
PERSON_MISSING = "memory.identity.person-missing"
UNSUPPORTED = "memory.identity.operation-unsupported"
NO_PERSON = without(SUBMIT, "person_id")

# (nome, leitor, bytes, motivo); sem motivo, o leitor devolve o documento.
FORM_CASES = [
    ("registration", read_registration, raw_of(REGISTRATION), None),
    ("identity check", read_request, raw_of(CHECK), None),
    ("memory submit", read_request, raw_of(SUBMIT), None),
    ("registration at the limit", read_registration, padded(REGISTRATION, 262_144), None),
    ("request at the limit", read_request, padded(SUBMIT, 262_144), None),
    ("32 levels", read_request, raw_of(SUBMIT, payload='{"x": ' + nested(30) + "}"), None),
    ("surrogate pair", read_request, raw_of(SUBMIT, payload='{"\\ud83d\\ude42": 1}'), None),
    *[
        (f"registration: {name}", read_registration, raw, REGISTRATION_INVALID)
        for name, raw in unreadable(REGISTRATION, "evidence")
    ],
    *[
        (f"registration: {name}", read_registration, raw, REGISTRATION_INVALID)
        for name, raw in unstorable(REGISTRATION, "evidence")
    ],
    ("registration is a request", read_registration, raw_of(CHECK), REGISTRATION_INVALID),
    # Regra 1, inclusive quando a pessoa também falta.
    *[
        (f"request: {name}", read_request, raw, REQUEST_INVALID)
        for name, raw in unreadable(SUBMIT, "payload")
    ],
    *[
        (f"no person and {name}", read_request, raw, REQUEST_INVALID)
        for name, raw in unreadable(NO_PERSON, "payload")
    ],
    ("request is a registration", read_request, raw_of(REGISTRATION), REQUEST_INVALID),
    ("no schema or person", read_request, raw_of(without(NO_PERSON, "schema")), REQUEST_INVALID),
    ("schema as a list", read_request, raw_of(NO_PERSON, schema="[]"), REQUEST_INVALID),
    # Regras 2 a 4: o que falta vem antes do resto da forma.
    *[
        (f"{field} {name}", read_request, raw_of({**SUBMIT, **broken}, **{field: text}), reason)
        for field, reason, broken in [
            ("person_id", PERSON_MISSING, {"machine_id": "", "signature": ""}),
            ("machine_id", "memory.identity.machine-missing", {"signature": "", "operation": "x"}),
            ("signature", "memory.identity.signature-missing", {"operation": "x", "extra": 1}),
        ]
        for name, text in [("null", "null"), ("empty", '""')]
    ],
    *[
        (f"no person and {name}", read_request, raw, PERSON_MISSING)
        for name, raw in unstorable(NO_PERSON, "payload")
    ],
    # Um valor presente de outro tipo não é falta: cai na regra 6.
    ("person_id zero", read_request, raw_of(SUBMIT, person_id="0"), REQUEST_INVALID),
    ("person_id as a list", read_request, raw_of(SUBMIT, person_id="[]"), REQUEST_INVALID),
    ("person_id as U+0000", read_request, raw_of(SUBMIT, person_id='"\\u0000"'), REQUEST_INVALID),
    # Regra 5, antes da regra 6.
    *[
        (f"unknown operation and {name}", read_request, raw, UNSUPPORTED)
        for name, raw in unstorable({**SUBMIT, "operation": "memory.approve"}, "payload")
    ],
    ("empty operation", read_request, raw_of(SUBMIT, operation='""'), UNSUPPORTED),
    ("null operation", read_request, raw_of(SUBMIT, operation="null"), REQUEST_INVALID),
    # Regra 6.
    *[
        (f"request: {name}", read_request, raw, REQUEST_INVALID)
        for name, raw in unstorable(SUBMIT, "payload")
    ],
    # O corpus. Motivo de regra posterior só aparece com a instância: aqui a forma passa.
    *[
        (
            f"corpus: {case['name']}",
            read_registration if case["name"].startswith("registration") else read_request,
            json.dumps(case["value"], ensure_ascii=True).encode(),
            case["reason"] if case["reason"] in FORM_REFUSALS else None,
        )
        for case in CORPUS["cases"]
    ],
]


@pytest.mark.parametrize(
    ("reader", "raw", "reason"), [case[1:] for case in FORM_CASES], ids=[c[0] for c in FORM_CASES]
)
def test_form_rules_use_only_the_bytes(reader, raw, reason):
    if reason is None:
        assert reader(raw) == json.loads(raw)
        return
    with pytest.raises(Exception) as refused:
        reader(raw)
    # Só o código: nem outro tipo de erro, nem mensagem interna, nem trecho da entrada.
    assert type(refused.value) is ValueError
    assert refused.value.args == (reason,)
    assert refused.value.__context__ is None


def review_request(operation, payload):
    # A assinatura só tem a forma certa: aqui ela não é conferida.
    return {**CHECK, "operation": operation, "payload": payload}


def approval(**changes):
    return {"request_hash": REVIEWED_HASH, "evidence": {**MERGE, **changes}}


def refusal(reason):
    return {"request_hash": REVIEWED_HASH, "reason": reason}


GITLAB = {
    "forge": "gitlab",
    "host": "gitlab.example.com:8443",
    "id": 7,
    "endpoint": "projects/empresa%2Fgrupo%2Frede/merge_requests/7",
    "merged_by": "gitlab:gitlab.example.com:8443/9",
}
REVIEW_ACCEPTED = [
    *REVIEW_PAYLOADS.items(),
    ("review.list", {"scope": "own"}),
    ("review.approve", {"request_hash": REVIEWED_HASH, "evidence": None}),
    ("review.approve", approval(**GITLAB)),
    # Forja, host e número que não combinam têm a forma certa: a recusa é a da regra 25.
    ("review.approve", approval(forge="gitlab", host="outro.example.com", id=43)),
    *[("review.refuse", refusal(reason)) for reason in ["x", " x ", "é" * 500, "\U0001f642" * 500]],
    # O registro fica para a regra 20.
    ("memory.write", {}),
    ("memory.write", {"any": 1}),
    *[
        ("profile.change", {"person_id": CHECK["person_id"], "profile": profile})
        for profile in PROFILES
    ],
]
ABOVE_THE_LIMIT = "github:github.com/9007199254740992"
REVIEW_REFUSED = [
    *[
        (operation, payload)
        for operation in REVIEW_PAYLOADS
        for payload in [None, [], "x", 1, [REVIEW_PAYLOADS[operation]]]
    ],
    # Campo a mais e campo a menos; em `memory.write`, isso é do registro.
    *[
        (operation, wrong)
        for operation, payload in REVIEW_PAYLOADS.items()
        if operation != "memory.write"
        for wrong in [{**payload, "extra": None}, *(without(payload, name) for name in payload)]
    ],
    *[("review.list", {"scope": scope}) for scope in ["all", "Team", "", None, ["team"]]],
    *[
        (operation, {**REVIEW_PAYLOADS[operation], "request_hash": value})
        for operation in ["review.read", "review.approve", "review.refuse"]
        for value in [REVIEWED_HASH[1:], REVIEWED_HASH.upper(), REVIEWED_HASH + "\n", "", None]
    ],
    *[
        ("review.approve", {"request_hash": REVIEWED_HASH, "evidence": evidence})
        for evidence in [{}, [], "x", False, *(without(MERGE, name) for name in MERGE)]
    ],
    *[
        ("review.approve", approval(**{name: value}))
        for name, values in {
            "extra": [None],
            "forge": ["bitbucket", "GitHub", None],
            "host": ["GitHub.com", "", None],
            "id": [0, -1, 9007199254740992, "42", 42.0, True, None],
            "endpoint": [
                "repos/empresa-exemplo/rede/issues/comments/42",
                "projects/empresa%2Frede/issues/1/notes/42",
                "repos/empresa-exemplo/rede/pulls/42/",
                "repos/empresa-exemplo/rede/pulls/042",
                "projects/rede/merge_requests/42",
                "repos/empresa-exemplo/" + "r" * 1000 + "/pulls/42",
                None,
            ],
            "commit": [MERGE["commit"][1:], MERGE["commit"] + "0", MERGE["commit"].upper(), None],
            "merged_by": ["9000000000000002", ABOVE_THE_LIMIT, None],
            "sha256": [MERGE["sha256"][1:], None],
        }.items()
        for value in values
    ],
    *[
        ("review.refuse", refusal(reason))
        for reason in ["", " ", " \t\n ", "\u00a0\u2003", "é" * 501, 1, None]
    ],
    *[
        ("profile.change", {**REVIEW_PAYLOADS["profile.change"], name: value})
        for name, values in {
            "person_id": ["42", ABOVE_THE_LIMIT, "", None],
            "profile": ["admin", "Architect", "", None, ["architect"]],
        }.items()
        for value in values
    ],
]


def test_review_payloads_are_closed():
    for operation, payload in REVIEW_ACCEPTED:
        document = review_request(operation, payload)
        assert read_request(raw_of(document)) == document, (operation, payload)
        assert conforms(ADAPTER, document), (operation, payload)
    for operation, payload in REVIEW_REFUSED:
        document = review_request(operation, payload)
        with pytest.raises(ValueError) as refused:
            read_request(raw_of(document))
        assert refused.value.args == (REQUEST_INVALID,), (operation, payload)
        assert not conforms(ADAPTER, document), (operation, payload)
    # O pedido também é fechado, e o payload é o da operação dele.
    for operation, payload in REVIEW_PAYLOADS.items():
        document = review_request(operation, payload)
        assert not conforms(REQUEST_ADAPTER, {**document, "extra": None}), operation
        for field in document:
            assert not conforms(REQUEST_ADAPTER, without(document, field)), (operation, field)
        for other, another in REVIEW_PAYLOADS.items():
            if other != operation and operation != "memory.write":
                assert not conforms(REQUEST_ADAPTER, review_request(operation, another)), other


def test_memory_list_payload_is_closed():
    def request(payload):
        return {**CHECK, "operation": "memory.list", "payload": payload}

    def form_only(document):
        # D10: a forma já existe, mas a instância ainda não responde à operação.
        with pytest.raises(ValueError) as refused:
            read_request(raw_of(document))
        assert refused.value.args == (UNSUPPORTED,), document["payload"]
        return conforms(REQUEST_ADAPTER, document), conforms(ADAPTER, document)

    # De 1 a 4 importâncias, em qualquer ordem.
    accepted = [
        list(values) for size in range(1, 5) for values in itertools.permutations(IMPORTANCES, size)
    ]
    assert len(accepted) == 64
    for importance in accepted:
        assert form_only(request({"importance": importance})) == (True, True), importance
    refused_values = [
        [],
        ["mandatory", "mandatory"],
        ["low", "medium", "low"],
        [*IMPORTANCES, "low"],
        [*IMPORTANCES, "critical"],
        ["critical"],
        ["Mandatory"],
        ["mandatory", ""],
        [None],
        [1],
        [["mandatory"]],
        "mandatory",
        {"mandatory": True},
        None,
    ]
    refused_payloads = [
        *[{"importance": value} for value in refused_values],
        {"importance": ["mandatory"], "extra": None},
        {"importance": ["mandatory"], "scope": "team"},
        {},
        None,
        [],
        ["mandatory"],
        "mandatory",
    ]
    for payload in refused_payloads:
        assert form_only(request(payload)) == (False, False), payload
    # O pedido também é fechado.
    document = request({"importance": ["mandatory"]})
    assert not conforms(REQUEST_ADAPTER, {**document, "extra": None})
    for field in document:
        assert not conforms(REQUEST_ADAPTER, without(document, field)), field
    # Quem valida só pelo schema também sabe os limites e que os valores não se repetem.
    assert identity_contract_schema()["$defs"]["ListedImportances"]["properties"] == {
        "importance": {
            "items": {"enum": list(IMPORTANCES), "type": "string"},
            "maxItems": 4,
            "minItems": 1,
            "title": "Importance",
            "type": "array",
            "uniqueItems": True,
        }
    }


def test_review_refusals_are_the_new_ones_of_the_contract():
    # Na ordem das regras 16 a 19 e 23 a 26. As outras já existiam na F1 e na F3.
    assert REVIEW_REFUSALS == (
        "memory.access.profile-forbidden",
        "memory.review.request-unknown",
        "memory.review.already-decided",
        "memory.review.request-invalid",
        "memory.review.record-exists",
        "memory.review.merge-required",
        "memory.review.evidence-mismatch",
        "memory.member.unknown",
    )
    assert not set(REVIEW_REFUSALS) & set(REFUSALS)


def test_form_limits_and_operations_are_the_ones_of_the_contract():
    assert MAX_INPUT_BYTES == 262_144
    models = (
        IdentityCheck,
        MemorySubmit,
        CatalogRead,
        ReviewList,
        ReviewRead,
        ReviewApprove,
        ReviewRefuse,
        MemoryWrite,
        ProfileChange,
        MemoryList,
    )
    operations = [m.model_fields["operation"].annotation for m in models]
    in_the_schema = tuple(v for annotation in operations for v in get_args(annotation))
    answered = ("identity.check", "memory.submit", "catalog.read", *REVIEW_PAYLOADS)
    assert in_the_schema == (*answered, "memory.list")
    # A instância responde a todas, menos `memory.list`, que por enquanto só tem a forma (D10).
    assert OPERATIONS == answered
