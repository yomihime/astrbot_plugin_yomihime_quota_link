"""Adopt proven Launcher data into a protected directory bound to its live path."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

from ..managed_key_file import ManagedKeyFileError
from ..private_files import PrivateFiles
from . import fs
from .managed_key_io import _pin, _private_descriptor, create_key, read_key

_PLUGIN = "astrbot_plugin_yomihime_quota_link"
_AREAS = ("config", "keys", "secrets", "state")
_HISTORY = b"quota-link:config-history:v1\n"


def _fail(reason: str):
    return fs._diagnose(
        ManagedKeyFileError(),
        diagnostic_stage="launcher_vault",
        diagnostic_reason=reason,
    )


def _present(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _mkdir(native, path: Path, *, exclusive: bool = False) -> None:
    with _private_descriptor(native) as attributes:
        if native.dll.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            return
        if not exclusive and native.last_error() == 183:
            return
        raise _fail("directory_create_failed")


def _completed(vault: Path) -> Path:
    # The final directory name is the commit record, published by one rename.
    # Requiring both durable documents also rejects an emptied vault.
    with _pin(vault, vault):
        if not PrivateFiles(vault, "config").read("accounts.json", 1):
            raise _fail("missing_config")
        history = PrivateFiles(vault, "state")
        if history.read("config-published.marker", len(_HISTORY) + 1) != _HISTORY:
            raise _fail("missing_history")
    return vault


def _check_binding(live: Path, slot: Path) -> None:
    from .migration_proof import verify_live_identity

    identity = verify_live_identity(live)
    if read_key(slot.parent, slot, "live.identity", len(identity) + 1) != identity:
        raise _fail("live_identity_mismatch")


def _resolve(live: Path) -> Path:
    suffix = live.parts[-7:]
    if len(suffix) != 7 or tuple(s.casefold() for s in suffix) != (
        ".astrbot_launcher",
        "instances",
        suffix[2].casefold(),
        "core",
        "data",
        "plugin_data",
        _PLUGIN,
    ):
        return live
    try:
        if str(UUID(suffix[2])) != suffix[2].lower():
            return live
    except ValueError:
        return live
    fs._parse_root(live)
    home = Path.home()
    trusted = home.joinpath(*suffix)
    if live == trusted:
        return live
    namespace = home / ".yomihime-quota-link"
    digest = hashlib.sha256(os.path.normcase(str(live)).encode("utf-8")).hexdigest()
    slot = namespace / digest
    vault = slot / "current"
    with _pin(home, home, private_data=False) as (native, *_):
        if _present(namespace):
            with _pin(namespace, namespace):
                if _present(slot):
                    with _pin(slot, namespace):
                        _check_binding(live, slot)
                        return _completed(vault)
        try:
            with _pin(live, live):
                for area in _AREAS:
                    PrivateFiles(live, area).entries()
            return live
        except ManagedKeyFileError:
            if not _present(trusted):
                raise _fail("recovery_source_unavailable") from None

        from .migration_proof import (
            MigrationProofError,
            verified_migration_snapshot,
            verify_live_identity,
        )

        identity = verify_live_identity(live)
        try:
            snapshot = verified_migration_snapshot(live, trusted)
        except MigrationProofError as error:
            if error.diagnostic_reason not in {
                "migration_master_read_granted",
                "migration_blob_read_granted",
            }:
                raise
            from .migration_proof import secure_migrated_snapshot

            logging.getLogger("astrbot").warning(
                "YQL Launcher migration found additional read access on a credential file. "
                "Verifying the backup and restoring private permissions; prior access is unknown."
            )
            snapshot = secure_migrated_snapshot(live, trusted)
        if not snapshot.get(("config", "accounts.json")) or (
            snapshot.get(("state", "config-published.marker")) != _HISTORY
        ):
            raise _fail("incomplete_source")
        _mkdir(native, namespace)
        with _pin(namespace, namespace):
            # Publish the slot and its complete current vault together. Failed
            # preparations remain private and do not reserve the live path.
            pending = namespace / ("pending-" + secrets.token_hex(16))
            _mkdir(native, pending, exclusive=True)
            with _pin(pending, namespace):
                create_key(namespace, pending, "live.identity", identity)
                stage = pending / "current"
                _mkdir(native, stage, exclusive=True)
                for (area, name), payload in snapshot.items():
                    files = PrivateFiles(stage, area)
                    files.create(name, payload)
                    if files.read(name, len(payload) + 1) != payload:
                        raise _fail("copy_mismatch")
                if verified_migration_snapshot(live, trusted) != snapshot:
                    raise _fail("source_changed")
                _check_binding(live, pending)
                _completed(stage)
            try:
                pending.rename(slot)  # Win32 refuses an existing destination.
            except OSError:
                if not _present(slot):
                    raise
            with _pin(slot, namespace):
                _check_binding(live, slot)
                return _completed(vault)


def resolve_launcher_vault(live_root: Path) -> Path:
    if os.name != "nt":
        return live_root
    try:
        return _resolve(live_root)
    except (OSError, fs.WindowsScanError):
        raise _fail("vault_unavailable") from None


def _check_database(path: Path) -> None:
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if (
            db.execute("PRAGMA user_version").fetchone() != (1,)
            or not {"accounts", "deliveries", "budgets", "unit_bindings"} <= tables
            or db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",)
        ):
            raise _fail("alert_history_invalid")


def resolve_launcher_alert_root(live_root: Path, vault: Path) -> Path:
    if live_root == vault:
        return live_root
    from .migration_proof import verified_alert_database

    ledger = vault / "alert-ledger"
    activated = vault / "alert-ledger-activated"
    filename = "alerts.sqlite3"
    trusted = Path.home().joinpath(*live_root.parts[-7:])
    try:
        with _pin(vault, vault) as (native, *_):
            _check_binding(live_root, vault.parent)
            if not _present(ledger) and not _present(activated):
                snapshot = verified_alert_database(live_root, trusted)
                pending = vault / ("pending-alert-" + secrets.token_hex(16))
                _mkdir(native, pending, exclusive=True)
                create_key(vault, pending, filename, snapshot)
                if read_key(vault, pending, filename, len(snapshot) + 1) != snapshot:
                    raise _fail("alert_copy_mismatch")
                _check_database(pending / filename)
                if verified_alert_database(live_root, trusted) != snapshot:
                    raise _fail("alert_history_changed")
                _check_binding(live_root, vault.parent)
                try:
                    pending.rename(ledger)
                except OSError:
                    if not _present(ledger):
                        raise
            # Validate only the file identity, private ACL and header on reopen.
            # The engine opens it mode=rw and verifies the schema itself.
            if read_key(vault, ledger, filename, 16) != b"SQLite format 3\x00":
                raise _fail("alert_history_invalid")
            _mkdir(native, activated)
            with _pin(activated, vault):
                return ledger
    except (OSError, fs.WindowsScanError, sqlite3.Error):
        raise _fail("alert_history_unavailable") from None
