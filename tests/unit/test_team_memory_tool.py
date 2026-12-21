"""RM-121 F1 (orkastery): a leitura das memórias do time por importância, pela tool MCP."""

import json
from pathlib import Path

import pytest

from orkmind.mcp.tools import orkmind_team_memory_list

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text()
)
RECORD = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")


class FakeStore:
    def __init__(self):
        self.calls = []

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
