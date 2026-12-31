"""RM-121 F2 (orkastery): the Team instance in PostgreSQL, and what both kinds of instance share.

`PostgresTeamInstance` is the Team instance seen by the login of one connection; the services in
`orkmind.core` decide on top of it. `TeamOperations` is for whoever operates the instance: that
login owns the tables. Row security in the database repeats the rule of the service, so a member
who opens the connection directly sees no more than through the tools.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from importlib import resources
from typing import Any, ClassVar

from psycopg import Connection, sql
from psycopg.errors import InsufficientPrivilege, UniqueViolation
from psycopg.rows import dict_row
from pydantic import TypeAdapter, ValidationError

from orkmind.core.company_brain import Identifier
from orkmind.core.team_identity import PersonId
from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import TEAM, InstanceDeclaration, require_instance
from orkmind.store.team_memory import TeamMemoryStore

_IDENTIFIER: TypeAdapter[str] = TypeAdapter(Identifier)
_PERSON_ID: TypeAdapter[str] = TypeAdapter(PersonId)

_CONTROL_TABLES = ("team_memory_instance", "team_memory_people", "team_memory_members")
_IDENTITY_SCRIPT = "team_memory_identity_v1.sql"
_IDENTITY_TABLES = ("team_memory_machines", "team_memory_requests")
_REVIEW_SCRIPT = "team_memory_review_v1.sql"
_REVIEW_TABLE = "team_memory_decisions"
_LIST_SCRIPT = "team_memory_list_v1.sql"
_SENT_COLUMNS = (
    "request_id",
    "tenant_id",
    "team_id",
    "person_id",
    "machine_id",
    "request",
    "request_hash",
)
_DECISION_COLUMNS = (
    "request_id",
    "decision_request_id",
    "status",
    "person_id",
    "reason",
    "evidence",
)
_RECORD_COLUMNS = ("tenant_id", "id", "team_id", "importance", "record", "content_hash")


def _require_identifier(value: object) -> None:
    try:
        _IDENTIFIER.validate_python(value, strict=True)
    except ValidationError:
        raise ValueError("memory.query.invalid") from None


def _is_contract_person(person_id: object) -> bool:
    """Whether the id has the form that `orkmind.team-identity/v1` requires of a person."""
    try:
        _PERSON_ID.validate_python(person_id, strict=True)
    except ValidationError:
        return False
    return True


class PostgresInstance:
    """A declared database seen through one connection."""

    def __init__(self, connection: Connection[Any]):
        if not connection.autocommit:
            raise ValueError("team-memory.store.autocommit-required")
        self.connection = connection
        self.connection.row_factory = dict_row

    def _one(self, query: str, params: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        row: dict[str, Any] | None = self.connection.execute(query, params).fetchone()
        return row

    def declaration(self) -> InstanceDeclaration | None:
        if self._one("SELECT 1 WHERE to_regclass('team_memory_instance') IS NOT NULL") is None:
            return None
        try:
            row = self._one("SELECT kind, tenant_id FROM team_memory_instance")
        except InsufficientPrivilege:
            # Reading is granted when the login is registered: this one never was.
            raise ValueError("memory.access.forbidden") from None
        return InstanceDeclaration(row["kind"], row["tenant_id"]) if row else None

    def active_person(self) -> str | None:
        row = self._one(
            "SELECT person_id FROM team_memory_people WHERE active AND login = session_user::text"
        )
        return row["person_id"] if row else None


class PostgresTeamInstance(PostgresInstance):
    """The Team instance for the services: `TeamInstance` to read, `PublishSource` to publish."""

    def __init__(self, connection: Connection[Any]):
        super().__init__(connection)
        self._store = TeamMemoryStore(connection)

    def active_profile(self, person_id: str, team_id: str) -> str | None:
        row = self._one(
            "SELECT profile FROM team_memory_members"
            " WHERE active AND person_id = %(person)s AND team_id = %(team)s",
            {"person": person_id, "team": team_id},
        )
        return row["profile"] if row else None

    def list_catalog(self, tenant_id: str) -> list[dict[str, Any]]:
        return self._store.list_catalog(tenant_id)

    def list_records(
        self, tenant_id: str, team_id: str, importance: list[str] | None = None
    ) -> list[dict[str, Any]]:
        return self._store.list_records(tenant_id, team_id, importance)

    def get_record(self, tenant_id: str, team_id: str, record_id: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT record FROM team_memory_records"
            " WHERE tenant_id = %(tenant)s AND team_id = %(team)s AND id = %(id)s",
            {"tenant": tenant_id, "team": team_id, "id": record_id},
        )
        return row["record"] if row else None

    @contextmanager
    def consistent_read(self) -> Iterator[None]:
        with self.connection.transaction():
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield

    def sees_every_row(self) -> bool:
        limited = self._one(
            "SELECT 1 WHERE row_security_active('team_memory_catalog')"
            " OR row_security_active('team_memory_records')"
        )
        return limited is None


class InstanceOperations(PostgresInstance):
    """What the operator does in both kinds of instance. A subclass gives the kind and its SQL.

    Each operation is one transaction. It returns `criado`, `atualizado` or `igual`, as in F1.
    """

    kind: ClassVar[str]
    scripts: ClassVar[tuple[str, ...]]  # in the order they run
    tables: ClassVar[tuple[str, ...]]  # those of every declared instance, all of one owner
    tenant_tables: ClassVar[tuple[str, ...]]  # those with a tenant_id in each row

    def __init__(self, connection: Connection[Any], tenant_id: str):
        super().__init__(connection)
        _require_identifier(tenant_id)
        self.tenant_id = tenant_id

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        try:
            with self.connection.transaction():
                yield
        except InsufficientPrivilege:
            raise ValueError("memory.access.forbidden") from None

    @contextmanager
    def _operation(self) -> Iterator[None]:
        with self._transaction():
            require_instance(self, self.kind, self.tenant_id)
            yield

    def declare(self) -> str:
        """Create the tables and policies and declare the kind and the tenant of the database.

        Declaring the same again only adds what an instance of a previous version does not have.
        """
        wanted = InstanceDeclaration(self.kind, self.tenant_id)
        with self._transaction():
            self._one("SELECT pg_advisory_xact_lock(hashtext('team_memory_instance'))")
            current = self.declaration()
            if current == wanted:
                return "atualizado" if self._update_declared() else "igual"
            if current is not None:
                raise ValueError("memory.instance.conflict")
            for script in self.scripts:
                self._run_script(script)
            for table in self.tenant_tables:
                other = sql.SQL("SELECT 1 FROM {} WHERE tenant_id <> %s LIMIT 1").format(
                    sql.Identifier(table)
                )
                if self.connection.execute(other, (self.tenant_id,)).fetchone():
                    raise ValueError("memory.instance.conflict")
            self.connection.execute(
                "INSERT INTO team_memory_instance (kind, tenant_id) VALUES (%s, %s)",
                (self.kind, self.tenant_id),
            )
        return "criado"

    def _run_script(self, script: str) -> None:
        text = resources.files("orkmind.store").joinpath(script).read_text("utf-8")
        self.connection.execute(text)

    def _update_declared(self) -> bool:
        """Add what a previous version did not create. False when nothing is missing."""
        return False

    def add_person(self, login: str, person_id: str) -> str:
        """Bind a login to a person, or activate again a person who was deactivated.

        The binding does not change: another login for the person, or the login of someone else,
        is refused, because it would hand over the memberships. A person activated again has the
        memberships that were not revoked.
        """
        with self._operation():
            _require_identifier(person_id)
            self._require_restricted_login(login)
            rows = self.connection.execute(
                "SELECT person_id, login, active FROM team_memory_people"
                " WHERE person_id = %s OR login = %s FOR UPDATE",
                (person_id, login),
            ).fetchall()
            if any((r["person_id"], r["login"]) != (person_id, login) for r in rows):
                raise ValueError("memory.query.invalid")
            if rows and rows[0]["active"]:
                return "igual"
            self.connection.execute(
                "INSERT INTO team_memory_people (person_id, login) VALUES (%s, %s)"
                " ON CONFLICT (person_id) DO UPDATE SET active = true, updated_at = now()",
                (person_id, login),
            )
            return "atualizado" if rows else "criado"

    def deactivate_person(self, person_id: str) -> str:
        """The person stops reading at the next call, in every team."""
        with self._operation():
            if not self._person(person_id)["active"]:
                return "igual"
            self.connection.execute(
                "UPDATE team_memory_people SET active = false, updated_at = now()"
                " WHERE person_id = %s",
                (person_id,),
            )
            return "atualizado"

    def _person(self, person_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT login, active FROM team_memory_people WHERE person_id = %(person)s FOR UPDATE",
            {"person": person_id},
        )
        if row is None:
            raise ValueError("memory.query.invalid")
        return row

    def _require_restricted_login(self, login: str) -> None:
        """Refuse a login that row security does not limit, by itself or through a role.

        Any membership counts, even without inheritance: SET ROLE would be enough.
        """
        role = self._one(
            "SELECT oid FROM pg_roles WHERE rolcanlogin AND rolname::text = %(login)s",
            {"login": login},
        )
        if role is None:
            raise ValueError("memory.query.invalid")
        unrestricted = self._one(
            "SELECT 1 FROM pg_roles r WHERE pg_has_role(%(role)s::oid, r.oid, 'MEMBER')"
            " AND (r.rolsuper OR r.rolbypassrls OR r.oid IN (SELECT c.relowner FROM pg_class c"
            " WHERE c.oid = ANY(%(tables)s::text[]::regclass[]))) LIMIT 1",
            {"role": role["oid"], "tables": list(self.tables)},
        )
        if unrestricted is not None:
            raise ValueError("memory.login.unrestricted")

    def _grant_reading(self, login: str, tables: tuple[str, ...]) -> None:
        """Let the login query the tables. The policies decide which rows it sees."""
        where = self._one(
            "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE c.oid = 'team_memory_instance'::regclass"
        )
        assert where is not None
        self.connection.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(where["nspname"]), sql.Identifier(login)
            )
        )
        self.connection.execute(
            sql.SQL("GRANT SELECT ON {} TO {}").format(
                sql.SQL(", ").join(map(sql.Identifier, tables)), sql.Identifier(login)
            )
        )


class TeamOperations(InstanceOperations):
    """The operator of a Team instance. Records and catalog still enter by `TeamMemoryStore`."""

    kind = TEAM
    scripts = (
        "team_memory_v1.sql",
        "team_memory_instance_v1.sql",
        "team_memory_team_v1.sql",
        _IDENTITY_SCRIPT,
        _REVIEW_SCRIPT,
        _LIST_SCRIPT,
    )
    tenant_tables = ("team_memory_catalog", "team_memory_records")
    tables = (*_CONTROL_TABLES, *tenant_tables)

    def _update_declared(self) -> bool:
        """Add the machines, the requests, the review and the reading that are still missing.

        The people already registered receive what `add_person` gives now. A stored request outside
        the form of the contract makes the review fail, and the transaction undoes everything.
        """
        missing = [
            script
            for script, present in (
                (_IDENTITY_SCRIPT, self._has_identity()),
                (_REVIEW_SCRIPT, self._has_review()),
                (_LIST_SCRIPT, self._has_list()),
            )
            if not present
        ]
        if not missing:
            return False
        # Whoever creates a table owns it, and the operator has to own them all.
        owner = self._one(
            "SELECT 1 FROM pg_class WHERE oid = 'team_memory_instance'::regclass"
            " AND pg_get_userbyid(relowner) = current_user"
        )
        if owner is None:
            raise ValueError("memory.access.forbidden")
        for script in missing:
            self._run_script(script)
        # A login may have been dropped since the person was registered.
        people = self.connection.execute(
            "SELECT p.login FROM team_memory_people p JOIN pg_roles r ON r.rolname::text = p.login"
        ).fetchall()
        for person in people:
            self._grant_identity(person["login"])
        return True

    def _has_identity(self) -> bool:
        return self._has_table("team_memory_requests")

    def _has_review(self) -> bool:
        return self._has_table(_REVIEW_TABLE)

    def _has_list(self) -> bool:
        """The reading has no table of its own. Looking up a function needs no permission."""
        found = self._one(
            "SELECT 1 WHERE to_regprocedure('team_memory_lists_request(uuid)') IS NOT NULL"
        )
        return found is not None

    def _has_table(self, table: str) -> bool:
        found = self._one(
            "SELECT 1 WHERE to_regclass(%(table)s::text) IS NOT NULL", {"table": table}
        )
        return found is not None

    def _grant_identity(self, login: str) -> None:
        """What a registered person needs to be identified, to send requests and to review.

        Everyone receives the same, and the policies decide by the profile of the moment. The dates
        are not among the columns, so the sender does not choose them.
        """
        if not self._has_identity():
            return
        self._grant_reading(login, (*_CONTROL_TABLES, *_IDENTITY_TABLES))
        self._grant_insert(login, "team_memory_requests", _SENT_COLUMNS)
        self.connection.execute(
            sql.SQL("GRANT EXECUTE ON FUNCTION team_memory_request_exists(uuid) TO {}").format(
                sql.Identifier(login)
            )
        )
        if self._has_review():
            self._grant_reading(login, (_REVIEW_TABLE,))
            self._grant_insert(login, _REVIEW_TABLE, _DECISION_COLUMNS)
            self._grant_insert(login, "team_memory_records", _RECORD_COLUMNS)

    def _grant_insert(self, login: str, table: str, columns: tuple[str, ...]) -> None:
        self.connection.execute(
            sql.SQL("GRANT INSERT ({}) ON {} TO {}").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.Identifier(table),
                sql.Identifier(login),
            )
        )

    def add_person(self, login: str, person_id: str) -> str:
        with self._transaction():
            result = super().add_person(login, person_id)
            # Also when nothing changed: 0.6.0 may have registered the person.
            self._grant_identity(login)
            return result

    def rename_person(self, person_id: str, new_person_id: str) -> str:
        """Give a person registered by 0.6.0 the id that the identity contract requires.

        Only an id outside the form of the contract can be left: it never had a machine or a
        request, so nothing signed changes hands. The login and the memberships stay as they are,
        with the date of each membership, and the records keep the author they were stored with.
        """
        _require_identifier(person_id)
        if _is_contract_person(person_id) or not _is_contract_person(new_person_id):
            raise ValueError("memory.query.invalid")
        with self._operation():
            if not self._has_identity():
                raise ValueError("memory.instance.undeclared")
            self._person(person_id)
            try:
                # One statement: the foreign key of the memberships is checked when it ends.
                self.connection.execute(
                    "WITH members AS (UPDATE team_memory_members SET person_id = %(new)s"
                    " WHERE person_id = %(person)s)"
                    " UPDATE team_memory_people SET person_id = %(new)s, updated_at = now()"
                    " WHERE person_id = %(person)s",
                    {"person": person_id, "new": new_person_id},
                )
            except UniqueViolation:
                # The new id is of someone else, active or not.
                raise ValueError("memory.query.invalid") from None
            return "atualizado"

    def add_member(self, person_id: str, team_id: str, profile: str) -> str:
        """Give the person an active membership in the team, or change its profile.

        The team may still be missing from the catalog.
        """
        with self._operation():
            _require_identifier(team_id)
            if profile not in PROFILES:
                raise ValueError("memory.query.invalid")
            login = self._person(person_id)["login"]
            # Checked again: the login may have received a role after the person was included.
            self._require_restricted_login(login)
            self._grant_reading(login, self.tables)
            self._grant_identity(login)
            current = self._membership(person_id, team_id)
            if current == {"profile": profile, "active": True}:
                return "igual"
            self.connection.execute(
                "INSERT INTO team_memory_members (person_id, team_id, profile) VALUES (%s, %s, %s)"
                " ON CONFLICT (person_id, team_id) DO UPDATE"
                " SET profile = EXCLUDED.profile, active = true, updated_at = now()",
                (person_id, team_id, profile),
            )
            return "atualizado" if current else "criado"

    def revoke_member(self, person_id: str, team_id: str) -> str:
        """The person stops reading this team at the next call."""
        with self._operation():
            current = self._membership(person_id, team_id)
            if current is None:
                raise ValueError("memory.query.invalid")
            if not current["active"]:
                return "igual"
            self.connection.execute(
                "UPDATE team_memory_members SET active = false, updated_at = now()"
                " WHERE person_id = %s AND team_id = %s",
                (person_id, team_id),
            )
            return "atualizado"

    def _membership(self, person_id: str, team_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT profile, active FROM team_memory_members"
            " WHERE person_id = %(person)s AND team_id = %(team)s FOR UPDATE",
            {"person": person_id, "team": team_id},
        )
