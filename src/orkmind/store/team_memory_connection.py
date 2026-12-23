"""RM-121 F2 (orkastery): the connections to the Team and Organization instances.

Each connection comes only from its own environment variable, never from an argument, from the
configuration file or from `ORKMIND_DATABASE_URL`, which is the local memory. The login of the
connection decides what can be done with it.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import psycopg

TEAM_DATABASE_VARIABLE = "ORKMIND_TEAM_DATABASE_URL"
ORGANIZATION_DATABASE_VARIABLE = "ORKMIND_ORGANIZATION_DATABASE_URL"
TENANT_VARIABLE = "ORKMIND_TEAM_TENANT"


def _configured(variable: str) -> str:
    # An empty connection string would make libpq choose a database by itself.
    value = os.environ.get(variable, "").strip()
    if not value:
        raise ValueError("memory.configuration.missing")
    return value


def configured_tenant() -> str:
    return _configured(TENANT_VARIABLE)


@contextmanager
def _connect(variable: str) -> Iterator[psycopg.Connection[Any]]:
    conninfo = _configured(variable)
    try:
        with psycopg.connect(conninfo, autocommit=True, connect_timeout=3) as connection:
            yield connection
    except (psycopg.Error, UnicodeError):
        # The original message may have the connection or the content of a memory.
        raise ValueError("memory.instance.unavailable") from None


def team_connection() -> AbstractContextManager[psycopg.Connection[Any]]:
    """The configured Team instance. A database failure inside the block becomes a refusal."""
    return _connect(TEAM_DATABASE_VARIABLE)


def organization_connection() -> AbstractContextManager[psycopg.Connection[Any]]:
    """The configured Organization instance, with the same treatment of failures."""
    return _connect(ORGANIZATION_DATABASE_VARIABLE)
