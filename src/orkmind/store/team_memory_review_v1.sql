-- RM-121 F5 (orkastery): the decisions on the memory requests of a Team instance, the form of every
-- stored request and what Architects and Leadership read to decide.
-- Runs after team_memory_identity_v1.sql: in the same transaction for a new instance, or alone in
-- one declared by a previous version. Needs PostgreSQL 14 or newer.
--
-- Whoever has the login may write without the service, so the table takes only documents with the
-- fields and the sizes of the contract: an answer of the review never goes over its limit. The
-- service refuses more than these functions do, and they never refuse what it accepts.
-- RETURN binds each name when the function is created, whatever the search_path of the caller.
CREATE FUNCTION team_memory_is_closed(document jsonb, fields text[]) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN CASE WHEN jsonb_typeof(document) = 'object'
        THEN document ?& fields AND document - fields = '{}'::jsonb
        ELSE false END;

CREATE FUNCTION team_memory_is_text(value jsonb, longest integer) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN jsonb_typeof(value) = 'string' AND char_length(value #>> '{}') BETWEEN 1 AND longest;

CREATE FUNCTION team_memory_is_identifier(value jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN jsonb_typeof(value) = 'string'
        AND value #>> '{}' ~ '^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}$';

CREATE FUNCTION team_memory_is_catalog_ref(ref jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN team_memory_is_closed(ref, '{kind,id}')
        AND ref ->> 'kind' IN ('system','platform','component','environment','team')
        AND team_memory_is_identifier(ref -> 'id');

CREATE FUNCTION team_memory_is_layer_tags(tags jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN CASE WHEN jsonb_typeof(tags) = 'array'
        THEN jsonb_array_length(tags) BETWEEN 1 AND 30 AND NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(tags) AS t (tag)
            WHERE (
                team_memory_is_closed(t.tag, '{layer,context}')
                AND t.tag ->> 'layer' IN ('architecture','engineering','factory')
                AND team_memory_is_catalog_ref(t.tag -> 'context')
            ) IS NOT TRUE
        )
        ELSE false END;

-- The form of the F1 record, without its catalog. Whether the record agrees with the request that
-- brings it is checked when it would become team memory.
CREATE FUNCTION team_memory_is_record(record jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN team_memory_is_closed(
            record,
            '{schema,tenant_id,id,title,content,importance,context,layer_tags,team_id,author}'
        )
        AND record ->> 'schema' = 'orkmind.team-memory-record/v1'
        AND team_memory_is_identifier(record -> 'tenant_id')
        AND team_memory_is_identifier(record -> 'id')
        AND team_memory_is_text(record -> 'title', 160)
        AND team_memory_is_text(record -> 'content', 20000)
        AND record ->> 'importance' IN ('low','medium','important','mandatory')
        AND team_memory_is_catalog_ref(record -> 'context')
        AND team_memory_is_layer_tags(record -> 'layer_tags')
        AND team_memory_is_identifier(record -> 'team_id')
        AND team_memory_is_closed(record -> 'author', '{person_id,machine_id,profile}')
        AND team_memory_is_identifier(record #> '{author,person_id}')
        AND team_memory_is_identifier(record #> '{author,machine_id}')
        AND record #>> '{author,profile}'
            IN ('reader','builder','maintainer','architect','leadership');

CREATE FUNCTION team_memory_is_merge_evidence(evidence jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN team_memory_is_closed(
            evidence, '{forge,host,id,endpoint,commit,merged_by,sha256}'
        )
        AND evidence ->> 'forge' IN ('github','gitlab')
        AND team_memory_is_text(evidence -> 'host', 160)
        AND jsonb_typeof(evidence -> 'id') = 'number'
        AND evidence ->> 'id' ~ '^[1-9][0-9]{0,15}$'
        AND team_memory_is_text(evidence -> 'endpoint', 1000)
        AND evidence ->> 'commit' ~ '^[0-9a-f]{40}$'
        AND team_memory_is_identifier(evidence -> 'merged_by')
        AND evidence ->> 'sha256' ~ '^[0-9a-f]{64}$';

-- The payload of the five operations that store their request. Any other operation is refused.
CREATE FUNCTION team_memory_is_payload(operation text, payload jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN CASE operation
        WHEN 'memory.submit' THEN team_memory_is_record(payload)
        WHEN 'memory.write' THEN team_memory_is_record(payload)
        WHEN 'review.approve' THEN
            team_memory_is_closed(payload, '{request_hash,evidence}')
            AND payload ->> 'request_hash' ~ '^[0-9a-f]{64}$'
            AND (
                jsonb_typeof(payload -> 'evidence') = 'null'
                OR team_memory_is_merge_evidence(payload -> 'evidence')
            )
        WHEN 'review.refuse' THEN
            team_memory_is_closed(payload, '{request_hash,reason}')
            AND payload ->> 'request_hash' ~ '^[0-9a-f]{64}$'
            AND team_memory_is_text(payload -> 'reason', 500)
        WHEN 'profile.change' THEN
            team_memory_is_closed(payload, '{person_id,profile}')
            AND team_memory_is_identifier(payload -> 'person_id')
            AND payload ->> 'profile'
                IN ('reader','builder','maintainer','architect','leadership')
        ELSE false END;

-- A stored request outside this form stops the update, which then changes nothing.
ALTER TABLE team_memory_requests
    DROP CONSTRAINT team_memory_requests_document,
    -- The policies look at the columns, so the document has to be the one the columns describe.
    -- A missing field gives null, and IS TRUE refuses it.
    ADD CONSTRAINT team_memory_requests_document CHECK ((
        team_memory_is_closed(
            request,
            '{schema,request_id,tenant_id,team_id,person_id,machine_id,operation,created_at,payload,signature}'
        )
        AND request ->> 'schema' = 'orkmind.team-identity-request/v1'
        AND request ->> 'request_id' = request_id::text
        AND request ->> 'tenant_id' = tenant_id
        AND request ->> 'team_id' = team_id
        AND request ->> 'person_id' = person_id
        AND request ->> 'machine_id' = machine_id
        AND request ->> 'created_at'
            ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
        AND request ->> 'signature' ~ '^[A-Za-z0-9+/]{85}[AQgw]==$'
        AND team_memory_is_payload(request ->> 'operation', request -> 'payload')
    ) IS TRUE);

-- The two orders of `review.list`, the hash that a decision cites and the requests of a machine.
-- The database does not calculate the hash: if it were unique, a false one would keep the true
-- request out.
CREATE INDEX team_memory_requests_team
    ON team_memory_requests (team_id, received_at, request_id);
CREATE INDEX team_memory_requests_person
    ON team_memory_requests (person_id, team_id, received_at, request_id);
CREATE INDEX team_memory_requests_hash ON team_memory_requests (request_hash);
CREATE INDEX team_memory_requests_machine ON team_memory_requests (machine_id, team_id);

-- One decision for each memory request, and it is final. A request without one is pending. The
-- signed request that decided is stored like any other: in `memory.write`, it is the request itself.
-- Who decided, the reason and the evidence are repeated here because the author reads the decision
-- and not the request of who decided.
CREATE TABLE team_memory_decisions (
    request_id          uuid        PRIMARY KEY REFERENCES team_memory_requests (request_id),
    decision_request_id uuid        NOT NULL UNIQUE REFERENCES team_memory_requests (request_id),
    status              text        NOT NULL CHECK (status IN ('approved','refused')),
    person_id           text        NOT NULL,
    reason              text        CHECK (char_length(reason) BETWEEN 1 AND 500),
    evidence            jsonb,
    decided_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT team_memory_decisions_reason CHECK ((status = 'refused') = (reason IS NOT NULL)),
    CONSTRAINT team_memory_decisions_evidence CHECK (
        evidence IS NULL
        OR (status = 'approved' AND team_memory_is_merge_evidence(evidence)) IS TRUE
    )
);

ALTER TABLE team_memory_decisions ENABLE ROW LEVEL SECURITY;

-- Beside the policy of the author. Like the ones of the F2, it names the person and the membership
-- in full and does not rely on the policies of their tables.
CREATE POLICY team_memory_requests_review ON team_memory_requests FOR SELECT
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'team')
        AND team_id IN (
            SELECT m.team_id FROM team_memory_members m JOIN team_memory_people p USING (person_id)
            WHERE m.active AND p.active AND p.login = session_user::text
                AND m.profile IN ('architect','leadership')
        )
    );

-- Here the policies of the requests are the rule: who reads a request reads its decision.
CREATE POLICY team_memory_decisions_read ON team_memory_decisions FOR SELECT
    USING (EXISTS (
        SELECT 1 FROM team_memory_requests r
        WHERE r.request_id = team_memory_decisions.request_id
    ));

-- Whether the caller is an Architect or Leadership of a team that received a request from the
-- machine, whose key is needed to check the signature. The policy that stores a request reads the
-- machines, so theirs cannot read the requests: PostgreSQL would refuse the recursion. The function
-- runs as the owner of the tables and answers only true or false, about the caller. Everyone may
-- execute it, because the policy calls it for people registered by the previous version too.
CREATE FUNCTION team_memory_reviews_machine(wanted text) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
    RETURN EXISTS (
        SELECT 1 FROM team_memory_requests r
        JOIN team_memory_members m ON m.team_id = r.team_id
        JOIN team_memory_people p ON p.person_id = m.person_id
        WHERE r.machine_id = wanted
            AND m.active AND m.profile IN ('architect','leadership')
            AND p.active AND p.login = session_user::text
    );

CREATE POLICY team_memory_machines_review ON team_memory_machines FOR SELECT
    USING (team_memory_reviews_machine(machine_id));
