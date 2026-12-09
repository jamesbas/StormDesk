import struct
from typing import Any

import pyodbc
import pytest
from azure.core.credentials import AccessToken

from stormdesk import db


class FakeCredential:
    def __init__(self) -> None:
        self.scopes: tuple[str, ...] = ()

    def get_token(self, *scopes: str, **_: Any) -> AccessToken:
        self.scopes = scopes
        return AccessToken("tok-é", 0)


def test_token_struct_is_length_prefixed_utf16le() -> None:
    packed = db.token_struct("ab")

    assert packed == struct.pack("<I", 4) + "ab".encode("utf-16-le")


def test_connection_string_uses_driver_18_and_no_authentication_keyword() -> None:
    conn_str = db.connection_string("srv.database.windows.net", "stormdesk")

    assert conn_str.startswith("Driver={ODBC Driver 18 for SQL Server};")
    assert "Server=tcp:srv.database.windows.net,1433;" in conn_str
    assert "Encrypt=yes;" in conn_str
    assert "Authentication" not in conn_str


def test_connect_passes_entra_token_via_attrs_before(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_connect(conn_str: str, **kwargs: Any) -> str:
        captured.update(conn_str=conn_str, **kwargs)
        return "conn"

    monkeypatch.setattr(pyodbc, "connect", fake_connect)
    credential = FakeCredential()

    result = db.connect("srv", "stormdesk", credential)

    assert result == "conn"
    assert credential.scopes == ("https://database.windows.net/.default",)
    assert captured["attrs_before"] == {1256: db.token_struct("tok-é")}
    assert captured["autocommit"] is False


def test_split_batches_handles_go_variants_and_drops_comment_only_batches() -> None:
    script = (
        "-- header comment\n"
        "go\n"
        "CREATE TABLE dbo.a (id INT);\n"
        "  GO  \r\n"
        "/* block\n comment */\n"
        "GO 2\n"
        "CREATE VIEW dbo.v AS SELECT 1 AS x;\r\n"
        "GO;\n"
        "SELECT 'GOAL' AS go_column;\n"
    )

    assert db.split_batches(script) == [
        "CREATE TABLE dbo.a (id INT);",
        "CREATE VIEW dbo.v AS SELECT 1 AS x;",
        "SELECT 'GOAL' AS go_column;",
    ]


def test_split_batches_of_comment_only_script_is_empty() -> None:
    assert db.split_batches("-- Implemented in Phase 4.\n") == []
