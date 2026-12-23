-- RM-121 F2 (orkastery): what a Team or Organization database declares, and its people.
-- Respects the search_path of the connection. The operator owns the tables and is not subject to
-- row security; every other login sees only what a policy allows and has no policy to write.
CREATE TABLE IF NOT EXISTS team_memory_instance (
    singleton   boolean     PRIMARY KEY DEFAULT true CHECK (singleton),
    kind        text        NOT NULL CHECK (kind IN ('team','organization')),
    tenant_id   text        NOT NULL,
    declared_at timestamptz NOT NULL DEFAULT now()
);

-- One login for each person. session_user is the authenticated login, unaffected by SET ROLE.
CREATE TABLE IF NOT EXISTS team_memory_people (
    person_id  text        PRIMARY KEY,
    login      text        NOT NULL UNIQUE,
    active     boolean     NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE team_memory_instance ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_memory_people ENABLE ROW LEVEL SECURITY;

-- Readable by any login with SELECT, so an inactive person is told forbidden, not undeclared.
CREATE POLICY team_memory_instance_read ON team_memory_instance FOR SELECT USING (true);

CREATE POLICY team_memory_people_read ON team_memory_people FOR SELECT
    USING (active AND login = session_user::text);
