"""Team identity v1 (RM-121 F3 of orkastery). Deterministic contract, no storage or authority grant.

Who sends a memory to the Team instance, and from which machine: the declaration signed by the
machine, the registration made by the operator and the identified request. The reference is
`docs/referencia/contratos/identidade-do-time-rm121.md` of orkastery; the corpus in
`tests/fixtures/team-identity-v1.json` is shared byte for byte with the `ork`.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Annotated, Any, Literal, Union

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AfterValidator, Field, TypeAdapter, model_validator

from orkmind.core.company_brain import Identifier, canonical, digest
from orkmind.core.team_memory import Closed

CONTRACT_ID = "orkmind.team-identity/v1"
MACHINE_SCHEMA = "orkmind.team-identity-machine/v1"
REGISTRATION_SCHEMA = "orkmind.team-identity-registration/v1"
REQUEST_SCHEMA = "orkmind.team-identity-request/v1"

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
    forge: Literal["github", "gitlab"]
    host: Annotated[str, Field(min_length=1, max_length=160, pattern=rf"^{_HOST}$")]
    id: Annotated[int, Field(ge=1, le=MAX_SAFE_INTEGER)]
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


MACHINE_ADAPTER: TypeAdapter[Any] = TypeAdapter(Machine)
REGISTRATION_ADAPTER: TypeAdapter[Any] = TypeAdapter(Registration)
REQUEST_ADAPTER: TypeAdapter[Any] = TypeAdapter(
    Annotated[Union[IdentityCheck, MemorySubmit], Field(discriminator="operation")]
)
ADAPTER: TypeAdapter[Any] = TypeAdapter(Union[Machine, Registration, IdentityCheck, MemorySubmit])


def identity_contract_schema() -> dict[str, Any]:
    """The JSON Schema written to `src/orkmind/contracts/team-identity.v1.json`.

    Top-level keys sorted.
    """
    schema = ADAPTER.json_schema()
    schema.update(
        {
            "$id": CONTRACT_ID,
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "x-semantic-validation": "team_identity.Machine and PersonId; RM-121 F3",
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
