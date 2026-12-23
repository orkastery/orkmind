-- RM-121 F2 (orkastery): memberships of a Team instance and who reads its catalog and records.
-- Runs after team_memory_v1.sql and team_memory_instance_v1.sql, in the same transaction.
CREATE TABLE IF NOT EXISTS team_memory_members (
    person_id  text        NOT NULL REFERENCES team_memory_people (person_id),
    team_id    text        NOT NULL,
    profile    text        NOT NULL
        CHECK (profile IN ('reader','builder','maintainer','architect','leadership')),
    active     boolean     NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (person_id, team_id)
);

ALTER TABLE team_memory_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_memory_catalog ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_memory_records ENABLE ROW LEVEL SECURITY;

CREATE POLICY team_memory_members_read ON team_memory_members FOR SELECT
    USING (active AND person_id IN (
        SELECT p.person_id FROM team_memory_people p
        WHERE p.active AND p.login = session_user::text
    ));

-- The two policies below name the person and the membership in full. They do not rely on the
-- policies of the control tables, which a later version may widen.
CREATE POLICY team_memory_catalog_read ON team_memory_catalog FOR SELECT
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'team')
        AND EXISTS (
            SELECT 1 FROM team_memory_members m JOIN team_memory_people p USING (person_id)
            WHERE m.active AND p.active AND p.login = session_user::text
        )
    );

CREATE POLICY team_memory_records_read ON team_memory_records FOR SELECT
    USING (
        tenant_id = (SELECT i.tenant_id FROM team_memory_instance i WHERE i.kind = 'team')
        AND team_id IN (
            SELECT m.team_id FROM team_memory_members m JOIN team_memory_people p USING (person_id)
            WHERE m.active AND p.active AND p.login = session_user::text
        )
    );
