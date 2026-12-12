"""Bounded file I/O, exclusive creation and atomic document publication."""

from __future__ import annotations

import os
import re
import secrets
import stat
from collections.abc import Callable
from pathlib import Path

from .managed_key_file import ManagedKeyFileError

_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,128}\Z")


class PrivateFiles:
    def __init__(self, data_root: str | Path, directory: str) -> None:
        self.data_root = Path(data_root)
        if (
            not self.data_root.is_absolute()
            or ".." in self.data_root.parts
            or directory not in {"keys", "secrets", "config", "state"}
        ):
            raise ManagedKeyFileError("key_file_invalid")
        self.root = self.data_root / directory
        self.directory = directory

    @staticmethod
    def _name(name: str) -> str:
        if type(name) is not str or not _NAME.fullmatch(name) or name in {".", ".."}:
            raise ManagedKeyFileError("key_file_invalid")
        return name

    def has_ciphertext(self) -> bool:
        try:
            with os.scandir(self.root) as entries:
                return any(entry.name.endswith(".blob") for entry in entries)
        except FileNotFoundError:
            return False
        except OSError:
            raise ManagedKeyFileError() from None

    def exists(self, name: str) -> bool:
        """Check only the named document and propagate actual access failures."""
        path = self.root / self._name(name)
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise ManagedKeyFileError()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            raise ManagedKeyFileError() from None

    def _read(self, name: str, limit: int, *, flush: bool) -> bytes:
        path = self.root / self._name(name)

        def opener(path, flags):
            # Avoid blocking on a FIFO before we can check the opened file.
            return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))

        try:
            with open(path, "r+b" if flush else "rb", opener=opener) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ManagedKeyFileError()
                value = stream.read(limit)
                if flush:
                    os.fsync(stream.fileno())
                return value
        except OSError:
            raise ManagedKeyFileError() from None

    def read(self, name: str, limit: int) -> bytes:
        return self._read(name, limit, flush=False)

    def confirm(self, name: str, limit: int) -> bytes:
        """Flush a complete candidate again before relying on its contents."""
        return self._read(name, limit, flush=True)

    def create(self, name: str, payload: bytes) -> None:
        path = self.root / self._name(name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle = os.open(path, flags, 0o600)
            try:
                remaining = memoryview(payload)
                while remaining:
                    written = os.write(handle, remaining)
                    if written <= 0:
                        raise ManagedKeyFileError()
                    remaining = remaining[written:]
                os.fsync(handle)
            finally:
                # Preserve interrupted immutable candidates for recovery.
                os.close(handle)
        except FileExistsError:
            raise ManagedKeyFileError("key_file_exists") from None
        except OSError:
            raise ManagedKeyFileError() from None

    def replace(
        self, name: str, payload: bytes, *, authorize: Callable[[], None] | None = None
    ) -> None:
        target = self.root / self._name(name)
        candidate = "candidate-" + secrets.token_hex(16) + ".tmp"
        self.create(candidate, payload)
        self.exists(name)  # Reject non-regular replacement targets.
        if authorize is not None:
            authorize()
        try:
            os.replace(self.root / candidate, target)
        except OSError:
            raise ManagedKeyFileError() from None

    def delete(self, name: str) -> bool:
        if not self.exists(name):
            return False
        try:
            (self.root / name).unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            raise ManagedKeyFileError() from None
