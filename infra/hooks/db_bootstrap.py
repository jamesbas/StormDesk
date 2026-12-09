"""Database bootstrap: SQL access for the app's managed identity, then migrations and seed.

Runs as the SQL Entra admin with an Entra token; no SQL passwords exist (docs/SPEC.md §2.4, §2.6).
In Azure it runs as the ``db-init`` Container Apps Job inside the VNet (SQL public access is
disabled by the MCAPSGov SFI policy), authenticating as the ``id-stormdesk-sqladmin`` managed
identity; infra/hooks/db_init.py starts it after ``azd deploy``. Outside Azure it falls back to
the azd / Azure CLI sign-in, for servers the caller can reach.

1. Connect with pyodbc + ODBC Driver 18 + the admin's token (retrying while serverless SQL resumes).
2. Create the app identity's contained user (idempotent) and grant reader/writer/EXECUTE.
3. Apply db/migrations/*.sql, then db/seed/*.sql and *.csv in name order, each tracked in
   dbo.schema_history. Migrations are immutable once applied; seeds must be idempotent and re-run
   when they change. CSV seeds are loaded by a registered loader with parameterized queries.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pyodbc
from azure.core.credentials import TokenCredential
from azure.identity import (
    AzureDeveloperCliCredential,
    ChainedTokenCredential,
    DefaultAzureCredential,
    ManagedIdentityCredential,
)

from stormdesk.db import DEFAULT_ODBC_DRIVER, connect, split_batches
from stormdesk.sites import read_sites_csv, upsert_sites

log = logging.getLogger("db_bootstrap")

REPO_ROOT = Path(__file__).resolve().parents[2]

# SQL error numbers worth retrying: serverless resume, failover, throttling, login timeout.
_TRANSIENT_SQL_ERRORS = ("40613", "40197", "40501", "10928", "10929", "HYT00")

ScriptKind = Literal["migration", "seed"]


class BootstrapError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    sql_server_fqdn: str
    sql_database: str
    identity_name: str
    identity_client_id: str
    odbc_driver: str
    tenant_id: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        required = {
            "sql_server_fqdn": "SQL_SERVER",
            "sql_database": "SQL_DATABASE",
            "identity_name": "AZURE_MANAGED_IDENTITY_NAME",
            "identity_client_id": "AZURE_MANAGED_IDENTITY_CLIENT_ID",
        }
        missing = [var for var in required.values() if not env.get(var)]
        if missing:
            raise BootstrapError(f"Missing environment values: {', '.join(missing)}")
        values = {field: env[var] for field, var in required.items()}
        return cls(
            **values,
            odbc_driver=env.get("SQL_ODBC_DRIVER") or DEFAULT_ODBC_DRIVER,
            tenant_id=env.get("AZURE_TENANT_ID") or None,
        )


@dataclass(frozen=True)
class Script:
    name: str
    kind: ScriptKind
    checksum: str
    batches: tuple[str, ...]
    csv_path: Path | None = None


def _load_sites(conn: pyodbc.Connection, path: Path) -> None:
    upsert_sites(conn, read_sites_csv(path))


CSV_LOADERS: dict[str, Callable[[pyodbc.Connection, Path], None]] = {
    "sites_contoso.csv": _load_sites,
}


def checksum(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def load_scripts(db_dir: Path) -> list[Script]:
    """Load migrations then seeds, sorted by name. Comment-only files are skipped (not recorded)."""
    scripts: list[Script] = []
    folders: tuple[tuple[str, ScriptKind], ...] = (("migrations", "migration"), ("seed", "seed"))
    for folder, kind in folders:
        patterns = ("*.sql", "*.csv") if kind == "seed" else ("*.sql",)
        paths = sorted(p for pattern in patterns for p in (db_dir / folder).glob(pattern))
        for path in paths:
            text = path.read_text(encoding="utf-8")
            name = f"{folder}/{path.name}"
            if path.suffix == ".csv":
                if path.name not in CSV_LOADERS:
                    raise BootstrapError(f"no loader registered for {name} (see CSV_LOADERS)")
                scripts.append(Script(name, kind, checksum(text), (), csv_path=path))
                continue
            batches = tuple(split_batches(text))
            if not batches:
                log.info("skip %s (no executable SQL yet)", name)
                continue
            scripts.append(Script(name, kind, checksum(text), batches))
    return scripts


def plan(scripts: list[Script], applied: Mapping[str, str]) -> list[Script]:
    """Return scripts to run given {script name: checksum} already recorded in schema_history."""
    pending: list[Script] = []
    for script in scripts:
        previous = applied.get(script.name)
        if previous == script.checksum:
            continue
        if previous is not None and script.kind == "migration":
            raise BootstrapError(
                f"{script.name} changed after it was applied; add a new migration file instead."
            )
        pending.append(script)
    return pending


def is_transient(error: pyodbc.Error) -> bool:
    text = str(error)
    return any(code in text for code in _TRANSIENT_SQL_ERRORS)


def with_retries[T](
    action: Callable[[], T], *, deadline_s: float = 300, base_delay_s: float = 5
) -> T:
    started = time.monotonic()
    delay = base_delay_s
    while True:
        try:
            return action()
        except pyodbc.Error as error:
            if not is_transient(error) or time.monotonic() - started > deadline_s:
                raise
            log.info("transient SQL error, retrying in %.0fs: %s", delay, error)
            time.sleep(delay)
            delay = min(delay * 2, 30)


def open_connection(credential: TokenCredential, settings: Settings) -> pyodbc.Connection:
    return with_retries(
        lambda: connect(
            settings.sql_server_fqdn, settings.sql_database, credential, driver=settings.odbc_driver
        )
    )


def drain(cursor: pyodbc.Cursor) -> None:
    # Errors in later statements of a batch surface only when advancing result sets.
    while cursor.nextset():
        pass


def ensure_identity_user(conn: pyodbc.Connection, name: str, client_id: str) -> None:
    """Create the MI's contained user by SID (its client ID), avoiding Graph display-name lookup."""
    expected_sid = uuid.UUID(client_id).bytes_le
    cursor = conn.cursor()
    row = cursor.execute("SELECT sid FROM sys.database_principals WHERE name = ?", name).fetchone()
    if row is None:
        cursor.execute(
            """
            DECLARE @name sysname = ?, @sid varbinary(16) = ?;
            DECLARE @sql nvarchar(max) = N'CREATE USER ' + QUOTENAME(@name)
                + N' WITH SID = ' + CONVERT(nvarchar(34), @sid, 1) + N', TYPE = E;';
            EXEC sys.sp_executesql @sql;
            """,
            name,
            expected_sid,
        )
        drain(cursor)
        log.info("created contained user [%s]", name)
    elif bytes(row.sid) != expected_sid:
        raise BootstrapError(
            f"Database user [{name}] exists but maps to a different identity. Drop it manually "
            "(DROP USER) if the managed identity was recreated, then re-run `azd deploy`."
        )

    cursor.execute(
        """
        DECLARE @name sysname = ?, @sql nvarchar(max);
        IF ISNULL(IS_ROLEMEMBER(N'db_datareader', @name), 0) = 0
        BEGIN
            SET @sql = N'ALTER ROLE db_datareader ADD MEMBER ' + QUOTENAME(@name) + N';';
            EXEC sys.sp_executesql @sql;
        END;
        IF ISNULL(IS_ROLEMEMBER(N'db_datawriter', @name), 0) = 0
        BEGIN
            SET @sql = N'ALTER ROLE db_datawriter ADD MEMBER ' + QUOTENAME(@name) + N';';
            EXEC sys.sp_executesql @sql;
        END;
        SET @sql = N'GRANT EXECUTE TO ' + QUOTENAME(@name) + N';';
        EXEC sys.sp_executesql @sql;
        """,
        name,
    )
    drain(cursor)
    conn.commit()
    log.info("granted db_datareader, db_datawriter, EXECUTE to [%s]", name)


HISTORY_DDL = """
IF OBJECT_ID(N'dbo.schema_history', N'U') IS NULL
    CREATE TABLE dbo.schema_history (
        script      NVARCHAR(260) NOT NULL PRIMARY KEY,
        checksum    CHAR(64)      NOT NULL,
        applied_utc DATETIME2     NOT NULL DEFAULT SYSUTCDATETIME()
    );
"""

RECORD_SQL = """
MERGE dbo.schema_history AS t
USING (SELECT ? AS script, ? AS checksum) AS s ON t.script = s.script
WHEN MATCHED THEN UPDATE SET checksum = s.checksum, applied_utc = SYSUTCDATETIME()
WHEN NOT MATCHED THEN INSERT (script, checksum) VALUES (s.script, s.checksum);
"""


def applied_scripts(conn: pyodbc.Connection) -> dict[str, str]:
    cursor = conn.cursor()
    cursor.execute(HISTORY_DDL)
    conn.commit()
    rows = cursor.execute("SELECT script, checksum FROM dbo.schema_history").fetchall()
    return {str(row.script): str(row.checksum) for row in rows}


def apply_script(conn: pyodbc.Connection, script: Script) -> None:
    cursor = conn.cursor()
    try:
        if script.csv_path is not None:
            CSV_LOADERS[script.csv_path.name](conn, script.csv_path)
        for batch in script.batches:
            cursor.execute(batch)
            drain(cursor)
        cursor.execute(RECORD_SQL, script.name, script.checksum)
        conn.commit()
    except pyodbc.Error:
        conn.rollback()
        raise
    log.info("applied %s", script.name)


def admin_credential(env: Mapping[str, str], tenant_id: str | None) -> TokenCredential:
    """The SQL Entra admin: the job's managed identity in Azure, else the local azd/CLI sign-in."""
    if env.get("IDENTITY_ENDPOINT") and env.get("AZURE_CLIENT_ID"):
        # Container Apps sets IDENTITY_ENDPOINT; AZURE_CLIENT_ID selects id-stormdesk-sqladmin.
        return ManagedIdentityCredential(client_id=env["AZURE_CLIENT_ID"])
    return ChainedTokenCredential(
        AzureDeveloperCliCredential(tenant_id=tenant_id or ""),
        DefaultAzureCredential(exclude_managed_identity_credential=True),
    )


def run(settings: Settings, credential: TokenCredential, db_dir: Path) -> None:
    scripts = load_scripts(db_dir)
    conn = open_connection(credential, settings)
    try:
        ensure_identity_user(conn, settings.identity_name, settings.identity_client_id)
        pending = plan(scripts, applied_scripts(conn))
        for script in pending:
            apply_script(conn, script)
        log.info(
            "database ready: %d script(s) applied, %d up to date",
            len(pending),
            len(scripts) - len(pending),
        )
    finally:
        conn.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[db_bootstrap] %(message)s")
    try:
        settings = Settings.from_env(os.environ)
        run(settings, admin_credential(os.environ, settings.tenant_id), REPO_ROOT / "db")
    except (BootstrapError, pyodbc.Error) as error:
        log.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
