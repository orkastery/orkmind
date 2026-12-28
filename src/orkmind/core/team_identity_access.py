"""Team identity access (RM-121 F3 of orkastery): what a Team instance does with a signed request.

The same rules serve the PostgreSQL instance and the in-memory one used by the tests. The person
comes from the login of the connection and has to be the one of the request. A request that is
received waits for a review and is not team memory: catalog and records stay as they were.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from orkmind.core.team_identity import request_hash, signature_matches
from orkmind.core.team_memory import PROFILES, validate_record
from orkmind.core.team_memory_access import TEAM, DeclaredInstance, require_instance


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
    record = validate_record(request["payload"], instance.list_catalog(request["tenant_id"]))
    author = record["author"]
    if (record["tenant_id"], record["team_id"], author["person_id"], author["machine_id"]) != (
        request["tenant_id"],
        request["team_id"],
        request["person_id"],
        request["machine_id"],
    ):
        raise ValueError("memory.identity.author-mismatch")
    if author["profile"] != profile:
        raise ValueError("memory.identity.profile-mismatch")
    if instance.store_request(request, sent_hash):
        return {"result": "recebido"}
    # The id arrived after rule 15 was checked.
    if _already_received(instance, request, sent_hash):
        return {"result": "igual"}
    # Neither stored nor found: never say it was received.
    raise ValueError("memory.instance.unavailable")


# The only place that knows what each operation does. A new operation enters here and in the
# models of `team_identity`.
_OPERATIONS: dict[
    str, Callable[[RequestInstance, dict[str, Any], str, str], dict[str, Any]]
] = {
    "identity.check": _identity_check,
    "memory.submit": _memory_submit,
}


def handle_request(
    instance: RequestInstance, tenant_id: str, request: dict[str, Any]
) -> dict[str, Any]:
    """Answer a request, or raise ValueError(<reason>): rules 7 to 18, in order.

    `request` comes from `read_request`, which applied rules 1 to 6. `tenant_id` is the one
    configured for the connection. Returns `result`, `request_id` and `request_hash`, and also
    `profile` in `identity.check`.
    """
    require_instance(instance, TEAM, tenant_id)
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
    return {**answer, "request_id": request["request_id"], "request_hash": sent_hash}
