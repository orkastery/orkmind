"""RM-121 F2 (orkastery): as instâncias da memória do time, em memória.

As regras são as do serviço, as mesmas da versão com PostgreSQL. O que o próprio banco aplica
fica em `tests/integration/test_team_memory_instances.py`.
"""

import json
from pathlib import Path

import pytest

from orkmind.core.models import MemoryEntry
from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import (
    ORGANIZATION,
    TEAM,
    InstanceDeclaration,
    list_team_index,
    list_team_records,
    open_team_record,
)
from orkmind.core.team_memory_publish import PublishResult, publish_team_index
from orkmind.store.memory_adapter import MemoryAdapter
from tests.unit.team_memory_in_memory import (
    InMemoryOrganizationDatabase,
    InMemoryTeamDatabase,
    InMemoryTeamInstance,
)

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
    database.operators.add("login-operator")
    return database


def organization_database(declaration=InstanceDeclaration(ORGANIZATION, TENANT)):
    """Uma base com um leitor e um login de publicação para os dois times."""
    database = InMemoryOrganizationDatabase(declaration)
    database.add_person("login-reader", "person-reader")
    for team_id in (TEAM_A, TEAM_B):
        database.add_publisher("login-publisher", TENANT, team_id)
    return database


def publish(team, organization, team_id=TEAM_A):
    return publish_team_index(
        team.connect("login-operator"), organization.connect("login-publisher"), TENANT, team_id
    )


def read_index(organization, team_id=None):
    return list_team_index(organization.connect("login-reader"), TENANT, team_id)


def index_entry(record):
    """A entrada esperada, escrita campo a campo para não repetir o código do serviço."""
    return {
        "schema": "orkmind.team-memory-index-entry/v1",
        "tenant_id": record["tenant_id"],
        "id": record["id"],
        "team_id": record["team_id"],
        "title": record["title"],
        "context": record["context"],
        "layer_tags": record["layer_tags"],
        "importance": record["importance"],
    }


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


@pytest.mark.asyncio
async def test_organization_returns_index_without_content():
    """O critério de saída da F2, com as três instâncias."""
    builder = MemoryAdapter()
    await builder.initialize()
    private = "The builder keeps this private note."
    await builder.store(MemoryEntry(id="mem-private", collection="docs", content=private))
    team, organization = team_database(), organization_database()
    assert publish(team, organization) == PublishResult(created=2, updated=0, removed=0, kept=0)

    [group] = read_index(organization)
    assert group["team_id"] == TEAM_A
    assert group["entries"] == [index_entry(RECORD_A_MANDATORY), index_entry(RECORD_A)]
    # O catálogo tem só o que as entradas citam, sem o item do outro time.
    assert group["catalog"] == sorted(CORPUS["catalog"], key=lambda i: (i["kind"], i["id"]))

    stored = json.dumps([*organization.entries.values(), *organization.catalog.values()])
    for absent in (RECORD_A["content"], '"content"', '"author"', "person-example", "content_hash"):
        assert absent not in stored
    assert open_team_record(team.connect("login-a"), TENANT, TEAM_A, RECORD_A["id"]) == RECORD_A
    assert_forbidden(team, "login-reader")

    # A memória privada continua só na instância do Builder.
    assert (await builder.retrieve("mem-private")).content == private
    for text in (stored, json.dumps(list(team.records.values()))):
        assert "mem-private" not in text and private not in text


def test_only_active_person_reads_the_index():
    organization = organization_database()
    publish(team_database(), organization)
    reader = organization.connect("login-reader")
    assert len(list_team_index(reader, TENANT)) == 1
    assert list_team_index(reader, TENANT, "team-missing") == []

    organization.deactivate_person("person-reader")
    for login in ("login-reader", "login-publisher", "login-unknown"):
        instance = organization.connect(login)
        refused("memory.access.forbidden", list_team_index, instance, TENANT)
        refused("memory.access.forbidden", list_team_index, instance, TENANT, TEAM_A)
        assert instance.reads == []


@pytest.mark.parametrize(
    ("declaration", "reason"),
    [
        (None, "memory.instance.undeclared"),
        (InstanceDeclaration(TEAM, TENANT), "memory.instance.kind-mismatch"),
        (InstanceDeclaration(ORGANIZATION, "other"), "memory.instance.tenant-mismatch"),
    ],
    ids=["undeclared", "kind", "tenant"],
)
def test_instance_declaration_is_required_to_read_the_index(declaration, reason):
    reader = organization_database(declaration).connect("login-reader")
    refused(reason, list_team_index, reader, TENANT)
    assert reader.reads == []


def test_publish_refuses_wrong_instance_kind():
    def check(reason, source_declaration, destination_declaration):
        source = team_database(source_declaration).connect("login-operator")
        destination = organization_database(destination_declaration).connect("login-publisher")
        refused(reason, publish_team_index, source, destination, TENANT, TEAM_A)
        assert source.reads == destination.reads == destination.writes == []

    team = InstanceDeclaration(TEAM, TENANT)
    organization = InstanceDeclaration(ORGANIZATION, TENANT)
    check("memory.instance.kind-mismatch", organization, organization)
    check("memory.instance.kind-mismatch", team, team)
    check("memory.instance.undeclared", None, organization)
    check("memory.instance.undeclared", team, None)
    check("memory.instance.tenant-mismatch", InstanceDeclaration(TEAM, "other"), organization)
    check("memory.instance.tenant-mismatch", team, InstanceDeclaration(ORGANIZATION, "other"))


def test_publish_reconciles_and_keeps_previous_index_on_failure(monkeypatch):
    team, organization = team_database(), organization_database()
    publish(team, organization)
    first = read_index(organization)

    # Repetir sem mudança não grava nada.
    source, destination = (
        team.connect("login-operator"),
        organization.connect("login-publisher"),
    )
    repeated = publish_team_index(source, destination, TENANT, TEAM_A)
    assert repeated == PublishResult(created=0, updated=0, removed=0, kept=2)
    assert destination.writes == [] and read_index(organization) == first

    # Uma entrada criada, uma atualizada e uma removida; o catálogo deixa o que ninguém cita.
    single_tag = {
        **RECORD_A,
        "title": "Changed decision",
        "layer_tags": RECORD_A["layer_tags"][:1],
    }
    new = {**single_tag, "id": "mem-new", "title": "New decision"}
    team.put_record(single_tag)
    team.put_record(new)
    team.remove_record(RECORD_A_MANDATORY["id"])
    assert publish(team, organization) == PublishResult(created=1, updated=1, removed=1, kept=0)
    [group] = read_index(organization)
    assert group["entries"] == [index_entry(single_tag), index_entry(new)]
    assert [(i["kind"], i["id"]) for i in group["catalog"]] == [
        ("platform", "plat-example"),
        ("system", "prod-example"),
        ("team", TEAM_A),
    ]

    def assert_index_kept(reason):
        source = team.connect("login-operator")
        destination = organization.connect("login-publisher")
        refused(reason, publish_team_index, source, destination, TENANT, TEAM_A)
        assert destination.writes == [] and organization.locked == set()
        assert read_index(organization) == [group]

    # A origem tem uma mudança pendente nas duas falhas, na entrada inválida e na leitura.
    team.remove_record("mem-new")
    team.records[RECORD_A["id"]] = {**single_tag, "title": " "}
    assert_index_kept("memory.index.invalid")

    def broken_read(*_args):
        raise ValueError("memory.instance.unavailable")

    team.records[RECORD_A["id"]] = single_tag
    with monkeypatch.context() as patch:
        patch.setattr(InMemoryTeamInstance, "list_records", broken_read)
        assert_index_kept("memory.instance.unavailable")
    assert publish(team, organization) == PublishResult(created=0, updated=0, removed=1, kept=1)

    # O último registro do time leva junto as entradas e o catálogo.
    team.remove_record(RECORD_A["id"])
    assert publish(team, organization) == PublishResult(created=0, updated=0, removed=1, kept=0)
    assert read_index(organization) == [] and organization.catalog == {}


def test_publish_updates_a_renamed_catalog_item():
    """O título novo chega ao índice mesmo quando nenhuma entrada muda."""
    team, organization = team_database(), organization_database()
    publish(team, organization)
    renamed = [{**i, "title": "New name"} if i["id"] == "prod-example" else i for i in CATALOG]
    team.put_catalog(renamed)
    assert publish(team, organization) == PublishResult(created=0, updated=0, removed=0, kept=2)
    [group] = read_index(organization)
    assert {i["title"] for i in group["catalog"] if i["id"] == "prod-example"} == {"New name"}


def test_publish_leaves_other_teams_untouched():
    """Cada time tem a sua instância, e as duas usam o mesmo `id` e o mesmo item do catálogo."""
    team_a, team_b, organization = team_database(), team_database(), organization_database()
    same_id = {**RECORD_B, "id": RECORD_A["id"], "title": "Decision of the other team"}
    team_b.put_record(same_id)
    team_b.put_catalog(
        [{**i, "title": "Name in B"} if i["id"] == "prod-example" else i for i in CATALOG]
    )
    publish(team_b, organization, TEAM_B)
    [group_b] = read_index(organization, TEAM_B)
    assert group_b["entries"] == [index_entry(same_id), index_entry(RECORD_B)]

    assert publish(team_a, organization) == PublishResult(created=2, updated=0, removed=0, kept=0)
    [group_a, _] = groups = read_index(organization)
    assert groups == [group_a, group_b]
    assert index_entry(RECORD_A) in group_a["entries"]
    titles = [
        next(i["title"] for i in g["catalog"] if i["id"] == "prod-example") for g in groups
    ]
    assert titles == ["Example product", "Name in B"]

    for record_id in (RECORD_A["id"], RECORD_A_MANDATORY["id"]):
        team_a.remove_record(record_id)
    assert publish(team_a, organization) == PublishResult(created=0, updated=0, removed=2, kept=0)
    assert read_index(organization) == [group_b]


def test_publish_refuses_source_that_does_not_see_the_whole_team():
    """Um login comum veria parte do time, e o resto sairia do índice como removido."""
    team, organization = team_database(), organization_database()
    publish(team, organization)
    before = read_index(organization)
    team.remove_record(RECORD_A["id"])
    for login in ("login-a", "login-unknown"):
        source, destination = team.connect(login), organization.connect("login-publisher")
        refused(
            "memory.publish.source-forbidden",
            publish_team_index,
            source,
            destination,
            TENANT,
            TEAM_A,
        )
        assert source.reads == destination.writes == []
        assert read_index(organization) == before


def test_publish_refuses_login_that_does_not_publish_the_team():
    team, organization = team_database(), organization_database()
    publish(team, organization)
    before = read_index(organization)
    team.remove_record(RECORD_A["id"])
    organization.revoke_publisher("login-publisher", TENANT, TEAM_A)
    for login in ("login-publisher", "login-reader", "login-unknown"):
        source, destination = team.connect("login-operator"), organization.connect(login)
        refused(
            "memory.publish.forbidden", publish_team_index, source, destination, TENANT, TEAM_A
        )
        assert source.reads == destination.writes == []
    assert read_index(organization) == before


def test_publish_refuses_team_outside_the_source_catalog():
    """Uma origem trocada não esvazia o índice de um time que ela não conhece."""
    organization = organization_database()
    publish(team_database(), organization, TEAM_B)
    before = read_index(organization)
    source_of_a = InMemoryTeamDatabase(InstanceDeclaration(TEAM, TENANT))
    source_of_a.put_catalog(CORPUS["catalog"])
    source_of_a.operators.add("login-operator")
    refused("memory.publish.team-unknown", publish, source_of_a, organization, TEAM_B)
    assert read_index(organization) == before


def test_publish_reads_the_source_only_with_the_team_locked(monkeypatch):
    """Sem isso, uma leitura antiga substituiria no índice uma leitura mais nova (D6)."""
    team, organization = team_database(), organization_database()
    source, destination = (
        team.connect("login-operator"),
        organization.connect("login-publisher"),
    )
    seen = []
    for name in ("list_catalog", "list_records"):
        original = getattr(source, name)

        def read(*args, original=original):
            seen.append(set(organization.locked))
            return original(*args)

        monkeypatch.setattr(source, name, read)
    publish_team_index(source, destination, TENANT, TEAM_A)
    assert seen == [{(TENANT, TEAM_A)}] * 2


@pytest.mark.parametrize(
    "change",
    [
        {"team_id": TEAM_B},
        {"tenant_id": "other"},
        {"context": {"kind": "system", "id": "prod-missing"}},
    ],
    ids=["team", "tenant", "context"],
)
def test_publish_refuses_source_answer_that_does_not_match_the_team(change, monkeypatch):
    """Registro de outro time ou tenant, ou que cita item fora do catálogo, não vai ao índice."""
    organization = organization_database()
    source = team_database().connect("login-operator")
    destination = organization.connect("login-publisher")
    monkeypatch.setattr(source, "list_records", lambda *_args: [RECORD_A, {**RECORD_A, **change}])
    refused("memory.index.invalid", publish_team_index, source, destination, TENANT, TEAM_A)
    assert destination.writes == [] and organization.entries == {}
