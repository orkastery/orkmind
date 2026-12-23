"""Team memory index entry v1 (RM-121 F2 of orkastery). Deterministic contract, no storage.

What the Organization instance keeps about a team memory: title, context, layer tags, importance
and team, plus the ids needed to open the record in the Team instance. The content, the author
and the hash of the record never enter the index: the hash covers the content and would confirm
a guess about it.
"""

from __future__ import annotations

import copy
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, ValidationError

from orkmind.core.company_brain import Identifier
from orkmind.core.team_memory import CatalogRef, Closed, LayerTag, Title

INDEX_ENTRY_SCHEMA = "orkmind.team-memory-index-entry/v1"

# The only fields copied from a record. A new record field stays out until it is listed here.
COPIED_FIELDS = ("tenant_id", "id", "team_id", "title", "context", "layer_tags", "importance")


class IndexEntry(Closed):
    schema_: Literal["orkmind.team-memory-index-entry/v1"] = Field(alias="schema")
    tenant_id: Identifier
    id: Identifier
    team_id: Identifier
    title: Title
    context: CatalogRef
    layer_tags: Annotated[list[LayerTag], Field(min_length=1, max_length=30)]
    importance: Literal["low", "medium", "important", "mandatory"]


INDEX_ENTRY_ADAPTER = TypeAdapter(IndexEntry)


def index_entry_contract_schema() -> dict[str, Any]:
    """The JSON Schema written to `src/orkmind/contracts/team-memory-index-entry.v1.json`.

    Top-level keys sorted.
    """
    schema = INDEX_ENTRY_ADAPTER.json_schema()
    schema.update(
        {
            "$id": INDEX_ENTRY_SCHEMA,
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "x-semantic-validation": "team_memory_index.validate_index_entry; RM-121 F2",
        }
    )
    return dict(sorted(schema.items()))


def _conforms(entry: dict[str, Any]) -> bool:
    try:
        INDEX_ENTRY_ADAPTER.validate_python(entry)
    except ValidationError:
        return False
    tags = {(t["layer"], t["context"]["kind"], t["context"]["id"]) for t in entry["layer_tags"]}
    return entry["title"].strip() != "" and len(tags) == len(entry["layer_tags"])


def validate_index_entry(entry: object) -> dict[str, Any]:
    """Return a copy of the entry or raise ValueError("memory.index.invalid").

    The refusal carries no value of the entry, which may hold content sent by mistake.
    """
    if not isinstance(entry, dict) or not _conforms(entry):
        raise ValueError("memory.index.invalid")
    return copy.deepcopy(entry)


def index_entry_from_record(record: object) -> dict[str, Any]:
    """Build the entry of a team memory record, copying only `COPIED_FIELDS`."""
    if not isinstance(record, dict):
        raise ValueError("memory.index.invalid")
    copied = {field: record[field] for field in COPIED_FIELDS if field in record}
    return validate_index_entry({"schema": INDEX_ENTRY_SCHEMA, **copied})
