"""Launcher vault activation, restart and incomplete-publication behavior."""

import hashlib
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from quota_link.security.managed_key_file import ManagedKeyFileError
from quota_link.security.private_files import PrivateFiles
from quota_link.security.windows import launcher_vault as vault

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows storage")

_SUFFIX = Path(
    ".astrbot_launcher/instances/11111111-2222-4333-8444-555555555555/"
    "core/data/plugin_data/astrbot_plugin_yomihime_quota_link"
)


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    trusted = home / _SUFFIX
    trusted.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    live = tmp_path / "moved" / _SUFFIX
    # The source-proof operation is tested independently. An absent synthetic
    # live root makes the normal private-store validation fail here.
    from quota_link.security.windows import migration_proof

    monkeypatch.setattr(migration_proof, "verify_live_identity", lambda *_: b"identity")
    snapshot = {
        ("config", "accounts.json"): b'{"revision":4}',
        ("state", "config-published.marker"): vault._HISTORY,
        ("keys", "key"): b"synthetic key",
        ("secrets", "blob"): b"synthetic ciphertext",
    }
    monkeypatch.setattr(
        migration_proof, "verified_migration_snapshot", lambda *_: dict(snapshot)
    )
    return live, trusted, snapshot


def test_activation_and_restart_uses_current_values(launcher):
    live, trusted, snapshot = launcher
    destination = vault.resolve_launcher_vault(live)
    assert destination not in (live, trusted)
    for (area, name), value in snapshot.items():
        assert PrivateFiles(destination, area).read(name, len(value) + 1) == value
    config = PrivateFiles(destination, "config")
    config.replace("accounts.json", b'{"revision":5}')
    assert vault.resolve_launcher_vault(live) == destination
    assert config.read("accounts.json", 64) == b'{"revision":5}'
    assert list(trusted.iterdir()) == []


def test_missing_current_cannot_reactivate(launcher):
    live, _, _ = launcher
    destination = vault.resolve_launcher_vault(live)
    destination.rename(destination.with_name("saved"))
    with pytest.raises(ManagedKeyFileError):
        vault.resolve_launcher_vault(live)


def test_partial_current_fails_closed(launcher):
    live, _, _ = launcher
    destination = vault.resolve_launcher_vault(live)
    PrivateFiles(destination, "state").delete("config-published.marker")
    with pytest.raises(ManagedKeyFileError):
        vault.resolve_launcher_vault(live)


def test_replaced_live_root_rejects_existing_slot(launcher, monkeypatch):
    from quota_link.security.windows import migration_proof

    live, _, _ = launcher
    vault.resolve_launcher_vault(live)
    monkeypatch.setattr(
        migration_proof, "verify_live_identity", lambda *_: b"different"
    )
    with pytest.raises(ManagedKeyFileError) as rejected:
        vault.resolve_launcher_vault(live)
    assert rejected.value.diagnostic_reason == "live_identity_mismatch"


def test_missing_source_never_provisions(launcher):
    live, trusted, _ = launcher
    trusted.rmdir()
    with pytest.raises(ManagedKeyFileError, match="key_file_unavailable"):
        vault.resolve_launcher_vault(live)
    assert not (Path.home() / ".yomihime-quota-link").exists()


def test_incomplete_source_never_provisions(launcher):
    live, _, snapshot = launcher
    del snapshot["config", "accounts.json"]
    with pytest.raises(ManagedKeyFileError):
        vault.resolve_launcher_vault(live)
    assert not (Path.home() / ".yomihime-quota-link").exists()


def test_interrupted_staging_can_retry(launcher, monkeypatch):
    live, _, _ = launcher
    with monkeypatch.context() as patch:

        def interrupted(*_):
            raise OSError("synthetic interruption")

        patch.setattr(PrivateFiles, "create", interrupted)
        with pytest.raises(ManagedKeyFileError):
            vault.resolve_launcher_vault(live)
    destination = vault.resolve_launcher_vault(live)
    assert (
        PrivateFiles(destination, "config").read("accounts.json", 64)
        == b'{"revision":4}'
    )


@pytest.fixture
def ledger_source(launcher, monkeypatch):
    from quota_link.security.windows import migration_proof

    live, trusted, _ = launcher
    root = vault.resolve_launcher_vault(live)
    path = trusted / "alerts.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            "CREATE TABLE accounts(id INTEGER); CREATE TABLE deliveries(id INTEGER);"
            "CREATE TABLE budgets(id INTEGER); CREATE TABLE unit_bindings(id INTEGER);"
            "INSERT INTO deliveries VALUES(23); PRAGMA user_version=1;"
        )
    monkeypatch.setattr(
        migration_proof, "verified_alert_database", lambda *_: path.read_bytes()
    )
    return live, root, path


def test_ledger_restart_and_deleted_activation(ledger_source):
    live, root, source = ledger_source
    ledger = vault.resolve_launcher_alert_root(live, root)
    target = ledger / "alerts.sqlite3"
    assert target.read_bytes() == source.read_bytes()
    with closing(sqlite3.connect(target)) as db:
        db.execute("INSERT INTO deliveries VALUES(24)")
        db.commit()
    source.unlink()
    assert vault.resolve_launcher_alert_root(live, root) == ledger
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT id FROM deliveries ORDER BY id").fetchall() == [
            (23,),
            (24,),
        ]
    ledger.rename(ledger.with_name("saved-ledger"))
    with pytest.raises(ManagedKeyFileError):
        vault.resolve_launcher_alert_root(live, root)


def test_ledger_bad_version_fails_independently_and_can_retry(ledger_source):
    live, root, source = ledger_source
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA user_version=0")
    with pytest.raises(ManagedKeyFileError):
        vault.resolve_launcher_alert_root(live, root)
    assert vault.resolve_launcher_vault(live) == root
    assert not (root / "alert-ledger").exists()
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA user_version=1")
    assert (vault.resolve_launcher_alert_root(live, root) / "alerts.sqlite3").is_file()


@pytest.mark.parametrize(
    "broad_files", [False, True], ids=["private", "inherited-modify"]
)
def test_moved_instance_reads_original_credential_from_private_vault(
    tmp_path, monkeypatch, broad_files
):
    import asyncio

    from quota_link.config_store import ConfigStore
    from quota_link.security import SecretStore

    home = tmp_path / "profile"
    trusted = home / _SUFFIX
    live = tmp_path / "moved" / _SUFFIX
    for root in (trusted, live):
        root.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("QUOTA_LINK_SECRET_KEY", raising=False)
    store = ConfigStore(SecretStore(trusted), {})
    provider = {"id": "demo", "display_name": "Demo", "type": "deepseek"}
    asyncio.run(
        store.dispatch(
            "update", {"revision": 0, "config": {"providers": [provider]}}, lambda: None
        )
    )
    asyncio.run(
        store.dispatch(
            "credential-replace",
            {
                "revision": 1,
                "account_id": "demo",
                "field": "api_key",
                "value": "test-only-secret",
            },
            lambda: None,
        )
    )
    for group in ("config", "keys", "secrets", "state"):
        original = PrivateFiles(trusted, group)
        for name in original.entries():
            PrivateFiles(live, group).create(name, original.read(name, 1048576))

    def acl(path, *args):
        return subprocess.run(
            ["icacls", str(path), *args], check=True, capture_output=True
        ).stdout

    acl(live.parents[5], "/grant", "*S-1-5-11:(D)")
    sensitive = [live / "keys" / "master.key", *list((live / "secrets").glob("*.blob"))]
    if broad_files:
        assert len(sensitive) == 2
        for path in sensitive:
            acl(path.parent, "/grant", "*S-1-5-11:(OI)(IO)(M)")
            acl(path, "/inheritance:e")
    observed = [live.parents[5], trusted, live, *trusted.rglob("*"), *live.rglob("*")]
    before_acl = {path: acl(path) for path in observed}
    before_data = {
        path: hashlib.sha256(path.read_bytes()).digest()
        for path in observed
        if path.is_file()
    }
    with pytest.raises(ManagedKeyFileError):
        PrivateFiles(live, "config").entries()
    recovered = vault.resolve_launcher_vault(live)
    assert recovered != live and recovered != trusted
    assert vault.resolve_launcher_vault(live) == recovered
    changed = {path for path in observed if acl(path) != before_acl[path]}
    assert changed == (set(sensitive) if broad_files else set())
    assert all(
        hashlib.sha256(path.read_bytes()).digest() == digest
        for path, digest in before_data.items()
    )
    clone = ConfigStore(SecretStore(recovered), {})
    assert (
        clone.runtime_config()["providers"][0]["auth"]["api_key"] == "test-only-secret"
    )
    assert asyncio.run(clone.dispatch("read", {}, lambda: None))["revision"] == 2
