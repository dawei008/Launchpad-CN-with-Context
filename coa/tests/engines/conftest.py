# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Real database engines for the tests in this directory.

The unit tests answer catalog statements and queries from stand-ins, so they
cannot tell what an engine does: what it shows to a login that holds only
``SELECT``, where it looks a table name up, how it reads a constant, what it
names a result column. These tests start the engine itself in a container and
run the product's own statements against it.

They do not run with the unit tests. To run them, on a machine with Docker::

    COA_ENGINE_TESTS=1 uv run --with pg8000 --with pymysql --with python-tds \
        pytest tests/engines --no-cov

An engine whose driver is not installed is skipped. Images are named by
``COA_ENGINE_TESTS_POSTGRES_IMAGE``, ``COA_ENGINE_TESTS_MYSQL_IMAGE`` and
``COA_ENGINE_TESTS_SQLSERVER_IMAGE`` (defaults below). Each container publishes
one loopback port, gets generated passwords, and is removed when the session ends.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_ENABLED = os.environ.get("COA_ENGINE_TESTS") == "1"
_START_TIMEOUT_SECONDS = 180


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip the tests of this directory unless the run opted in.

    The hook is handed every collected item of the session, so it marks only the
    ones that live here.
    """
    if _ENABLED:
        return
    here = Path(__file__).parent
    skip = pytest.mark.skip(reason="real-engine tests run only with COA_ENGINE_TESTS=1 and Docker")
    for item in items:
        if here in item.path.parents:
            item.add_marker(skip)


@dataclass
class Engine:
    """A started engine: where it listens and how to log in as its administrator."""

    port: int
    admin_user: str
    admin_password: str
    connect: Callable[..., Any]
    """``connect(user, password, database)`` -> an open DB-API connection."""

    def admin(self, database: str) -> Any:
        """Open a connection as the administrator."""
        return self.connect(self.admin_user, self.admin_password, database)


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=600).stdout.strip()


def _start(image: str, env: dict[str, str], container_port: int, *command: str) -> tuple[str, int]:
    """Start *image* detached with *container_port* published on a free loopback port."""
    name = f"coa-engine-test-{secrets.token_hex(4)}"
    env_args = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
    _docker("run", "-d", "--name", name, *env_args, "-p", f"127.0.0.1::{container_port}", image, *command)
    published = _docker("port", name, f"{container_port}/tcp").splitlines()[0]
    return name, int(published.rsplit(":", 1)[1])


def _wait_until_ready(engine: Engine, database: str) -> None:
    """Block until the administrator can log in; the last error is raised on timeout."""
    deadline = time.monotonic() + _START_TIMEOUT_SECONDS
    while True:
        try:
            engine.admin(database).close()
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(2)


def execute_all(conn: Any, statements: list[str]) -> None:
    """Run DDL statements one by one and commit."""
    cursor = conn.cursor()
    try:
        for statement in statements:
            cursor.execute(statement)
    finally:
        cursor.close()
    conn.commit()


@pytest.fixture(scope="session")
def postgres() -> Iterator[Engine]:
    """PostgreSQL in a container; database ``postgres``."""
    pg8000 = pytest.importorskip("pg8000")
    password = secrets.token_hex(16)
    image = os.environ.get("COA_ENGINE_TESTS_POSTGRES_IMAGE", "postgres:17")
    # TLS on, with the certificate the image ships: the question service's adapter connects with TLS only.
    name, port = _start(
        image,
        {"POSTGRES_PASSWORD": password},
        5432,
        "-c",
        "ssl=on",
        "-c",
        "ssl_cert_file=/etc/ssl/certs/ssl-cert-snakeoil.pem",
        "-c",
        "ssl_key_file=/etc/ssl/private/ssl-cert-snakeoil.key",
    )

    def connect(user: str, password: str, database: str) -> Any:
        return pg8000.connect(host="127.0.0.1", port=port, user=user, password=password, database=database)

    engine = Engine(port=port, admin_user="postgres", admin_password=password, connect=connect)
    try:
        _wait_until_ready(engine, "postgres")
        yield engine
    finally:
        _docker("rm", "-f", "-v", name)


def _mysql(*command: str) -> Iterator[Engine]:
    """MySQL in a container, started with ``command`` as the server's options."""
    pymysql = pytest.importorskip("pymysql")
    password = secrets.token_hex(16)
    image = os.environ.get("COA_ENGINE_TESTS_MYSQL_IMAGE", "mysql:8.4")
    name, port = _start(image, {"MYSQL_ROOT_PASSWORD": password}, 3306, *command)

    def connect(user: str, password: str, database: str | None) -> Any:
        return pymysql.connect(host="127.0.0.1", port=port, user=user, password=password, database=database)

    engine = Engine(port=port, admin_user="root", admin_password=password, connect=connect)
    try:
        _wait_until_ready(engine, None)  # type: ignore[arg-type]
        yield engine
    finally:
        _docker("rm", "-f", "-v", name)


@pytest.fixture(scope="session")
def mysql() -> Iterator[Engine]:
    """MySQL in a container; a "schema" is a database, so ``database`` may be ``None``.

    The server's own default on Linux: ``lower_case_table_names=0``, table names
    and table aliases compared by case.
    """
    yield from _mysql()


@pytest.fixture(scope="session")
def mysql_names_without_case() -> Iterator[Engine]:
    """MySQL initialized with ``lower_case_table_names=1``: table names and table aliases compared without case.

    The setting is fixed when the data directory is initialized, so it is another server, not a session option.
    """
    yield from _mysql("--lower-case-table-names=1")


@pytest.fixture(scope="session")
def sqlserver() -> Iterator[Engine]:
    """SQL Server in a container; the administrator connects to ``master``."""
    pytds = pytest.importorskip("pytds")
    # SQL Server refuses a password without upper case, lower case, a digit and a symbol.
    password = f"Aa1!{secrets.token_hex(12)}"
    image = os.environ.get("COA_ENGINE_TESTS_SQLSERVER_IMAGE", "mcr.microsoft.com/mssql/server:2019-latest")
    name, port = _start(image, {"ACCEPT_EULA": "Y", "MSSQL_SA_PASSWORD": password, "MSSQL_PID": "Express"}, 1433)

    def connect(user: str, password: str, database: str) -> Any:
        return pytds.connect(
            server="127.0.0.1", port=port, database=database, user=user, password=password, autocommit=True
        )

    engine = Engine(port=port, admin_user="sa", admin_password=password, connect=connect)
    try:
        _wait_until_ready(engine, "master")
        yield engine
    finally:
        _docker("rm", "-f", "-v", name)
