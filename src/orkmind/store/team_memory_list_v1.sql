-- RM-121 F6a (orkastery): what every active member of a team reads of its approved memories.
-- Runs after team_memory_review_v1.sql: in the same transaction for a new instance, or alone in one
-- declared by a previous version. Needs PostgreSQL 14 or newer.
--
-- It creates no table and no rule to write. An instance that has the first function has the
-- reading, so whatever else this file creates comes in the same transaction.

-- Whether the request is the one of a memory in force in a team of the caller: approved, and with
-- its record unchanged among the memories of that team. A pending request may have the same record.
-- The policy of the memories reads the requests, so theirs cannot read the memories: PostgreSQL
-- would refuse the recursion. The function runs as the owner of the tables and answers only true or
-- false, about the caller. Everyone may execute it, because the policy calls it for people
-- registered by a previous version too.
--
-- The memory is found by the primary key alone, and OFFSET 0 keeps the other conditions out of the
-- search. Without statistics of the tables, PostgreSQL would choose the index by team and compare
-- each request with every memory of it.
CREATE FUNCTION team_memory_lists_request(wanted uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
    RETURN EXISTS (
        SELECT 1 FROM team_memory_requests r
        JOIN team_memory_decisions d ON d.request_id = r.request_id
        CROSS JOIN LATERAL (
            SELECT s.team_id, s.record FROM team_memory_records s
            WHERE s.tenant_id = r.tenant_id AND s.id = r.request #>> '{payload,id}'
            OFFSET 0
        ) AS stored
        WHERE r.request_id = wanted
            AND r.tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'team')
            AND d.status = 'approved'
            AND stored.team_id = r.team_id
            AND stored.record = r.request -> 'payload'
            AND EXISTS (
                SELECT 1 FROM team_memory_members m JOIN team_memory_people p USING (person_id)
                WHERE m.team_id = r.team_id AND m.active
                    AND p.active AND p.login = session_user::text
            )
    );

-- Whether the machine signed a request like that. Its key is needed to check the signature.
CREATE FUNCTION team_memory_lists_machine(wanted text) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog
    RETURN EXISTS (
        SELECT 1 FROM team_memory_requests r
        WHERE r.machine_id = wanted AND team_memory_lists_request(r.request_id)
    );

-- Beside the policies of the author and of the review. The decision needs none: who reads a request
-- reads its decision.
CREATE POLICY team_memory_requests_list ON team_memory_requests FOR SELECT
    USING (team_memory_lists_request(request_id));

CREATE POLICY team_memory_machines_list ON team_memory_machines FOR SELECT
    USING (team_memory_lists_machine(machine_id));
