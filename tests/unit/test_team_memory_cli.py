"""RM-121 F2 (orkastery): os comandos que operam as instâncias da memória do time."""

import json
from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner
from psycopg.conninfo import make_conninfo

from orkmind.cli import team_memory as commands
from orkmind.cli.main import cli
from orkmind.core.team_memory_access import ORGANIZATION, TEAM, InstanceDeclaration
from tests.unit.team_memory_in_memory import InMemoryOrganizationDatabase, InMemoryTeamDatabase

CORPUS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/team-memory-v1.json").read_text(
        encoding="utf-8"
    )
)
RECORD = next(c["value"] for c in CORPUS["cases"] if c["name"] == "complete record")
TEAM_ID = RECORD["team_id"]
SCHEMA = "orkmind.team-memory-operation/v1"


def conninfo(name):
    """Montada por parâmetros: a conferência do pacote reprova DSN com senha no texto."""
    return make_conninfo(
        host=f"{name}.example", dbname=name, user="login-operator", password="password-example"
    )


DATABASES = {TEAM: conninfo("team"), ORGANIZATION: conninfo("organization")}
VARIABLES = {
    TEAM: "ORKMIND_TEAM_DATABASE_URL",
    ORGANIZATION: "ORKMIND_ORGANIZATION_DATABASE_URL",
}
SECRET = f"SENSITIVE {DATABASES[TEAM]} {RECORD['title']} {RECORD['content']}"

LOGIN = ("--login", "login-example")
PERSON = ("--person", "person-example")
TEAM_OPTION = ("--team", TEAM_ID)
# Cada operação: o comando, a instância que ele abre e a chamada que chega à operação.
OPERATIONS = [
    (("declare", "--instance", TEAM), TEAM, ("declare",)),
    (("declare", "--instance", ORGANIZATION), ORGANIZATION, ("declare",)),
    (("add-person", *LOGIN, *PERSON), TEAM, ("add_person", LOGIN[1], PERSON[1])),
    (
        ("rename-person", *PERSON, "--new-person", "github:github.com/42"),
        TEAM,
        ("rename_person", PERSON[1], "github:github.com/42"),
    ),
    (
        ("deactivate-person", "--instance", TEAM, *PERSON),
        TEAM,
        ("deactivate_person", PERSON[1]),
    ),
    (
        ("deactivate-person", "--instance", ORGANIZATION, *PERSON),
        ORGANIZATION,
        ("deactivate_person", PERSON[1]),
    ),
    (
        ("add-member", *PERSON, *TEAM_OPTION, "--profile", "builder"),
        TEAM,
        ("add_member", PERSON[1], TEAM_ID, "builder"),
    ),
    (("revoke-member", *PERSON, *TEAM_OPTION), TEAM, ("revoke_member", PERSON[1], TEAM_ID)),
    (("add-reader", *LOGIN, *PERSON), ORGANIZATION, ("add_reader", LOGIN[1], PERSON[1])),
    (("add-publisher", *LOGIN, *TEAM_OPTION), ORGANIZATION, ("add_publisher", LOGIN[1], TEAM_ID)),
    (
        ("revoke-publisher", *LOGIN, *TEAM_OPTION),
        ORGANIZATION,
        ("revoke_publisher", LOGIN[1], TEAM_ID),
    ),
]
PUBLISH = ("publish", *TEAM_OPTION)
COMMANDS = [(arguments, kind) for arguments, kind, _ in OPERATIONS] + [(PUBLISH, TEAM)]
each_operation = pytest.mark.parametrize(("arguments", "kind", "call"), OPERATIONS)
each_command = pytest.mark.parametrize(("arguments", "kind"), COMMANDS)


class FakeConnection:
    """Uma conexão aberta em que toda consulta falha com dado sensível na mensagem."""

    autocommit = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def execute(self, *_):
        raise psycopg.errors.InternalError_(SECRET)

    def transaction(self):
        return self


@pytest.fixture
def connections(monkeypatch):
    """As três bases configuradas. Guarda cada conexão pedida; nenhuma chega a um servidor."""
    opened = []

    def connect(conninfo, **_):
        opened.append(conninfo)
        return FakeConnection()

    monkeypatch.setenv("ORKMIND_TEAM_TENANT", "synthetic")
    monkeypatch.setenv("ORKMIND_DATABASE_URL", conninfo("local"))
    for kind, variable in VARIABLES.items():
        monkeypatch.setenv(variable, DATABASES[kind])
    monkeypatch.setattr(psycopg, "connect", connect)
    return opened


def run(*arguments):
    """Roda o comando e devolve o código de saída, a resposta e o texto de ajuda do erro."""
    result = CliRunner().invoke(cli, ["team-memory", *arguments])
    assert result.stdout.count("\n") == 1
    answer = json.loads(result.stdout)
    assert answer.pop("schema") == SCHEMA
    return result.exit_code, answer, result.stderr


def refused(reason):
    """A resposta inteira de uma recusa que não é erro de digitação do comando."""
    return 1, {"state": "refused", "error": reason}, ""


def test_commands_take_only_the_documented_options():
    group = cli.commands["team-memory"]
    options = {
        name: sorted(option for p in command.params for option in p.opts)
        for name, command in group.commands.items()
    }
    assert options == {
        "declare": ["--instance"],
        "add-person": ["--login", "--person"],
        "rename-person": ["--new-person", "--person"],
        "deactivate-person": ["--instance", "--person"],
        "add-member": ["--person", "--profile", "--team"],
        "revoke-member": ["--person", "--team"],
        "add-machine": [],
        "revoke-machine": ["--machine"],
        "request": [],
        "add-reader": ["--login", "--person"],
        "add-publisher": ["--login", "--team"],
        "revoke-publisher": ["--login", "--team"],
        "publish": ["--team"],
    }
    assert group.params == []
    # Todo comando está nos testes parametrizados deste arquivo ou em `test_team_identity_cli.py`.
    identity = {"add-machine", "revoke-machine", "request"}
    assert {arguments[0] for arguments, _ in COMMANDS} | identity == set(group.commands)


@each_command
def test_connection_typed_as_argument_is_refused_without_repeating_it(connections, arguments, kind):
    typed = DATABASES[kind]
    attempts = [
        (typed, *arguments),
        ("--database-url", typed, *arguments),
        (*arguments, typed),
        (*arguments, "--database-url", typed),
        (*arguments, f"--database-url={typed}"),
        (arguments[0], typed),
    ]
    if "--instance" in arguments:
        attempts.append((*arguments, "--instance", typed))
    if "--profile" in arguments:
        attempts.append((*arguments, "--profile", typed))
    for attempt in attempts:
        code, answer, help_text = run(*attempt)
        assert (code, answer) == (1, {"state": "refused", "error": "memory.query.invalid"})
        assert "Usage:" in help_text
        for part in (typed, "team.example", "organization.example", "password-example"):
            assert part not in help_text
    assert connections == []


@each_command
@pytest.mark.parametrize("configured", [None, "", "  "])
def test_missing_connection_never_falls_back_to_the_local_database(
    connections, monkeypatch, arguments, kind, configured
):
    if configured is None:
        monkeypatch.delenv(VARIABLES[kind])
    else:
        monkeypatch.setenv(VARIABLES[kind], configured)
    assert run(*arguments) == refused("memory.configuration.missing")
    assert connections == []


@each_command
def test_missing_tenant_is_refused_before_connecting(connections, monkeypatch, arguments, kind):
    monkeypatch.delenv("ORKMIND_TEAM_TENANT")
    assert run(*arguments) == refused("memory.configuration.missing")
    assert connections == []


@each_command
@pytest.mark.parametrize("failure", ["connect", "query", "encoding"])
def test_database_failure_shows_only_the_refusal_code(
    connections, monkeypatch, arguments, kind, failure
):
    def refuse(*_, **__):
        if failure == "encoding":
            raise UnicodeEncodeError("utf-8", SECRET, 0, 1, SECRET)
        raise psycopg.OperationalError(SECRET)

    if failure != "query":
        monkeypatch.setattr(psycopg, "connect", refuse)
    assert run(*arguments) == refused("memory.instance.unavailable")


class FakeOperations:
    """Guarda a chamada que recebeu, no lugar das operações de uma instância."""

    calls: list
    refusal = None

    def __init__(self, connection, tenant_id):
        assert isinstance(connection, FakeConnection)
        assert tenant_id == "synthetic"

    def __getattr__(self, name):
        def operation(*arguments):
            self.calls.append((name, *arguments))
            if self.refusal:
                raise ValueError(self.refusal)
            return "criado"

        return operation


@pytest.fixture
def operations(connections, monkeypatch):
    """Só a classe da instância certa responde; a outra não pode ser usada."""

    def use(kind, refusal=None):
        fake = type("Operations", (FakeOperations,), {"calls": [], "refusal": refusal})
        names = {TEAM: "TeamOperations", ORGANIZATION: "OrganizationOperations"}
        for other, name in names.items():
            monkeypatch.setattr(commands, name, fake if other == kind else None)
        return fake.calls

    return use


@each_operation
def test_command_calls_its_operation_in_its_instance(
    connections, operations, arguments, kind, call
):
    calls = operations(kind)
    assert run(*arguments) == (0, {"state": "ok", "result": "criado"}, "")
    assert calls == [call]
    assert connections == [DATABASES[kind]]


@each_operation
def test_refusal_of_the_operation_shows_only_the_code(operations, arguments, kind, call):
    operations(kind, refusal="memory.login.unrestricted")
    assert run(*arguments) == refused("memory.login.unrestricted")


@pytest.fixture
def instances(connections, monkeypatch):
    """As duas bases em memória, com um registro no Time e o login da conexão nas duas."""
    team = InMemoryTeamDatabase(InstanceDeclaration(TEAM, "synthetic"))
    team.put_catalog(CORPUS["catalog"])
    team.put_record(RECORD)
    team.operators.add("login-operator")
    organization = InMemoryOrganizationDatabase(InstanceDeclaration(ORGANIZATION, "synthetic"))
    organization.add_publisher("login-publisher", "synthetic", TEAM_ID)
    monkeypatch.setattr(
        commands, "PostgresTeamInstance", lambda _: team.connect("login-operator")
    )
    monkeypatch.setattr(
        commands,
        "PostgresOrganizationInstance",
        lambda _: organization.connect("login-publisher"),
    )
    return team, organization


def test_publish_shows_only_the_counts(connections, instances):
    team, organization = instances
    counts = {"state": "ok", "created": 0, "updated": 0, "removed": 0, "kept": 0}
    assert run(*PUBLISH) == (0, {**counts, "created": 1}, "")
    assert connections == [DATABASES[TEAM], DATABASES[ORGANIZATION]]
    assert [entry["id"] for entry in organization.entries.values()] == [RECORD["id"]]

    assert run(*PUBLISH) == (0, {**counts, "kept": 1}, "")
    team.put_record({**RECORD, "title": "Another title"})
    assert run(*PUBLISH) == (0, {**counts, "updated": 1}, "")
    team.remove_record(RECORD["id"])
    assert run(*PUBLISH) == (0, {**counts, "removed": 1}, "")
    assert organization.entries == {}


def test_publish_refusals_show_only_the_code(instances):
    team, organization = instances
    organization.revoke_publisher("login-publisher", "synthetic", TEAM_ID)
    assert run(*PUBLISH) == refused("memory.publish.forbidden")
    organization.add_publisher("login-publisher", "synthetic", TEAM_ID)
    team.operators.clear()
    assert run(*PUBLISH) == refused("memory.publish.source-forbidden")
    assert organization.entries == {}


def test_publish_needs_both_connections(connections, monkeypatch):
    monkeypatch.delenv(VARIABLES[ORGANIZATION])
    assert run(*PUBLISH) == refused("memory.configuration.missing")
    assert connections == [DATABASES[TEAM]]


def test_publish_refuses_an_invalid_team_before_connecting(connections):
    typed = DATABASES[TEAM]
    assert run("publish", "--team", typed) == refused("memory.query.invalid")
    assert connections == []
