"""Azure SQL access via pyodbc with a Microsoft Entra access token.

SPEC §6: get a token for https://database.windows.net/.default, encode it as UTF-16-LE, prefix a
4-byte little-endian length, and pass it via ``attrs_before={1256: token_struct}``. The connection
string must not contain ``Authentication=`` when a token is supplied.
"""

from __future__ import annotations

import re
import struct
from typing import Final

import pyodbc
from azure.core.credentials import TokenCredential

SQL_TOKEN_SCOPE: Final = "https://database.windows.net/.default"  # noqa: S105 (OAuth scope, not a secret)
SQL_COPT_SS_ACCESS_TOKEN: Final = 1256
DEFAULT_ODBC_DRIVER: Final = "ODBC Driver 18 for SQL Server"

_GO_SEPARATOR = re.compile(r"^[ \t]*GO(?:[ \t]+\d+)?[ \t]*;?[ \t]*$", re.IGNORECASE | re.MULTILINE)
_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)


def token_struct(access_token: str) -> bytes:
    raw = access_token.encode("utf-16-le")
    return struct.pack(f"<I{len(raw)}s", len(raw), raw)


def connection_string(server: str, database: str, driver: str = DEFAULT_ODBC_DRIVER) -> str:
    return (
        f"Driver={{{driver}}};Server=tcp:{server},1433;Database={database};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30;"
    )


def connect(
    server: str,
    database: str,
    credential: TokenCredential,
    *,
    driver: str = DEFAULT_ODBC_DRIVER,
    autocommit: bool = False,
) -> pyodbc.Connection:
    token = credential.get_token(SQL_TOKEN_SCOPE).token
    return pyodbc.connect(
        connection_string(server, database, driver),
        attrs_before={SQL_COPT_SS_ACCESS_TOKEN: token_struct(token)},
        autocommit=autocommit,
    )


def split_batches(script: str) -> list[str]:
    """Split a T-SQL script on ``GO`` lines, dropping batches that contain only comments."""
    batches = (batch.strip() for batch in _GO_SEPARATOR.split(script.replace("\r\n", "\n")))
    return [batch for batch in batches if not _is_comment_only(batch)]


def _is_comment_only(batch: str) -> bool:
    return not _LINE_COMMENT.sub("", _BLOCK_COMMENT.sub("", batch)).strip()
