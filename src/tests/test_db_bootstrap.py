from collections.abc import Iterator
from pathlib import Path

import pytest
from azure.identity import ChainedTokenCredential, ManagedIdentityCredential

import db_bootstrap as boot
import db_init


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _script(name: str, kind: boot.ScriptKind, checksum: str) -> boot.Script:
    return boot.Script(name=name, kind=kind, checksum=checksum, batches=("SELECT 1;",))


def test_load_scripts_orders_migrations_before_seed_and_skips_comment_only(tmp_path: Path) -> None:
    _write(tmp_path / "seed" / "a_policies.sql", "INSERT INTO dbo.t VALUES (1);")
    _write(tmp_path / "migrations" / "002_more.sql", "CREATE TABLE dbo.b (id INT);")
    _write(tmp_path / "migrations" / "001_schema.sql", "CREATE TABLE dbo.a (id INT);\nGO\n")
    _write(tmp_path / "seed" / "b_placeholder.sql", "-- Implemented later.\n")

    scripts = boot.load_scripts(tmp_path)

    assert [(s.name, s.kind) for s in scripts] == [
        ("migrations/001_schema.sql", "migration"),
        ("migrations/002_more.sql", "migration"),
        ("seed/a_policies.sql", "seed"),
    ]


def test_checksum_ignores_line_ending_style() -> None:
    assert boot.checksum("a\r\nb\r\n") == boot.checksum("a\nb\n")


def test_plan_runs_new_and_changed_seed_scripts_and_skips_unchanged() -> None:
    scripts = [
        _script("migrations/001.sql", "migration", "m1"),
        _script("migrations/002.sql", "migration", "m2"),
        _script("seed/policies.sql", "seed", "s-new"),
    ]
    applied = {"migrations/001.sql": "m1", "seed/policies.sql": "s-old"}

    pending = boot.plan(scripts, applied)

    assert [s.name for s in pending] == ["migrations/002.sql", "seed/policies.sql"]


def test_plan_rejects_a_migration_changed_after_it_was_applied() -> None:
    scripts = [_script("migrations/001.sql", "migration", "edited")]

    with pytest.raises(boot.BootstrapError, match="add a new migration"):
        boot.plan(scripts, {"migrations/001.sql": "original"})


def test_csv_seeds_need_a_registered_loader(tmp_path: Path) -> None:
    _write(tmp_path / "seed" / "sites_contoso.csv", "site_code\n")
    scripts = boot.load_scripts(tmp_path)
    assert [(s.name, s.csv_path is not None, s.batches) for s in scripts] == [
        ("seed/sites_contoso.csv", True, ())
    ]

    _write(tmp_path / "seed" / "unknown.csv", "x\n")
    with pytest.raises(boot.BootstrapError, match="no loader registered"):
        boot.load_scripts(tmp_path)


def test_settings_from_env_reports_all_missing_values() -> None:
    with pytest.raises(boot.BootstrapError) as excinfo:
        boot.Settings.from_env({"SQL_DATABASE": "stormdesk"})

    message = str(excinfo.value)
    assert "SQL_SERVER" in message
    assert "AZURE_MANAGED_IDENTITY_CLIENT_ID" in message
    assert "SQL_DATABASE" not in message


def test_admin_credential_is_the_job_identity_inside_container_apps() -> None:
    env = {"IDENTITY_ENDPOINT": "http://localhost:42356/msi/token", "AZURE_CLIENT_ID": "abc"}
    assert isinstance(boot.admin_credential(env, None), ManagedIdentityCredential)
    assert isinstance(boot.admin_credential({}, "tenant"), ChainedTokenCredential)


def test_db_init_rejects_placeholder_image_and_knows_terminal_states() -> None:
    with pytest.raises(db_init.DbInitError, match="placeholder"):
        db_init.check_image("mcr.microsoft.com/k8se/quickstart-jobs:latest")
    image = "crabc.azurecr.io/stormdesk/api-stormdesk-demo:azd-deploy-1"
    assert db_init.check_image(image) == image
    assert db_init.is_terminal("Succeeded") and db_init.is_terminal("Failed")
    assert not db_init.is_terminal("Running") and not db_init.is_terminal("Processing")


def test_db_init_survives_transient_poll_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    image = "crabc.azurecr.io/stormdesk/api:1"
    polls: Iterator[str | Exception] = iter(
        [db_init.DbInitError("ConnectTimeout"), "Running", "Succeeded"]
    )

    def fake_az(args: list[str]) -> str:
        if args[:2] == ["containerapp", "show"]:
            return image
        if args[2:3] == ["start"]:
            return '{"name": "db-init-abc"}'
        if args[2:4] == ["execution", "show"]:
            result = next(polls)
            if isinstance(result, Exception):
                raise result
            return result
        return ""

    monkeypatch.setattr(db_init, "az", fake_az)
    monkeypatch.setattr(db_init, "POLL_INTERVAL_S", 0)
    db_init.run({"AZURE_RESOURCE_GROUP": "rg"})

    polls = iter(["Failed"])
    with pytest.raises(db_init.DbInitError, match="ended as Failed"):
        db_init.run({"AZURE_RESOURCE_GROUP": "rg"})
