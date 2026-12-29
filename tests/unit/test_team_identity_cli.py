"""RM-121 F3 (orkastery): os comandos `request`, `add-machine` e `revoke-machine`.

As instâncias são as em memória, ligadas ao comando no lugar das do PostgreSQL. Os comandos com
banco ficam em `tests/integration/test_team_identity.py`, e `rename-person`, em
`tests/unit/test_team_memory_cli.py`.
"""

import copy
import io
import json
import subprocess
import sys

import psycopg
import pytest
from click.testing import CliRunner
from psycopg.conninfo import make_conninfo

from orkmind.cli import team_memory as commands
from orkmind.cli.main import cli
from orkmind.core.team_identity import MAX_INPUT_BYTES, read_request
from orkmind.core.team_identity_access import add_machine, revoke_machine
from tests.unit.test_team_identity_contract import (
    FORM_CASES,
    REGISTRATION_INVALID,
    REQUEST_INVALID,
    raw_of,
)
from tests.unit.test_team_identity_machines import (
    MACHINE_ID,
    OPERATOR,
    REGISTRATION,
    machines_database,
    stored,
)
from tests.unit.test_team_identity_service import (
    CHECK,
    MACHINE,
    PERSON,
    SUBMIT,
    SUBMIT_HASH,
    TENANT,
    login_of,
    team_database,
)

SCHEMA = "orkmind.team-memory-operation/v1"
# Montada por parâmetros: a conferência do pacote reprova DSN com senha no texto.
DATABASE = make_conninfo(
    host="team.example", dbname="team", user="login-example", password="password-example"
)
SECRET = f"SENSITIVE {DATABASE} {SUBMIT['payload']['content']}"
REVOKE = ("revoke-machine", "--machine", MACHINE_ID)
# Cada comando com uma entrada que passa pela forma.
COMMANDS = [
    (("request",), raw_of(SUBMIT)),
    (("request",), raw_of(CHECK)),
    (("add-machine",), raw_of(REGISTRATION)),
    (REVOKE, b""),
]
each_command = pytest.mark.parametrize(
    ("arguments", "raw"), COMMANDS, ids=["submit", "check", "add-machine", "revoke-machine"]
)
MALFORMED = [
    ("request" if reader is read_request else "add-machine", raw, reason)
    for _, reader, raw, reason in FORM_CASES
    if reason is not None
]
each_malformed = pytest.mark.parametrize(
    ("command", "raw", "reason"), MALFORMED, ids=[case[0] for case in FORM_CASES if case[3]]
)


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
    """A base do Time configurada. Guarda cada conexão pedida; nenhuma chega a um servidor."""
    opened = []

    def connect(conninfo, **_):
        opened.append(conninfo)
        return FakeConnection()

    monkeypatch.setenv("ORKMIND_TEAM_TENANT", TENANT)
    monkeypatch.setenv("ORKMIND_TEAM_DATABASE_URL", DATABASE)
    monkeypatch.setattr(psycopg, "connect", connect)
    return opened


def run(*arguments, raw=b""):
    """Roda o comando com `raw` na entrada padrão."""
    result = CliRunner().invoke(cli, ["team-memory", *arguments], input=raw)
    assert result.stdout.count("\n") == 1
    answer = json.loads(result.stdout)
    assert answer.pop("schema") == SCHEMA
    return result.exit_code, answer, result.stderr


def refused(reason):
    """A resposta inteira de uma recusa que não é erro de digitação do comando."""
    return 1, {"state": "refused", "error": reason}, ""


def ok(**fields):
    return 0, {"state": "ok", **fields}, ""


@each_malformed
def test_malformed_input_shows_only_the_refusal_code(connections, command, raw, reason):
    # `run` confere a saída inteira: um trecho da entrada ou uma mensagem interna não caberia.
    assert run(command, raw=raw) == refused(reason)
    assert connections == []


@each_malformed
def test_form_is_refused_before_the_configuration(monkeypatch, command, raw, reason):
    def forbidden(*_, **__):
        raise AssertionError("a forma usa só os bytes da entrada")

    monkeypatch.setattr(commands, "configured_tenant", forbidden)
    monkeypatch.setattr(commands, "team_connection", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    assert run(command, raw=raw) == refused(reason)


@pytest.mark.parametrize("machine_id", ["", MACHINE_ID.upper(), f"{MACHINE_ID}\n", DATABASE])
def test_machine_id_is_refused_before_the_configuration(connections, monkeypatch, machine_id):
    monkeypatch.delenv("ORKMIND_TEAM_TENANT")
    assert run("revoke-machine", "--machine", machine_id) == refused("memory.query.invalid")
    assert connections == []


@pytest.mark.parametrize(
    ("command", "reason"), [("request", REQUEST_INVALID), ("add-machine", REGISTRATION_INVALID)]
)
def test_input_is_read_only_up_to_one_byte_above_the_limit(command, reason):
    long = io.BytesIO(b" " * (MAX_INPUT_BYTES * 2))
    assert run(command, raw=long) == refused(reason)
    assert long.tell() == MAX_INPUT_BYTES + 1


@pytest.mark.parametrize("redirection", ["<&-", "0>/dev/null"], ids=["closed", "write only"])
def test_standard_input_that_cannot_be_read_is_malformed(redirection):
    """Num processo de verdade, porque o `CliRunner` troca a entrada padrão."""
    script = f'exec "$0" -m orkmind.cli.main team-memory request {redirection}'
    result = subprocess.run(
        ["sh", "-c", script, sys.executable], capture_output=True, text=True, timeout=60
    )
    answer = {"schema": SCHEMA, "state": "refused", "error": REQUEST_INVALID}
    assert (result.returncode, json.loads(result.stdout)) == (1, answer)
    assert "Traceback" not in result.stderr


@each_command
def test_connection_typed_as_argument_is_refused_without_repeating_it(connections, arguments, raw):
    for attempt in [
        (*arguments, DATABASE),
        (*arguments, "--database-url", DATABASE),
        (*arguments, f"--database-url={DATABASE}"),
    ]:
        code, answer, help_text = run(*attempt, raw=raw)
        assert (code, answer) == (1, {"state": "refused", "error": "memory.query.invalid"})
        assert "Usage:" in help_text
        for part in (DATABASE, "team.example", "password-example"):
            assert part not in help_text
    assert connections == []


@each_command
@pytest.mark.parametrize("variable", ["ORKMIND_TEAM_TENANT", "ORKMIND_TEAM_DATABASE_URL"])
@pytest.mark.parametrize("configured", [None, "", "  "])
def test_missing_configuration_never_falls_back_to_the_local_database(
    connections, monkeypatch, arguments, raw, variable, configured
):
    monkeypatch.setenv("ORKMIND_DATABASE_URL", DATABASE)
    if configured is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, configured)
    assert run(*arguments, raw=raw) == refused("memory.configuration.missing")
    assert connections == []


@each_command
@pytest.mark.parametrize("failure", ["connect", "query", "encoding"])
def test_database_failure_shows_only_the_refusal_code(
    connections, monkeypatch, arguments, raw, failure
):
    def refuse(*_, **__):
        if failure == "encoding":
            raise UnicodeEncodeError("utf-8", SECRET, 0, 1, SECRET)
        raise psycopg.OperationalError(SECRET)

    if failure != "query":
        monkeypatch.setattr(psycopg, "connect", refuse)
    assert run(*arguments, raw=raw) == refused("memory.instance.unavailable")


@pytest.fixture
def instance(connections, monkeypatch):
    """Liga os comandos a uma base em memória, vista por um login."""

    def use(database, login):
        class Registry:
            """`PostgresMachineRegistry` sem banco: as operações do serviço, sem transação."""

            def __init__(self, connection):
                assert isinstance(connection, FakeConnection)

            def add(self, tenant_id, registration):
                return add_machine(database.connect(login), tenant_id, registration)

            def revoke(self, tenant_id, machine_id):
                return revoke_machine(database.connect(login), tenant_id, machine_id)

        def request_instance(connection):
            assert isinstance(connection, FakeConnection)
            return database.connect(login)

        monkeypatch.setattr(commands, "PostgresMachineRegistry", Registry)
        monkeypatch.setattr(commands, "PostgresRequestInstance", request_instance)
        return database

    return use


def test_request_answers_with_the_fields_of_the_contract(connections, instance):
    database = instance(team_database(MACHINE), login_of(PERSON))
    submit = {"request_id": SUBMIT["request_id"], "request_hash": SUBMIT_HASH}
    # O hash do `identity.check` é o escrito na página do contrato.
    check = {
        "request_id": CHECK["request_id"],
        "request_hash": "8cc23c1327eb1ec12b2ad02958cff8132311817c917ac8c0851172fca2c07b4f",
    }
    assert run("request", raw=raw_of(CHECK)) == ok(
        result="identificado", profile="builder", **check
    )
    assert database.requests == {}
    assert run("request", raw=raw_of(SUBMIT)) == ok(result="recebido", **submit)
    assert run("request", raw=raw_of(SUBMIT)) == ok(result="igual", **submit)
    assert [r["request"] for r in database.requests.values()] == [SUBMIT]
    # Uma conexão por comando, sempre a do Time.
    assert connections == [DATABASE] * 3


def test_machines_are_registered_and_revoked(connections, instance):
    database = instance(machines_database(PERSON), OPERATOR)
    unknown = refused("memory.identity.machine-unknown")
    assert run(*REVOKE) == unknown
    assert run("add-machine", raw=raw_of(REGISTRATION)) == ok(result="criado")
    assert run("add-machine", raw=raw_of(REGISTRATION)) == ok(result="igual")
    assert database.machines == {MACHINE_ID: stored(REGISTRATION)}
    assert run(*REVOKE) == ok(result="atualizado")
    assert run(*REVOKE) == ok(result="igual")
    revoked = refused("memory.identity.machine-revoked")
    assert run("add-machine", raw=raw_of(REGISTRATION)) == revoked
    assert database.machines == {MACHINE_ID: stored(REGISTRATION, active=False)}
    assert connections == [DATABASE] * 6


def test_refusals_of_the_instance_show_only_the_code(instance, monkeypatch):
    database = instance(team_database(), login_of(PERSON))
    before = copy.deepcopy(vars(database))
    for arguments, raw, reason in [
        (("request",), raw_of(SUBMIT), "memory.identity.person-unknown"),
        (("add-machine",), raw_of(REGISTRATION), "memory.access.forbidden"),
        (REVOKE, b"", "memory.access.forbidden"),
    ]:
        assert run(*arguments, raw=raw) == refused(reason)
    # O tenant é o configurado, nunca o do documento.
    monkeypatch.setenv("ORKMIND_TEAM_TENANT", "outra-empresa")
    for arguments, raw in COMMANDS:
        assert run(*arguments, raw=raw) == refused("memory.instance.tenant-mismatch")
    assert vars(database) == before
