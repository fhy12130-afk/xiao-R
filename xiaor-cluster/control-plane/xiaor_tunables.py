"""Shared, dependency-free runtime limits and safe local file operations.

Only the fields below can cross the JSON boundary. Snapshot the validated
document, never the merged environment or other guard settings.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import sys
import time
import unicodedata
from pathlib import Path

CODEX = "codex-task"
AGY = "agy-task"
PREFIXES = ("", "interactive_", "selftask_", "xiaor_bg_")
DEFAULTS = {
    CODEX: {
        "max_5h": 40,
        "max_day": 80,
        "max_concurrency": 2,
        "pacing_sec": 60.0,
        "default_model": "gpt-6.3-astra",
        "default_effort": "high",
    },
    AGY: {
        "max_5h": 0,  # A zero AGY 5h cap leaves the rolling 24h cap in force.
        "max_day": 120,
        "interactive_max_5h": 60,
        "interactive_max_day": 240,
        "selftask_max_5h": 25,
        "selftask_max_day": 90,
        "xiaor_bg_max_5h": 50,
        "xiaor_bg_max_day": 200,
        "batch_pacing_sec": 3.0,
    },
}
MODELS = {"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol"}
EFFORTS = {"low", "medium", "high", "xhigh", "ultra"}
BOUNDS = {
    CODEX: {"max_5h": (1, 200), "max_day": (1, 500), "max_concurrency": (1, 4), "pacing_sec": (15.0, 3600.0)},
    AGY: {
        **{p + "max_5h": (0, 200) for p in PREFIXES},
        **{p + "max_day": (1, 600) for p in PREFIXES},
        "batch_pacing_sec": (1.0, 600.0),
    },
}
ENV_NAMES = {
    CODEX: {
        "max_5h": "CODEX_TASK_MAX_5H",
        "max_day": "CODEX_TASK_MAX_DAY",
        "max_concurrency": "CODEX_TASK_MAX_CONCURRENCY",
        "pacing_sec": "CODEX_TASK_PACING_SEC",
        "default_model": "CODEX_TASK_MODEL",
        "default_effort": "CODEX_TASK_EFFORT",
    },
    AGY: {
        **{
            p + key: ("AGY_TASK_" + key + ("_" + p[:-1] if p else "")).upper()
            for p in PREFIXES
            for key in ("max_5h", "max_day")
        },
        "batch_pacing_sec": "AGY_BATCH_PACING_SEC",
    },
}
MAX_BYTES = 65536
# The envelope can double the size of a whitespace-padded JSON document.
MAX_SNAPSHOT_BYTES = 3 * MAX_BYTES
SNAPSHOT = ".tunables-last-good.json"
LOCK = ".tunables.lock"
AUDIT = "tunables-audit.jsonl"
EPOCH_PREFIX = ".tunables-reset-"
_OPEN = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
_DIRECTORY = os.O_DIRECTORY | os.O_RDONLY | _OPEN


class ConfigError(ValueError):
    """A diagnostic safe to show to the caller, without untrusted values."""


class ConfigSyncError(ConfigError):
    """Cannot trust either live or cached data until the writer has committed."""


class TransactionError(ConfigError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class SnapshotMismatch(ConfigError):
    """A snapshot does not belong to this target and source path."""


def _env_path(name, warnings=None) -> Path | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return Path(raw).expanduser().absolute()
    except (OSError, ValueError, RuntimeError):
        if warnings is not None:
            warnings.append(f"ignored {name}: invalid path")
        return None


def _xiaor_path(warnings=None) -> Path:
    root = _env_path("XIAOR_HOME", warnings) or _env_path("AGENTS", warnings)
    if root is not None:
        return root
    standard = Path("/data/agents")
    return standard if standard.is_dir() else Path.home() / ".xiaor"


def resolve_xiaor_home() -> Path:
    return _xiaor_path().resolve()


def _state_dir(target: str, warnings=None) -> Path:
    var = target.upper().replace("-", "_") + "_STATE"
    return _env_path(var, warnings) or Path.home() / ".local/state" / target


def state_dir(target: str) -> Path:
    return _state_dir(target)


def config_path(target: str, warnings=None) -> Path:
    var = target.upper().replace("-", "_") + "_TUNABLES_FILE"
    # Keep the original path until each component has passed O_NOFOLLOW.
    return _env_path(var, warnings) or _xiaor_path(warnings) / "router/tunables" / (target + ".json")


def _absolute(path) -> Path:
    path = Path(path).expanduser().absolute()
    # macOS exposes these OS-owned aliases even for tempfile.gettempdir().
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        path = Path("/private").joinpath(*path.parts[1:])
    return path


def validate_output_path(path) -> Path:
    """Reject links and both directions of overlap before any worktree exception."""
    raw = _absolute(path)
    for component in (*reversed(raw.parents), raw):
        if component.is_symlink():
            raise ValueError("拒绝写入符号链接或经过符号链接的路径")
    home, root = Path.home(), _xiaor_path()
    protected = [home / "opt/bin", root / "router/tunables", root / "router/agy-router-settings.json"]
    for target in DEFAULTS:
        protected.extend((home / ".local/state" / target, state_dir(target), config_path(target)))
    try:
        dest = raw.resolve()
        # macOS commonly resolves differently cased names to the same file.
        candidate = Path(str(dest).casefold()) if sys.platform == "darwin" else dest
        for item in protected:
            boundary = item.resolve()
            if sys.platform == "darwin":
                boundary = Path(str(boundary).casefold())
            if candidate.is_relative_to(boundary) or boundary.is_relative_to(candidate):
                raise ValueError("拒绝写入受保护路径或其上级目录")
    except (OSError, RuntimeError) as exc:
        raise ValueError("无法安全确认输出路径") from exc
    return dest


@contextlib.contextmanager
def _directory(path, *, create=False, private=True):
    """Walk with directory fds. Only the immediate parent must be non-writable by others."""
    path = _absolute(path)
    fd = os.open("/", _DIRECTORY)
    try:
        for part in path.parts[1:]:
            created = False
            try:
                child = os.open(part, _DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                if not create or part == "..":
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
                    created = True
                child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if created:
                os.fchmod(fd, 0o700)
        st = os.fstat(fd)
        if private and (st.st_mode & 0o022 or st.st_uid not in (0, os.geteuid())):
            raise ConfigError("unsafe directory owner or permissions")
        yield fd
    finally:
        os.close(fd)


def _check_file(st, *, private=False):
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or st.st_uid not in (0, os.geteuid())
        or st.st_mode & 0o022
        or (private and stat.S_IMODE(st.st_mode) != 0o600)
    ):
        raise ConfigError("unsafe file type, links, owner or permissions")


def ensure_directory(path):
    with _directory(path, create=True):
        pass


def _state_fd(path, flags, *, create, private):
    """Check before truncation or I/O. Never fix permissions on preexisting objects."""
    path = Path(path)
    flags |= _OPEN
    with _directory(path.parent, create=create) as parent:
        if not getattr(os, "O_NONBLOCK", 0):
            with contextlib.suppress(FileNotFoundError):
                _check_file(os.stat(path.name, dir_fd=parent, follow_symlinks=False), private=private)
        created = False
        try:
            fd = os.open(path.name, flags, dir_fd=parent)
        except FileNotFoundError:
            if not create:
                raise
            # Reopen a concurrent creator's winner under the same pinned parent.
            try:
                fd = os.open(path.name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                created = True
            except (FileExistsError, FileNotFoundError):
                fd = os.open(path.name, flags, dir_fd=parent)
        try:
            if created:
                os.fchmod(fd, 0o600)
            _check_file(os.fstat(fd), private=private)
            return fd
        except BaseException:
            os.close(fd)
            raise


def open_state_file(path, mode="r", *, private=False):
    if mode not in ("r", "rb", "r+", "a", "ab", "a+", "w", "wb"):
        raise ValueError("unsupported state file mode")
    flags = {"r": os.O_RDONLY, "a": os.O_WRONLY | os.O_APPEND, "w": os.O_WRONLY}[mode[0]]
    if mode == "a+":
        flags = os.O_RDWR | os.O_APPEND
    elif mode == "r+":
        flags = os.O_RDWR
    fd = _state_fd(path, flags, create=mode[0] != "r", private=private)
    try:
        if mode[0] == "w":
            os.ftruncate(fd, 0)
        return os.fdopen(fd, mode, encoding=None if "b" in mode else "utf-8")
    except BaseException:
        os.close(fd)
        raise


def read_state_json(path):
    with open_state_file(path, "rb") as stream:
        return json.load(stream)


def _read_file(path: Path, *, private=False, limit=MAX_BYTES):
    with open_state_file(path, "rb", private=private) as stream:
        info = os.fstat(stream.fileno())
        raw = os.read(stream.fileno(), limit + 1)
    if max(info.st_size, len(raw)) > limit:
        raise ConfigError(f"file exceeds {limit} bytes")
    if len(raw) != info.st_size:
        raise ConfigError("incomplete or changing file")
    return raw, info


def _read(path: Path, *, private=False) -> bytes:
    return _read_file(path, private=private)[0]


@contextlib.contextmanager
def _append_fd(path: Path, *, private=True):
    fd = _state_fd(path, os.O_WRONLY | os.O_APPEND, create=True, private=private)
    try:
        yield fd
    finally:
        os.close(fd)


def _flock(fd, operation, deadline):
    if deadline is None:
        return fcntl.flock(fd, operation)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("guard lock deadline exceeded")
        try:
            return fcntl.flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            time.sleep(min(0.05, remaining))


@contextlib.contextmanager
def file_lock(path, *, private=True, deadline=None, mode=None):
    with _append_fd(Path(path), private=private) as fd:
        _flock(fd, fcntl.LOCK_EX, deadline)
        if mode is not None and stat.S_IMODE(os.fstat(fd).st_mode) != mode:
            os.fchmod(fd, mode)
        yield  # closing the fd releases the lock


def _atomic(path: Path, raw: bytes, *, private=True, mode=0o600):
    with _directory(path.parent, create=True, private=private) as parent:
        with contextlib.suppress(FileNotFoundError):
            _check_file(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
        tmp = ".tmp-" + secrets.token_hex(12)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, mode)
                stream.write(raw)
                stream.flush()
                os.fsync(fd)
            os.replace(tmp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=parent)


def _encode(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n").encode("utf-8")


def atomic_json(path, obj):
    _atomic(Path(path), _encode(obj))


def write_output(path, payload: bytes):
    _atomic(validate_output_path(path), payload, private=False)


def parse_argument(target: str, name: str, text: str):
    """CLI and ENV provide text. The JSON validator never coerces types."""
    kind = type(DEFAULTS[target][name])
    if kind is str:
        return text
    try:
        if "_" not in text:
            return kind(text)
    except (ValueError, OverflowError):
        pass
    raise ConfigError(f"{name}: expected {kind.__name__}")


def _validate_field(target, name, value, *, env=False):
    if name not in DEFAULTS[target]:
        raise ConfigError("unknown field")
    if name == "default_model":
        if (
            type(value) is not str
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", value)
            or value not in MODELS
        ):
            raise ConfigError("default_model: unsupported model")
    elif name == "default_effort":
        if type(value) is not str or value not in EFFORTS:
            raise ConfigError("default_effort: unsupported effort")
    else:
        low, high = BOUNDS[target][name]
        if type(low) is int:
            if type(value) is not int:
                raise ConfigError(f"{name}: expected integer")
        else:
            if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
                raise ConfigError(f"{name}: expected finite number")
            flags = (
                ("CODEX_TASK_SKIP_AUTH_CHECK", "CODEX_TASK_ALLOW_TEST_PACING")
                if target == CODEX
                else ("AGY_ALLOW_TEST_PACING",)
            )
            if env and any(os.environ.get(flag) == "1" for flag in flags):
                low = 0.0
        if not low <= value <= high:
            raise ConfigError(f"{name}: expected {low}..{high}")


def _conflict(target, values):
    for p in PREFIXES if target == AGY else ("",):
        a, b = p + "max_5h", p + "max_day"
        if values[a] > values[b]:
            return (a, b), f"{a} must be <= {b}"
    if target == AGY:
        for key, maximum in (("max_5h", 340), ("max_day", 1300)):
            names = tuple(p + key for p in PREFIXES)
            if sum(values[name] for name in names) > maximum:
                return names, f"sum({key}) must be <= {maximum}"
    return None


def validate_fields(target: str, fields: dict):
    if type(fields) is not dict:
        raise ConfigError("expected namespace object")
    for name, value in fields.items():
        _validate_field(target, name, value)
    conflict = _conflict(target, {**DEFAULTS[target], **fields})
    if conflict:
        raise ConfigError(conflict[1])


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ConfigError("duplicate key")
        obj[key] = value
    return obj


def _nonfinite(_):
    raise ConfigError("non-finite JSON number")


def _decode(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_nonfinite)
    except ConfigError:
        raise
    except (ValueError, RecursionError, OverflowError):
        raise ConfigError("invalid UTF-8 or JSON") from None


def _parse(target: str, raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise ConfigError("oversized configuration")
    obj = _decode(raw)
    namespace = target.replace("-", "_")
    if type(obj) is not dict or set(obj) != {"version", namespace}:
        raise ConfigError(f"expected only version and {namespace}")
    if type(obj["version"]) is not int or obj["version"] != 1:
        raise ConfigError("version: expected integer 1")
    validate_fields(target, obj[namespace])
    return obj[namespace]


def _apply_env(target, values, sources, warnings):
    overrides = {}
    for key, var in ENV_NAMES[target].items():
        if var in os.environ:
            try:
                value = parse_argument(target, key, os.environ[var])
                _validate_field(target, key, value, env=True)
                overrides[key] = value
            except ConfigError as exc:
                warnings.append(f"ignored {var}: {exc}")
    # Evaluate pairs together so a valid joint increase is order-independent.
    while conflict := _conflict(target, {**values, **overrides}):
        names, message = conflict
        if len(names) == 2:
            short, daily = names
            if daily in overrides and short not in overrides:
                # An inherited 5h limit exceeds a valid, positive daily override.
                # Keep the stricter daily budget, without modifying JSON or defaults.
                overrides[short] = overrides[daily]
                warnings.append(f"clamped {short} to {daily} due to {ENV_NAMES[target][daily]}")
                continue
        for key in names:
            if key not in overrides:
                continue
            # Only undo changes that worsened this inequality. For a pair this
            # means a 5h increase or a daily decrease. Keep unrelated reductions.
            delta = overrides[key] - values[key]
            if len(names) == 2 and key == names[1]:
                delta = -delta
            if delta > 0:
                warnings.append(f"ignored {ENV_NAMES[target][key]}: {message}")
                del overrides[key]
    values.update(overrides)
    sources.update(dict.fromkeys(overrides, "env"))


def _source_path(path):
    # Use the lexical absolute path, with Darwin's system aliases normalized.
    # Never resolve a replacement link into the identity of a different source.
    return os.path.normpath(_absolute(path))


def _path_key(path):
    name = _source_path(path)
    return unicodedata.normalize("NFD", name.casefold()) if sys.platform == "darwin" else name


def _epoch_path(target, path):
    # The directory already binds the parent. Key by entry, so referring to
    # this directory through a different mount does not split the generation.
    source = os.fsencode(target + "\0" + Path(_path_key(path)).name)
    return path.parent / (EPOCH_PREFIX + hashlib.sha256(source).hexdigest())


def _check_paths(path, state, marker):
    name = Path(_path_key(path)).name
    if name in (SNAPSHOT, LOCK, AUDIT) or name.startswith(EPOCH_PREFIX):
        raise ConfigError("configuration path conflicts with guard metadata")
    # Reject a reserved *file* used as the other directory before creating anything.
    for directory, files in ((path.parent, (state / SNAPSHOT, state / LOCK, state / AUDIT)),
                             (state, (path, path.parent / LOCK, marker))):
        if any(Path(_path_key(directory)).is_relative_to(_path_key(item)) for item in files):
            raise ConfigError("configuration directory conflicts with guard metadata")


def _entry(path):
    try:
        with _directory(path.parent) as parent:
            return os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


@contextlib.contextmanager
def _source_read_lock(path, deadline):
    """Readers must never create source metadata, even as root."""
    try:
        fd = _state_fd(path, os.O_RDONLY, create=False, private=False)
    except FileNotFoundError:
        yield False
        return
    try:
        _flock(fd, fcntl.LOCK_SH, deadline)
        yield True
    finally:
        os.close(fd)


@contextlib.contextmanager
def _locked_config(path, state, marker, *, read=False, deadline=None):
    """Order locks by directory identity, including aliases of the same directory."""
    with contextlib.ExitStack() as stack:
        dirs = {}
        source = None
        for directory in (path.parent, state):
            try:
                fd = stack.enter_context(_directory(directory, create=not read or directory == state))
            except FileNotFoundError:
                if read and directory != state:
                    continue  # The source directory itself may have disappeared.
                raise
            st = os.fstat(fd)
            key = (st.st_dev, st.st_ino)
            if directory == path.parent:
                source = key
            dirs[key] = (directory, fd)

        locked, mode = False, None
        for key in sorted(dirs):
            directory, fd = dirs[key]
            lock = directory / LOCK
            try:
                if key == source and read:
                    locked = stack.enter_context(_source_read_lock(lock, deadline))
                else:
                    # Only an editor may publish source metadata. The separate
                    # state lock and last-good snapshot always stay private.
                    if key == source:
                        mode = 0o644 if os.fstat(fd).st_mode & 0o011 else 0o600
                    stack.enter_context(file_lock(lock, private=key != source, deadline=deadline,
                                                  mode=mode if key == source else None))
            except TimeoutError:
                raise
            except (ConfigError, OSError):
                if not read:
                    raise
                raise ConfigSyncError("cannot safely acquire tunables lock") from None

        # Inspect entries through the checked parents. Never follow a leaf link
        # here: _read rejects those and may still use a separate safe snapshot.
        seen = set()
        for key, (directory, fd) in dirs.items():
            entries = [LOCK]
            if key == source:
                entries.extend((path.name, marker.name))
            if directory == state:
                entries.extend((SNAPSHOT, AUDIT))
            for entry in entries:
                try:
                    st = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    raise ConfigError("configuration and guard metadata share an inode")
                seen.add(key)
        yield locked, mode


def _snapshot_bytes(target, path, raw, epoch):
    return _encode({"version": 1, "target": target, "path": _source_path(path),
                    "reset_epoch": epoch, "document": raw.decode("utf-8")})


def _snapshot_document(target, path, saved, epoch):
    obj = _decode(saved)
    if isinstance(obj, dict) and "target" in obj:
        if (set(obj) - {"reset_epoch"} != {"version", "target", "path", "document"}
                or type(obj["version"]) is not int or obj["version"] != 1
                or not isinstance(obj["document"], str)):
            raise ConfigError("invalid snapshot envelope")
        if obj["target"] != target or obj["path"] != _source_path(path):
            raise SnapshotMismatch("snapshot target or source path changed")
        if obj.get("reset_epoch") != epoch:
            raise SnapshotMismatch("snapshot reset epoch changed")
        try:
            raw = obj["document"].encode("utf-8")
        except UnicodeError:
            raise ConfigError("invalid snapshot encoding") from None
        return _parse(target, raw), raw

    # An old snapshot has no provenance. Accept it for the installation default
    # only, and immediately migrate. A valid live file always upgrades it.
    fields = _parse(target, saved)
    if epoch is not None:
        raise SnapshotMismatch("legacy snapshot predates reset")
    standard = Path("/data/agents")
    root = standard if standard.is_dir() else Path.home() / ".xiaor"
    if _source_path(path) != _source_path(root / "router/tunables" / (target + ".json")):
        raise SnapshotMismatch("legacy snapshot has no verified source for this path")
    return fields, saved


def _read_optional(path, *, snapshot=False):
    try:
        return _read_file(path, private=snapshot, limit=MAX_SNAPSHOT_BYTES if snapshot else MAX_BYTES)
    except FileNotFoundError:
        return None, None


def _read_epoch(marker):
    previous = _read_optional(marker)
    if previous[0] is None:
        return previous, None
    value = _decode(previous[0])
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{32}", value):
        raise ConfigError("invalid reset epoch")
    return previous, value


def _refresh_snapshot(target, path, snapshot, raw, epoch, warnings):
    try:
        previous, _ = _read_optional(snapshot, snapshot=True)
        encoded = _snapshot_bytes(target, path, raw, epoch)
        if previous != encoded:
            _atomic(snapshot, encoded)
    except (ConfigError, OSError):
        warnings.append("could not refresh protected snapshot")


def _load(target, path, snapshot, epoch, warnings):
    try:
        raw = _read(path)
        fields = _parse(target, raw)
    except FileNotFoundError:
        issue = None
    except (ConfigError, OSError) as exc:
        issue = str(exc) if isinstance(exc, ConfigError) else "unsafe or unreadable file"
    else:
        return "loaded", fields, raw
    try:
        saved, _ = _read_optional(snapshot, snapshot=True)
        if saved is not None:
            fields, raw = _snapshot_document(target, path, saved, epoch)
            warnings.append(f"tunables {issue or 'missing'}; using last good snapshot")
            return "degraded", fields, raw
    except SnapshotMismatch as exc:
        warnings.append(str(exc))
    except (ConfigError, OSError):
        warnings.append("snapshot unsafe or invalid")
        issue = issue or "missing"
    if issue is None:
        return "default", {}, None
    warnings.append(f"tunables rejected ({issue}); using defaults")
    return "rejected", {}, None


def _read_consistent(target, path, state, marker, warnings, deadline):
    snapshot = state / SNAPSHOT
    for attempt in range(2):
        with _locked_config(path, state, marker, read=True, deadline=deadline) as (locked, _):
            if attempt and not locked:
                raise ConfigSyncError("tunables lock disappeared during read")
            try:
                (_, before), epoch = _read_epoch(marker)
            except (ConfigError, OSError):
                raise ConfigSyncError("cannot safely read tunables reset epoch") from None
            notes = []
            result = _load(target, path, snapshot, epoch, notes)
            if not locked:
                # A first editor always creates its lock before changing the
                # source. Discard the speculative read before publishing it.
                after = _entry(marker)
                if (_entry(path.parent / LOCK) or (before is None) != (after is None)
                        or (before and not os.path.samestat(before, after))):
                    continue
            warnings.extend(notes)
            status, _, raw = result
            if raw is not None and (status == "loaded" or epoch is None):
                _refresh_snapshot(target, path, snapshot, raw, epoch, warnings)
            return result


def load_config(target: str, state_dir=None, *, deadline=None) -> dict:
    warnings = []
    path = config_path(target, warnings)
    state = _state_dir(target, warnings)
    if state_dir is not None:
        state = Path(state_dir).expanduser().absolute()
    marker = _epoch_path(target, path)
    try:
        _check_paths(path, state, marker)
        # A never-configured installation needs no writes. Check the source
        # lock last: an editor always creates it before making any change.
        if not any(map(_entry, (path, state / SNAPSHOT, marker, path.parent / LOCK))):
            status, fields, raw = "default", {}, None
        else:
            status, fields, raw = _read_consistent(target, path, state, marker, warnings, deadline)
    except (TimeoutError, ConfigSyncError):
        raise
    except PermissionError:
        raise ConfigSyncError("cannot safely inspect tunables metadata") from None
    except (OSError, ConfigError) as exc:
        # An unlocked retry could expose an edit still awaiting its audit record.
        issue = str(exc) if isinstance(exc, ConfigError) else "guard metadata unavailable"
        warnings.append(f"tunables rejected ({issue}); using defaults")
        status, fields, raw = "rejected", {}, None
    values = {**DEFAULTS[target], **fields}
    sources = dict.fromkeys(values, "default")
    sources.update(dict.fromkeys(fields, "snapshot" if status == "degraded" else "json"))
    _apply_env(target, values, sources, warnings)
    values["tunables"] = {
        "version": 1,
        "state": status,
        "path": str(path),
        "revision": "sha256:" + hashlib.sha256(raw).hexdigest() if raw is not None else None,
        "sources": sources,
        "warnings": warnings,
    }
    return values


def _safe_reason(reason: str) -> str:
    # Avoid retaining part of a multi-word, quoted, or multiline credential.
    if re.search(
        r"(?i)password|passwd|passphrase|\bpwd\b|secret|token|(?:api|access)[-_ ]?key|authorization|cookie|"
        r"credentials?|session(?:[-_ ]?id)?|bearer|basic\s+|private[-_ ]?key|://[^/\s]*@|sk-|gh[pousr]_|github_pat_|"
        r"[a-z0-9_+/=-]{32,}|密[码钥]|口令|凭证",
        reason,
    ):
        return "[REDACTED]"
    return " ".join(reason.split())[:256]


def _remove(path, expected):
    if expected is None:
        return
    with _directory(path.parent) as parent:
        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        _check_file(current)
        if (not os.path.samestat(current, expected) or current.st_ctime_ns != expected.st_ctime_ns
                or current.st_size != expected.st_size):
            raise ConfigError("file changed before reset")
        os.unlink(path.name, dir_fd=parent)
        os.fsync(parent)


def _restore(path, previous, written, *, snapshot):
    raw, info = previous
    current, current_info = _read_optional(path, snapshot=snapshot)
    # A no-op set can still have changed the file's mode from 0644 to 0600.
    if current == raw and (raw is None or stat.S_IMODE(current_info.st_mode) == stat.S_IMODE(info.st_mode)):
        return
    if current != written:
        raise ConfigError("concurrent change during rollback")
    if raw is None:
        _remove(path, current_info)
    else:
        _atomic(path, raw, mode=stat.S_IMODE(info.st_mode) & 0o777)


def _commit(log, line, edits):
    """Both locks are held. Roll back data and any short audit append on failure."""
    length = os.fstat(log).st_size
    attempted = []
    stage = "update"
    try:
        for path, previous, data, snapshot, mode in edits:
            attempted.append((path, previous, data, snapshot))
            if data is None:
                _remove(path, previous[1])
            else:
                _atomic(path, data, mode=mode)
                check, _ = _read_optional(path, snapshot=snapshot)
                if check != data:
                    raise ConfigError("readback verification failed")
        stage = "audit"
        if os.write(log, line) != len(line):
            raise ConfigError("incomplete audit write")
        os.fsync(log)
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        incomplete = False
        for path, previous, data, snapshot in reversed(attempted):
            try:
                _restore(path, previous, data, snapshot=snapshot)
            except (OSError, ValueError, RuntimeError):
                incomplete = True
        try:
            if os.fstat(log).st_size != length:
                os.ftruncate(log, length)
                os.fsync(log)
        except (OSError, ValueError, RuntimeError):
            incomplete = True
        if incomplete:
            raise TransactionError("partial_commit", f"{stage} failed; rollback incomplete") from exc
        raise TransactionError("rolled_back", f"{stage} failed; changes rolled back") from exc


def update_config(target: str, changes: dict, *, reset=False, reason=""):
    """Merge persisted fields only. Never promote an ENV override to disk."""
    warnings = []
    path, state = config_path(target, warnings), _state_dir(target, warnings)
    if warnings:
        raise ConfigError(warnings[0])
    snapshot = state / SNAPSHOT
    audit = state / AUDIT
    marker = _epoch_path(target, path)
    _check_paths(path, state, marker)
    if not reset and not changes:
        raise ConfigError("set requires at least one field")
    with _locked_config(path, state, marker) as (_, mode):
        previous_epoch, epoch = _read_epoch(marker)
        original = _read_optional(path)
        saved = _read_optional(snapshot, snapshot=True)
        raw = original[0]
        namespace = target.replace("-", "_")
        before = {}
        if raw is not None:
            try:
                before = _parse(target, raw)
            except ConfigError as exc:
                if reset:
                    raise ConfigError(f"reset refused: expected a valid {namespace} configuration") from exc
                raise
        matching_snapshot = False
        if saved[0] is not None and (reset or raw is None):
            try:
                fields, _ = _snapshot_document(target, path, saved[0], epoch)
            except SnapshotMismatch:
                pass  # Never merge or remove an unrelated snapshot.
            else:
                matching_snapshot = True
                if raw is None:
                    before = fields
        edits = []
        if reset or epoch is None:
            epoch = secrets.token_hex(16)
        if reset or previous_epoch[1] is None or stat.S_IMODE(previous_epoch[1].st_mode) != mode:
            edits.append((marker, previous_epoch, _encode(epoch), False, mode))
        if reset:
            after = {}
            edits.append((path, original, None, False, None))
            if matching_snapshot:
                edits.append((snapshot, saved, None, True, None))
        else:
            after = {**before, **changes}
            validate_fields(target, after)
            data = _encode({"version": 1, namespace: after})
            # Preserve an explicitly shared document, never publish private values.
            shared = original[1] is not None and stat.S_IMODE(original[1].st_mode) == 0o644
            edits.append((path, original, data, False, mode if shared else 0o600))
            edits.append((snapshot, saved, _snapshot_bytes(target, path, data, epoch), True, 0o600))
        diff = {
            key: {"before": before.get(key), "after": after.get(key)}
            for key in before.keys() | after.keys()
            if before.get(key) != after.get(key)
        }
        line = _encode({"ts": time.time(), "target": target, "action": "reset" if reset else "set",
                        "diff": diff, "reason": _safe_reason(reason)})
        with _append_fd(audit) as log:
            _commit(log, line, edits)
