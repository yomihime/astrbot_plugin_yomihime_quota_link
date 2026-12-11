"""Small, credential-free view of local credential-storage metadata.

The input DTO may contain private configuration. Only fixed state strings leave
this boundary. Saved records describe local persistence, not provider validity.
"""

import re
from dataclasses import dataclass
from typing import Literal

from .i18n import message, render_text
from .settings import AccountDirectory


def storage_failure_details(error: BaseException) -> str:
    """Project storage errors onto log-safe fields, including wrapped native errors."""
    details = {}
    seen = set()
    while error is not None and id(error) not in seen and len(seen) < 12:
        seen.add(id(error))
        traceback = error.__traceback__
        while traceback is not None:
            module = traceback.tb_frame.f_globals.get("__name__", "")
            if module.startswith(__package__ + "."):
                # Only a plugin source module and line, never frame locals or paths.
                details["source"] = (
                    f"{module[len(__package__) + 1 :]}:{traceback.tb_lineno}"
                )
            traceback = traceback.tb_next
        module = type(error).__module__
        if module == "builtins" or module.startswith(__package__ + "."):
            details["error"] = type(error).__name__
        if module.startswith(__package__ + ".security."):
            # Only these plugin-owned exceptions carry native diagnostic labels.
            for field in (
                "code",
                "diagnostic_stage",
                "diagnostic_reason",
                "diagnostic_role",
            ):
                value = getattr(error, field, None)
                if isinstance(value, str) and re.fullmatch(
                    r"[a-z][a-z0-9_]{0,63}", value
                ):
                    details[field.removeprefix("diagnostic_")] = value
            for field in ("depth", "access_mask"):
                value = getattr(error, field, None)
                if type(value) is int and 0 <= value <= 0xFFFFFFFF:
                    details[field] = hex(value) if field == "access_mask" else value
        winerror = getattr(error, "winerror", None)
        if type(winerror) is int and 0 <= winerror <= 0xFFFFFFFF:
            details["winerror"] = winerror
        # Storage wrappers deliberately use 'from None' for public API errors.
        error = error.__cause__ or error.__context__
    return (
        " ".join(f"{key}={value}" for key, value in details.items()) or "error=unknown"
    )


StorageState = Literal["unknown", "ready", "migration_pending", "unavailable"]
CredentialState = Literal["encrypted", "environment", "mixed", "missing", "unknown"]

_CREDENTIAL_FIELDS = frozenset(
    {
        "api_key",
        "access_key_id",
        "access_key_secret",
        "security_token",
        "token",
        "secret",
        "key",
    }
)
_STORAGE_LABELS = {
    "unknown": message("storage.unknown"),
    "ready": message("storage.ready"),
    "migration_pending": message("storage.migration_pending"),
    "unavailable": message("storage.unavailable"),
}
_CREDENTIAL_LABELS = {
    "encrypted": message("credential.encrypted"),
    "environment": message("credential.environment"),
    "mixed": message("credential.mixed"),
    "missing": message("credential.missing"),
    "unknown": message("credential.unknown"),
}


@dataclass(frozen=True, slots=True)
class LocalStorageStatus:
    """Fixed labels in account-directory order; no identifiers or raw values."""

    state: StorageState = "unknown"
    account_states: tuple[CredentialState, ...] = ()


def project_storage_status(
    directory: AccountDirectory, dto: object
) -> LocalStorageStatus:
    """Reduce a local ConfigStore DTO without retaining any of its raw values.

    Missing per-account evidence stays unknown. Malformed metadata fails closed
    for the entire projection, so no partial result can claim a saved state.
    """
    unknown = ("unknown",) * len(directory.entries)
    unavailable = LocalStorageStatus("unavailable", unknown)
    if type(dto) is not dict:
        return unavailable
    migration = dto.get("migration")
    encryption = dto.get("encryption")
    credentials = dto.get("credentials")
    if (
        type(migration) is not dict
        or type(migration.get("pending")) is not bool
        or type(encryption) is not dict
        or type(encryption.get("ready")) is not bool
        or type(credentials) is not dict
    ):
        return unavailable
    if not encryption["ready"]:
        return unavailable
    if migration["pending"]:
        return LocalStorageStatus("migration_pending", unknown)

    # Validate every supplied account status, including records absent from the
    # current directory. Raw account keys are used only for in-memory matching.
    states = {}
    for account_id, fields in credentials.items():
        if type(account_id) is not str or type(fields) is not dict:
            return unavailable
        if not fields:
            states[account_id] = "unknown"
            continue
        if set(fields) != _CREDENTIAL_FIELDS:
            return unavailable
        sources = set()
        for metadata in fields.values():
            if (
                type(metadata) is not dict
                or set(metadata) != {"configured", "source"}
                or type(metadata["configured"]) is not bool
                or type(metadata["source"]) is not str
            ):
                return unavailable
            configured, source = metadata["configured"], metadata["source"]
            if configured:
                if source not in {"encrypted", "environment"}:
                    return unavailable
                sources.add(source)
            elif source != "missing":
                return unavailable
        states[account_id] = (
            "mixed"
            if len(sources) == 2
            else next(iter(sources))
            if sources
            else "missing"
        )
    return LocalStorageStatus(
        "ready", tuple(states.get(entry.id, "unknown") for entry in directory.entries)
    )


def storage_summary(status: LocalStorageStatus) -> str:
    """Return fixed, safe text even for an invalid externally built state."""
    return render_text(_STORAGE_LABELS.get(status.state, _STORAGE_LABELS["unknown"]))


def credential_label(status: LocalStorageStatus, index: int) -> str:
    """Describe a saved record without claiming credential or network validity."""
    if status.state != "ready" or type(index) is not int:
        return render_text(_CREDENTIAL_LABELS["unknown"])
    if index < 0 or index >= len(status.account_states):
        return render_text(_CREDENTIAL_LABELS["unknown"])
    return render_text(
        _CREDENTIAL_LABELS.get(
            status.account_states[index], _CREDENTIAL_LABELS["unknown"]
        )
    )
