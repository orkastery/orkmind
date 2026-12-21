"""Team memory v1 (RM-121 F1 of orkastery). Deterministic contract, no storage or authority grant.

The record a builder shares with a team and the catalog item that gives the record its context.
The `ork` validates before sending with the same refusals, in the same order
(`core/src/team-memory-contract.ts`); the corpus in `tests/fixtures/team-memory-v1.json` is
shared byte for byte with the `ork`.
"""

from __future__ import annotations

import copy
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from orkmind.core.company_brain import Identifier

CONTRACT_ID = "orkmind.team-memory/v1"
RECORD_SCHEMA = "orkmind.team-memory-record/v1"
CATALOG_ITEM_SCHEMA = "orkmind.team-memory-catalog-item/v1"

# Owner decision 2: four importances; there is no `critical`, `mandatory` holds it.
IMPORTANCES = ("low", "medium", "important", "mandatory")
LAYERS = ("architecture", "engineering", "factory")
KINDS = ("system", "platform", "component", "environment", "team")
PROFILES = ("reader", "builder", "maintainer", "architect", "leadership")

Kind = Literal["system", "platform", "component", "environment", "team"]
Title = Annotated[str, Field(min_length=1, max_length=160)]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CatalogRef(Closed):
    kind: Kind
    id: Identifier


class LayerTag(Closed):
    layer: Literal["architecture", "engineering", "factory"]
    context: CatalogRef


class Author(Closed):
    person_id: Identifier
    machine_id: Identifier
    profile: Literal["reader", "builder", "maintainer", "architect", "leadership"]


class Record(Closed):
    schema_: Literal["orkmind.team-memory-record/v1"] = Field(alias="schema")
    tenant_id: Identifier
    id: Identifier
    title: Title
    content: Annotated[str, Field(min_length=1, max_length=20000)]
    importance: Literal["low", "medium", "important", "mandatory"]
    context: CatalogRef
    layer_tags: Annotated[list[LayerTag], Field(min_length=1, max_length=30)]
    team_id: Identifier
    author: Author


class CatalogItem(Closed):
    schema_: Literal["orkmind.team-memory-catalog-item/v1"] = Field(alias="schema")
    tenant_id: Identifier
    id: Identifier
    kind: Kind
    title: Title


RECORD_ADAPTER = TypeAdapter(Record)
CATALOG_ADAPTER = TypeAdapter(CatalogItem)
ADAPTER = TypeAdapter(Union[Record, CatalogItem])


def contract_schema() -> dict[str, Any]:
    """The JSON Schema written to `src/orkmind/contracts/team-memory.v1.json`.

    Top-level keys sorted.
    """
    schema = ADAPTER.json_schema()
    schema.update(
        {
            "$id": CONTRACT_ID,
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "x-semantic-validation": "team_memory.semantic and validate_record; RM-121 F1",
        }
    )
    return dict(sorted(schema.items()))


def _refuse(reason: str):
    # No untrusted content (including possible secrets) in diagnostics: only the typed reason.
    raise ValueError(reason) from None


def _missing(value: dict, key: str) -> bool:
    return key not in value or value[key] is None or value[key] == ""


def _conforms(adapter: TypeAdapter, value: object) -> bool:
    try:
        adapter.validate_python(value)
        return True
    except ValidationError:
        return False


def _key(ref: dict) -> tuple[str, str]:
    return (ref["kind"], ref["id"])


def validate_catalog(items: object) -> list[dict]:
    """The team catalog: contract items, a single tenant, no repeated (kind, id) pair."""
    if not isinstance(items, list) or not all(_conforms(CATALOG_ADAPTER, i) for i in items):
        _refuse("memory.catalog.invalid")
    copied = copy.deepcopy(items)
    if len({_key(i) for i in copied}) != len(copied) or len({i["tenant_id"] for i in copied}) > 1:
        _refuse("memory.catalog.conflict")
    return copied


def validate_record(record: object, catalog: object) -> dict:
    """Validate a record against the contract and the catalog.

    Return a copy or raise ValueError(<reason>).

    The fields of the F1 exit criterion are checked before the schema, so the refusal names
    the missing field.
    The first rule that fails decides the reason
    (order of `docs/referencia/contratos/memoria-do-time-rm121.md`).
    """
    items = validate_catalog(catalog)
    if not isinstance(record, dict):
        _refuse("memory.record.invalid")
    if _missing(record, "importance"):
        _refuse("memory.record.importance-missing")
    if not (isinstance(record["importance"], str) and record["importance"] in IMPORTANCES):
        _refuse("memory.record.importance-invalid")
    if _missing(record, "context"):
        _refuse("memory.record.context-missing")
    tags = record.get("layer_tags")
    if not isinstance(tags, list) or len(tags) == 0:
        _refuse("memory.record.layer-tag-missing")
    if any(not isinstance(t, dict) or _missing(t, "context") for t in tags):
        _refuse("memory.record.layer-tag-context-missing")
    author = record.get("author")
    if (
        isinstance(author, dict)
        and "profile" in author
        and not (isinstance(author["profile"], str) and author["profile"] in PROFILES)
    ):
        _refuse("memory.record.author-profile-invalid")
    if (
        not _conforms(RECORD_ADAPTER, record)
        or record["title"].strip() == ""
        or record["content"].strip() == ""
    ):
        _refuse("memory.record.invalid")
    copied = copy.deepcopy(record)
    # A reader only reads: never writes nor submits memory to the team.
    if copied["author"]["profile"] == "reader":
        _refuse("memory.record.author-cannot-write")
    if any(i["tenant_id"] != copied["tenant_id"] for i in items):
        _refuse("memory.record.tenant-mismatch")
    in_catalog = {_key(i) for i in items}
    if _key(copied["context"]) not in in_catalog:
        _refuse("memory.record.context-not-in-catalog")
    if any(_key(t["context"]) not in in_catalog for t in copied["layer_tags"]):
        _refuse("memory.record.layer-tag-context-not-in-catalog")
    if len({(t["layer"],) + _key(t["context"]) for t in copied["layer_tags"]}) != len(
        copied["layer_tags"]
    ):
        _refuse("memory.record.layer-tag-duplicate")
    if ("team", copied["team_id"]) not in in_catalog:
        _refuse("memory.record.team-not-in-catalog")
    return copied
