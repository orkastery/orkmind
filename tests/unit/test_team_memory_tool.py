"""RM-121 (orkastery): a leitura das memórias do time pelas tools MCP."""

import asyncio
import json
from pathlib import Path
from threading import Event

import psycopg
import pytest
import pytest_asyncio
from mcp.types import CallToolRequestParams

from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from orkmind.core.team_memory_publish import publish_team_index
from orkmind.mcp import server
from orkmind.mcp.tools import (
    orkmind_team_memory_get,
    orkmind_team_memory_index,
    orkmind_team_memory_list,
)
from orkmind.store import team_memory_organization
from tests.unit.team_memory_in_memory import InMemoryOrganizationDatabase, InMemoryTeamDatabase

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text()
)
RECORD = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")


@pytest_asyncio.fixture(autouse=True)
async def awake_loop():
    """Acorda o laço a cada 10 ms, também durante o encerramento das threads.

    O sandbox do verify recusa o envio no socket com que uma thread acorda o laço. Sem outro
    evento, a resposta de `asyncio.to_thread` nunca seria vista. Um `call_later` não é uma tarefa,
    então continua valendo quando o laço cancela as tarefas e espera as threads.
    """
    loop = asyncio.get_running_loop()

    def tick():
        loop.call_later(0.01, tick)

    tick()


class FakeStore:
    def __init__(self):
        self.calls = []

    def declaration(self):
        return InstanceDeclaration(TEAM, "synthetic")

    def active_person(self):
        return "person-example"

    def active_profile(self, person_id, team_id):
        return "reader"

    def list_catalog(self, tenant_id):
        self.calls.append(("catalog", tenant_id))
        return CORPUS["catalog"]

    def list_records(self, tenant_id, team_id, importance=None):
        self.calls.append(("records", tenant_id, team_id, importance))
        return [RECORD]


def test_list_returns_the_documented_shape():
    store = FakeStore()
    out = orkmind_team_memory_list(store, "synthetic", RECORD["team_id"], ["mandatory"])
    assert out == {
        "schema": "orkmind.team-memory-list/v1",
        "tenant_id": "synthetic",
        "team_id": RECORD["team_id"],
        "catalog": CORPUS["catalog"],
        "records": [RECORD],
    }
    assert ("records", "synthetic", RECORD["team_id"], ["mandatory"]) in store.calls


def test_list_without_filter_passes_none():
    store = FakeStore()
    orkmind_team_memory_list(store, "synthetic", RECORD["team_id"])
    assert ("records", "synthetic", RECORD["team_id"], None) in store.calls


@pytest.mark.parametrize("bad", [["critical"], ["crítico"], "mandatory", [1]])
def test_list_refuses_unknown_importance(bad):
    with pytest.raises(ValueError, match="^memory.query.importance-invalid$"):
        orkmind_team_memory_list(FakeStore(), "synthetic", RECORD["team_id"], bad)


def test_tool_registered_in_stdio_server_without_tenant_argument():
    from orkmind.mcp.server import _build_tools

    tool = next(t for t in _build_tools() if t.name == "orkmind_team_memory_list")
    assert tool.input_schema["required"] == ["team_id"]
    assert "tenant_id" not in tool.input_schema["properties"]
    assert tool.input_schema["additionalProperties"] is False


@pytest.mark.asyncio
async def test_stdio_tenant_comes_from_configuration_not_from_arguments(monkeypatch):
    from orkmind.mcp import server

    monkeypatch.setenv("ORKMIND_TEAM_TENANT", "synthetic")
    with pytest.raises(ValueError, match="^memory.query.invalid$"):
        await server._team_memory_list({"team_id": "team-example", "tenant_id": "other"})


@pytest.mark.asyncio
async def test_stdio_without_tenant_configuration_is_refused(monkeypatch):
    from orkmind.mcp import server

    monkeypatch.delenv("ORKMIND_TEAM_TENANT", raising=False)
    with pytest.raises(ValueError, match="^memory.configuration.missing$"):
        await server._team_memory_list({"team_id": "team-example"})


# F2: a instância configurada de cada tool, o vínculo e as recusas que chegam ao cliente.

LOCAL_DATABASE = "host=local.example dbname=local"
TEAM_DATABASE = "host=team.example dbname=team user=login-example"
ORGANIZATION_DATABASE = "host=organization.example dbname=organization user=login-example"
SECRET = "SENSITIVE host=team.example user=login-example content of a memory"
QUERY = {"team_id": RECORD["team_id"]}
CALLS = {
    "orkmind_team_memory_list": QUERY,
    "orkmind_team_memory_get": {**QUERY, "id": RECORD["id"]},
    "orkmind_team_memory_index": QUERY,
}
# A variável que cada tool usa e a única base que ela pode abrir.
CONFIGURATION = {
    "orkmind_team_memory_list": ("ORKMIND_TEAM_DATABASE_URL", TEAM_DATABASE),
    "orkmind_team_memory_get": ("ORKMIND_TEAM_DATABASE_URL", TEAM_DATABASE),
    "orkmind_team_memory_index": ("ORKMIND_ORGANIZATION_DATABASE_URL", ORGANIZATION_DATABASE),
}
each_tool = pytest.mark.parametrize("name", CALLS)


class BrokenConnection:
    """Uma conexão aberta em que toda consulta falha com dado sensível na mensagem."""

    autocommit = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def execute(self, *_):
        raise psycopg.errors.InternalError_(SECRET)


@pytest.fixture
def connections(monkeypatch):
    """As três bases configuradas. Guarda cada conexão pedida; nenhuma chega a um servidor."""
    opened = []

    def connect(conninfo, **_):
        opened.append(conninfo)
        return BrokenConnection()

    monkeypatch.setenv("ORKMIND_TEAM_TENANT", "synthetic")
    monkeypatch.setenv("ORKMIND_DATABASE_URL", LOCAL_DATABASE)
    monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", TEAM_DATABASE)
    monkeypatch.setenv("ORKMIND_ORGANIZATION_DATABASE_URL", ORGANIZATION_DATABASE)
    monkeypatch.setattr(psycopg, "connect", connect)
    return opened


async def assert_refused(reason, name, arguments):
    """A resposta inteira é o código: nada mais chega ao cliente."""
    result = await server._call_tool_handler(
        None, CallToolRequestParams(name=name, arguments=arguments)
    )
    assert result.is_error is True
    assert [c.text for c in result.content] == [reason]
    assert result.structured_content is None


@pytest.mark.asyncio
@each_tool
@pytest.mark.parametrize("configured", [None, "", "  "])
async def test_team_read_never_falls_back_to_the_local_database(
    connections, monkeypatch, name, configured
):
    variable, _ = CONFIGURATION[name]
    if configured is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, configured)
    await assert_refused("memory.configuration.missing", name, CALLS[name])
    assert connections == []


@pytest.mark.asyncio
@each_tool
async def test_each_tool_opens_only_its_own_instance(connections, name):
    await assert_refused("memory.instance.unavailable", name, CALLS[name])
    assert connections == [CONFIGURATION[name][1]]


@pytest.mark.asyncio
@each_tool
@pytest.mark.parametrize("failure", ["connect", "query", "encoding"])
async def test_database_failure_returns_only_the_refusal_code(
    connections, monkeypatch, name, failure
):
    def refuse(*_, **__):
        if failure == "encoding":
            raise UnicodeEncodeError("utf-8", SECRET, 0, 1, SECRET)
        raise psycopg.OperationalError(SECRET)

    if failure != "query":
        monkeypatch.setattr(psycopg, "connect", refuse)
    await assert_refused("memory.instance.unavailable", name, CALLS[name])


@pytest.mark.asyncio
@each_tool
@pytest.mark.parametrize("step", ["connect", "query"])
async def test_slow_database_does_not_hold_the_other_requests(connections, monkeypatch, name, step):
    waiting, released = Event(), Event()

    def slow(*_, **__):
        waiting.set()
        # No laço de eventos, ninguém poderia liberar esta espera.
        assert released.wait(5), "a consulta segurou o laço de eventos"
        raise psycopg.OperationalError(SECRET)

    if step == "connect":
        monkeypatch.setattr(psycopg, "connect", slow)
    else:
        monkeypatch.setattr(BrokenConnection, "execute", slow)
    reading = asyncio.create_task(assert_refused("memory.instance.unavailable", name, CALLS[name]))
    while not waiting.is_set() and not reading.done():
        await asyncio.sleep(0.01)
    # Outra chamada termina enquanto o banco ainda não respondeu.
    await assert_refused("memory.query.invalid", name, {"other": "argument"})
    assert not reading.done()
    released.set()
    await reading


@pytest.mark.asyncio
async def test_team_tools_take_no_identity_tenant_or_connection_argument(connections):
    schemas = {
        t.name: t.input_schema
        for t in server._build_tools()
        if t.name.startswith("orkmind_team_memory_")
    }
    assert {name: set(s["properties"]) for name, s in schemas.items()} == {
        "orkmind_team_memory_list": {"team_id", "importance"},
        "orkmind_team_memory_get": {"team_id", "id"},
        "orkmind_team_memory_index": {"team_id"},
    }
    for name, schema in schemas.items():
        assert schema["additionalProperties"] is False
        for extra in ("person_id", "login", "profile", "tenant_id", "database_url", "conninfo"):
            await assert_refused("memory.query.invalid", name, {**CALLS[name], extra: "other"})
    assert connections == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, 1, "", "team\x00example", ["team-example"]])
async def test_invalid_identifier_is_refused_before_connecting(connections, bad):
    for name, arguments in CALLS.items():
        await assert_refused("memory.query.invalid", name, {**arguments, "team_id": bad})
    await assert_refused("memory.query.invalid", "orkmind_team_memory_get", {**QUERY, "id": bad})
    await assert_refused("memory.query.invalid", "orkmind_team_memory_get", QUERY)
    assert connections == []


def test_only_active_member_reads_through_the_tools():
    database = InMemoryTeamDatabase(InstanceDeclaration(TEAM, "synthetic"))
    database.put_catalog(CORPUS["catalog"])
    database.put_record(RECORD)
    database.add_person("login-member", "person-member")
    database.add_member("person-member", RECORD["team_id"], "reader")
    member = database.connect("login-member")
    target = ("synthetic", RECORD["team_id"])

    assert orkmind_team_memory_get(member, *target, RECORD["id"]) == RECORD
    assert orkmind_team_memory_list(member, *target)["records"] == [RECORD]
    with pytest.raises(ValueError, match="^memory.record.not-found$"):
        orkmind_team_memory_get(member, *target, "mem-missing")

    database.revoke_member("person-member", RECORD["team_id"])
    with pytest.raises(ValueError, match="^memory.access.forbidden$"):
        orkmind_team_memory_list(member, *target)
    for record_id in (RECORD["id"], "mem-missing"):
        with pytest.raises(ValueError, match="^memory.access.forbidden$"):
            orkmind_team_memory_get(member, *target, record_id)


OTHER_TEAM = {**RECORD, "id": "mem-other", "team_id": "team-other", "content": "Other content."}


@pytest.fixture
def organization():
    """A base da Organização com o índice de dois times, publicado pelo serviço."""
    declaration = InstanceDeclaration(TEAM, "synthetic")
    team = InMemoryTeamDatabase(declaration)
    item = next(i for i in CORPUS["catalog"] if i["kind"] == "team")
    team.put_catalog([*CORPUS["catalog"], {**item, "id": "team-other", "title": "Other team"}])
    team.operators.add("login-operator")
    database = InMemoryOrganizationDatabase(InstanceDeclaration(ORGANIZATION, "synthetic"))
    database.add_person("login-reader", "person-reader")
    for record in (RECORD, OTHER_TEAM):
        team.put_record(record)
        database.add_publisher("login-publisher", "synthetic", record["team_id"])
        publish_team_index(
            team.connect("login-operator"),
            database.connect("login-publisher"),
            "synthetic",
            record["team_id"],
        )
    return database


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"team_id": "team-other"}])
async def test_index_tool_returns_each_team_without_content(
    connections, monkeypatch, organization, arguments
):
    monkeypatch.setattr(
        team_memory_organization,
        "PostgresOrganizationInstance",
        lambda _: organization.connect("login-reader"),
    )
    result = await server._call_tool_handler(
        None, CallToolRequestParams(name="orkmind_team_memory_index", arguments=arguments)
    )
    assert not result.is_error
    answer = json.loads(result.content[0].text)
    assert set(answer) == {"schema", "tenant_id", "teams"}
    assert answer["schema"] == "orkmind.team-memory-index-list/v1"
    assert answer["tenant_id"] == "synthetic"

    wanted = arguments.get("team_id")
    published = [r for r in (RECORD, OTHER_TEAM) if wanted in (None, r["team_id"])]
    assert [group["team_id"] for group in answer["teams"]] == [r["team_id"] for r in published]
    for group, record in zip(answer["teams"], published, strict=True):
        assert set(group) == {"team_id", "catalog", "entries"}
        assert [i["id"] for i in group["catalog"] if i["kind"] == "team"] == [record["team_id"]]
        copied = ("tenant_id", "id", "team_id", "title", "context", "layer_tags", "importance")
        assert group["entries"] == [
            {
                "schema": "orkmind.team-memory-index-entry/v1",
                **{field: record[field] for field in copied},
            }
        ]
        assert record["content"] not in result.content[0].text
    assert connections == [ORGANIZATION_DATABASE]


def test_only_active_person_of_the_organization_reads_the_index_tool(organization):
    reader = organization.connect("login-reader")
    assert orkmind_team_memory_index(reader, "synthetic", "team-missing")["teams"] == []

    organization.deactivate_person("person-reader")
    for login in ("login-reader", "login-unknown"):
        instance = organization.connect(login)
        with pytest.raises(ValueError, match="^memory.access.forbidden$"):
            orkmind_team_memory_index(instance, "synthetic")
        assert instance.reads == []
