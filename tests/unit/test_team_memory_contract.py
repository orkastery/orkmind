"""RM-121 F1 (orkastery): o contrato orkmind.team-memory/v1.

As mesmas recusas do `ork`, na mesma ordem.
"""

import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

from orkmind.core.team_memory import (
    CATALOG_ADAPTER,
    IMPORTANCES,
    KINDS,
    LAYERS,
    PROFILES,
    RECORD_ADAPTER,
    contract_schema,
    validate_catalog,
    validate_record,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/team-memory-v1.json"
CORPUS = json.loads(FIXTURE.read_text())
# sha256 de core/test/fixtures/team-memory-v1.json do orkastery
# (main de 18/12/2026, PR #384): o corpus é comum.
ORK_CORPUS_SHA256 = "052c993d79a9b15ffd3bb2f857cc2d9d957deaa25c5dabb343c02810a4ff705a"


@pytest.mark.parametrize("case", CORPUS["cases"], ids=lambda c: c["name"])
def test_corpus_case(case):
    if case["valid"]:
        assert validate_record(case["value"], CORPUS["catalog"]) == case["value"]
    else:
        with pytest.raises(ValueError, match=f"^{re.escape(case['reason'])}$"):
            validate_record(case["value"], CORPUS["catalog"])


def test_fixture_is_the_ork_corpus():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == ORK_CORPUS_SHA256


def test_schema_is_the_canonical_model():
    stored = json.loads((ROOT / "src/orkmind/contracts/team-memory.v1.json").read_text())
    assert stored == contract_schema()
    assert stored["$id"] == "orkmind.team-memory/v1"
    for definition in stored["$defs"].values():
        assert definition["additionalProperties"] is False
    assert "critical" not in json.dumps(stored)


def test_values_of_the_contract():
    assert IMPORTANCES == ("low", "medium", "important", "mandatory")
    assert LAYERS == ("architecture", "engineering", "factory")
    assert KINDS == ("system", "platform", "component", "environment", "team")
    assert PROFILES == ("reader", "builder", "maintainer", "architect", "leadership")
    assert RECORD_ADAPTER is not None and CATALOG_ADAPTER is not None


def test_catalog_conflicts():
    catalog = CORPUS["catalog"]
    assert validate_catalog(catalog) == catalog
    with pytest.raises(ValueError, match="^memory.catalog.conflict$"):
        validate_catalog(catalog + [catalog[0]])
    with pytest.raises(ValueError, match="^memory.catalog.conflict$"):
        validate_catalog(catalog + [{**catalog[1], "id": "plat-2", "tenant_id": "outro"}])
    with pytest.raises(ValueError, match="^memory.catalog.invalid$"):
        validate_catalog([{**catalog[0], "kind": "project"}])
    with pytest.raises(ValueError, match="^memory.catalog.invalid$"):
        validate_catalog([{**catalog[0], "extra": True}])
    with pytest.raises(ValueError, match="^memory.catalog.invalid$"):
        validate_catalog("not a list")


def test_record_is_copied_not_aliased():
    case = next(c for c in CORPUS["cases"] if c["name"] == "complete record")
    value = copy.deepcopy(case["value"])
    out = validate_record(value, CORPUS["catalog"])
    out["title"] = "changed"
    assert value["title"] == case["value"]["title"]
