"""Orchestrator credential sourcing (Phase 12.2.12, review finding R3).

Untrusted code can no longer read other processes' environments (Seatbelt denies
`process-info*` and `KERN_PROCARGS2` for every sandboxed profile). As defence in depth, secrets
need not live in Noxx's exec-time environment at all: a token can be read at the moment of use
from an owner-only file (`token_file`), and is then handed only to the one trusted child that
needs it. An environment variable is still accepted for compatibility; its value sits in
Noxx's exec-time environment block, which same-user processes OUTSIDE the sandbox can read.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


class CredentialError(RuntimeError):
    """A configured credential source is unsafe or unreadable (fail closed)."""


def read_secret(*, env_name: str, file_path: Path | None) -> str:
    """Return the secret from `file_path` (preferred) or `env_name` ("" when neither is set)."""
    if file_path is not None:
        path = Path(os.path.expanduser(str(file_path)))
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise CredentialError(f"Cannot open credential file {path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise CredentialError(f"Credential file {path} is not a regular file.")
            if st.st_uid != os.getuid():
                raise CredentialError(f"Credential file {path} is not owned by the current user.")
            if st.st_mode & 0o077:
                raise CredentialError(f"Credential file {path} must not be group/world accessible (chmod 600).")
            data = os.read(fd, 65536)
        finally:
            os.close(fd)
        return data.decode("utf-8", errors="strict").strip()
    return os.environ.get(env_name, "").strip()
