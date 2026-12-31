"""Team identity v1 (RM-121 F3 of orkastery). Deterministic contract, no storage or authority grant.

Who sends a memory to the Team instance, and from which machine: the declaration signed by the
machine, the registration made by the operator and the identified request. The reference is
`docs/referencia/contratos/identidade-do-time-rm121.md` of orkastery, completed by
`catalogo-do-time-rm121.md` for `catalog.read`, by `revisao-do-time-rm121.md` for the six
operations of the review (F5) and by `leitura-do-time-rm121.md` for `memory.list` (F6a). The
corpora `team-identity-v1.json` and `team-catalog-v1.json`, in `tests/fixtures`, are shared byte
for byte with the `ork`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from typing import Annotated, Any, Literal, Union

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AfterValidator, Field, TypeAdapter, ValidationError, model_validator

from orkmind.core.company_brain import Identifier, canonical, digest
from orkmind.core.team_memory import Closed

CONTRACT_ID = "orkmind.team-identity/v1"
MACHINE_SCHEMA = "orkmind.team-identity-machine/v1"
REGISTRATION_SCHEMA = "orkmind.team-identity-registration/v1"
REQUEST_SCHEMA = "orkmind.team-identity-request/v1"
MANDATORY_SCHEMA = "orkmind.team-memory-mandatory/v1"

# Every `memory.identity.*` refusal of the contract: the registration ones, then the request ones.
REFUSALS = (
    "memory.identity.registration-invalid",
    "memory.identity.evidence-mismatch",
    "memory.identity.machine-conflict",
    "memory.identity.request-invalid",
    "memory.identity.person-missing",
    "memory.identity.machine-missing",
    "memory.identity.signature-missing",
    "memory.identity.operation-unsupported",
    "memory.identity.person-unknown",
    "memory.identity.person-mismatch",
    "memory.identity.machine-unknown",
    "memory.identity.machine-revoked",
    "memory.identity.signature-invalid",
    "memory.identity.request-conflict",
    "memory.identity.author-mismatch",
    "memory.identity.profile-mismatch",
)

# The refusals that only the operations of the review have, in the order of their contract.
REVIEW_REFUSALS = (
    "memory.access.profile-forbidden",
    "memory.review.request-unknown",
    "memory.review.already-decided",
    "memory.review.request-invalid",
    "memory.review.record-exists",
    "memory.review.merge-required",
    "memory.review.evidence-mismatch",
    "memory.member.unknown",
)

# The operations the instance answers. Any other is `memory.identity.operation-unsupported`.
OPERATIONS = (
    "identity.check",
    "memory.submit",
    "catalog.read",
    "review.list",
    "review.read",
    "review.approve",
    "review.refuse",
    "memory.write",
    "profile.change",
)

MAX_INPUT_BYTES = 262_144
# The document itself is the first level.
MAX_DEPTH = 32
MAX_SAFE_INTEGER = 9007199254740991
# SPKI DER of an Ed25519 key: these 12 bytes, then the 32 of the key.
SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")

# The patterns use `[0-9]`: in Pydantic, `\d` also accepts digits outside ASCII.
_HOST = r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[1-9][0-9]{0,4})?"
_NAME = r"[A-Za-z0-9._-]+"
_ID = r"[1-9][0-9]{0,15}"


def _safe_account(person_id: str) -> str:
    # The pattern accepts 16 digits, and the account id only goes up to the largest safe integer.
    if int(person_id.rpartition("/")[2]) > MAX_SAFE_INTEGER:
        raise ValueError("account id above the largest safe integer")
    return person_id


def _not_blank(reason: str) -> str:
    if not reason.strip():
        raise ValueError("reason with only spaces")
    return reason


def _no_repeats(values: list[str]) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError("repeated value")
    return values


Forge = Literal["github", "gitlab"]
Host = Annotated[str, Field(min_length=1, max_length=160, pattern=rf"^{_HOST}$")]
# The id of a comment, or the number of a pull request.
ForgeNumber = Annotated[int, Field(ge=1, le=MAX_SAFE_INTEGER)]
PersonId = Annotated[
    str,
    Field(min_length=1, max_length=160, pattern=rf"^(github|gitlab):{_HOST}/{_ID}$"),
    AfterValidator(_safe_account),
]
MachineId = Annotated[str, Field(pattern=r"^ed25519:[0-9a-f]{64}$")]
PublicKey = Annotated[
    str, Field(pattern=r"^MCowBQYDK2VwAyEA[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$")
]
Signature = Annotated[str, Field(pattern=r"^[A-Za-z0-9+/]{85}[AQgw]==$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
UtcTime = Annotated[
    str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
]
RequestId = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
]


class Machine(Closed):
    schema_: Literal["orkmind.team-identity-machine/v1"] = Field(alias="schema")
    tenant_id: Identifier
    person_id: PersonId
    machine_id: MachineId
    public_key: PublicKey
    issued_at: UtcTime
    signature: Signature

    @model_validator(mode="after")
    def _id_of_the_key(self) -> Machine:
        if self.machine_id != machine_id_of(self.public_key):
            raise ValueError("machine_id of another key")
        return self


class Evidence(Closed):
    forge: Forge
    host: Host
    id: ForgeNumber
    endpoint: Annotated[
        str,
        Field(
            min_length=1,
            max_length=1000,
            pattern=(
                rf"^(repos/{_NAME}/{_NAME}/issues/comments/{_ID}"
                rf"|projects/{_NAME}(%2F{_NAME})+/issues/{_ID}/notes/{_ID})$"
            ),
        ),
    ]
    sha256: Sha256


class Registration(Closed):
    schema_: Literal["orkmind.team-identity-registration/v1"] = Field(alias="schema")
    machine: Machine
    evidence: Evidence


class _Request(Closed):
    schema_: Literal["orkmind.team-identity-request/v1"] = Field(alias="schema")
    request_id: RequestId
    tenant_id: Identifier
    team_id: Identifier
    person_id: PersonId
    machine_id: MachineId
    created_at: UtcTime
    signature: Signature


class IdentityCheck(_Request):
    operation: Literal["identity.check"]
    payload: None


class MemorySubmit(_Request):
    operation: Literal["memory.submit"]
    # Only an object here: the record has its own refusals, checked with the instance catalog.
    payload: dict[str, Any]


class CatalogRead(_Request):
    operation: Literal["catalog.read"]
    payload: None


# The merge of the pull request of a mandatory memory, read in the forge by who approves it.
class MergeEvidence(Closed):
    forge: Forge
    host: Host
    id: ForgeNumber
    endpoint: Annotated[
        str,
        Field(
            min_length=1,
            max_length=1000,
            pattern=(
                rf"^(repos/{_NAME}/{_NAME}/pulls/{_ID}"
                rf"|projects/{_NAME}(%2F{_NAME})+/merge_requests/{_ID})$"
            ),
        ),
    ]
    commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    merged_by: PersonId
    sha256: Sha256


class ListScope(Closed):
    scope: Literal["team", "own"]


class CitedRequest(Closed):
    request_hash: Sha256


class Approval(CitedRequest):
    evidence: MergeEvidence | None


class Refusal(CitedRequest):
    reason: Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_not_blank)]


class NewProfile(Closed):
    person_id: PersonId
    profile: Literal["reader", "builder", "maintainer", "architect", "leadership"]


class ListedImportances(Closed):
    importance: Annotated[
        list[Literal["low", "medium", "important", "mandatory"]],
        Field(min_length=1, max_length=4, json_schema_extra={"uniqueItems": True}),
        AfterValidator(_no_repeats),
    ]


class ReviewList(_Request):
    operation: Literal["review.list"]
    payload: ListScope


class ReviewRead(_Request):
    operation: Literal["review.read"]
    payload: CitedRequest


class ReviewApprove(_Request):
    operation: Literal["review.approve"]
    payload: Approval


class ReviewRefuse(_Request):
    operation: Literal["review.refuse"]
    payload: Refusal


class MemoryWrite(_Request):
    operation: Literal["memory.write"]
    # Only an object here, as in `memory.submit`.
    payload: dict[str, Any]


class ProfileChange(_Request):
    operation: Literal["profile.change"]
    payload: NewProfile


# Only the form for now: until it is in `OPERATIONS`, `read_request` refuses it as unsupported.
class MemoryList(_Request):
    operation: Literal["memory.list"]
    payload: ListedImportances


AnyRequest = Union[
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
]

MACHINE_ADAPTER: TypeAdapter[Any] = TypeAdapter(Machine)
REGISTRATION_ADAPTER: TypeAdapter[Any] = TypeAdapter(Registration)
REQUEST_ADAPTER: TypeAdapter[Any] = TypeAdapter(
    Annotated[AnyRequest, Field(discriminator="operation")]
)
ADAPTER: TypeAdapter[Any] = TypeAdapter(Union[Machine, Registration, AnyRequest])


def identity_contract_schema() -> dict[str, Any]:
    """The JSON Schema written to `src/orkmind/contracts/team-identity.v1.json`.

    Top-level keys sorted.
    """
    schema = ADAPTER.json_schema()
    schema.update(
        {
            "$id": CONTRACT_ID,
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "x-semantic-validation": (
                "team_identity.Machine and PersonId; RM-121 F3. Refusal.reason; RM-121 F5"
            ),
        }
    )
    return dict(sorted(schema.items()))


def machine_id_of(public_key: str) -> str:
    """`ed25519:` and the SHA-256 of the SPKI DER bytes of `public_key`."""
    return "ed25519:" + hashlib.sha256(base64.b64decode(public_key, validate=True)).hexdigest()


def _unsigned(document: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key != "signature"}


def signed_text(document: dict[str, Any]) -> bytes:
    """What the machine signs: the contract, a line break and the document without `signature`."""
    return f"{CONTRACT_ID}\n{canonical(_unsigned(document))}".encode()


def request_hash(request: dict[str, Any]) -> str:
    """The digest of the request without `signature` and without the contract line."""
    return digest(_unsigned(request))


def mandatory_document(request: dict[str, Any]) -> dict[str, Any]:
    """The document of the pull request of a mandatory memory, from its `memory.submit`.

    The evidence of the merge has its digest. Every orkastery user of the company reads it, so it
    has no content, author, record id or `request_id`.
    """
    fields = ("tenant_id", "team_id", "title", "importance", "context", "layer_tags")
    return {
        "schema": MANDATORY_SCHEMA,
        **{field: request["payload"][field] for field in fields},
        "request_hash": request_hash(request),
    }


def signature_matches(document: dict[str, Any], public_key: str) -> bool:
    """Whether `signature` is the Ed25519 signature of the document by `public_key`.

    The key is an argument because a request is checked with the registered key.
    """
    try:
        key = base64.b64decode(public_key, validate=True)
        if not key.startswith(SPKI_PREFIX):
            return False
        Ed25519PublicKey.from_public_bytes(key[len(SPKI_PREFIX) :]).verify(
            base64.b64decode(document["signature"], validate=True), signed_text(document)
        )
    except (InvalidSignature, ValueError):
        return False
    return True


def _finite(number: str) -> float:
    value = float(number)
    if math.isinf(value):  # `1e999` is valid JSON, but `canonical` cannot write it back.
        raise ValueError("number out of range")
    return value


def _no_constant(name: str) -> None:
    raise ValueError("NaN and Infinity are not JSON")


def _read_object(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in `raw`, or None when there is none that can be read."""
    if len(raw) > MAX_INPUT_BYTES:
        return None
    try:
        # Decoded here because `json.loads` guesses UTF-16 and UTF-32 when it gets bytes.
        value = json.loads(raw.decode("utf-8"), parse_float=_finite, parse_constant=_no_constant)
    except (ValueError, RecursionError):  # ValueError includes an integer with too many digits.
        return None
    return value if isinstance(value, dict) else None


# After `json.loads`, a valid pair is one character: any surrogate left has no pair.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _storable(document: dict[str, Any]) -> bool:
    """Whether the nesting is within the limit and no text has U+0000 or a lone surrogate.

    Not recursive, because the nesting is chosen by who sends the document.
    """
    pending: list[tuple[Any, int]] = [(document, 1)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, str):
            if _UNSTORABLE.search(value):
                return False
        elif isinstance(value, (dict, list)):
            if depth > MAX_DEPTH:
                return False
            if isinstance(value, dict):
                pending.extend((key, depth + 1) for key in value)
                value = value.values()
            pending.extend((item, depth + 1) for item in value)
    return True


def _well_formed(adapter: TypeAdapter[Any], document: dict[str, Any]) -> bool:
    if not _storable(document):
        return False
    try:
        adapter.validate_python(document)
    except ValidationError:
        return False
    return True


def read_registration(raw: bytes) -> dict[str, Any]:
    """The registration in `raw`, or ValueError(<reason>): rule 1 of `add-machine`.

    Uses only the bytes. The signature and the evidence are checked later, with the instance.
    """
    registration = _read_object(raw)
    if registration is None or not _well_formed(REGISTRATION_ADAPTER, registration):
        raise ValueError("memory.identity.registration-invalid")
    return registration


def read_request(raw: bytes) -> dict[str, Any]:
    """The request in `raw`, or ValueError(<reason>): rules 1 to 6 of the request, in order.

    Uses only the bytes. The first rule that fails decides the reason, so the refusal names the
    missing person, machine or signature before the rest of the form.
    """
    request = _read_object(raw)
    if request is None or request.get("schema") != REQUEST_SCHEMA:
        raise ValueError("memory.identity.request-invalid")
    for field, reason in (
        ("person_id", "memory.identity.person-missing"),
        ("machine_id", "memory.identity.machine-missing"),
        ("signature", "memory.identity.signature-missing"),
    ):
        if request.get(field) in (None, ""):
            raise ValueError(reason)
    operation = request.get("operation")
    if isinstance(operation, str) and operation not in OPERATIONS:
        raise ValueError("memory.identity.operation-unsupported")
    if not _well_formed(REQUEST_ADAPTER, request):
        raise ValueError("memory.identity.request-invalid")
    return request
