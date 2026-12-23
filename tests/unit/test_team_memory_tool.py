"""RM-121 (orkastery): a leitura das memórias do time pelas tools MCP."""

import json
from pathlib import Path

import psycopg
import pytest
from mcp.types import CallToolRequestParams

from orkmind.core.team_memory_access import TEAM, InstanceDeclaration
from orkmind.mcp import server
from orkmind.mcp.tools import orkmind_team_memory_get, orkmind_team_memory_list
from tests.unit.team_memory_in_memory import InMemoryTeamDatabase

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text()
)
RECORD = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")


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


@pytest.mark.asyncio
async def test_list_returns_the_documented_shape():
    store = FakeStore()
    out = await orkmind_team_memory_list(store, "synthetic", RECORD["team_id"], ["mandatory"])
    assert out == {
        "schema": "orkmind.team-memory-list/v1",
        "tenant_id": "synthetic",
        "team_id": RECORD["team_id"],
        "catalog": CORPUS["catalog"],
        "records": [RECORD],
    }
    assert ("records", "synthetic", RECORD["team_id"], ["mandatory"]) in store.calls


@pytest.mark.asyncio
async def test_list_without_filter_passes_none():
    store = FakeStore()
    await orkmind_team_memory_list(store, "synthetic", RECORD["team_id"])
    assert ("records", "synthetic", RECORD["team_id"], None) in store.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [["critical"], ["crítico"], "mandatory", [1]])
async def test_list_refuses_unknown_importance(bad):
    with pytest.raises(ValueError, match="^memory.query.importance-invalid$"):
        await orkmind_team_memory_list(FakeStore(), "synthetic", RECORD["team_id"], bad)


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


# F2: a instância do Time configurada, o vínculo e as recusas que chegam ao cliente.

LOCAL_DATABASE = "host=local.example dbname=local"
TEAM_DATABASE = "host=team.example dbname=team user=login-example"
SECRET = "SENSITIVE host=team.example user=login-example content of a memory"
QUERY = {"team_id": RECORD["team_id"]}
CALLS = {
    "orkmind_team_memory_list": QUERY,
    "orkmind_team_memory_get": {**QUERY, "id": RECORD["id"]},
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
    """As duas bases configuradas. Guarda cada conexão pedida; nenhuma chega a um servidor."""
    opened = []

    def connect(conninfo, **_):
        opened.append(conninfo)
        return BrokenConnection()

    monkeypatch.setenv("ORKMIND_TEAM_TENANT", "synthetic")
    monkeypatch.setenv("ORKMIND_DATABASE_URL", LOCAL_DATABASE)
    monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", TEAM_DATABASE)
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
    if configured is None:
        monkeypatch.delenv("ORKMIND_TEAM_DATABASE_URL")
    else:
        monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", configured)
    await assert_refused("memory.configuration.missing", name, CALLS[name])
    assert connections == []


@pytest.mark.asyncio
@each_tool
async def test_team_read_uses_only_the_team_connection(connections, name):
    await assert_refused("memory.instance.unavailable", name, CALLS[name])
    assert connections == [TEAM_DATABASE]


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
async def test_team_tools_take_no_identity_tenant_or_connection_argument(connections):
    schemas = {
        t.name: t.input_schema
        for t in server._build_tools()
        if t.name.startswith("orkmind_team_memory_")
    }
    assert {name: set(s["properties"]) for name, s in schemas.items()} == {
        "orkmind_team_memory_list": {"team_id", "importance"},
        "orkmind_team_memory_get": {"team_id", "id"},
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


@pytest.mark.asyncio
async def test_only_active_member_reads_through_the_tools():
    database = InMemoryTeamDatabase(InstanceDeclaration(TEAM, "synthetic"))
    database.put_catalog(CORPUS["catalog"])
    database.put_record(RECORD)
    database.add_person("login-member", "person-member")
    database.add_member("person-member", RECORD["team_id"], "reader")
    member = database.connect("login-member")
    target = ("synthetic", RECORD["team_id"])

    assert await orkmind_team_memory_get(member, *target, RECORD["id"]) == RECORD
    assert (await orkmind_team_memory_list(member, *target))["records"] == [RECORD]
    with pytest.raises(ValueError, match="^memory.record.not-found$"):
        await orkmind_team_memory_get(member, *target, "mem-missing")

    database.revoke_member("person-member", RECORD["team_id"])
    with pytest.raises(ValueError, match="^memory.access.forbidden$"):
        await orkmind_team_memory_list(member, *target)
    for record_id in (RECORD["id"], "mem-missing"):
        with pytest.raises(ValueError, match="^memory.access.forbidden$"):
            await orkmind_team_memory_get(member, *target, record_id)
