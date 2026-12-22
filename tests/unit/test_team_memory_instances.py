"""RM-121 F2 (orkastery): as instâncias da memória do time, em memória.

As regras são as do serviço, as mesmas da versão com PostgreSQL. O que o próprio banco aplica
fica em `tests/integration/test_team_memory_instances.py`.
"""

import json
from pathlib import Path

import pytest

from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    InstanceDeclaration,
    list_team_records,
    open_team_record,
)
from tests.unit.team_memory_in_memory import InMemoryTeamDatabase

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text(
        encoding="utf-8"
    )
)
TENANT = "synthetic"
TEAM_A = "team-example"
TEAM_B = "team-other"
CATALOG = [
    *CORPUS["catalog"],
    {
        "schema": "orkmind.team-memory-catalog-item/v1",
        "tenant_id": TENANT,
        "id": TEAM_B,
        "kind": "team",
        "title": "Other team",
    },
]
RECORD_A = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")
RECORD_A_MANDATORY = {**RECORD_A, "id": "mem-mandatory", "importance": "mandatory"}
RECORD_B = {
    **RECORD_A,
    "id": "mem-other",
    "team_id": TEAM_B,
    "content": "The other team keeps this content.",
}


def team_database(declaration=InstanceDeclaration(TEAM, TENANT)):
    """Uma base com dois times, uma pessoa em cada um e uma pessoa sem time."""
    database = InMemoryTeamDatabase(declaration)
    database.put_catalog(CATALOG)
    for record in (RECORD_A, RECORD_A_MANDATORY, RECORD_B):
        database.put_record(record)
    for name in ("a", "b", "teamless"):
        database.add_person(f"login-{name}", f"person-{name}")
    database.add_member("person-a", TEAM_A, "builder")
    database.add_member("person-b", TEAM_B, "leadership")
    return database


def refused(reason, call, *args):
    with pytest.raises(ValueError) as caught:
        call(*args)
    assert str(caught.value) == reason


def assert_forbidden(database, login, team_id=TEAM_A):
    """A recusa é a mesma para id existente e inexistente, e nada do time chega a ser lido."""
    instance = database.connect(login)
    refused("memory.access.forbidden", list_team_records, instance, TENANT, team_id)
    for record_id in (RECORD_A["id"], RECORD_B["id"], "mem-missing"):
        refused("memory.access.forbidden", open_team_record, instance, TENANT, team_id, record_id)
    assert instance.reads == []


def test_only_active_member_opens_content():
    database = team_database()
    member = database.connect("login-a")
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A
    catalog, records = list_team_records(member, TENANT, TEAM_A)
    assert {(i["kind"], i["id"]) for i in catalog} == {(i["kind"], i["id"]) for i in CATALOG}
    assert records == [RECORD_A_MANDATORY, RECORD_A]

    assert_forbidden(database, "login-unknown")
    assert_forbidden(database, "login-teamless")
    assert_forbidden(database, "login-b")
    assert_forbidden(database, "login-a", TEAM_B)
    assert_forbidden(database, "login-a", "team-missing")

    # A mesma conexão deixa de ler na chamada seguinte à revogação.
    database.revoke_member("person-a", TEAM_A)
    refused("memory.access.forbidden", open_team_record, member, TENANT, TEAM_A, RECORD_A["id"])
    assert_forbidden(database, "login-a")
    assert open_team_record(database.connect("login-b"), TENANT, TEAM_B, RECORD_B["id"]) == RECORD_B


def test_inactive_person_is_not_an_active_member():
    database = team_database()
    database.deactivate_person("person-a")
    assert_forbidden(database, "login-a")


@pytest.mark.parametrize("profile", PROFILES)
def test_active_member_of_any_profile_reads(profile):
    database = team_database()
    database.add_member("person-a", TEAM_A, profile)
    member = database.connect("login-a")
    assert open_team_record(member, TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A
    assert len(list_team_records(member, TENANT, TEAM_A)[1]) == 2


def test_active_member_with_unknown_profile_is_refused():
    database = team_database()
    database.add_member("person-a", TEAM_A, "guest")
    assert_forbidden(database, "login-a")


@pytest.mark.parametrize("record_id", ["mem-missing", RECORD_B["id"]], ids=["missing", "other"])
def test_active_member_gets_not_found_outside_the_team(record_id):
    """O id de outro time recebe a mesma resposta do id que não existe."""
    member = team_database().connect("login-a")
    refused("memory.record.not-found", open_team_record, member, TENANT, TEAM_A, record_id)


def test_active_member_filters_by_importance():
    member = team_database().connect("login-a")
    assert list_team_records(member, TENANT, TEAM_A, ["important"])[1] == [RECORD_A]
    assert list_team_records(member, TENANT, TEAM_A, [])[1] == []
    for bad in (["critical"], "mandatory", [1]):
        refused(
            "memory.query.importance-invalid", list_team_records, member, TENANT, TEAM_A, bad
        )


@pytest.mark.parametrize(
    ("declaration", "reason"),
    [
        (None, "memory.instance.undeclared"),
        (InstanceDeclaration(ORGANIZATION, TENANT), "memory.instance.kind-mismatch"),
        (InstanceDeclaration(TEAM, "other"), "memory.instance.tenant-mismatch"),
    ],
    ids=["undeclared", "kind", "tenant"],
)
def test_instance_declaration_is_required_to_read(declaration, reason):
    """Vale também para quem tem vínculo ativo, e nada do time chega a ser lido."""
    member = team_database(declaration).connect("login-a")
    refused(reason, list_team_records, member, TENANT, TEAM_A)
    refused(reason, open_team_record, member, TENANT, TEAM_A, RECORD_A["id"])
    assert member.reads == []
