"""RM-121 F2 (orkastery): the commands that operate Team and Organization instances.

Each command calls one operation of `orkmind.store` or `orkmind.core`; there is no SQL here. The
connections come only from the environment (`orkmind.store.team_memory_connection`), so no command
takes one. The answer is one line of JSON on stdout: the result, or the code of the refusal with
exit code 1. A refusal never repeats what was typed, because it could be a connection.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any

import click

from orkmind.core.team_memory import PROFILES
from orkmind.core.team_memory_access import ORGANIZATION, TEAM
from orkmind.core.team_memory_publish import publish_team_index
from orkmind.store.team_memory_connection import (
    configured_tenant,
    organization_connection,
    team_connection,
)
from orkmind.store.team_memory_instance import (
    InstanceOperations,
    PostgresTeamInstance,
    TeamOperations,
    _require_identifier,
)
from orkmind.store.team_memory_organization import (
    OrganizationOperations,
    PostgresOrganizationInstance,
)

SCHEMA = "orkmind.team-memory-operation/v1"


def _answer(state: str, **fields: Any) -> None:
    click.echo(json.dumps({"schema": SCHEMA, "state": state, **fields}))


@contextmanager
def _refusals() -> Iterator[None]:
    """Turn a refusal, or a command typed wrong, into the JSON answer and exit code 1."""
    try:
        yield
        return
    except click.UsageError as error:
        # The message of click repeats the arguments. The help of the command does not.
        if error.ctx is not None:
            click.echo(error.ctx.get_help(), err=True)
        reason = "memory.query.invalid"
    except ValueError as refusal:
        reason = str(refusal)
    _answer("refused", error=reason)
    raise click.exceptions.Exit(1)


class _TeamMemoryGroup(click.Group):
    """Covers its own arguments (`make_context`) and those of the commands (`invoke`)."""

    def make_context(self, *args: Any, **kwargs: Any) -> click.Context:
        with _refusals():
            return super().make_context(*args, **kwargs)
        raise AssertionError("unreachable")

    def invoke(self, ctx: click.Context) -> Any:
        with _refusals():
            return super().invoke(ctx)


def _operate(kind: str, operation: Callable[[Any], str]) -> None:
    """Run one operation as the operator of the configured instance of this kind."""
    tenant = configured_tenant()
    operations: type[InstanceOperations]
    if kind == TEAM:
        connect, operations = team_connection, TeamOperations
    else:
        connect, operations = organization_connection, OrganizationOperations
    with connect() as connection:
        result = operation(operations(connection, tenant))
    _answer("ok", result=result)


_instance = click.option(
    "--instance",
    "kind",
    required=True,
    type=click.Choice([TEAM, ORGANIZATION]),
    help="Kind of the instance",
)
_login = click.option("--login", required=True, help="Database login, already created")
_person = click.option("--person", "person_id", required=True, help="Id of the person")
_team = click.option("--team", "team_id", required=True, help="Id of the team")


@click.group("team-memory", cls=_TeamMemoryGroup)
def team_memory() -> None:
    """Operate the team memory instances and publish the index of a team.

    The connections come from ORKMIND_TEAM_DATABASE_URL and ORKMIND_ORGANIZATION_DATABASE_URL,
    and the tenant from ORKMIND_TEAM_TENANT.
    """


@team_memory.command("declare")
@_instance
def declare(kind: str) -> None:
    """Create the tables of an instance and declare its kind and tenant."""
    _operate(kind, lambda operations: operations.declare())


@team_memory.command("add-person")
@_login
@_person
def add_person(login: str, person_id: str) -> None:
    """Bind a login to a person of the Team instance."""
    _operate(TEAM, lambda operations: operations.add_person(login, person_id))


@team_memory.command("deactivate-person")
@_instance
@_person
def deactivate_person(kind: str, person_id: str) -> None:
    """End every reading of a person in an instance."""
    _operate(kind, lambda operations: operations.deactivate_person(person_id))


@team_memory.command("add-member")
@_person
@_team
@click.option("--profile", required=True, type=click.Choice(sorted(PROFILES)))
def add_member(person_id: str, team_id: str, profile: str) -> None:
    """Give a person a membership in a team, or change its profile."""
    _operate(TEAM, lambda operations: operations.add_member(person_id, team_id, profile))


@team_memory.command("revoke-member")
@_person
@_team
def revoke_member(person_id: str, team_id: str) -> None:
    """Revoke the membership of a person in a team."""
    _operate(TEAM, lambda operations: operations.revoke_member(person_id, team_id))


@team_memory.command("add-reader")
@_login
@_person
def add_reader(login: str, person_id: str) -> None:
    """Bind a login to a person who reads the index of the Organization instance."""
    _operate(ORGANIZATION, lambda operations: operations.add_reader(login, person_id))


@team_memory.command("add-publisher")
@_login
@_team
def add_publisher(login: str, team_id: str) -> None:
    """Let a login publish the index of a team."""
    _operate(ORGANIZATION, lambda operations: operations.add_publisher(login, team_id))


@team_memory.command("revoke-publisher")
@_login
@_team
def revoke_publisher(login: str, team_id: str) -> None:
    """End the publication of a team by a login."""
    _operate(ORGANIZATION, lambda operations: operations.revoke_publisher(login, team_id))


@team_memory.command("publish")
@_team
def publish(team_id: str) -> None:
    """Make the index of a team in the Organization equal to its records.

    The Team connection must be of the operator of that instance, and the Organization
    connection of a publisher of the team.
    """
    tenant = configured_tenant()
    _require_identifier(team_id)
    with team_connection() as team, organization_connection() as organization:
        result = publish_team_index(
            PostgresTeamInstance(team), PostgresOrganizationInstance(organization), tenant, team_id
        )
    _answer("ok", **asdict(result))
