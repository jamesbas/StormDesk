import os
from collections.abc import Iterator
from pathlib import Path

import pyodbc
import pytest

import db_bootstrap as boot

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEST_SQL = (
    "Driver={ODBC Driver 18 for SQL Server};Server=(localdb)\\MSSQLLocalDB;"
    "Trusted_Connection=yes;Encrypt=no;"
)


@pytest.fixture(scope="session")
def sql_conn() -> Iterator[pyodbc.Connection]:
    """A fresh database built by the real bootstrap path (migrations + seeds); dropped afterwards.

    Uses LocalDB by default (Windows dev boxes); set STORMDESK_TEST_SQL to another ODBC connection
    string (without Database=) to use a container or dev server. Skips when none is reachable.
    """
    server = os.environ.get("STORMDESK_TEST_SQL", DEFAULT_TEST_SQL)
    try:
        master = pyodbc.connect(server, autocommit=True, timeout=30)
    except pyodbc.Error as error:
        pytest.skip(f"no SQL Server for integration tests: {error}")
    name = f"stormdesk_test_{os.getpid()}"
    master.execute(f"CREATE DATABASE [{name}]")
    try:
        conn = pyodbc.connect(f"{server}Database={name};", timeout=30)
        for script in boot.plan(boot.load_scripts(REPO_ROOT / "db"), boot.applied_scripts(conn)):
            boot.apply_script(conn, script)
        yield conn
        conn.close()
    finally:
        master.execute(f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
        master.execute(f"DROP DATABASE [{name}]")
        master.close()
