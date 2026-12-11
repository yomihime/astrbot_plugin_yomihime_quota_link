"""Read-only evidence that a legacy Windows path matches an established private vault."""

from __future__ import annotations

import ctypes
import hmac
import json
import os
import re
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from types import MappingProxyType
from uuid import UUID

from ..key_provider import EnvironmentKeyProvider
from ..managed_key import _KEY_MAGIC, ManagedKeyProvider
from ..private_files import PrivateFiles
from ..secret_codec import AESGCMSecretCodec
from ..store import _HISTORY_NAME, _HISTORY_PAYLOAD, _MAX_CONFIG, _MAX_SECRET, _REF
from . import fs
from .maintenance import (
    _OWNER_RIGHTS_SID,
    _TRUSTED_INSTALLER,
    INHERIT_ONLY_ACE,
    _mapped_mask,
    _SecurityNative,
    _validate_descriptor,
)
from .managed_key_io import (
    _GENERIC_READ,
    _bindings,
    _file_check,
    _pin,
    _private_descriptor,
    read_key,
)

_DIRECTORIES = ("config", "keys", "secrets", "state")
_MAX_FILES = 1024
_MAX_TOTAL = 32 * 1024 * 1024
_LIMITS = {
    ("config", "accounts.json"): _MAX_CONFIG,
    ("keys", "master.key"): len(_KEY_MAGIC) + 32,
    ("keys", "selection.json"): 1024,
    ("state", _HISTORY_NAME): len(_HISTORY_PAYLOAD),
}


class MigrationProofError(RuntimeError):
    """Static failure categories suitable for sanitized diagnostics."""

    diagnostic_stage = "migration_proof"

    def __init__(self, reason):
        self.diagnostic_reason = self.code = reason
        super().__init__(reason)


def _limit(directory, name):
    if directory == "secrets" and name.endswith(".blob") and _REF.fullmatch(name[:-5]):
        return _MAX_SECRET + 256
    try:
        return _LIMITS[directory, name]
    except KeyError:
        raise MigrationProofError("migration_inventory_invalid") from None


def _private_snapshot(root):
    snapshot = {}
    total = 0
    for directory in _DIRECTORIES:
        files = PrivateFiles(root, directory)
        names = files.entries()
        if len(snapshot) + len(names) > _MAX_FILES:
            raise MigrationProofError("migration_budget_exceeded")
        for name in names:
            limit = min(_limit(directory, name), _MAX_TOTAL - total)
            data = files.read(name, limit + 1)
            if len(data) > limit:
                raise MigrationProofError("migration_budget_exceeded")
            snapshot[directory, name] = data
            total += len(data)
    return snapshot


def _established(snapshot):
    from ...config_store import ConfigStore

    class ManifestReader:
        def read_config(self):
            return json.loads(snapshot["config", "accounts.json"])

    manifest = ConfigStore(ManifestReader(), {})._read()
    if (
        manifest["revision"] < 1
        or snapshot.get(("state", _HISTORY_NAME)) != _HISTORY_PAYLOAD
    ):
        raise MigrationProofError("migration_history_incomplete")
    refs = {
        entry["ref"]
        for group in manifest["credentials"].values()
        for entry in group.values()
        if entry["source"] == "encrypted"
    }
    if any(("secrets", ref + ".blob") not in snapshot for ref in refs):
        raise MigrationProofError("migration_credentials_incomplete")
    if ("keys", "selection.json") not in snapshot:
        if any(directory in {"keys", "secrets"} for directory, _ in snapshot):
            raise MigrationProofError("migration_key_incomplete")
        return
    selector = json.loads(snapshot["keys", "selection.json"])
    if (
        type(selector) is not dict
        or set(selector) != {"version", "source", "check"}
        or type(selector["version"]) is not int
        or selector["version"] != 1
        or selector["source"] not in {"managed", "environment"}
        or not re.fullmatch(r"[0-9a-f]{64}", selector["check"])
    ):
        raise MigrationProofError("migration_key_incomplete")
    key = snapshot.get(("keys", "master.key"))
    if selector["source"] == "managed":
        if (
            key is None
            or len(key) != len(_KEY_MAGIC) + 32
            or not key.startswith(_KEY_MAGIC)
            or not hmac.compare_digest(
                ManagedKeyProvider._check(key[len(_KEY_MAGIC) :]), selector["check"]
            )
        ):
            raise MigrationProofError("migration_key_incomplete")
    elif key is not None:
        raise MigrationProofError("migration_key_incomplete")
    else:
        key = EnvironmentKeyProvider("QUOTA_LINK_SECRET_KEY").get_key()
    selected = key[len(_KEY_MAGIC) :] if selector["source"] == "managed" else key
    if not hmac.compare_digest(ManagedKeyProvider._check(selected), selector["check"]):
        raise MigrationProofError("migration_key_incomplete")
    if "QUOTA_LINK_SECRET_KEY" in os.environ and not hmac.compare_digest(
        EnvironmentKeyProvider("QUOTA_LINK_SECRET_KEY").get_key(), selected
    ):
        raise MigrationProofError("migration_key_incomplete")

    class SnapshotKey:
        def get_key(self):
            return selected

    codec = AESGCMSecretCodec(SnapshotKey())
    for directory, name in snapshot:
        if directory != "secrets":
            continue
        ref = name[:-5]
        try:
            value = codec.decrypt(snapshot["secrets", ref + ".blob"])
        except ValueError:
            raise MigrationProofError("migration_credentials_incomplete") from None
        prefix = ref.encode("ascii") + b"\0"
        if not value.startswith(prefix) or len(value) - len(prefix) > _MAX_SECRET:
            raise MigrationProofError("migration_credentials_incomplete")
    from ..secret_codec import _MAGIC

    if any(
        not blob.startswith(_MAGIC) or len(blob) < len(_MAGIC) + 28
        for (directory, _), blob in snapshot.items()
        if directory == "secrets"
    ):
        raise MigrationProofError("migration_credentials_incomplete")


def _open(native, path, *, directory, write_dacl=False):
    access = fs.FILE_READ_ATTRIBUTES | (
        fs.FILE_LIST_DIRECTORY if directory else _GENERIC_READ
    )
    if write_dacl:
        access |= 0x40000  # WRITE_DAC
    flags = fs.FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= fs.FILE_FLAG_BACKUP_SEMANTICS
    value = fs._handle_value(
        native.CreateFileW(
            path,
            access,
            fs.FILE_SHARE_READ | (2 if directory else 0),
            None,
            fs.OPEN_EXISTING,
            flags,
            None,
        )
    )
    if value is None:
        raise MigrationProofError("migration_open_failed")
    return fs._Handle(native, value)


def _check(native, handle, path, serial, identity, directory):
    info = fs._verify_opened(native, handle, identity, serial, directory=directory)
    if (
        not identity
        or native.final_path(handle).rstrip("\\").casefold() != path.casefold()
        or (not directory and info.nNumberOfLinks != 1)
    ):
        raise MigrationProofError("migration_identity_changed")
    return info


def _inventory(native, handle, maximum, limit):
    entries = fs._enumerate(native, handle, max_entries=limit, max_component=maximum)
    result = {item.name: item.file_id for item in entries}
    if len({name.casefold() for name in result}) != len(entries):
        raise MigrationProofError("migration_inventory_invalid")
    return result


def _sensitive_acl(native, handle, trusted, *, master):
    owner, aces = native.descriptor(handle)
    if any(
        ace.kind == 0
        and not ace.flags & INHERIT_ONLY_ACE
        and ace.sid not in trusted[:3]
        and not (ace.sid == _OWNER_RIGHTS_SID and owner in trusted[:3])
        and _mapped_mask(ace.mask) & fs.FILE_READ_DATA
        for ace in aces
    ):
        raise MigrationProofError(
            "migration_master_read_granted" if master else "migration_blob_read_granted"
        )
    try:
        _validate_descriptor(owner, aces, *trusted, role="data", directory=False)
    except ValueError:
        raise MigrationProofError("migration_sensitive_acl_unverified") from None


@contextmanager
def _pinned_root(root):
    spec = fs._parse_root(root)
    if not spec.components:
        raise MigrationProofError("migration_root_invalid")
    native = _SecurityNative()
    _bindings(native)
    guid = fs._volume_name(native, spec.drive_root)
    with ExitStack() as stack:
        volume = stack.enter_context(
            fs._open_volume_root(native, guid, share_mode=fs.FILE_SHARE_READ | 2)
        )
        serial, maximum = fs._volume_serial(native, volume)
        path = guid.rstrip("\\")
        pins = []

        def pin(expected, identity=None, *, directory=True, write_dacl=False):
            handle = stack.enter_context(
                _open(native, expected, directory=directory, write_dacl=write_dacl)
            )
            if identity is None:
                identity = fs._file_id(fs._get_info(native, handle))
            info = _check(native, handle, expected, serial, identity, directory)
            pins.append((handle, expected, serial, identity, directory))
            return handle, info

        for component in spec.components:
            fs._validate_component(component, maximum)
            path += "\\" + component
            parent, _ = pin(path)
        yield native, path, parent, maximum, pin
        for args in pins:
            _check(native, *args)


def _compare_file(native, leaf, info, expected):
    if (info.nFileSizeHigh << 32 | info.nFileSizeLow) != len(expected):
        raise MigrationProofError("migration_content_mismatch")
    buf = ctypes.create_string_buffer(len(expected) + 1)
    read = wintypes.DWORD()
    if (
        not native.ReadFile(leaf.value, buf, len(buf), ctypes.byref(read), None)
        or read.value != len(expected)
        or not hmac.compare_digest(buf.raw[: read.value], expected)
    ):
        raise MigrationProofError("migration_content_mismatch")


def _repairable(native, leaf, trusted, master):
    """Only inherited outsider grants on an operator-owned object qualify."""
    try:
        _sensitive_acl(native, leaf, trusted, master=master)
        return False
    except MigrationProofError as error:
        if error.code not in {
            "migration_master_read_granted",
            "migration_blob_read_granted",
        }:
            raise
    owner, aces = native.descriptor(leaf)
    if owner != trusted[0]:
        raise MigrationProofError("migration_repair_owner_mismatch")
    for ace in aces:
        if ace.kind != 0 or ace.flags & ~0x1F:
            raise MigrationProofError("migration_repair_acl_unsupported")
        if ace.sid not in (*trusted[:3], _OWNER_RIGHTS_SID):
            if _mapped_mask(ace.mask) & 0xC0000:  # WRITE_DAC or WRITE_OWNER
                raise MigrationProofError("migration_repair_acl_control_granted")
            if not ace.flags & 0x10:  # INHERITED_ACE
                raise MigrationProofError("migration_repair_acl_unsupported")
    return True


def _protect_handle(native, handle):
    security = native.security
    security.SetKernelObjectSecurity.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    security.SetKernelObjectSecurity.restype = wintypes.BOOL
    with _private_descriptor(native) as attributes:
        # Only change the DACL and its inheritance protection. No owner,
        # group, SACL or filesystem pathname is supplied to the operation.
        if not security.SetKernelObjectSecurity(
            handle.value, 0x80000004, attributes.lpSecurityDescriptor
        ):
            raise MigrationProofError("migration_repair_dacl_denied")
    descriptor = ctypes.c_void_p()
    if native.GetSecurityInfo(
        handle.value, 1, 4, None, None, None, None, ctypes.byref(descriptor)
    ):
        raise MigrationProofError("migration_repair_unconfirmed")
    try:
        security.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.WORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        security.GetSecurityDescriptorControl.restype = wintypes.BOOL
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if (
            not security.GetSecurityDescriptorControl(
                descriptor, ctypes.byref(control), ctypes.byref(revision)
            )
            or not control.value & 0x1000
        ):
            raise MigrationProofError("migration_repair_unconfirmed")
    finally:
        native.LocalFree(descriptor)


def _compare_live(root, snapshot, *, repair_source=None):
    with _pinned_root(root) as (native, path, parent, maximum, pin):
        sensitive = []
        plan = []
        trusted = (
            native.operator(),
            *(
                native._fixed_sid(sid)
                for sid in ("S-1-5-18", "S-1-5-32-544", _TRUSTED_INSTALLER)
            ),
        )
        children = _inventory(native, parent, maximum, 4096)
        checks = [(path, fs._file_id(fs._get_info(native, parent)), children, 4096)]
        for directory in _DIRECTORIES:
            names = {name for group, name in snapshot if group == directory}
            if directory not in children:
                if names or directory in {name.casefold() for name in children}:
                    raise MigrationProofError("migration_inventory_mismatch")
                continue
            subpath = path + "\\" + directory
            child, _ = pin(subpath, children[directory])
            entries = _inventory(native, child, maximum, _MAX_FILES)
            if entries.keys() != names:
                raise MigrationProofError("migration_inventory_mismatch")
            checks.append((subpath, children[directory], entries, _MAX_FILES))
            for name, identity in entries.items():
                expected = snapshot[directory, name]
                leaf, info = pin(subpath + "\\" + name, identity, directory=False)
                if name == "master.key" or directory == "secrets":
                    master = name == "master.key"
                    if repair_source is None:
                        _sensitive_acl(native, leaf, trusted, master=master)
                    elif _repairable(native, leaf, trusted, master):
                        # Acquire every handle before starting any ACL changes.
                        writer, writer_info = pin(
                            subpath + "\\" + name,
                            identity,
                            directory=False,
                            write_dacl=True,
                        )
                        _compare_file(native, writer, writer_info, expected)
                        plan.append((writer, master, subpath + "\\" + name, identity))
                    sensitive.append((leaf, master))
                _compare_file(native, leaf, info, expected)
        for directory_path, identity, original, limit in checks:
            handle, _ = pin(directory_path, identity)
            if _inventory(native, handle, maximum, limit) != original:
                raise MigrationProofError("migration_inventory_mismatch")
        if plan:
            serial = fs._get_info(native, parent).dwVolumeSerialNumber
            latest = _private_snapshot(repair_source)
            _established(latest)
            if latest != snapshot:
                raise MigrationProofError("migration_content_mismatch")
            for writer, master, target, identity in plan:
                _check(
                    native,
                    writer,
                    target,
                    serial,
                    identity,
                    False,
                )
                _repairable(native, writer, trusted, master)
            for writer, master, target, identity in plan:
                _check(
                    native,
                    writer,
                    target,
                    serial,
                    identity,
                    False,
                )
                if _repairable(native, writer, trusted, master):
                    _protect_handle(native, writer)
                    if native.descriptor(writer)[0] != trusted[0]:
                        raise MigrationProofError("migration_repair_owner_mismatch")
                    _sensitive_acl(native, writer, trusted, master=master)
        for leaf, master in sensitive:
            _sensitive_acl(native, leaf, trusted, master=master)


def verified_migration_snapshot(
    live: Path, trusted: Path
) -> Mapping[tuple[str, str], bytes]:
    """Return only strict-source bytes. Live reads are used solely for equality."""
    if os.name != "nt" or live == trusted:
        raise MigrationProofError("migration_root_invalid")
    try:
        snapshot = _private_snapshot(trusted)
        _established(snapshot)
        _compare_live(live, snapshot)
        return MappingProxyType(snapshot)
    except MigrationProofError:
        raise
    except Exception:
        raise MigrationProofError("migration_evidence_unavailable") from None


def verify_migration_source(live: Path, trusted: Path) -> None:
    verified_migration_snapshot(live, trusted)


_DB = "alerts.sqlite3"
_DB_LIMIT = 16 * 1024 * 1024
_SIDECARS = frozenset(_DB + suffix for suffix in ("-journal", "-wal", "-shm"))


def _db_identity(native, handle, maximum):
    entries = _inventory(native, handle, maximum, 4096)
    if _SIDECARS.intersection(name.casefold() for name in entries):
        raise MigrationProofError("migration_alert_sidecar_present")
    if _DB not in entries:
        raise MigrationProofError("migration_alert_database_missing")
    return entries[_DB]


def verified_alert_database(live: Path, trusted: Path) -> bytes:
    """Return a closed, byte-matched legacy alerts database from the private root."""
    if os.name != "nt" or live == trusted:
        raise MigrationProofError("migration_root_invalid")
    try:
        with _pin(trusted, trusted) as (
            old,
            old_path,
            serial,
            operator,
            owners,
            parent,
            maximum,
        ):
            identity = _db_identity(old, parent, maximum)
            old_file = old_path + "\\" + _DB
            with _open(old, old_file, directory=False) as source:
                _check(old, source, old_file, serial, identity, False)
                _file_check(old, source, old_file, serial, operator, owners)
                data = read_key(trusted, trusted, _DB, _DB_LIMIT + 1)
                if (
                    len(data) > _DB_LIMIT
                    or len(data) < 100
                    or not data.startswith(b"SQLite format 3\0")
                ):
                    raise MigrationProofError("migration_alert_database_invalid")
                with _pinned_root(live) as (native, path, live_parent, limit, pin):
                    leaf_id = _db_identity(native, live_parent, limit)
                    leaf, info = pin(path + "\\" + _DB, leaf_id, directory=False)
                    _compare_file(native, leaf, info, data)
                    refreshed, _ = pin(
                        path, fs._file_id(fs._get_info(native, live_parent))
                    )
                    if _db_identity(native, refreshed, limit) != leaf_id:
                        raise MigrationProofError("migration_identity_changed")
                    with _open(old, old_path, directory=True) as refreshed_old:
                        if _db_identity(old, refreshed_old, maximum) != identity:
                            raise MigrationProofError("migration_identity_changed")
                    _file_check(old, source, old_file, serial, operator, owners)
                return data
    except MigrationProofError:
        raise
    except Exception:
        raise MigrationProofError("migration_alert_evidence_unavailable") from None


def verify_live_identity(live: Path) -> bytes:
    """Stable NTFS volume GUID and root file ID for the Launcher's live directory."""
    if os.name != "nt":
        raise MigrationProofError("migration_root_invalid")
    try:
        with _pinned_root(live) as (native, path, parent, _maximum, _pin_handle):
            volume = path[: path.index("}") + 1].lower()
            identity = fs._file_id(fs._get_info(native, parent))
            return f"{volume}/{identity:016x}".encode("ascii")
    except MigrationProofError:
        raise
    except Exception:
        raise MigrationProofError("migration_identity_unavailable") from None


def secure_migrated_snapshot(
    live: Path, trusted: Path
) -> Mapping[tuple[str, str], bytes]:
    """Tighten only matched Launcher credential leaves and return strictly verified bytes."""
    if os.name != "nt" or live == trusted:
        raise MigrationProofError("migration_root_invalid")
    suffix = live.parts[-7:]
    try:
        if (
            len(suffix) != 7
            or tuple(part.casefold() for part in suffix)
            != (
                ".astrbot_launcher",
                "instances",
                str(UUID(suffix[2])),
                "core",
                "data",
                "plugin_data",
                "astrbot_plugin_yomihime_quota_link",
            )
            or trusted != Path.home().joinpath(*suffix)
        ):
            raise MigrationProofError("migration_root_invalid")
        snapshot = _private_snapshot(trusted)
        _established(snapshot)
        _compare_live(live, snapshot, repair_source=trusted)
        result = verified_migration_snapshot(live, trusted)
        if result != snapshot:
            raise MigrationProofError("migration_content_mismatch")
        return result
    except MigrationProofError:
        raise
    except Exception:
        raise MigrationProofError("migration_repair_unavailable") from None
