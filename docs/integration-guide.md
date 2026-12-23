# OrkMind Integration Guide

OrkMind integrates with AI agent runtimes as a semantic memory layer. The MVP supports
two integrators:

## 1. Claude Code (via MCP Server)

OrkMind runs as an MCP server over stdio, exposing 13 tools that Claude Code can call.

### Setup

See [MCP Setup](mcp-setup.md) for detailed instructions.

### Available Tools

| Tool | Description |
|------|-------------|
| `orkmind_query` | Query memories for current context (with detection) |
| `orkmind_get_rules` | Get all mandatory rules matching tags |
| `orkmind_add` | Add a new memory entry |
| `orkmind_update` | Update an existing entry |
| `orkmind_delete` | Delete an entry |
| `orkmind_list` | List entries by collection |
| `orkmind_stats` | Get store statistics |
| `orkmind_guardrail_check` | Audit which governed rules are present in a session (read-only) |
| `orkmind_handoff` | Validate and store a session handoff package |
| `orkmind_brain` | Call the versioned Company Brain API |
| `orkmind_team_memory_list` | List the memories of a team, for its active members |
| `orkmind_team_memory_get` | Open one team memory with its content, for active members of the team |
| `orkmind_team_memory_index` | List the index the teams published to the Organization, without the content |

The three `orkmind_team_memory_*` tools do not read the local memory. The connection and the
tenant come only from environment variables, never from a tool argument:

| Variable | Used by |
|----------|---------|
| `ORKMIND_TEAM_DATABASE_URL` | `orkmind_team_memory_list` and `orkmind_team_memory_get` |
| `ORKMIND_ORGANIZATION_DATABASE_URL` | `orkmind_team_memory_index` |
| `ORKMIND_TEAM_TENANT` | All three |

Without the variables it needs, a tool answers `memory.configuration.missing`.

### How Claude Code Uses OrkMind

1. Install the SKILL.md (see `skills/claude-code/SKILL.md`)
2. Before taking actions, Claude queries OrkMind for mandatory rules
3. Context detection infers relevant tags from conversation and files
4. Mandatory rules are always injected into the response context

## 2. Hermes Agent (via MemoryProvider)

OrkMind provides a MemoryProvider that Hermes can use as its memory backend.

### Setup

See [Hermes Setup](hermes-setup.md) for detailed instructions.

### Provider Interface

```python
from orkmind.hermes.provider import OrkMindMemoryProvider

provider = OrkMindMemoryProvider()

# Recall memories for current context
memories = await provider.recall(
    context="deploying the app",
    tags={"skill": ["deploy"]},
)

# Store a new memory
await provider.store_memory(
    content="Deploy requires approval from team lead",
    collection="rule",
    tags={"skill": ["deploy"]},
    mandatory=True,
)

# Get mandatory rules
rules = await provider.get_rules(tags={"skill": ["deploy"]})
```

## Architecture

Both integrators share the same core:

```
Claude Code -> MCP Server -> SemanticLayer -> MemoryStore -> PostgreSQL
Hermes      -> Provider   -> SemanticLayer -> MemoryStore -> PostgreSQL
```

The SemanticLayer handles:
- Ontology validation (23 collections, 11 tag dimensions)
- Context detection (keyword + file path detectors)
- Mandatory rule injection
- Token budget management
- Priority-based ordering
