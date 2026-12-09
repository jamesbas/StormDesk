"""db/seed/policies.sql rollout rules against a real SQL Server (fresh throwaway database)."""

import os
from collections.abc import Iterator

import pyodbc
import pytest
from conftest import DEFAULT_TEST_SQL, REPO_ROOT

import db_bootstrap as boot
from stormdesk.services.decisions import create_policy_version

pytestmark = pytest.mark.sql


@pytest.fixture
def empty_db(sql_conn: pyodbc.Connection) -> Iterator[pyodbc.Connection]:
    """A database with migrations only; ``sql_conn`` makes this skip when SQL is unreachable."""
    server = os.environ.get("STORMDESK_TEST_SQL", DEFAULT_TEST_SQL)
    master = pyodbc.connect(server, autocommit=True, timeout=30)
    name = f"stormdesk_seed_{os.getpid()}"
    master.execute(f"CREATE DATABASE [{name}]")
    try:
        conn = pyodbc.connect(f"{server}Database={name};", timeout=30)
        boot.applied_scripts(conn)  # creates dbo.schema_history
        for script in boot.load_scripts(REPO_ROOT / "db"):
            if script.kind == "migration":
                boot.apply_script(conn, script)
        yield conn
        conn.close()
    finally:
        master.execute(f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
        master.execute(f"DROP DATABASE [{name}]")
        master.close()


def test_a_newly_seeded_higher_version_activates_but_admin_versions_survive_reseeding(
    empty_db: pyodbc.Connection,
) -> None:
    policies = next(s for s in boot.load_scripts(REPO_ROOT / "db") if s.name == "seed/policies.sql")

    def active_site_impact() -> list[int]:
        rows = empty_db.execute(
            "SELECT version FROM dbo.decision_policies WHERE name = 'site_impact' AND is_active = 1"
        ).fetchall()
        return [int(r.version) for r in rows]

    boot.apply_script(empty_db, policies)
    assert active_site_impact() == [2]

    # A database seeded before v2 existed (v1 active) picks up v2 on the next deploy.
    empty_db.execute(
        "DELETE FROM dbo.decision_policies WHERE name = 'site_impact' AND version = 2; "
        "UPDATE dbo.decision_policies SET is_active = 1 WHERE name = 'site_impact' AND version = 1;"
    )
    empty_db.commit()
    boot.apply_script(empty_db, policies)
    assert active_site_impact() == [2]

    # An admin-slider version is the highest; re-running the seed must not switch back.
    create_policy_version(empty_db, "site_impact", 0.9)
    boot.apply_script(empty_db, policies)
    assert active_site_impact() == [3]
    photo = empty_db.execute(
        "SELECT version FROM dbo.decision_policies WHERE name = 'photo_check' AND is_active = 1"
    ).fetchall()
    assert [int(r.version) for r in photo] == [1]
