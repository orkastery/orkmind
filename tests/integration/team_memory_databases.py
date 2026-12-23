"""Bases e logins descartáveis para os testes com banco da RM-121 F2.

Cada instância é uma base própria, e o login de operação é o dono dela, sem ser superusuário.
Bases e logins valem para o servidor inteiro: os nomes são únicos e tudo é removido no fim.
A conexão é montada por parâmetros, porque a conferência do pacote reprova DSN com senha.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tests.conftest import TEST_DB_ENV, resolve_test_database_url


class DisposableDatabases:
    def __init__(self, admin_conninfo: str):
        self._admin_conninfo = admin_conninfo
        self._suffix = uuid4().hex[:12]
        self._password = uuid4().hex
        self._databases: list[str] = []
        self._logins: list[str] = []
        self._connections: list[psycopg.Connection] = []
        self._admin = psycopg.connect(admin_conninfo, autocommit=True, connect_timeout=3)

    def admin(self, statement: str, *names: str) -> None:
        """Um comando do administrador do servidor, com os nomes no lugar de cada `{}`."""
        self._admin.execute(sql.SQL(statement).format(*map(sql.Identifier, names)))

    def login(self, name: str, attributes: str = "") -> str:
        """Cria um login comum, ou com os atributos pedidos, e devolve o nome dele."""
        login = f"okm_test_{name}_{self._suffix}"
        self._admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} " + attributes).format(
                sql.Identifier(login), sql.Literal(self._password)
            )
        )
        self._logins.append(login)
        return login

    def database(self, name: str, owner: str) -> str:
        database = f"okm_test_{name}_{self._suffix}"
        self.admin("CREATE DATABASE {} OWNER {}", database, owner)
        self._databases.append(database)
        return database

    def install_vector(self, database: str) -> None:
        """Cria a extensão da base do Builder. O dono dela não pode, por não ser superusuário."""
        with psycopg.connect(
            make_conninfo(self._admin_conninfo, dbname=database), connect_timeout=3
        ) as connection:
            connection.execute("CREATE EXTENSION vector")

    def conninfo(self, database: str, login: str) -> str:
        return make_conninfo(
            self._admin_conninfo, dbname=database, user=login, password=self._password
        )

    def connect(self, database: str, login: str) -> psycopg.Connection:
        connection = psycopg.connect(
            self.conninfo(database, login), autocommit=True, connect_timeout=3
        )
        self._connections.append(connection)
        return connection

    def close(self) -> None:
        try:
            for connection in self._connections:
                connection.close()
            # As permissões dos logins somem com as bases, e só então eles podem ser removidos.
            for database in self._databases:
                self.admin("DROP DATABASE {} WITH (FORCE)", database)
            for login in self._logins:
                self.admin("DROP ROLE {}", login)
        finally:
            self._admin.close()


@contextmanager
def disposable_databases() -> Iterator[DisposableDatabases]:
    if not os.environ.get(TEST_DB_ENV):
        pytest.fail(
            f"team-memory.test.database-unavailable: isolated {TEST_DB_ENV} required; no skip"
        )
    databases = DisposableDatabases(resolve_test_database_url())
    try:
        yield databases
    finally:
        databases.close()
