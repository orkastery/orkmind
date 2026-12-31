"""Team identity access (RM-121 F3 to F6a of orkastery): signed requests and their machines.

The same rules serve the PostgreSQL instance and the in-memory one used by the tests. The person
comes from the login of the connection and has to be the one of the request. A request that is
received waits for a review and is not team memory: catalog and records stay as they were.
Architects and Leadership of the team read what waits and decide it, and an approved memory enters
the team together with the decision. They also write directly what is not mandatory. Anyone else
reads only what they sent. Leadership also changes the profile of the members of its team. The
memories in force are for every member of the team, with the proof of their approval.

Machines are registered and revoked only by who operates the instance.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from orkmind.core.company_brain import digest
from orkmind.core.team_identity import (
    MachineId,
    mandatory_document,
    request_hash,
    signature_matches,
)
from orkmind.core.team_memory import PROFILES, validate_record
from orkmind.core.team_memory_access import TEAM, DeclaredInstance, require_instance

OPERATION_SCHEMA = "orkmind.team-memory-operation/v1"
# The whole line of an answer, with its line break, as it is written. `catalog.read` is refused
# above it, `memory.list` brings only the first memories that fit, and the largest `review.list`
# and `review.read` are below it.
MAX_ANSWER_BYTES = 1_048_576
# How many requests `review.list` shows, and how many memories `memory.list` does at most. The
# total of each also counts the others.
MAX_LISTED = 50
# The profiles that decide what becomes memory of the team.
_REVIEWERS = ("architect", "leadership")
_MACHINE_ID: TypeAdapter[str] = TypeAdapter(MachineId)
# How the endpoint of a comment or of a pull request starts in each forge.
_ENDPOINT_ROOT = {"github": "repos/", "gitlab": "projects/"}


def operation_line(state: str, **fields: Any) -> str:
    """The whole answer of a command: one line of JSON, only in ASCII, with its line break."""
    return json.dumps({"schema": OPERATION_SCHEMA, "state": state, **fields}) + "\n"


def _written_bytes(line: str) -> int:
    """How many bytes `line` has in the output, where the system may write its break as two.

    `operation_line` is only ASCII: each character is one byte.
    """
    return len(line.removesuffix("\n")) + len(os.linesep)


def _of_the_forge(evidence: dict[str, Any], person_id: str) -> bool:
    """Whether the evidence is of the forge and host of the person, and its endpoint of its id."""
    endpoint: str = evidence["endpoint"]
    return (
        person_id.rpartition("/")[0] == f"{evidence['forge']}:{evidence['host']}"
        and endpoint.startswith(_ENDPOINT_ROOT[evidence["forge"]])
        and endpoint.rpartition("/")[2] == str(evidence["id"])
    )


@dataclass(frozen=True)
class RegisteredMachine:
    """What a request needs to know about a machine of the person."""

    public_key: str
    active: bool


class RequestInstance(DeclaredInstance, Protocol):
    """A Team instance seen through the connection of who sends. It answers; the service decides."""

    def active_person(self) -> str | None:
        """The active person bound to the login of the connection."""

    def active_profile(self, person_id: str, team_id: str) -> str | None:
        """The profile of the person's active membership in the team."""

    def machine(self, person_id: str, machine_id: str) -> RegisteredMachine | None:
        """The machine registered to this person, also when revoked. None if it is of another."""

    def list_catalog(self, tenant_id: str) -> list[dict[str, Any]]: ...

    def request_exists(self, request_id: str) -> bool:
        """Whether this id was already received, from any person."""

    def received_hash(self, person_id: str, request_id: str) -> str | None:
        """The `request_hash` stored with this id, or None when this person did not send it."""

    def store_request(self, request: dict[str, Any], request_hash: str) -> bool:
        """Store the whole signed request. False, writing nothing, when the id already exists."""


@dataclass(frozen=True)
class MemoryRequest:
    """A stored memory request, with the dates, the status and the decision as they are answered."""

    request_hash: str
    received_at: str
    status: str
    request: dict[str, Any]
    decision: dict[str, Any] | None


@dataclass(frozen=True)
class Decision:
    """What a signed request decides about a memory request. In `memory.write` they are the same."""

    request_id: str
    decision_request_id: str
    status: str
    person_id: str
    reason: str | None = None
    evidence: dict[str, Any] | None = None


class ReviewInstance(RequestInstance, Protocol):
    """A Team instance that also has the review, seen through the connection of who sends.

    `profile` is the one the service is deciding with. When the person no longer has it in the
    team, the two reads raise `memory.access.forbidden`: what they find depends on it.
    """

    def has_review(self) -> bool:
        """Whether `declare` already gave the review to this instance."""

    def review_transaction(self, request_id: str) -> AbstractContextManager[None]:
        """Everything a request reads and writes, or nothing when a refusal leaves the block.

        Two requests with the same id run one after the other.
        """

    def list_memory_requests(
        self, person_id: str, team_id: str, profile: str, scope: str
    ) -> tuple[int, list[MemoryRequest]]:
        """How many memory requests of the team are in the scope, and the first `MAX_LISTED`.

        `team` has the pending ones, oldest first. `own` has the ones of the person, newest first.
        The same date is decided by the `request_id`, in the same direction. Total and requests
        are of the same moment. The requests come without `payload.content`.
        """

    def find_memory_requests(
        self, person_id: str, team_id: str, profile: str, request_hash: str
    ) -> list[MemoryRequest]:
        """The memory requests of the team stored with this hash, oldest first.

        More than one only when someone stored a false hash without the service: at most one has
        the hash when it is calculated again.
        """

    def store_decision(self, decision: Decision) -> bool:
        """False, writing nothing, when the memory request was already decided."""

    def record_exists(self, record_id: str) -> bool:
        """Whether the instance has a memory with this id, also one of another team."""

    def store_record(self, record: dict[str, Any]) -> bool:
        """Store the record of an approved request. False, writing nothing, when the id exists."""

    def change_profile(self, team_id: str, person_id: str, profile: str) -> bool:
        """Change the profile of an active membership, and nothing else of it.

        False, writing nothing, when the active person has none in the team, or when who sends is
        no longer Leadership of it.
        """


@dataclass(frozen=True)
class ApprovedMemory(MemoryRequest):
    """A memory in force in the team: its approved request, and the key that checks its signature.

    The record is the `payload` of the request.
    """

    public_key: str


class ListInstance(ReviewInstance, Protocol):
    """A Team instance that also has the reading of the approved memories of a team."""

    def has_list(self) -> bool:
        """False when a Team instance still needs `declare` to have the reading.

        The same for any login, also for one that cannot read the declaration.
        """

    def list_approved_memories(
        self, person_id: str, tenant_id: str, team_id: str, importance: list[str]
    ) -> tuple[int, list[ApprovedMemory]]:
        """How many memories of the team are in force with these importances, and the first ones.

        A memory is in force when its record is equal to the one of an approved request. When it
        is of more than one, the first of them in the order below. At most `MAX_LISTED` come,
        newest approval first. In the same second, the `request_hash` decides, and then the
        `request_id`.

        Everything is of the same moment. Raises `memory.access.forbidden` when the person has no
        active membership in the team at that moment, instead of finding nothing.
        """


def _already_received(instance: RequestInstance, request: dict[str, Any], sent_hash: str) -> bool:
    """Rule 15. Whether this same request was received; another one with its id is refused.

    Asks for the id first. In the other order, the same request stored between the two reads
    would look like one of another person. A received request is never removed.
    """
    if not instance.request_exists(request["request_id"]):
        return False
    if instance.received_hash(request["person_id"], request["request_id"]) != sent_hash:
        raise ValueError("memory.identity.request-conflict")
    return True


def _store_new(instance: RequestInstance, request: dict[str, Any], sent_hash: str) -> bool:
    """Store the request. False when this same one arrived after rule 15 was checked."""
    if instance.store_request(request, sent_hash):
        return True
    if _already_received(instance, request, sent_hash):
        return False
    # Neither stored nor found: never say it was received.
    raise ValueError("memory.instance.unavailable")


def _names_the_sender(record: dict[str, Any], request: dict[str, Any]) -> bool:
    """Whether the record is of the tenant, team, person and machine of the request."""
    author = record["author"]
    return (record["tenant_id"], record["team_id"], author["person_id"], author["machine_id"]) == (
        request["tenant_id"],
        request["team_id"],
        request["person_id"],
        request["machine_id"],
    )


def _sent_record(
    instance: RequestInstance, request: dict[str, Any], profile: str
) -> dict[str, Any]:
    """The record in the payload: valid with the current catalog, and of who sends it.

    Rules 16 to 18 of `memory.submit`, and 20 to 22 of `memory.write`.
    """
    record = validate_record(request["payload"], instance.list_catalog(request["tenant_id"]))
    if not _names_the_sender(record, request):
        raise ValueError("memory.identity.author-mismatch")
    if record["author"]["profile"] != profile:
        raise ValueError("memory.identity.profile-mismatch")
    return record


def _with_request(
    answer: dict[str, Any], request: dict[str, Any], sent_hash: str
) -> dict[str, Any]:
    """The answer of an operation with the fields that say which request it is of."""
    return {**answer, "request_id": request["request_id"], "request_hash": sent_hash}


def _fits(answer: dict[str, Any], request: dict[str, Any], sent_hash: str) -> bool:
    """Whether the whole line of this answer is within the limit."""
    line = operation_line("ok", **_with_request(answer, request, sent_hash))
    return _written_bytes(line) <= MAX_ANSWER_BYTES


def _identity_check(
    instance: RequestInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    return {"result": "identificado", "profile": profile}


def _memory_submit(
    instance: RequestInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Rules 15 to 18, then the request is stored once."""
    # Before the record: a later change of catalog or profile does not refuse what was received.
    if _already_received(instance, request, sent_hash):
        return {"result": "igual"}
    _sent_record(instance, request, profile)
    return {"result": "recebido" if _store_new(instance, request, sent_hash) else "igual"}


def _catalog_read(
    instance: RequestInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Every profile reads the whole catalog of the tenant. Nothing is stored.

    Rule 15 of this operation: a catalog that does not fit in the answer is refused, never cut.
    """
    catalog = instance.list_catalog(request["tenant_id"])
    answer = {"result": "lido", "profile": profile, "catalog": catalog}
    if not _fits(answer, request, sent_hash):
        raise ValueError("memory.catalog.too-large")
    return answer


def _listed(stored: MemoryRequest) -> dict[str, Any]:
    """An item of `review.list`: what identifies the memory, without its content."""
    record = stored.request["payload"]
    return {
        "request_hash": stored.request_hash,
        "received_at": stored.received_at,
        "status": stored.status,
        "person_id": stored.request["person_id"],
        **{field: record[field] for field in ("title", "importance", "context", "layer_tags")},
        "decision": stored.decision,
    }


def _review_list(
    instance: ReviewInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Rule 16: `team` is only for who reviews, and `own` for every profile. Nothing is stored."""
    scope = request["payload"]["scope"]
    if scope == "team" and profile not in _REVIEWERS:
        raise ValueError("memory.access.profile-forbidden")
    total, found = instance.list_memory_requests(
        request["person_id"], request["team_id"], profile, scope
    )
    return {"result": "listado", "total": total, "items": [_listed(stored) for stored in found]}


def _cited_request(
    instance: ReviewInstance, request: dict[str, Any], profile: str
) -> MemoryRequest:
    """Rule 17. The memory request of this team with the hash that the payload cites.

    One of another person is unknown to who does not review. Whoever writes without the service may
    store a false hash, so the request that has it when it is calculated again comes first.
    """
    cited = request["payload"]["request_hash"]
    found = [
        stored
        for stored in instance.find_memory_requests(
            request["person_id"], request["team_id"], profile, cited
        )
        if profile in _REVIEWERS or stored.request["person_id"] == request["person_id"]
    ]
    if not found:
        raise ValueError("memory.review.request-unknown")
    return next((stored for stored in found if request_hash(stored.request) == cited), found[0])


def _whole(stored: MemoryRequest, public_key: str) -> dict[str, Any]:
    """The whole memory request, its decision and the key that checks its signature."""
    return {
        "received_at": stored.received_at,
        "status": stored.status,
        "decision": stored.decision,
        "request": stored.request,
        "public_key": public_key,
    }


def _review_read(
    instance: ReviewInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Rule 17, then the whole request and the key that checks its signature. Nothing is stored."""
    stored = _cited_request(instance, request, profile)
    machine = instance.machine(stored.request["person_id"], stored.request["machine_id"])
    if machine is None:
        # A stored request always has its machine: the profile changed after the request was read.
        raise ValueError("memory.access.forbidden")
    return {"result": "lido", **_whole(stored, machine.public_key)}


def _proves_the_merge(
    evidence: dict[str, Any], request: dict[str, Any], stored: dict[str, Any]
) -> bool:
    """Whether the evidence is of the forge of who signs and of the document of this memory."""
    document_hash: str = evidence["sha256"]
    return (
        _of_the_forge(evidence, request["person_id"])
        and _of_the_forge(evidence, evidence["merged_by"])
        and document_hash == digest(mandatory_document(stored))
    )


def _approved_record(
    instance: ReviewInstance, request: dict[str, Any], stored: MemoryRequest
) -> dict[str, Any]:
    """Rules 19, 20 and 23 to 25: the record that becomes team memory, as it was sent."""
    sent = stored.request
    machine = instance.machine(sent["person_id"], sent["machine_id"])
    if machine is None:
        # As in `review.read`: the profile changed after the request was read.
        raise ValueError("memory.access.forbidden")
    # Checked again because whoever writes without the service may store anything of the right
    # form. The record that contradicts its request would enter in the name of someone else.
    if not (
        request_hash(sent) == request["payload"]["request_hash"]
        and signature_matches(sent, machine.public_key)
        and _names_the_sender(sent["payload"], sent)
    ):
        raise ValueError("memory.review.request-invalid")
    record = validate_record(sent["payload"], instance.list_catalog(request["tenant_id"]))
    if instance.record_exists(record["id"]):
        raise ValueError("memory.review.record-exists")
    evidence = request["payload"]["evidence"]
    mandatory = record["importance"] == "mandatory"
    if mandatory and evidence is None:
        raise ValueError("memory.review.merge-required")
    if evidence is not None and not (mandatory and _proves_the_merge(evidence, request, sent)):
        raise ValueError("memory.review.evidence-mismatch")
    return record


def _decide(
    instance: ReviewInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Rules 15 to 20 and 23 to 25, then the request, its decision and the approved memory.

    All in one transaction: a refusal leaves the memory request pending and the id free.
    """
    approves = request["operation"] == "review.approve"
    with instance.review_transaction(request["request_id"]):
        # Before the profile: a later change of it does not refuse what was already decided.
        if _already_received(instance, request, sent_hash):
            return {"result": "igual"}
        if profile not in _REVIEWERS:
            raise ValueError("memory.access.profile-forbidden")
        stored = _cited_request(instance, request, profile)
        if stored.status != "pending":
            raise ValueError("memory.review.already-decided")
        record = _approved_record(instance, request, stored) if approves else None
        if not _store_new(instance, request, sent_hash):
            return {"result": "igual"}
        decision = Decision(
            request_id=stored.request["request_id"],
            decision_request_id=request["request_id"],
            status="approved" if approves else "refused",
            person_id=request["person_id"],
            reason=request["payload"].get("reason"),
            evidence=request["payload"].get("evidence"),
        )
        # Another decision, or another memory with the id, may have arrived after the rules above.
        if not instance.store_decision(decision):
            raise ValueError("memory.review.already-decided")
        if record is not None and not instance.store_record(record):
            raise ValueError("memory.review.record-exists")
    return {"result": "aprovado" if approves else "recusado"}


def _memory_write(
    instance: ReviewInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Rules 15, 16 and 20 to 24, then the request, approved by its own author, and the memory.

    All in one transaction, as in `_decide`.
    """
    with instance.review_transaction(request["request_id"]):
        if _already_received(instance, request, sent_hash):
            return {"result": "igual"}
        if profile not in _REVIEWERS:
            raise ValueError("memory.access.profile-forbidden")
        record = _sent_record(instance, request, profile)
        if instance.record_exists(record["id"]):
            raise ValueError("memory.review.record-exists")
        if record["importance"] == "mandatory":
            # It depends on a merge, and this operation has nowhere to bring its evidence.
            raise ValueError("memory.review.merge-required")
        if not _store_new(instance, request, sent_hash):
            return {"result": "igual"}
        decision = Decision(
            request_id=request["request_id"],
            decision_request_id=request["request_id"],
            status="approved",
            person_id=request["person_id"],
        )
        if not instance.store_decision(decision):
            # Nobody decides a request before it is stored: never say that this one is valid.
            raise ValueError("memory.instance.unavailable")
        # Another memory with the id may have arrived after rule 23.
        if not instance.store_record(record):
            raise ValueError("memory.review.record-exists")
    return {"result": "gravado"}


def _profile_change(
    instance: ReviewInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Rules 15, 16 and 26, then the request and the new profile, in one transaction.

    The profile the person already has is stored like any other: `igual` always means that nothing
    was written. An older change that is sent again does not undo a later one.
    """
    with instance.review_transaction(request["request_id"]):
        if _already_received(instance, request, sent_hash):
            return {"result": "igual"}
        if profile != "leadership":
            raise ValueError("memory.access.profile-forbidden")
        # The request first: Leadership may give up its own profile, and then could not store it.
        if not _store_new(instance, request, sent_hash):
            return {"result": "igual"}
        wanted = request["payload"]
        if not instance.change_profile(request["team_id"], wanted["person_id"], wanted["profile"]):
            if instance.active_profile(request["person_id"], request["team_id"]) != "leadership":
                # Who sends lost the profile after rule 16: nothing is known about the member.
                raise ValueError("memory.access.forbidden")
            raise ValueError("memory.member.unknown")
    return {"result": "atualizado"}


def _memory_list(
    instance: ListInstance, request: dict[str, Any], sent_hash: str, profile: str
) -> dict[str, Any]:
    """Every profile reads the memories in force in the team. Nothing is stored.

    Each memory comes whole or does not come. The first one that does not fit in the answer ends
    the list, even when a later one would fit, and `total` still counts all of them.
    """
    total, found = instance.list_approved_memories(
        request["person_id"],
        request["tenant_id"],
        request["team_id"],
        request["payload"]["importance"],
    )
    answer: dict[str, Any] = {"result": "listado", "total": total, "items": []}
    for memory in found:
        longer = {**answer, "items": [*answer["items"], _whole(memory, memory.public_key)]}
        if not _fits(longer, request, sent_hash):
            break
        answer = longer
    return answer


_Operation = Callable[[ListInstance, dict[str, Any], str, str], dict[str, Any]]

# The operations that need the review, which an instance declared by a previous version lacks.
_REVIEW_OPERATIONS: dict[str, _Operation] = {
    "review.list": _review_list,
    "review.read": _review_read,
    "review.approve": _decide,
    "review.refuse": _decide,
    "memory.write": _memory_write,
    "profile.change": _profile_change,
}

# The only place that knows what each operation does. A new operation enters here and in the
# models of `team_identity`.
_OPERATIONS: dict[str, _Operation] = {
    "identity.check": _identity_check,
    "memory.submit": _memory_submit,
    "catalog.read": _catalog_read,
    **_REVIEW_OPERATIONS,
    "memory.list": _memory_list,
}


def _has_operation(instance: ListInstance, operation: str) -> bool:
    """Whether `declare` already gave this instance what the operation needs.

    Asks only about the operation of the request: the others do not depend on it.
    """
    if operation == "memory.list":
        return instance.has_list()
    return operation not in _REVIEW_OPERATIONS or instance.has_review()


def _require_operation(instance: ListInstance, tenant_id: str, operation: str) -> None:
    """Rule 7: the instance is the expected one and has what the operation needs."""
    try:
        require_instance(instance, TEAM, tenant_id)
    except ValueError as refusal:
        # A login that was never registered cannot read the declaration and is refused here by
        # rule 9. When the reading is missing, rule 7 comes first, with the same refusal for all.
        if (
            operation == "memory.list"
            and str(refusal) == "memory.identity.person-unknown"
            and not instance.has_list()
        ):
            raise ValueError("memory.instance.undeclared") from None
        raise
    if not _has_operation(instance, operation):
        raise ValueError("memory.instance.undeclared")


def handle_request(
    instance: ListInstance, tenant_id: str, request: dict[str, Any]
) -> dict[str, Any]:
    """Answer a request, or raise ValueError(<reason>): the rules from 7 on, in order.

    `request` comes from `read_request`, which applied rules 1 to 6. `tenant_id` is the one
    configured for the connection. Returns `result`, `request_id` and `request_hash`, and also the
    fields that the contract gives to the operations that only read.
    """
    _require_operation(instance, tenant_id, request["operation"])
    if request["tenant_id"] != tenant_id:
        raise ValueError("memory.instance.tenant-mismatch")
    person_id = instance.active_person()
    if person_id is None:
        raise ValueError("memory.identity.person-unknown")
    if request["person_id"] != person_id:
        raise ValueError("memory.identity.person-mismatch")
    machine = instance.machine(person_id, request["machine_id"])
    if machine is None:
        raise ValueError("memory.identity.machine-unknown")
    if not machine.active:
        raise ValueError("memory.identity.machine-revoked")
    if not signature_matches(request, machine.public_key):
        raise ValueError("memory.identity.signature-invalid")
    profile = instance.active_profile(person_id, request["team_id"])
    if profile is None or profile not in PROFILES:
        raise ValueError("memory.access.forbidden")
    sent_hash = request_hash(request)
    answer = _OPERATIONS[request["operation"]](instance, request, sent_hash, profile)
    return _with_request(answer, request, sent_hash)


@dataclass(frozen=True)
class MachineOwner:
    """Whose machine it is, and whether it was not revoked."""

    person_id: str
    active: bool


class MachineRegistry(DeclaredInstance, Protocol):
    """A Team instance seen through the connection of who operates it."""

    def operates(self) -> bool:
        """Whether this login may register machines and sees the ones of every person."""

    def person_is_active(self, person_id: str) -> bool: ...

    def machine_owner(self, machine_id: str) -> MachineOwner | None:
        """The owner of the machine, also when revoked. None if it was never registered."""

    def store_machine(self, registration: dict[str, Any]) -> bool:
        """Store the declaration and the evidence. False, writing nothing, when the id exists."""

    def store_revocation(self, machine_id: str) -> bool:
        """Revoke the machine for good. False, writing nothing, when it was already revoked."""


def _require_operator(instance: MachineRegistry, tenant_id: str) -> None:
    require_instance(instance, TEAM, tenant_id)
    if not instance.operates():
        raise ValueError("memory.access.forbidden")


def _evidence_matches(machine: dict[str, Any], evidence: dict[str, Any]) -> bool:
    """Whether the comment is of the forge and host of the person and holds this declaration."""
    declaration_hash: str = evidence["sha256"]
    return _of_the_forge(evidence, machine["person_id"]) and declaration_hash == digest(machine)


def _already_registered(instance: MachineRegistry, machine: dict[str, Any]) -> bool:
    """Rules 8 and 9. Whether the machine is active for this same person."""
    owner = instance.machine_owner(machine["machine_id"])
    if owner is None:
        return False
    if owner.person_id != machine["person_id"]:
        raise ValueError("memory.identity.machine-conflict")
    if not owner.active:
        raise ValueError("memory.identity.machine-revoked")
    return True


def add_machine(instance: MachineRegistry, tenant_id: str, registration: dict[str, Any]) -> str:
    """Register a machine, or raise ValueError(<reason>): rules 2 to 9 of `add-machine`, in order.

    `registration` comes from `read_registration`, which applied rule 1. Returns `criado`, or
    `igual` when the machine is already active for the person; the first evidence stays.
    """
    _require_operator(instance, tenant_id)
    machine = registration["machine"]
    if machine["tenant_id"] != tenant_id:
        raise ValueError("memory.instance.tenant-mismatch")
    if not signature_matches(machine, machine["public_key"]):
        raise ValueError("memory.identity.signature-invalid")
    if not _evidence_matches(machine, registration["evidence"]):
        raise ValueError("memory.identity.evidence-mismatch")
    if not instance.person_is_active(machine["person_id"]):
        raise ValueError("memory.identity.person-unknown")
    if _already_registered(instance, machine):
        return "igual"
    if instance.store_machine(registration):
        return "criado"
    # The machine arrived after rules 8 and 9 were checked.
    if _already_registered(instance, machine):
        return "igual"
    # Neither stored nor found: never say it was registered.
    raise ValueError("memory.instance.unavailable")


def require_machine_id(machine_id: object) -> None:
    """Refuse an id outside the format of the contract. Does not need the instance."""
    try:
        _MACHINE_ID.validate_python(machine_id, strict=True)
    except ValidationError:
        raise ValueError("memory.query.invalid") from None


def revoke_machine(instance: MachineRegistry, tenant_id: str, machine_id: str) -> str:
    """Revoke a machine for good. Returns `atualizado`, or `igual` when it was already revoked."""
    require_machine_id(machine_id)
    _require_operator(instance, tenant_id)
    if instance.machine_owner(machine_id) is None:
        raise ValueError("memory.identity.machine-unknown")
    return "atualizado" if instance.store_revocation(machine_id) else "igual"
