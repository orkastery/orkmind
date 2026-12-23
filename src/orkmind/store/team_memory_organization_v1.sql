-- RM-121 F2 (orkastery): publishers of an Organization instance, the index and its catalog.
-- Runs after team_memory_instance_v1.sql, in the same transaction.
CREATE TABLE IF NOT EXISTS team_memory_publishers (
    login      text        NOT NULL,
    team_id    text        NOT NULL,
    active     boolean     NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (login, team_id)
);

-- A CHECK takes no subquery, so the comparison between tags lives in a function. Its search_path is
-- fixed because it runs with the one of whoever writes.
CREATE OR REPLACE FUNCTION team_memory_distinct_tags(tags jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE SET search_path = pg_catalog
    AS $$
        SELECT CASE WHEN jsonb_typeof(tags) = 'array' THEN
            (SELECT count(*) = count(DISTINCT tag) FROM jsonb_array_elements(tags) AS tag)
        ELSE false END
    $$;

-- The team is part of both keys: two teams may use the same id and name the same item differently.
-- The checks refuse anything outside the contract, because a publisher may write without the
-- service. Only the title is free text: every other string is an identifier. The predicates are
-- strict, so a missing field is an error, `@@` gives null and IS TRUE refuses it. The title needs
-- one character that is not white space, listed as in the service because `\s` varies by locale.
CREATE TABLE IF NOT EXISTS team_memory_index (
    tenant_id  text        NOT NULL,
    team_id    text        NOT NULL,
    id         text        NOT NULL,
    entry      jsonb       NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, team_id, id),
    CONSTRAINT team_memory_index_contract CHECK ((
        jsonb_typeof(entry) = 'object'
        AND entry - '{schema,tenant_id,id,team_id,title,context,layer_tags,importance}'::text[] = '{}'
        AND entry ->> 'schema' = 'orkmind.team-memory-index-entry/v1'
        AND entry ->> 'tenant_id' = tenant_id
        AND entry ->> 'team_id' = team_id
        AND entry ->> 'id' = id
        AND entry ->> 'importance' IN ('low','medium','important','mandatory')
        AND jsonb_typeof(entry -> 'title') = 'string'
        AND char_length(entry ->> 'title') BETWEEN 1 AND 160
        AND entry ->> 'title' ~ '[^\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]'
        AND entry #>> '{context,kind}' IN ('system','platform','component','environment','team')
        AND entry @@ 'strict $.layer_tags.size() >= 1 && $.layer_tags.size() <= 30
            && exists($.context.kind) && exists($.context.id) && exists($.layer_tags[*].layer)
            && exists($.layer_tags[*].context.kind) && exists($.layer_tags[*].context.id)
            && !exists($.context.keyvalue() ? (@.key != "kind" && @.key != "id"))
            && !exists($.layer_tags[*].keyvalue() ? (@.key != "layer" && @.key != "context"))
            && !exists($.layer_tags[*].context.keyvalue() ? (@.key != "kind" && @.key != "id"))
            && !exists($.context.* ? (@.type() != "string"))
            && !exists($.layer_tags[*].layer ? (@.type() != "string"))
            && !exists($.layer_tags[*].context.* ? (@.type() != "string"))
            && !exists($.layer_tags[*].layer ? (@ != "architecture" && @ != "engineering"
                && @ != "factory"))
            && !exists($.layer_tags[*].context.kind ? (@ != "system" && @ != "platform"
                && @ != "component" && @ != "environment" && @ != "team"))'
        AND team_memory_distinct_tags(entry -> 'layer_tags')
        AND (entry - 'title') @@ 'strict !exists($.** ? (@.type() == "string"
            && !(@ like_regex "^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}$")))'
    ) IS TRUE)
);

CREATE TABLE IF NOT EXISTS team_memory_index_catalog (
    tenant_id  text        NOT NULL,
    team_id    text        NOT NULL,
    kind       text        NOT NULL CHECK (kind IN ('system','platform','component','environment','team')),
    id         text        NOT NULL,
    item       jsonb       NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, team_id, kind, id),
    CONSTRAINT team_memory_index_catalog_contract CHECK ((
        jsonb_typeof(item) = 'object'
        AND item - '{schema,tenant_id,id,kind,title}'::text[] = '{}'
        AND item ->> 'schema' = 'orkmind.team-memory-catalog-item/v1'
        AND item ->> 'tenant_id' = tenant_id
        AND item ->> 'kind' = kind
        AND item ->> 'id' = id
        AND jsonb_typeof(item -> 'title') = 'string'
        AND char_length(item ->> 'title') BETWEEN 1 AND 160
        AND (item - 'title') @@ 'strict !exists($.** ? (@.type() == "string"
            && !(@ like_regex "^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}$")))'
    ) IS TRUE)
);

ALTER TABLE team_memory_publishers ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_memory_index ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_memory_index_catalog ENABLE ROW LEVEL SECURITY;

CREATE POLICY team_memory_publishers_read ON team_memory_publishers FOR SELECT
    USING (active AND login = session_user::text);

-- An active person reads every team. A publisher reads only the teams it publishes: without that,
-- PostgreSQL would skip its updates and deletes in silence. The policies name the login in full
-- and do not rely on those of the control tables. One policy for each command: FOR ALL would
-- also widen the reading.
CREATE POLICY team_memory_index_read ON team_memory_index FOR SELECT
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND (
            EXISTS (
                SELECT 1 FROM team_memory_people p WHERE p.active AND p.login = session_user::text
            )
            OR team_id IN (
                SELECT p.team_id FROM team_memory_publishers p
                WHERE p.active AND p.login = session_user::text
            )
        )
    );

CREATE POLICY team_memory_index_insert ON team_memory_index FOR INSERT
    WITH CHECK (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND team_id IN (
            SELECT p.team_id FROM team_memory_publishers p
            WHERE p.active AND p.login = session_user::text
        )
    );

-- Without WITH CHECK, the new row obeys the same rule: an entry does not move to another team.
CREATE POLICY team_memory_index_update ON team_memory_index FOR UPDATE
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND team_id IN (
            SELECT p.team_id FROM team_memory_publishers p
            WHERE p.active AND p.login = session_user::text
        )
    );

CREATE POLICY team_memory_index_delete ON team_memory_index FOR DELETE
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND team_id IN (
            SELECT p.team_id FROM team_memory_publishers p
            WHERE p.active AND p.login = session_user::text
        )
    );

CREATE POLICY team_memory_index_catalog_read ON team_memory_index_catalog FOR SELECT
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND (
            EXISTS (
                SELECT 1 FROM team_memory_people p WHERE p.active AND p.login = session_user::text
            )
            OR team_id IN (
                SELECT p.team_id FROM team_memory_publishers p
                WHERE p.active AND p.login = session_user::text
            )
        )
    );

CREATE POLICY team_memory_index_catalog_insert ON team_memory_index_catalog FOR INSERT
    WITH CHECK (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND team_id IN (
            SELECT p.team_id FROM team_memory_publishers p
            WHERE p.active AND p.login = session_user::text
        )
    );

CREATE POLICY team_memory_index_catalog_update ON team_memory_index_catalog FOR UPDATE
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND team_id IN (
            SELECT p.team_id FROM team_memory_publishers p
            WHERE p.active AND p.login = session_user::text
        )
    );

CREATE POLICY team_memory_index_catalog_delete ON team_memory_index_catalog FOR DELETE
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'organization')
        AND team_id IN (
            SELECT p.team_id FROM team_memory_publishers p
            WHERE p.active AND p.login = session_user::text
        )
    );
