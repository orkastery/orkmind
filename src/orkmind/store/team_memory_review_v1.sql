-- RM-121 F5 (orkastery): the decisions on the memory requests of a Team instance, the form of every
-- stored request, what Architects and Leadership read to decide and what they may write.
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

-- The reason of a refusal, which cannot have only spaces. The list is the whole set that str.strip()
-- of Python removes, the rule of the service: btrim alone removes only U+0020, and what a regular
-- expression takes as a space depends on the locale of the database.
CREATE FUNCTION team_memory_is_reason(reason text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    RETURN char_length(reason) BETWEEN 1 AND 500 AND btrim(
        reason,
        E'\u0009\u000A\u000B\u000C\u000D\u001C\u001D\u001E\u001F\u0020\u0085\u00A0\u1680'
        '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200A'
        '\u2028\u2029\u202F\u205F\u3000'
    ) <> '';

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
            AND jsonb_typeof(payload -> 'reason') = 'string'
            AND team_memory_is_reason(payload ->> 'reason')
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
    reason              text        CHECK (team_memory_is_reason(reason)),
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

-- The policy of the F3 lets whoever is not a Reader store a request, in its own name and from an
-- active machine. This one is required beside it, for the operations of the review. Any other
-- operation goes on to the constraint of the table, which refuses what is not stored.
CREATE POLICY team_memory_requests_review_insert ON team_memory_requests AS RESTRICTIVE FOR INSERT
    WITH CHECK (
        (request ->> 'operation'
            IN ('memory.write','review.approve','review.refuse','profile.change')) IS NOT TRUE
        OR EXISTS (
            SELECT 1 FROM team_memory_members m JOIN team_memory_people p USING (person_id)
            WHERE m.active AND p.active AND p.login = session_user::text
                AND p.person_id = team_memory_requests.person_id
                AND m.team_id = team_memory_requests.team_id
                AND CASE team_memory_requests.request ->> 'operation'
                    WHEN 'profile.change' THEN m.profile = 'leadership'
                    WHEN 'memory.write' THEN m.profile IN ('architect','leadership')
                        AND team_memory_requests.request #>> '{payload,importance}' <> 'mandatory'
                    ELSE m.profile IN ('architect','leadership') END
        )
    );

-- A decision says what the signed request of who decides says, about a memory request of the same
-- team. `memory.write` decides only itself. There is no policy to update or delete, and the keys of
-- the table keep the first decision.
CREATE POLICY team_memory_decisions_insert ON team_memory_decisions FOR INSERT
    WITH CHECK (EXISTS (
        SELECT 1 FROM team_memory_requests r
        JOIN team_memory_requests d ON d.team_id = r.team_id
        JOIN team_memory_people p ON p.person_id = d.person_id
        JOIN team_memory_members m ON m.person_id = p.person_id AND m.team_id = r.team_id
        JOIN team_memory_machines k ON k.person_id = p.person_id AND k.machine_id = d.machine_id
        WHERE r.request_id = team_memory_decisions.request_id
            AND d.request_id = team_memory_decisions.decision_request_id
            AND p.person_id = team_memory_decisions.person_id
            AND p.active AND p.login = session_user::text
            AND m.active AND m.profile IN ('architect','leadership')
            AND k.active
            AND r.request ->> 'operation' IN ('memory.submit','memory.write')
            AND CASE d.request ->> 'operation'
                WHEN 'memory.write' THEN d.request_id = r.request_id
                    AND team_memory_decisions.status = 'approved'
                WHEN 'review.approve' THEN d.request #>> '{payload,request_hash}' = r.request_hash
                    AND team_memory_decisions.status = 'approved'
                    AND team_memory_decisions.evidence
                        IS NOT DISTINCT FROM NULLIF(d.request #> '{payload,evidence}', 'null')
                WHEN 'review.refuse' THEN d.request #>> '{payload,request_hash}' = r.request_hash
                    AND team_memory_decisions.status = 'refused'
                    AND team_memory_decisions.reason = d.request #>> '{payload,reason}'
                ELSE false END
            -- Only a mandatory memory has evidence, and it never enters by `memory.write`.
            AND CASE
                WHEN team_memory_decisions.status = 'refused' THEN true
                WHEN r.request #>> '{payload,importance}' = 'mandatory' THEN
                    r.request ->> 'operation' = 'memory.submit'
                    AND team_memory_decisions.evidence IS NOT NULL
                ELSE team_memory_decisions.evidence IS NULL END
    ));

-- Team memory is the record of an approved request, unchanged, stored by who approved it. A record
-- that contradicts its request in tenant, team, person or machine would enter in the name of
-- someone else. There is no policy to update, so it never takes the place of another.
CREATE POLICY team_memory_records_insert ON team_memory_records FOR INSERT
    WITH CHECK (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'team')
        AND record ->> 'tenant_id' = tenant_id
        AND record ->> 'team_id' = team_id
        AND record ->> 'id' = id
        AND record ->> 'importance' = importance
        -- The database does not calculate this hash either.
        AND content_hash ~ '^[0-9a-f]{64}$'
        AND EXISTS (
            SELECT 1 FROM team_memory_decisions d
            JOIN team_memory_requests r ON r.request_id = d.request_id
            JOIN team_memory_people p ON p.person_id = d.person_id
            JOIN team_memory_members m ON m.person_id = p.person_id AND m.team_id = r.team_id
            WHERE d.status = 'approved'
                AND p.active AND p.login = session_user::text
                AND m.active AND m.profile IN ('architect','leadership')
                AND r.request -> 'payload' = team_memory_records.record
                AND r.tenant_id = team_memory_records.tenant_id
                AND r.team_id = team_memory_records.team_id
                AND r.person_id = team_memory_records.record #>> '{author,person_id}'
                AND r.machine_id = team_memory_records.record #>> '{author,machine_id}'
        )
    );

-- Whether a memory of the instance has the id, also in a team that the caller does not read. Only
-- Architects and Leadership are told; for anyone else the answer is false. It runs as the owner of
-- the tables, like the function above, and so does the next one.
CREATE FUNCTION team_memory_record_exists(wanted text) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
    RETURN EXISTS (SELECT 1 FROM team_memory_records r WHERE r.id = wanted)
        AND EXISTS (
            SELECT 1 FROM team_memory_members m JOIN team_memory_people p USING (person_id)
            WHERE m.active AND m.profile IN ('architect','leadership')
                AND p.active AND p.login = session_user::text
        );

-- Leadership changes the profile of an active membership of its own team, and nothing else of it.
-- A function, because UPDATE on the table would open its other columns. False when nothing changed:
-- the caller is not Leadership of the team, or the person is not an active member of it.
CREATE FUNCTION team_memory_change_profile(wanted_team text, wanted_person text, new_profile text)
    RETURNS boolean
    LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog
    BEGIN ATOMIC
        WITH changed AS (
            UPDATE team_memory_members t SET profile = new_profile, updated_at = now()
            WHERE t.team_id = wanted_team AND t.person_id = wanted_person AND t.active
                AND EXISTS (
                    SELECT 1 FROM team_memory_people q
                    WHERE q.person_id = t.person_id AND q.active
                )
                AND EXISTS (
                    SELECT 1 FROM team_memory_members m JOIN team_memory_people p USING (person_id)
                    WHERE m.team_id = t.team_id AND m.active AND m.profile = 'leadership'
                        AND p.active AND p.login = session_user::text
                )
            RETURNING 1
        )
        SELECT EXISTS (SELECT 1 FROM changed);
    END;
