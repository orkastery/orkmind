"""RM-121 F1 (orkastery): catálogo e registros do time no PostgreSQL, idempotentes e validados."""

import copy
import json
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from orkmind.store.team_memory import TeamMemoryStore

pytestmark = pytest.mark.integration

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text()
)
CATALOG = CORPUS["catalog"]
RECORD = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")


@pytest.fixture
def store():
    dsn = os.environ.get("ORKMIND_TEST_DATABASE_URL")
    if not dsn:
        pytest.fail(
            "team-memory.test.database-unavailable: "
            "isolated ORKMIND_TEST_DATABASE_URL required; no skip"
        )
    conn = psycopg.connect(dsn, autocommit=True, connect_timeout=3)
    schema = "team_memory_test_" + uuid4().hex
    conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    s = TeamMemoryStore(conn)
    s.initialize()
    try:
        yield s
    finally:
        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        conn.close()


def _record(**changes):
    r = copy.deepcopy(RECORD)
    r.update(changes)
    return r


def test_put_and_list_round_trip(store):
    assert store.put_catalog(CATALOG) == ["criado"] * len(CATALOG)
    assert store.put_record(RECORD) == "criado"
    tenant = RECORD["tenant_id"]
    assert sorted(store.list_catalog(tenant), key=lambda i: (i["kind"], i["id"])) == sorted(
        CATALOG, key=lambda i: (i["kind"], i["id"])
    )
    assert store.list_records(tenant, RECORD["team_id"]) == [RECORD]


def test_put_is_idempotent(store):
    store.put_catalog(CATALOG)
    assert store.put_catalog(CATALOG) == ["igual"] * len(CATALOG)
    assert store.put_record(RECORD) == "criado"
    assert store.put_record(RECORD) == "igual"
    assert store.put_record(_record(content="Changed content.")) == "atualizado"
    assert (
        store.list_records(RECORD["tenant_id"], RECORD["team_id"])[0]["content"]
        == "Changed content."
    )


def test_put_record_validates_against_stored_catalog(store):
    store.put_catalog(CATALOG)
    bad = _record(context={"kind": "system", "id": "prod-ausente"})
    with pytest.raises(ValueError, match="^memory.record.context-not-in-catalog$"):
        store.put_record(bad)
    assert store.list_records(RECORD["tenant_id"], RECORD["team_id"]) == []


def test_put_record_without_catalog_is_refused(store):
    with pytest.raises(ValueError, match="^memory.record."):
        store.put_record(RECORD)


def test_list_filters_importance_and_team(store):
    store.put_catalog(CATALOG)
    store.put_record(_record(id="mem-mandatory", importance="mandatory"))
    store.put_record(_record(id="mem-low", importance="low"))
    ids = [
        r["id"] for r in store.list_records(RECORD["tenant_id"], RECORD["team_id"], ["mandatory"])
    ]
    assert ids == ["mem-mandatory"]
    every = [r["id"] for r in store.list_records(RECORD["tenant_id"], RECORD["team_id"])]
    assert every == ["mem-mandatory", "mem-low"]
    assert store.list_records(RECORD["tenant_id"], "team-outro") == []
    with pytest.raises(ValueError, match="^memory.query.importance-invalid$"):
        store.list_records(RECORD["tenant_id"], RECORD["team_id"], ["critical"])


def test_record_id_of_another_team_is_not_overwritten(store):
    team = next(i for i in CATALOG if i["kind"] == "team")
    other = {**team, "id": "team-other", "title": "Other team"}
    store.put_catalog(CATALOG + [other])
    assert store.put_record(RECORD) == "criado"
    with pytest.raises(ValueError, match="^memory.record.team-conflict$"):
        store.put_record(_record(team_id="team-other", content="Taken over."))
    kept = store.list_records(RECORD["tenant_id"], RECORD["team_id"])
    assert kept == [RECORD]
    assert store.list_records(RECORD["tenant_id"], "team-other") == []
