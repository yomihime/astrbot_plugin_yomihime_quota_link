"""Regression coverage for migration evidence and diagnostics."""

import json
import os
from types import SimpleNamespace

import pytest

from quota_link.security.store import _HISTORY_NAME, _HISTORY_PAYLOAD
from quota_link.security.windows import migration_proof as proof
from quota_link.security.windows.maintenance import _Ace


def snapshot(credentials=None):
    return {
        ("config", "accounts.json"): json.dumps(
            {
                "schema": "yomihime-quota-link/config/v1",
                "revision": 1,
                "migrated": True,
                "config": {},
                "credentials": credentials or {},
            }
        ).encode(),
        ("state", _HISTORY_NAME): _HISTORY_PAYLOAD,
    }


def test_published_manifest_and_reference_completeness():
    proof._established(snapshot())
    data = snapshot(
        {
            "account": {
                "token": {"source": "encrypted", "ref": "quota_secret_" + "0" * 48}
            }
        }
    )
    with pytest.raises(
        proof.MigrationProofError, match="migration_credentials_incomplete"
    ):
        proof._established(data)
    del data["state", _HISTORY_NAME]
    with pytest.raises(proof.MigrationProofError, match="migration_history_incomplete"):
        proof._established(data)


@pytest.mark.parametrize(
    ("master", "reason"),
    [(True, "migration_master_read_granted"), (False, "migration_blob_read_granted")],
)
def test_outsider_allow_read_is_classified(master, reason):
    native = SimpleNamespace(
        descriptor=lambda _: (b"owner", (_Ace(0, 0, 1, b"other"),))
    )
    with pytest.raises(proof.MigrationProofError) as error:
        proof._sensitive_acl(
            native, None, (b"owner", b"system", b"admins", b"installer"), master=master
        )
    assert error.value.code == error.value.diagnostic_reason == reason


@pytest.mark.skipif(os.name != "nt", reason="Windows handles")
def test_windows_compare_live_binds_names_identity_and_bytes(tmp_path):
    data = snapshot()
    for (group, name), value in data.items():
        directory = tmp_path / group
        directory.mkdir(exist_ok=True)
        (directory / name).write_bytes(value)
    proof._compare_live(tmp_path, data)
    manifest = tmp_path / "config/accounts.json"
    manifest.write_bytes(b"x" * len(data["config", "accounts.json"]))
    with pytest.raises(proof.MigrationProofError, match="migration_content_mismatch"):
        proof._compare_live(tmp_path, data)
    manifest.write_bytes(data["config", "accounts.json"])
    os.link(manifest, tmp_path / "outside-link")
    with pytest.raises(proof.MigrationProofError, match="migration_identity_changed"):
        proof._compare_live(tmp_path, data)


def test_inventory_name_is_checked_before_open(monkeypatch):
    class Files:
        def __init__(self, *_):
            pass

        def entries(self):
            return ("unexpected",)

        def read(self, *_):
            pytest.fail("invalid name reached a named read")

    monkeypatch.setattr(proof, "PrivateFiles", Files)
    with pytest.raises(proof.MigrationProofError, match="migration_inventory_invalid"):
        proof._private_snapshot(None)


@pytest.mark.skipif(os.name != "nt", reason="Windows handles")
def test_managed_snapshot_uses_only_trusted_private_files(tmp_path, monkeypatch):
    from quota_link.security.private_files import PrivateFiles
    from quota_link.security.store import SecretStore

    monkeypatch.delenv("QUOTA_LINK_SECRET_KEY", raising=False)
    live, trusted = tmp_path / "live", tmp_path / "trusted"
    live.mkdir()
    trusted.mkdir()
    store = SecretStore(trusted)
    ref = store.put(b"synthetic test credential")
    manifest = snapshot({"example": {"token": {"source": "encrypted", "ref": ref}}})
    store.write_config(json.loads(manifest["config", "accounts.json"]))
    for area in ("config", "keys", "secrets", "state"):
        source = PrivateFiles(trusted, area)
        for name in source.entries():
            PrivateFiles(live, area).create(
                name, source.read(name, proof._limit(area, name) + 1)
            )
    result = proof.verified_migration_snapshot(live, trusted)
    assert ("secrets", ref + ".blob") in result
    with pytest.raises(TypeError):
        result["config", "accounts.json"] = b"change"
    # A damaged ciphertext can match on both sides. Authentication must still fail.
    ciphertext = result["secrets", ref + ".blob"]
    damaged = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])
    for root in (live, trusted):
        PrivateFiles(root, "secrets").replace(ref + ".blob", damaged)
    with pytest.raises(
        proof.MigrationProofError, match="migration_credentials_incomplete"
    ):
        proof.verify_migration_source(live, trusted)
    # A valid GCM payload for a different reference cannot authorize this reference.
    second = store.put(b"other synthetic credential")
    swapped = PrivateFiles(trusted, "secrets").read(second + ".blob", 4096)
    PrivateFiles(trusted, "secrets").delete(second + ".blob")
    for root in (live, trusted):
        PrivateFiles(root, "secrets").replace(ref + ".blob", swapped)
    with pytest.raises(
        proof.MigrationProofError, match="migration_credentials_incomplete"
    ):
        proof.verify_migration_source(live, trusted)
    PrivateFiles(trusted, "secrets").replace(ref + ".blob", ciphertext)
    PrivateFiles(live, "secrets").delete(ref + ".blob")
    with pytest.raises(proof.MigrationProofError, match="migration_inventory_mismatch"):
        proof.verify_migration_source(live, trusted)


@pytest.mark.skipif(os.name != "nt", reason="Windows handles")
def test_alert_database_proof_checks_both_copies_and_journals(tmp_path):
    import sqlite3
    from contextlib import closing

    from quota_link.security.windows.managed_key_io import create_key

    live, trusted = tmp_path / "live", tmp_path / "trusted"
    live.mkdir()
    trusted.mkdir()
    live_db = live / "alerts.sqlite3"
    with closing(sqlite3.connect(live_db)) as db:
        db.execute("create table attempts (n integer)")
        db.commit()
    data = live_db.read_bytes()
    create_key(trusted, trusted, "alerts.sqlite3", data)
    assert proof.verified_alert_database(live, trusted) == data
    for location in (live, trusted):
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = location / ("alerts.sqlite3" + suffix)
            sidecar.touch()
            with pytest.raises(
                proof.MigrationProofError, match="migration_alert_sidecar_present"
            ):
                proof.verified_alert_database(live, trusted)
            sidecar.unlink()
    live_db.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(proof.MigrationProofError, match="migration_content_mismatch"):
        proof.verified_alert_database(live, trusted)
    live_db.write_bytes(data)
    os.link(live_db, tmp_path / "hardlink")
    with pytest.raises(proof.MigrationProofError, match="migration_identity_changed"):
        proof.verified_alert_database(live, trusted)


@pytest.mark.skipif(os.name != "nt", reason="Windows handles")
def test_live_identity_detects_directory_replacement(tmp_path):
    live = tmp_path / "launcher"
    live.mkdir()
    identity = proof.verify_live_identity(live)
    (live / "ordinary-file").touch()
    assert proof.verify_live_identity(live) == identity
    live.rename(tmp_path / "previous")
    live.mkdir()
    assert proof.verify_live_identity(live) != identity


@pytest.mark.skipif(os.name != "nt", reason="Windows handles")
def test_repair_verified_migrated_leaves(tmp_path, monkeypatch):
    import csv
    import subprocess
    from pathlib import Path

    from quota_link.security.private_files import PrivateFiles
    from quota_link.security.store import SecretStore

    monkeypatch.delenv("QUOTA_LINK_SECRET_KEY", raising=False)
    suffix = Path(
        ".astrbot_launcher/instances/11111111-2222-4333-8444-555555555555/core/data/plugin_data/astrbot_plugin_yomihime_quota_link"
    )
    home = tmp_path / "profile"
    monkeypatch.setattr(Path, "home", lambda: home)
    trusted, live = home / suffix, tmp_path / "moved" / suffix
    trusted.mkdir(parents=True)
    live.mkdir(parents=True)
    store = SecretStore(trusted)
    ref = store.put(b"synthetic repair fixture")
    manifest = snapshot({"example": {"token": {"source": "encrypted", "ref": ref}}})
    store.write_config(json.loads(manifest["config", "accounts.json"]))
    # Elevated runners can default new files to the Administrators group.
    # This fixture exercises the supported case of current-user-owned leaves.
    user = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"])
    owner_sid = next(csv.reader([user.decode("ascii", errors="replace").strip()]))[1]
    before = {}
    for area in ("config", "keys", "secrets", "state"):
        directory = live / area
        directory.mkdir()
        if area in {"keys", "secrets"}:
            subprocess.run(
                ["icacls", str(directory), "/grant", "*S-1-5-32-545:(OI)(CI)(M)"],
                capture_output=True,
                check=True,
            )
        source = PrivateFiles(trusted, area)
        for name in source.entries():
            before[area, name] = source.read(name, proof._limit(area, name) + 1)
            leaf = directory / name
            leaf.write_bytes(before[area, name])
            if area in {"keys", "secrets"}:
                subprocess.run(
                    ["icacls", str(leaf), "/setowner", "*" + owner_sid],
                    capture_output=True,
                    check=True,
                )
    with pytest.raises(
        proof.MigrationProofError, match="migration_master_read_granted"
    ):
        proof.verified_migration_snapshot(live, trusted)
    # A mismatch in the last group must prevent *all* writes to earlier leaves.
    (live / "state" / _HISTORY_NAME).write_bytes(b"x")
    with pytest.raises(proof.MigrationProofError, match="migration_content_mismatch"):
        proof.secure_migrated_snapshot(live, trusted)
    with pytest.raises(
        proof.MigrationProofError, match="migration_master_read_granted"
    ):
        proof.verified_migration_snapshot(live, trusted)
    (live / "state" / _HISTORY_NAME).write_bytes(_HISTORY_PAYLOAD)
    protected = []
    protect = proof._protect_handle

    def interrupt_after_first(native, leaf):
        if protected:
            raise proof.MigrationProofError("migration_repair_dacl_denied")
        protect(native, leaf)
        protected.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(proof, "_protect_handle", interrupt_after_first)
        with pytest.raises(
            proof.MigrationProofError, match="migration_repair_dacl_denied"
        ):
            proof.secure_migrated_snapshot(live, trusted)
    assert protected == [True]
    with pytest.raises(proof.MigrationProofError, match="migration_blob_read_granted"):
        proof.verified_migration_snapshot(live, trusted)
    assert proof.secure_migrated_snapshot(live, trusted) == before
    monkeypatch.setattr(
        proof,
        "_protect_handle",
        lambda *_: pytest.fail("already private file was modified"),
    )
    assert proof.secure_migrated_snapshot(live, trusted) == before


@pytest.mark.parametrize(
    ("owner", "extra", "reason"),
    [
        (b"system", (), "migration_repair_owner_mismatch"),
        (b"owner", (_Ace(1, 0, 2, b"outsider"),), "migration_repair_acl_unsupported"),
        (
            b"owner",
            (_Ace(0, 16, 0x40000, b"outsider"),),
            "migration_repair_acl_control_granted",
        ),
        (
            b"owner",
            (_Ace(0, 16, 0x80000, b"outsider"),),
            "migration_repair_acl_control_granted",
        ),
        (b"owner", (_Ace(0, 0, 1, b"outsider"),), "migration_repair_acl_unsupported"),
    ],
)
def test_repair_rejects_unrecoverable_dacl(owner, extra, reason):
    aces = (_Ace(0, 16, 1, b"outsider"), *extra)
    native = SimpleNamespace(descriptor=lambda _: (owner, aces))
    with pytest.raises(proof.MigrationProofError, match=reason):
        proof._repairable(
            native, None, (b"owner", b"system", b"admins", b"installer"), True
        )
