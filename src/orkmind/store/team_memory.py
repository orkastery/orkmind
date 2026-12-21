"""RM-121 F1 (orkastery): the team memory catalog and records in PostgreSQL.

Idempotent writes (`criado`, `atualizado`, `igual`); every record is validated against the
catalog already stored for its tenant, with the same refusals as the `ork`. No authority here:
who may write is decided by the caller.
"""

from __future__ import annotations

from importlib import resources

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from orkmind.core.company_brain import digest
from orkmind.core.team_memory import IMPORTANCES, validate_catalog, validate_record

_ORDER = {imp: n for n, imp in enumerate(reversed(IMPORTANCES))}  # mandatory first


class TeamMemoryStore:
    def __init__(self, connection):
        if not connection.autocommit:
            raise ValueError("team-memory.store.autocommit-required")
        self.connection = connection
        self.connection.row_factory = dict_row

    def initialize(self) -> None:
        sql = resources.files("orkmind.store").joinpath("team_memory_v1.sql").read_text("utf-8")
        with self.connection.transaction():
            self.connection.execute(sql)

    def put_catalog(self, items: list[dict]) -> list[str]:
        result = []
        with self.connection.transaction():
            for item in validate_catalog(items):
                row = self.connection.execute(
                    "SELECT item FROM team_memory_catalog"
                    " WHERE tenant_id=%s AND kind=%s AND id=%s FOR UPDATE",
                    (item["tenant_id"], item["kind"], item["id"]),
                ).fetchone()
                if row and row["item"] == item:
                    result.append("igual")
                    continue
                self.connection.execute(
                    "INSERT INTO team_memory_catalog (tenant_id, kind, id, item)"
                    " VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (tenant_id, kind, id)"
                    " DO UPDATE SET item=EXCLUDED.item, updated_at=now()",
                    (item["tenant_id"], item["kind"], item["id"], Jsonb(item)),
                )
                result.append("atualizado" if row else "criado")
        return result

    def put_record(self, record: dict) -> str:
        tenant = record.get("tenant_id") if isinstance(record, dict) else None
        catalog = self.list_catalog(tenant) if isinstance(tenant, str) else []
        valid = validate_record(record, catalog)
        content_hash = digest(valid)
        with self.connection.transaction():
            row = self.connection.execute(
                "SELECT content_hash, team_id FROM team_memory_records"
                " WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (valid["tenant_id"], valid["id"]),
            ).fetchone()
            # A record belongs to one team: another team never takes it over by reusing the id.
            if row and row["team_id"] != valid["team_id"]:
                raise ValueError("memory.record.team-conflict")
            if row and row["content_hash"] == content_hash:
                return "igual"
            self.connection.execute(
                "INSERT INTO team_memory_records"
                " (tenant_id, id, team_id, importance, record, content_hash) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (tenant_id, id) DO UPDATE SET "
                "importance=EXCLUDED.importance, record=EXCLUDED.record, "
                "content_hash=EXCLUDED.content_hash, "
                "updated_at=now()",
                (
                    valid["tenant_id"],
                    valid["id"],
                    valid["team_id"],
                    valid["importance"],
                    Jsonb(valid),
                    content_hash,
                ),
            )
        return "atualizado" if row else "criado"

    def list_catalog(self, tenant_id: str) -> list[dict]:
        rows = self.connection.execute(
            "SELECT item FROM team_memory_catalog WHERE tenant_id=%s ORDER BY kind, id",
            (tenant_id,),
        ).fetchall()
        return [r["item"] for r in rows]

    def list_records(
        self, tenant_id: str, team_id: str, importance: list[str] | None = None
    ) -> list[dict]:
        if importance is not None and (
            not isinstance(importance, list)
            or not all(isinstance(i, str) and i in IMPORTANCES for i in importance)
        ):
            raise ValueError("memory.query.importance-invalid")
        wanted = list(IMPORTANCES) if importance is None else importance
        rows = self.connection.execute(
            "SELECT record, importance, id FROM team_memory_records "
            "WHERE tenant_id=%s AND team_id=%s AND importance = ANY(%s)",
            (tenant_id, team_id, wanted),
        ).fetchall()
        rows.sort(key=lambda r: (_ORDER[r["importance"]], r["id"]))
        return [r["record"] for r in rows]
