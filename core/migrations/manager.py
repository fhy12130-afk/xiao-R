"""Compatibility facade for CLI and service callers.

The migration implementation lives in :mod:`core.migrations` so it can be
used as a tiny dependency-free module.  Keeping these named exports in a
module makes the command-line surface explicit and leaves room for a future
``MigrationManager`` object without changing imports.
"""

from __future__ import annotations

from . import (
    MIGRATIONS,
    Migration,
    MigrationError,
    backup_database,
    connect,
    current_version,
    integrity_check,
    migrate,
    restore_database,
)

__all__ = [
    "MIGRATIONS",
    "Migration",
    "MigrationError",
    "backup_database",
    "connect",
    "current_version",
    "integrity_check",
    "migrate",
    "restore_database",
]
