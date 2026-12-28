-- RM-121 F3 (orkastery): machines of a Team instance and the signed requests they send.
-- Runs after team_memory_team_v1.sql: in the same transaction for a new instance, or alone in one
-- declared by the previous version. Needs PostgreSQL 14 or newer.
--
-- The database does not check Ed25519 signatures. The signed document is stored whole, so that
-- whoever approves a request can check it again.
CREATE TABLE team_memory_machines (
    machine_id    text        PRIMARY KEY,
    tenant_id     text        NOT NULL,
    person_id     text        NOT NULL REFERENCES team_memory_people (person_id),
    declaration   jsonb       NOT NULL,
    evidence      jsonb       NOT NULL,
    active        boolean     NOT NULL DEFAULT true,
    registered_at timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (machine_id, person_id),
    -- A missing field gives null, and IS TRUE refuses it.
    CONSTRAINT team_memory_machines_declaration CHECK ((
        declaration ->> 'schema' = 'orkmind.team-identity-machine/v1'
        AND declaration ->> 'tenant_id' = tenant_id
        AND declaration ->> 'person_id' = person_id
        AND declaration ->> 'machine_id' = machine_id
    ) IS TRUE)
);

-- A received request is not team memory. Its id is never forgotten, whatever happens to it later.
CREATE TABLE team_memory_requests (
    request_id   uuid        PRIMARY KEY,
    tenant_id    text        NOT NULL,
    team_id      text        NOT NULL,
    person_id    text        NOT NULL,
    machine_id   text        NOT NULL,
    request      jsonb       NOT NULL,
    request_hash text        NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    received_at  timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (machine_id, person_id) REFERENCES team_memory_machines (machine_id, person_id),
    -- The policies look at the columns, so the document has to be the one the columns describe.
    CONSTRAINT team_memory_requests_document CHECK ((
        request ->> 'schema' = 'orkmind.team-identity-request/v1'
        AND request ->> 'operation' = 'memory.submit'
        AND request ->> 'request_id' = request_id::text
        AND request ->> 'tenant_id' = tenant_id
        AND request ->> 'team_id' = team_id
        AND request ->> 'person_id' = person_id
        AND request ->> 'machine_id' = machine_id
    ) IS TRUE)
);

ALTER TABLE team_memory_machines ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_memory_requests ENABLE ROW LEVEL SECURITY;

-- A revoked machine stays visible to its person, who is told that it was revoked.
CREATE POLICY team_memory_machines_read ON team_memory_machines FOR SELECT
    USING (person_id IN (
        SELECT p.person_id FROM team_memory_people p
        WHERE p.active AND p.login = session_user::text
    ));

CREATE POLICY team_memory_requests_read ON team_memory_requests FOR SELECT
    USING (person_id IN (
        SELECT p.person_id FROM team_memory_people p
        WHERE p.active AND p.login = session_user::text
    ));

-- Whoever has the login may write without the service, so the rule stands by itself. It names the
-- person, the machine and the membership in full and does not rely on the policies of their tables.
-- There is no policy to update or delete.
CREATE POLICY team_memory_requests_insert ON team_memory_requests FOR INSERT
    WITH CHECK (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'team')
        AND EXISTS (
            SELECT 1 FROM team_memory_people p
            JOIN team_memory_members m ON m.person_id = p.person_id
            JOIN team_memory_machines k ON k.person_id = p.person_id
            WHERE p.active AND p.login = session_user::text
                AND p.person_id = team_memory_requests.person_id
                AND m.active AND m.profile <> 'reader'
                AND m.team_id = team_memory_requests.team_id
                AND k.active AND k.machine_id = team_memory_requests.machine_id
        )
    );

-- Whether an id was already received, from any person. It runs as the owner of the tables, because
-- the policies hide the requests of others, and answers only true or false. RETURN binds the table
-- when the function is created: a temporary table with the same name does not take its place.
CREATE FUNCTION team_memory_request_exists(wanted uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
    RETURN EXISTS (SELECT 1 FROM team_memory_requests r WHERE r.request_id = wanted);

REVOKE ALL ON FUNCTION team_memory_request_exists(uuid) FROM PUBLIC;
