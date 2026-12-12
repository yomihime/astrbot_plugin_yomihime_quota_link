"""Portable storage and one-time import from v0.4.3."""

import asyncio
import hashlib
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quota_link.config_store import ConfigStore
from quota_link.security import SecretStore
from quota_link.security import launcher_vault as vault


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    monkeypatch.delenv("QUOTA_LINK_SECRET_KEY", raising=False)
    root = (
        tmp_path
        / "other-drive/.astrbot_launcher/instances/test/core/data/plugin_data/quota"
    )
    root.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    digest = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    source = tmp_path / ".yomihime-quota-link" / digest / "current"
    store = ConfigStore(SecretStore(source), {})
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
                "value": "synthetic-portable-secret",
            },
            lambda: None,
        )
    )
    ledger = source / "alert-ledger"
    ledger.mkdir()
    with closing(sqlite3.connect(ledger / "alerts.sqlite3")) as db:
        db.executescript(
            "CREATE TABLE deliveries(id); INSERT INTO deliveries VALUES(23);"
        )
    return root, source


def test_import_restart_and_move(launcher, monkeypatch):
    root, source = launcher
    monkeypatch.setattr(vault, "_legacy_vault", lambda _: source)
    (root / "alerts.sqlite3").write_bytes(b"earlier instance ledger")
    storage, ledger = vault.storage_paths(root)
    assert storage == ledger == root / "quota-store"
    assert (root / "alerts.sqlite3").read_bytes() == b"earlier instance ledger"
    assert (source / "config/accounts.json").is_file()
    assert not any(
        b"synthetic-portable-secret" in path.read_bytes()
        for path in storage.rglob("*")
        if path.is_file()
    )
    with closing(sqlite3.connect(ledger / "alerts.sqlite3")) as db:
        db.execute("INSERT INTO deliveries VALUES(24)")
        db.commit()
    monkeypatch.setattr(
        vault, "_legacy_vault", lambda _: pytest.fail("looked up old path")
    )
    moved = root.rename(root.with_name("moved"))
    storage, ledger = vault.storage_paths(moved)
    store = ConfigStore(SecretStore(storage), {})
    assert (
        store.runtime_config()["providers"][0]["auth"]["api_key"]
        == "synthetic-portable-secret"
    )
    assert asyncio.run(store.dispatch("read", {}, lambda: None))["revision"] == 2
    with closing(sqlite3.connect(ledger / "alerts.sqlite3")) as db:
        assert db.execute("SELECT id FROM deliveries ORDER BY id").fetchall() == [
            (23,),
            (24,),
        ]


def test_interrupted_import_keeps_original_and_retries(launcher, monkeypatch):
    root, source = launcher
    monkeypatch.setattr(vault, "_legacy_vault", lambda _: source)
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("synthetic interruption")

        patch.setattr(vault, "_copy_store", fail)
        assert vault.storage_paths(root) == (source, source / "alert-ledger")
        assert not (root / "quota-store").exists()
    assert vault.storage_paths(root)[0] == root / "quota-store"


def test_busy_ledger_defers_migration_until_next_start(launcher, monkeypatch):
    root, source = launcher
    monkeypatch.setattr(vault, "_legacy_vault", lambda _: source)
    ledger = source / "alert-ledger"
    with closing(sqlite3.connect(ledger / "alerts.sqlite3")) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        assert vault.storage_paths(root) == (source, ledger)
        assert not (root / "quota-store").exists()
    assert vault.storage_paths(root)[0] == root / "quota-store"


@pytest.mark.skipif(os.name != "nt", reason="v0.4.3 used the profile on Windows")
def test_changed_id_or_path_finds_legacy_store(launcher):
    root, source = launcher
    (source.parent / "live.identity").write_bytes(b"old directory identity")
    shutil.copytree(source / "keys", root / "keys")
    assert vault._legacy_vault(root) == source
    profile = Path.home().joinpath(*root.parts[-7:])
    shutil.copytree(source / "keys", profile / "keys")
    assert vault._legacy_vault(profile) is None
    other = root.parents[6].rename(Path.home() / "another-drive")
    moved = other.joinpath(*root.parts[-7:])
    assert vault._legacy_vault(moved) == source
    (moved / "keys/master.key").write_bytes(b"different key")
    assert vault._legacy_vault(moved) is None
