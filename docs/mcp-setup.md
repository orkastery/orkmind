# MCP Server Setup for Claude Code

## Prerequisites

- Python 3.11+
- PostgreSQL with pgvector extension
- OrkMind installed (`pip install -e .`)

## 1. Install OrkMind

```bash
pip install -e .
```

## 2. Configure Database

```bash
export ORKMIND_DATABASE_URL="postgresql://orkmind:senha-de-teste@localhost:5432/orkmind"
```

Or create `~/.orkmind/config.toml`:

```toml
[store]
database_url = "postgresql://orkmind:senha-de-teste@localhost:5432/orkmind"
```

## 3. Add MCP Server to Claude Code

Add to your Claude Code settings (`.claude/settings.json` or global settings):

```json
{
  "mcpServers": {
    "orkmind": {
      "command": "python",
      "args": ["-m", "orkmind.mcp"],
      "env": {
        "ORKMIND_DATABASE_URL": "postgresql://orkmind:senha-de-teste@localhost:5432/orkmind"
      }
    }
  }
}
```

## 4. Install the Skill (Optional)

Copy `skills/claude-code/SKILL.md` to your Claude Code skills directory:

```bash
cp skills/claude-code/SKILL.md ~/.claude/skills/orkmind/SKILL.md
```

This teaches Claude Code to query OrkMind before taking actions.

## 5. Verify

Start Claude Code and check that `orkmind_query` appears in the available tools:

```
> /mcp
```

## Available MCP Tools

- **orkmind_query**: Query memories with context detection
- **orkmind_get_rules**: Get mandatory rules for current context
- **orkmind_add**: Add a new memory
- **orkmind_update**: Update an existing memory
- **orkmind_delete**: Delete a memory
- **orkmind_list**: List memories by collection
- **orkmind_stats**: Get store statistics
- **orkmind_guardrail_check**: Audit which governed rules are present in a session (read-only)
- **orkmind_handoff**: Validate and store a session handoff package
- **orkmind_brain**: Call the versioned Company Brain API
- **orkmind_team_memory_list**: List the memories of a team, for its active members
- **orkmind_team_memory_get**: Open one team memory with its content, for active members of the team
- **orkmind_team_memory_index**: List the index the teams published to the Organization, without the content

The three `orkmind_team_memory_*` tools do not use `ORKMIND_DATABASE_URL`. They need
`ORKMIND_TEAM_TENANT` and the connection to the Team instance (`ORKMIND_TEAM_DATABASE_URL`) or to
the Organization instance (`ORKMIND_ORGANIZATION_DATABASE_URL`). See the
[team memory guide](team-memory.md), in Brazilian Portuguese.
