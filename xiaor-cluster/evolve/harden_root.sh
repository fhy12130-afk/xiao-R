#!/usr/bin/env bash
# Run a verified copy of this installer from a root-controlled location on Linux.
# Stage the complete trusted source bundle there; --source may include site policy.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
if (( EUID != 0 )); then
    echo 'Run manually as root with sudo bash harden_root.sh [XIAOR_HOME] [--source DIR] [--allow-user-parent] [--with-evolver-user] [--unlock]' >&2
    exit 1
fi
home_dir=${XIAOR_HOME:-}
if [[ -z "$home_dir" ]]; then
    user_home=$HOME
    if [[ -n "${SUDO_USER:-}" ]]; then user_home=$(getent passwd "$SUDO_USER" | cut -d: -f6); fi
    home_dir=${user_home:?}/.xiaor
fi
source_dir=${XIAOR_HARDEN_SOURCE:-}
unlock=0
split=0
allow_user_parent=0
positional=0
while (( $# )); do
    case "$1" in
        --unlock) unlock=1 ;;
        --with-evolver-user) split=1 ;;
        --allow-user-parent) allow_user_parent=1 ;;
        --source) shift; source_dir=${1:?missing trusted source directory} ;;
        -*) echo "Unknown option: $1" >&2; exit 2 ;;
        *) (( positional == 0 )) || exit 2; home_dir=$1; positional=1 ;;
    esac
    shift
done
router=$home_dir/router
python3 -IB - "$router" "$source_dir" "$unlock" "$allow_user_parent" <<'PYINSTALL'
import array
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

FS_IOC_GETFLAGS = 0x80086601
FS_IOC_SETFLAGS = 0x40086602
FS_IMMUTABLE_FL = 0x00000010


def trusted_directory(path):
    """Require a stable namespace. A root-owned sticky ancestor may host a private directory."""
    for directory in reversed((path, *path.parents)):
        info = directory.lstat()
        sticky_ancestor = directory != path and bool(info.st_mode & stat.S_ISVTX)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or (info.st_mode & 0o022 and not sticky_ancestor)):
            raise ValueError(f"root-controlled, symlink-free directory required: {directory}")


def symlink_free_directory(path):
    """Require every ancestor to be a real directory (no symlinks), allowing user-owned mounts."""
    non_root = []
    for directory in reversed((path, *path.parents)):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"symlink-free real directory required: {directory}")
        if info.st_uid != 0:
            non_root.append(str(directory))
    return non_root


def open_tree_fd(root_fd, relative, *, is_dir):
    flags = os.O_RDONLY | os.O_NOFOLLOW
    if is_dir:
        flags |= os.O_DIRECTORY
    if relative == Path("."):
        return os.dup(root_fd)
    cur = os.dup(root_fd)
    parts = relative.parts
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
            os.close(cur)
            cur = nxt
        leaf = os.open(parts[-1], flags, dir_fd=cur)
        os.close(cur)
        return leaf
    except BaseException:
        os.close(cur)
        raise


def fd_get_immutable(fd):
    buf = array.array("L", [0])
    fcntl.ioctl(fd, FS_IOC_GETFLAGS, buf, True)
    return bool(buf[0] & FS_IMMUTABLE_FL)


def fd_set_immutable(fd, value):
    info = os.fstat(fd)
    if info.st_uid != 0:
        raise ValueError("refusing to toggle immutable flag on non-root inode")
    buf = array.array("L", [0])
    fcntl.ioctl(fd, FS_IOC_GETFLAGS, buf, True)
    new_val = (buf[0] | FS_IMMUTABLE_FL) if value else (buf[0] & ~FS_IMMUTABLE_FL)
    if new_val != buf[0]:
        buf[0] = new_val
        fcntl.ioctl(fd, FS_IOC_SETFLAGS, buf, True)


def _walk_fd_inventory(root_fd):
    """Walk an already-opened directory fd without following symlinks or escaping root_fd."""
    entries = {Path("."): (True, "", 0o755)}
    def visit(dir_fd, rel_dir):
        st = os.fstat(dir_fd)
        if st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError(f"untrusted owner or writable directory: {rel_dir}")
        for name in os.listdir(dir_fd):
            rel = rel_dir / name if rel_dir != Path(".") else Path(name)
            info = os.lstat(name, dir_fd=dir_fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError(f"untrusted owner or writable entry: {rel}")
            if stat.S_ISDIR(info.st_mode):
                entries[rel] = (True, "", 0o755)
                sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
                try:
                    visit(sub, rel)
                finally:
                    os.close(sub)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
                try:
                    fst = os.fstat(fd)
                    if fst.st_uid != 0 or not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                        raise ValueError(f"entry changed while reading: {rel}")
                    with os.fdopen(os.dup(fd), "rb") as handle:
                        head = handle.read(2)
                        is_script = head == b"#!"
                        digest = hashlib.sha256(head)
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                    mode = 0o755 if is_script or rel.suffix in {".py", ".sh"} else 0o644
                    entries[rel] = (False, digest.hexdigest(), mode)
                finally:
                    os.close(fd)
            else:
                raise ValueError(f"refusing link or special file: {rel}")
    visit(root_fd, Path("."))
    return entries


def inventory(root):
    trusted_directory(root)
    entries = {Path("."): (True, "", 0o755)}
    def onerror(err):
        raise err
    for directory, dirs, files in os.walk(root, onerror=onerror):
        for name in dirs + files:
            path = Path(directory) / name
            info = path.lstat()
            relative = path.relative_to(root)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError(f"untrusted owner or writable source: {relative}")
            if stat.S_ISDIR(info.st_mode):
                entries[relative] = (True, "", 0o755)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"refusing link or special file: {relative}")
            with path.open("rb") as handle:
                is_script = handle.read(2) == b"#!"
                handle.seek(0)
                digest = hashlib.sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            mode = 0o755 if is_script or path.suffix in {".py", ".sh"} else 0o644
            entries[relative] = (False, digest.hexdigest(), mode)
    if len(entries) == 1:
        raise ValueError("empty source; provide the complete protected bundle with --source DIR")
    return entries


def sync_path(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validated_copy(source, stage, entries):
    stage.mkdir(mode=0o700)
    for relative, (directory, _, _) in entries.items():
        path = stage / relative
        if directory:
            path.mkdir(exist_ok=True)
        else:
            shutil.copyfile(source / relative, path, follow_symlinks=False)
            if path.suffix == ".json":
                json.loads(path.read_bytes())
            elif path.suffix == ".py":
                compile(path.read_bytes(), relative.as_posix(), "exec", dont_inherit=True)
            elif path.suffix == ".sh":
                subprocess.run(["/bin/bash", "--noprofile", "--norc", "-n", path], check=True,
                               cwd=stage, env={"PATH": os.defpath, "HOME": str(stage)})
    # No other account has ever had access to these inodes. Recover only the
    # approved content/modes, never inherited ownership, ACLs or set-ID bits.
    for relative, (_, _, mode) in entries.items():
        path = stage / relative
        for attr in os.listxattr(path):
            if attr in {"system.posix_acl_default", "system.posix_acl_access"}:
                os.removexattr(path, attr)
        os.chown(path, 0, 0)
        os.chmod(path, mode)
    verify_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _walk_fd_inventory(verify_fd) != entries:
            raise ValueError("staged content failed source digest verification")
    finally:
        os.close(verify_fd)
    for relative in sorted(entries, key=lambda p: len(p.parts), reverse=True):
        sync_path(stage / relative)
    sync_path(stage.parent)


def immutable(path):
    output = subprocess.check_output(["lsattr", "-d", path], text=True)
    return "i" in output.split(maxsplit=1)[0]


def flag(path, value):
    subprocess.run(["chattr", "+i" if value else "-i", path], check=True)


def exchange_at(left_fd, left_name, right_fd, right_name):
    # renameat2(RENAME_EXCHANGE) keeps protected continuously addressable.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise RuntimeError("Linux renameat2(RENAME_EXCHANGE) is required")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(left_fd, os.fsencode(left_name), right_fd, os.fsencode(right_name), 2) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _set_tree_immutable(root_fd, entries, value):
    order = sorted(entries, key=lambda p: len(p.parts), reverse=value)
    toggled = []
    try:
        for relative in order:
            is_dir = entries[relative][0]
            fd = open_tree_fd(root_fd, relative, is_dir=is_dir)
            try:
                if fd_get_immutable(fd) != value:
                    fd_set_immutable(fd, value)
                    toggled.append((relative, is_dir))
            finally:
                os.close(fd)
    except BaseException:
        for relative, is_dir in reversed(toggled):
            try:
                fd = open_tree_fd(root_fd, relative, is_dir=is_dir)
                try:
                    fd_set_immutable(fd, not value)
                finally:
                    os.close(fd)
            except OSError:
                pass
        raise


def run(router_arg, source_arg, unlock, allow_user_parent):
    if sys.platform != "linux":
        raise ValueError("installation requires Linux chattr and renameat2")
    router = Path(os.path.abspath(router_arg))
    non_root_ancestors = []
    if allow_user_parent:
        non_root_ancestors = symlink_free_directory(router)
    else:
        trusted_directory(router)
    dest = router / "protected"
    lock = os.open(router, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dest_info = os.lstat("protected", dir_fd=lock)
        if not stat.S_ISDIR(dest_info.st_mode):
            raise ValueError("expected an existing real router/protected directory")
        dest_fd = os.open("protected", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=lock)
        try:
            if unlock:
                entries = _walk_fd_inventory(dest_fd)
                _set_tree_immutable(dest_fd, entries, False)
                print("Immutable flags cleared.")
                return
            source = Path(os.path.abspath(source_arg)) if source_arg else dest
            entries = inventory(source)
            # An immutable previously installed tree can be verified in place.
            if fd_get_immutable(dest_fd):
                if _walk_fd_inventory(dest_fd) != entries:
                    raise ValueError("protected bundle differs; unlock it before maintenance")
                for rel, (is_dir, _, mode) in entries.items():
                    efd = open_tree_fd(dest_fd, rel, is_dir=is_dir)
                    try:
                        info = os.fstat(efd)
                        if not fd_get_immutable(efd) or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != mode:
                            raise ValueError("incomplete previous install; unlock before maintenance")
                    finally:
                        os.close(efd)
                print("Protected bundle already verified.")
                return
        finally:
            os.close(dest_fd)

        private = Path(tempfile.mkdtemp(prefix=".protected-install-", dir=router))
        os.chown(private, 0, 0)
        os.chmod(private, 0o700)
        private_fd = os.open(private.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=lock)
        stage = private / "bundle"
        exchanged = False
        try:
            validated_copy(source, stage, entries)
            stage_fd = os.open("bundle", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=private_fd)
            try:
                # Seal the newly staged root-owned inodes BEFORE exposing them into a user-owned parent,
                # eliminating any post-exchange rename/tamper window on individual files.
                # Note: renameat2 refuses moving an immutable directory itself, so seal children first,
                # exchange the directories atomically, then immediately seal the exposed root directory fd.
                child_entries = {k: v for k, v in entries.items() if k != Path(".")}
                _set_tree_immutable(stage_fd, child_entries, True)
                exchange_at(private_fd, "bundle", lock, "protected")
                exchanged = True
                try:
                    fd_set_immutable(stage_fd, True)
                    os.fsync(stage_fd)
                    os.fsync(private_fd)
                    os.fsync(lock)
                except BaseException:
                    try:
                        fd_set_immutable(stage_fd, False)
                    except OSError:
                        pass
                    exchange_at(private_fd, "bundle", lock, "protected")
                    exchanged = False
                    _set_tree_immutable(stage_fd, child_entries, False)
                    raise
            finally:
                os.close(stage_fd)
            print(f"Protected bundle installed. Old directory quarantined at {stage}")
            if non_root_ancestors:
                print(
                    "Note: protected/ and all files inside are root-owned and immutable (+i), "
                    f"while ancestor(s) {', '.join(non_root_ancestors)} remain user-owned. "
                    "For full parent-rename immunity, move protected scripts under a root-owned path (e.g. /opt or /etc)."
                )
        finally:
            os.close(private_fd)
            if not exchanged:
                shutil.rmtree(private)
    finally:
        os.close(lock)


try:
    run(sys.argv[1], sys.argv[2], sys.argv[3] == "1", sys.argv[4] == "1")
except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, SyntaxError) as error:
    sys.exit(f"Protected installation failed: {error}")
PYINSTALL
if (( unlock )); then exit 0; fi
if (( split )); then
    printf 'Router directory: %q\n' "$router"
    cat <<'PLAN'
Separate-account installation on Linux (administrator-run, with the acl tools).
Set ROUTER to the printed path and ROUTER_USER to the service account. All ancestor
directories must be root-controlled. Stop the router and publisher before setup or
maintenance. Use these directory-creation commands on a fresh root-owned router;
for an existing install, migrate its verified data into freshly created directories
under the respective service identities. Keep the old tree for recovery.

  id xiaor-evolver >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin xiaor-evolver
  # Check each destination is absent before initializing ownership.
  for name in releases core-repo evolve skills state; do
      test ! -e "$ROUTER/$name" && test ! -L "$ROUTER/$name" || exit 1
  done
  install -d -o xiaor-evolver -g root -m 0755 "$ROUTER/releases" "$ROUTER/evolve" "$ROUTER/skills"
  install -d -o xiaor-evolver -g root -m 0750 "$ROUTER/evolve/inbox" "$ROUTER/skills/_draft"
  install -d -o "$ROUTER_USER" -g root -m 0700 "$ROUTER/state"
  setfacl -m "u:$ROUTER_USER:rwx" "$ROUTER/evolve/inbox" "$ROUTER/skills/_draft"
  setfacl -m u:xiaor-evolver:rwx "$ROUTER"

Initialize the release store as xiaor-evolver so it owns core-repo and can replace
current/lkg. Supply baseline code with read/traverse permissions for the router.
Verify both service identities can read current and that only the publisher can
replace the links and write releases. Configure access for the publisher to read
router-produced heartbeat/logs and to restart the router user's services. The user
units target one user manager until the administrator wires separate identities.

For every later --unlock, update or hardening verification, stop both writers and
temporarily remove the publisher's write ACL on the root-owned router directory:

  setfacl -x u:xiaor-evolver "$ROUTER"
  chmod go-w "$ROUTER"

Run the privileged maintenance command with the original trusted source, verify
the result, then restore the publisher ACL and restart the writers:

  setfacl -m u:xiaor-evolver:rwx "$ROUTER"

Publisher state and proposals use private atomic files (0600). Have a publisher
service accept submissions, return status and perform authenticated freeze/ack
requests, or have the submitting owner grant the reader ACL on the temporary
inode before publishing each file. Default ACLs alone are masked by mode 0600.

PLAN
fi
