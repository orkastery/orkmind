-- RM-121 F1 (orkastery): team memory catalog and records. Respects the search_path of the connection.
CREATE TABLE IF NOT EXISTS team_memory_catalog (
    tenant_id  text        NOT NULL,
    kind       text        NOT NULL CHECK (kind IN ('system','platform','component','environment','team')),
    id         text        NOT NULL,
    item       jsonb       NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, kind, id)
);

CREATE TABLE IF NOT EXISTS team_memory_records (
    tenant_id    text        NOT NULL,
    id           text        NOT NULL,
    team_id      text        NOT NULL,
    importance   text        NOT NULL CHECK (importance IN ('low','medium','important','mandatory')),
    record       jsonb       NOT NULL,
    content_hash text        NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id)
);

CREATE INDEX IF NOT EXISTS team_memory_records_team ON team_memory_records (tenant_id, team_id, importance);
