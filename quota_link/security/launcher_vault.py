"""Import the external v0.4.3 Launcher vault once, alongside the plugin data."""

import hashlib
import logging
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from .private_files import PrivateFiles
from .store import _MAX_SECRET, SecretStore


def _legacy_vault(root: Path) -> Path | None:
    if os.name != "nt" or len(root.parts) < 7:
        return None
    suffix = root.parts[-7:]
    if suffix[0].lower() != ".astrbot_launcher" or suffix[1].lower() != "instances":
        return None
    original_root = Path.home().joinpath(*suffix)
    if root == original_root:
        return None
    namespace = Path.home() / ".yomihime-quota-link"
    if not namespace.is_dir():
        return None
    digest = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    exact = namespace / digest / "current"
    key = Path("keys/master.key")
    if not (root / key).is_file():
        selector = Path("keys/selection.json")
        if (root / selector).is_file() and (exact / selector).is_file():
            if (root / selector).read_bytes() == (exact / selector).read_bytes():
                return exact
        return None
    original = (root / key).read_bytes()
    if (exact / key).is_file():
        return exact if (exact / key).read_bytes() == original else None

    # A different path hash is only evidence of a move if the same Launcher
    # instance in the original profile also has this generated key.
    if (
        not (original_root / key).is_file()
        or (original_root / key).read_bytes() != original
    ):
        return None
    matches = []
    for candidate in namespace.glob("*/current/keys/master.key"):
        try:
            if (
                len(candidate.parents[2].name) == 64
                and candidate.read_bytes() == original
            ):
                matches.append(candidate.parents[1])
        except OSError:
            continue
    return matches[0] if len(matches) == 1 else None


def _copy_store(source: Path, stage: Path) -> None:
    from ..config_store import ConfigStore

    source_store = SecretStore(source)
    manifest = ConfigStore(source_store, {})._read()
    if not manifest["revision"]:
        raise ValueError("missing Launcher configuration")
    keys = PrivateFiles(source, "keys")
    for name in ("master.key", "selection.json"):
        if keys.exists(name):
            PrivateFiles(stage, "keys").create(name, keys.read(name, 1024))
    refs = {
        entry["ref"]
        for group in manifest["credentials"].values()
        for entry in group.values()
        if entry["source"] == "encrypted"
    }
    target = SecretStore(stage)
    for ref in refs:
        name = ref + ".blob"
        blob = PrivateFiles(source, "secrets").read(name, _MAX_SECRET + 256)
        PrivateFiles(stage, "secrets").create(name, blob)
        target.get(ref)  # Authenticate the staged ciphertext before publishing.
    target.write_config(manifest)


def _copy_ledger(source: Path, destination: Path) -> None:
    # SQLite's backup loop retries a locked source indefinitely by default.
    def check_progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("alert ledger busy")

    uri = "file:" + quote(str(source), safe="") + "?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True)) as old,
        closing(sqlite3.connect(destination)) as new,
    ):
        old.backup(new, progress=check_progress)


def storage_paths(root: Path) -> tuple[Path, Path]:
    """Return the configuration and ledger directories, including legacy fallback."""
    destination = root / "quota-store"
    if destination.is_dir():
        return destination, destination
    source = _legacy_vault(root)
    if source is None:
        return root, root

    ledger = source / "alert-ledger"
    if not ledger.exists() and not (source / "alert-ledger-activated").exists():
        ledger = root
    try:
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp) / "quota-store"
            stage.mkdir(mode=0o700)
            _copy_store(source, stage)
            # Include committed WAL pages and leave the v0.4.3 copy intact.
            _copy_ledger(ledger / "alerts.sqlite3", stage / "alerts.sqlite3")
            stage.rename(destination)
    except Exception as error:
        if not destination.is_dir():
            logging.getLogger("astrbot").warning(
                "YQL Launcher import deferred, using original storage (%s)",
                type(error).__name__,
            )
            return source, ledger
    return destination, destination
