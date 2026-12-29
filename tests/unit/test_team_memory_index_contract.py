"""RM-121 F2 (orkastery): o contrato orkmind.team-memory-index-entry/v1.

A entrada do índice não leva conteúdo, autor nem hash do registro.
"""

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from orkmind.core.team_memory_index import (
    INDEX_ENTRY_SCHEMA,
    index_entry_contract_schema,
    index_entry_from_record,
    validate_index_entry,
)
from orkmind.store.team_memory_organization import PostgresOrganizationInstance

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/gerar_contrato_team_memory.py"
CONTRACTS = ROOT / "src/orkmind/contracts"
CONTRACT_FILES = (
    "team-memory.v1.json",
    "team-memory-index-entry.v1.json",
    "team-identity.v1.json",
)
CORPUS = json.loads((ROOT / "tests/fixtures/team-memory-v1.json").read_text(encoding="utf-8"))
RECORDS = [c for c in CORPUS["cases"] if c["valid"]]
RECORD = next(c["value"] for c in RECORDS if c["name"] == "complete record")
FIELDS = {
    "schema",
    "tenant_id",
    "id",
    "team_id",
    "title",
    "context",
    "layer_tags",
    "importance",
}


def refused(call, value):
    with pytest.raises(ValueError) as caught:
        call(value)
    assert str(caught.value) == "memory.index.invalid"
    # O erro do Pydantic traz o valor recusado, então não pode vir encadeado.
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("case", RECORDS, ids=lambda c: c["name"])
def test_entry_copies_only_the_index_fields(case):
    record = case["value"]
    entry = index_entry_from_record(record)
    assert set(entry) == FIELDS
    assert entry["schema"] == INDEX_ENTRY_SCHEMA
    assert all(entry[field] == record[field] for field in FIELDS - {"schema"})
    assert record["content"] not in json.dumps(entry, ensure_ascii=False)
    assert validate_index_entry(entry) == entry


@pytest.mark.parametrize(
    "extra",
    [
        {"content": RECORD["content"]},
        {"author": RECORD["author"]},
        {"content_hash": "0" * 64},
    ],
    ids=lambda e: next(iter(e)),
)
def test_entry_refuses_content_author_and_hash(extra):
    refused(validate_index_entry, {**index_entry_from_record(RECORD), **extra})


def test_unknown_record_field_stays_out_of_the_entry():
    entry = index_entry_from_record({**RECORD, "content_hash": "0" * 64, "summary": "resumo"})
    assert entry == index_entry_from_record(RECORD)


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_entry_requires_every_field(field):
    entry = index_entry_from_record(RECORD)
    del entry[field]
    refused(validate_index_entry, entry)


OUTSIDE_THE_CONTRACT = pytest.mark.parametrize(
    "change",
    [
        {"schema": "orkmind.team-memory-record/v1"},
        {"title": "   "},
        {"title": "x" * 161},
        {"importance": "critical"},
        {"layer_tags": []},
        {"layer_tags": [RECORD["layer_tags"][0], RECORD["layer_tags"][0]]},
        {"layer_tags": [{**RECORD["layer_tags"][0], "content": "x"}]},
        {"context": {**RECORD["context"], "content": "x"}},
        {"context": {"kind": "project", "id": "prod-example"}},
        {"layer_tags": [{**RECORD["layer_tags"][0], "layer": "security"}]},
        {"team_id": ""},
        {"id": 7},
    ],
    ids=lambda c: json.dumps(c)[:50],
)


@OUTSIDE_THE_CONTRACT
def test_entry_refuses_values_outside_the_contract(change):
    refused(validate_index_entry, {**index_entry_from_record(RECORD), **change})


class StoredEntries:
    """Uma conexão que devolve as entradas como se já estivessem na base da Organização."""

    autocommit = True

    def __init__(self, *entries):
        self._rows = [
            {"team_id": RECORD["team_id"], "part": "entries", "value": entry} for entry in entries
        ]

    def execute(self, *_):
        return self

    def fetchall(self):
        return self._rows


@OUTSIDE_THE_CONTRACT
def test_reading_refuses_a_stored_entry_outside_the_contract(change):
    valid = index_entry_from_record(RECORD)
    [group] = PostgresOrganizationInstance(StoredEntries(valid)).list_index("synthetic")
    assert group["entries"] == [valid]
    instance = PostgresOrganizationInstance(StoredEntries(valid, {**valid, **change}))
    refused(instance.list_index, "synthetic")


@pytest.mark.parametrize("value", [None, "texto", [RECORD]], ids=["none", "text", "list"])
def test_refuses_what_is_not_an_object(value):
    refused(validate_index_entry, value)
    refused(index_entry_from_record, value)


def test_record_without_an_index_field_is_refused():
    refused(index_entry_from_record, {k: v for k, v in RECORD.items() if k != "importance"})


def test_entry_is_copied_not_aliased():
    record = copy.deepcopy(RECORD)
    entry = index_entry_from_record(record)
    entry["context"]["id"] = "changed"
    entry["layer_tags"].clear()
    assert record == RECORD


def test_schema_is_the_canonical_model():
    text = (CONTRACTS / "team-memory-index-entry.v1.json").read_text(encoding="utf-8")
    stored = json.loads(text)
    assert text == json.dumps(index_entry_contract_schema(), indent=2, ensure_ascii=False) + "\n"
    assert stored["$id"] == INDEX_ENTRY_SCHEMA
    assert set(stored["properties"]) == set(stored["required"]) == FIELDS
    assert stored["additionalProperties"] is False
    for definition in stored["$defs"].values():
        assert definition["additionalProperties"] is False


@pytest.mark.parametrize("changed", [None, *CONTRACT_FILES])
def test_script_checks_every_contract(tmp_path, changed):
    script = tmp_path / "scripts" / SCRIPT.name
    contracts = tmp_path / "src/orkmind/contracts"
    script.parent.mkdir()
    contracts.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    for name in CONTRACT_FILES:
        shutil.copy(CONTRACTS / name, contracts / name)
    if changed:
        (contracts / changed).write_text("{}\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(script), "--conferir"], capture_output=True, text=True, check=False
    )
    assert done.returncode == (1 if changed else 0), done.stderr
    assert changed is None or changed in done.stderr
