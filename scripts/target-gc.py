#!/usr/bin/env python3
"""Keep Hex's Cargo target/ directory below a soft size threshold.

WHY
---
Cargo has no native size limit for target/ and never removes stale artefacts:
every feature combination, profile, target triple and rustc version leaves its
outputs behind. [profile.dev] in Cargo.toml keeps debug info small (line tables
only, none for dependencies); this bounds the total by evicting the oldest
untouched files whenever the directory grows past the threshold.

HONEST LIMITS
-------------
This is a post-build soft threshold, not a hard cap DURING a build: a single
cargo invocation can still write past the limit while it runs, and the next GC
run brings it back below. Files whose mtime is younger than --min-age-days are
never evicted, so an immediate follow-up run can still be above the threshold.
There is no stable native Cargo knob for a hard build-time cap.

HARDLINK ACCOUNTING
-------------------
Storage is accounted per (device, inode), never per path: one inode's bytes
are counted once in the target total and can be freed at most once. Whole
inode groups are evicted together, and only when st_nlink equals the number of
links inside target/ (no external links); mtime, inode and nlink are
revalidated on an fd held across unlink and via lstat on the path right
before unlink (O_NOFOLLOW | O_NONBLOCK on POSIX; CreateFileW with
FILE_SHARE_DELETE | FILE_FLAG_OPEN_REPARSE_POINT + msvcrt.open_osfhandle
on Windows), and freed bytes are claimed only when fstat(fd).st_nlink
reaches the expected count afterwards. Externally linked groups are left
alone and reported as still occupying space.

SAFETY (fail-closed)
--------------------
- The resolved target must be a real (non-symlinked) directory carrying Cargo's
  CACHEDIR.TAG signature and a debug/ or release/ directory; it must not be
  the checkout root or an ancestor of it, compared by directory identity so a
  case-variant spelling on a case-insensitive filesystem cannot disguise it.
  This accepts custom CARGO_TARGET_DIR values while refusing arbitrary data
  directories and symlinked roots.
- Only regular files whose every link's mtime is at least --min-age-days old
  are evicted, oldest mtime first, whole inode groups only. Cargo rebuilds
  missing artefacts or incremental pieces.
- A .target-gc.lock file created with O_EXCL prevents overlapping GC runs;
  an existing lock is never reclaimed automatically (manual recovery only).
  Release compares the lock inode with fstat, closing the fd before unlink on
  Windows (its CRT fd lacks FILE_SHARE_DELETE).
- If any cargo/rustc/rustup process is running, or the platform process list
  (`ps` on Unix, `tasklist` on Windows) is unavailable/fails, GC refuses to
  delete anything.
- On POSIX, traversal and unlinks are anchored to directory fds opened from the
  target root with `O_DIRECTORY | O_NOFOLLOW`, and empty directories are never
  pruned. A same-UID process can still rename an already-open scanned directory
  to a path outside target/; the anchored unlink then removes the scanned inode
  at its moved location (never an unrelated inode, no privilege escalation).
  Platforms without `dir_fd` fall back to best-effort lstat with a wider
  same-UID parent-swap race.
- --dry-run changes nothing.

USAGE
-----
  scripts/target-gc.py [--max-gb N] [--min-age-days N] [--dry-run]
                       [--target-dir DIR]
Defaults: max from $TARGET_GC_MAX_GB or 5 GiB, target from $CARGO_TARGET_DIR
or <repo>/target next to this script's parent directory.
Both --max-gb and --min-age-days must be finite and >= 0.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import io
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import time

GIB = 1024 ** 3
DEFAULT_MAX_GB = 5.0
DEFAULT_MIN_AGE_DAYS = 1.0
LOCK_NAME = ".target-gc.lock"
CACHEDIR_SIGNATURE = "8a477f597d28d172789f06886806bc55"
CARGO_PROFILES = ("debug", "release")
PROTECTED_FILES = frozenset({".git", "Cargo.toml", "CACHEDIR.TAG", ".rustc_info.json", LOCK_NAME})
BUILD_COMMANDS = frozenset({"cargo", "rustc", "cargo-nextest", "rustdoc", "rustup"})
WINDOWS_BUILD_COMMANDS = frozenset({name + ".exe" for name in BUILD_COMMANDS})
EXEC_WRAPPERS = frozenset({"env", "nice", "nohup", "time", "sudo", "xcrun", "ionice", "taskset"})
NON_BUILD_COMMANDS = frozenset({
    "python", "python3", "bash", "sh", "zsh", "fish", "dash", "git", "node",
    "bun", "deno", "ruby", "perl", "php", "java", "dotnet", "swift", "make",
    "cmake", "ninja", "rsync", "scp", "ssh", "curl", "wget", "cat", "grep",
    "sed", "awk", "less", "more", "head", "tail", "vim", "nvim", "tmux",
    "screen", "ps", "top", "find", "ls", "cp", "mv", "rm", "mkdir",
})
MAX_PATH_JOIN = 16

# Windows CreateFileW constants (stdlib ctypes, no external dependencies).
WIN_SHARE_READ = 0x00000001
WIN_SHARE_WRITE = 0x00000002
WIN_SHARE_DELETE = 0x00000004
WIN_FILE_READ_ATTRIBUTES = 0x00000080
WIN_OPEN_EXISTING = 3
WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400


def log(msg: str) -> None:
    print(f"[{time.strftime('%F %T')}] target-gc: {msg}", flush=True)


@dataclass(frozen=True)
class InodeGroup:
    key: tuple[int, int]
    size: int
    mtime: float  # newest mtime among all links inside target
    paths: tuple[str, ...]
    nlink: int

    @property
    def exclusive(self) -> bool:
        """True when every link to this inode is inside target/."""
        return self.nlink == len(self.paths)


@dataclass(frozen=True)
class GCResult:
    total_bytes: int
    freed_bytes: int
    removed_files: int
    skipped_external: int = 0

    @property
    def remaining_bytes(self) -> int:
        return self.total_bytes - self.freed_bytes


def is_cargo_target_dir(root: str) -> bool:
    """Require Cargo's real, non-symlinked cache marker plus a profile directory."""
    tag = os.path.join(root, "CACHEDIR.TAG")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        lst = os.lstat(tag)
        if not stat.S_ISREG(lst.st_mode):
            return False
        fd = os.open(tag, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                return False
            with os.fdopen(fd, encoding="utf-8") as handle:
                fd = -1
                if handle.readline().strip() != f"Signature: {CACHEDIR_SIGNATURE}":
                    return False
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, UnicodeError):
        return False
    for profile in CARGO_PROFILES:
        try:
            if stat.S_ISDIR(os.lstat(os.path.join(root, profile)).st_mode):
                return True
        except OSError:
            continue
    return False


def _directory_identity(path: str) -> tuple[int, int] | None:
    """(device, inode) for a directory path, or None when it cannot be read.

    Spelling is not identity: on a case-insensitive filesystem the same
    directory answers to a differently-cased path whose string still differs
    after realpath, and a symlinked ancestor resolves to a canonical spelling
    that need not match the checkout's. Zero inodes (some Windows volumes)
    carry no identity, so they read as unavailable rather than equal.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not st.st_ino:
        return None
    return (st.st_dev, st.st_ino)


def is_safe_target(target: str, repo_root: str) -> bool:
    """Fail-closed: only real, non-reparse Cargo output directories."""
    target_abs = os.path.abspath(target)
    if is_reparse_or_link(target_abs):
        return False  # never traverse a symlinked or junction root
    root_real = os.path.realpath(repo_root)
    target_real = os.path.realpath(target_abs)
    # The checkout root and its ancestors are refused by directory identity,
    # not spelling, so a case-variant alias on a case-insensitive filesystem
    # (or a canonical path through a symlinked ancestor) cannot disguise the
    # checkout as a cargo target containing it. An ancestor whose identity
    # cannot be read refuses the run: separation must be provable.
    target_id = _directory_identity(target_real)
    if target_id is None:
        return False
    current = root_real
    while True:
        current_id = _directory_identity(current)
        if current_id is None:
            return False
        if current_id == target_id:
            return False  # the checkout root or one of its ancestors
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    try:
        if os.path.commonpath([target_real, root_real]) == target_real:
            return False  # ancestor spelled identically (e.g. a bind mount)
    except ValueError:  # different drives on Windows
        pass
    try:
        st = os.lstat(target_real)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or os.path.islink(os.path.join(target_real, LOCK_NAME)):
        return False
    return is_cargo_target_dir(target_real)


def is_reparse_or_link(path: str, st: os.stat_result | None = None) -> bool:
    """True for symlinks and Windows junctions/reparse points (or on lstat error)."""
    if os.path.islink(path):
        return True
    if os.name == "nt":
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
        try:
            lst = st if st is not None else os.lstat(path)
        except OSError:
            return True  # fail closed
        return bool(getattr(lst, "st_file_attributes", 0) & WIN_FILE_ATTRIBUTE_REPARSE_POINT)
    return False


def collect_groups(root: str) -> tuple[list[InodeGroup], int]:
    """Group regular files by (device, inode); return (groups, total_bytes).

    total_bytes counts each inode's storage once, even with multiple hardlinks
    inside root, matching what the filesystem actually stores. os.walk follows
    Windows junctions even with followlinks=False, so reparse dirs are pruned.
    """
    links: dict[tuple[int, int], list[tuple[float, str]]] = {}
    info: dict[tuple[int, int], tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames
            if d != ".git" and not is_reparse_or_link(os.path.join(dirpath, d))
        ]
        for name in filenames:
            if name in PROTECTED_FILES:
                continue
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if is_reparse_or_link(path, st) or not stat.S_ISREG(st.st_mode):
                continue
            key = (st.st_dev, st.st_ino)
            links.setdefault(key, []).append((st.st_mtime, path))
            info[key] = (st.st_size, st.st_nlink)

    groups = [
        InodeGroup(
            key=key,
            size=info[key][0],
            mtime=max(mtime for mtime, _ in entries),
            paths=tuple(sorted(path for _, path in entries)),
            nlink=info[key][1],
        )
        for key, entries in links.items()
    ]
    groups.sort(key=lambda g: (g.mtime, g.paths))
    return groups, sum(g.size for g in groups)


def choose_evictions(
    groups: list[InodeGroup],
    total_bytes: int,
    max_bytes: int,
    now: float,
    min_age_s: float,
) -> tuple[list[InodeGroup], int]:
    """Pick whole old exclusive inode groups, oldest first, until under max_bytes.

    Returns (chosen, skipped_external). Groups sorted oldest-first mean we can
    stop as soon as a group is too recent: all later groups are newer too.
    """
    remaining = total_bytes
    chosen: list[InodeGroup] = []
    skipped_external = 0
    for group in groups:
        if remaining <= max_bytes:
            break
        if now - group.mtime < min_age_s:
            break
        if not group.exclusive:
            skipped_external += 1
            continue
        chosen.append(group)
        remaining -= group.size
    return chosen, skipped_external


def is_build_process(args: str) -> bool:
    """Detect cargo/rustc/rustup in the leading command; fail closed on wrappers.

    Handles quoted args via shlex and unquoted absolute executable paths
    containing spaces by joining up to MAX_PATH_JOIN leading tokens, stopping
    at known non-build executables so later arguments (`python3 script.py cargo`)
    are never scanned. Once a recognized exec wrapper is seen, any ambiguous
    option or command prefix fails closed (treats the process as a build)
    rather than parsing arbitrary later arguments.
    """
    try:
        tokens = shlex.split(args)
    except ValueError:  # unbalanced quotes: fail closed
        return True
    index = 0
    saw_wrapper = False
    while index < len(tokens):
        token = tokens[index]
        base = os.path.basename(token)
        if base in BUILD_COMMANDS:
            return True
        if base in EXEC_WRAPPERS:
            saw_wrapper = True
            index += 1
            continue
        if "=" in token and not token.startswith("-"):
            index += 1
            continue
        if os.path.isabs(token):
            joined = token
            for extra in tokens[index + 1:index + MAX_PATH_JOIN]:
                if os.path.basename(joined) in NON_BUILD_COMMANDS:
                    break  # reached a non-build executable; never scan later args
                if extra.startswith("-"):
                    break
                candidate = joined + " " + extra
                cand_base = os.path.basename(candidate)
                if cand_base in BUILD_COMMANDS:
                    return True
                if cand_base in EXEC_WRAPPERS:
                    saw_wrapper = True
                elif cand_base in NON_BUILD_COMMANDS:
                    break
                joined = candidate
        return saw_wrapper  # ambiguous wrapper prefix fails closed
    return saw_wrapper


def windows_build_running(tasklist_output: str) -> bool:
    """Detect cargo.exe/rustc.exe/... image names in tasklist CSV rows."""
    try:
        rows = csv.reader(io.StringIO(tasklist_output), strict=True)
        for row in rows:
            if not row:
                continue
            image = os.path.basename(row[0].strip()).lower()
            if image in WINDOWS_BUILD_COMMANDS:
                return True
    except csv.Error:
        return True  # fail closed on unparsable process list
    return False


def build_running(process_output: str, *, windows: bool | None = None) -> bool:
    """Conservative guard: any cargo/rustc/rustup process means no GC this run.

    On Windows, parses `tasklist /FO CSV /NH` image names. On Unix, uses
    `ps -axo pid=,args=` so there is no truncated comm column at all.
    """
    if (os.name == "nt") if windows is None else windows:
        return windows_build_running(process_output)
    for line in process_output.splitlines():
        match = re.match(r"^\s*(\d+)\s+(.+?)\s*$", line)
        if match and is_build_process(match.group(2).strip()):
            return True
    return False


def read_windows_tasklist() -> str | None:
    """Return tasklist CSV output, or None when the guard cannot be verified."""
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def read_build_ps() -> str | None:
    """Return ps output, or None when the build guard cannot be verified."""
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,args="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None  # fail closed: never delete without checking processes
    if result.returncode != 0:
        return None
    return result.stdout


def read_process_list() -> str | None:
    """Platform process list, or None when the build guard cannot be verified."""
    return read_windows_tasklist() if os.name == "nt" else read_build_ps()


def lock_path_for(target_abs: str) -> str:
    return os.path.join(target_abs, LOCK_NAME)


def acquire_lock(target_abs: str, log_fn=log, *, windows: bool | None = None) -> int | None:
    """Return an open lock fd, or None when locking is blocked.

    No automatic stale-lock reclamation: a crashed run leaves .target-gc.lock
    behind and requires manual removal after confirming no GC is active.
    Any OSError (including permission/read-only failures) fails closed.
    """
    lock_path = lock_path_for(target_abs)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        log_fn(
            f"lock {lock_path} exists — skipping (if no GC is running, "
            "remove it manually to recover from a crashed run)"
        )
        return None
    except OSError as exc:
        log_fn(f"cannot create lock {lock_path}: {exc} — refusing to delete")
        return None
    try:
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError as exc:
        release_lock(fd, target_abs, windows=windows)  # remove the lock inode we just created
        log_fn(f"cannot write lock {lock_path}: {exc} — refusing to delete")
        return None
    return fd


def release_lock(fd: int, target_abs: str, *, windows: bool | None = None) -> None:
    """Only unlink the regular lock file we created, never a replacement.

    Windows' O_EXCL fd lacks FILE_SHARE_DELETE, so capture its identity with
    fstat, close it before lstat+inode compare+unlink, and keep the held-fd
    sequence on POSIX.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    lock_path = lock_path_for(target_abs)
    ours = None
    try:
        ours = os.fstat(fd)
    except OSError:
        pass
    if is_windows:
        try:
            os.close(fd)
        except OSError:
            pass
        fd = -1
    try:
        if ours is not None:
            current = os.lstat(lock_path)
            if stat.S_ISREG(current.st_mode) and (ours.st_dev, ours.st_ino) == (current.st_dev, current.st_ino):
                os.unlink(lock_path)
    except OSError:
        pass
    finally:
        if fd >= 0:
            os.close(fd)


def open_windows_artifact(path: str, *, ctypes_mod=None, msvcrt_mod=None) -> int | None:
    """Open a Windows artifact with FILE_SHARE_DELETE so os.unlink works while held.

    Uses CreateFileW (FILE_READ_ATTRIBUTES, FILE_SHARE_READ|WRITE|DELETE,
    OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT) and msvcrt.open_osfhandle so
    os.fstat() still exposes st_nlink/st_mtime/st_dev/st_ino. Reparse points
    (symlinks/junctions) are refused. Returns None on any failure; on success
    the CRT fd owns the handle and os.close(fd) releases it.
    """
    if ctypes_mod is None:
        import ctypes as ctypes_mod
    if msvcrt_mod is None:
        import msvcrt as msvcrt_mod

    class FileTime(ctypes_mod.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes_mod.c_uint32),
            ("dwHighDateTime", ctypes_mod.c_uint32),
        ]

    class ByHandleFileInformation(ctypes_mod.Structure):
        _fields_ = [
            ("dwFileAttributes", ctypes_mod.c_uint32),
            ("ftCreationTime", FileTime),
            ("ftLastAccessTime", FileTime),
            ("ftLastWriteTime", FileTime),
            ("dwVolumeSerialNumber", ctypes_mod.c_uint32),
            ("nFileSizeHigh", ctypes_mod.c_uint32),
            ("nFileSizeLow", ctypes_mod.c_uint32),
            ("nNumberOfLinks", ctypes_mod.c_uint32),
            ("nFileIndexHigh", ctypes_mod.c_uint32),
            ("nFileIndexLow", ctypes_mod.c_uint32),
        ]

    kernel32 = ctypes_mod.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes_mod.c_wchar_p, ctypes_mod.c_uint32, ctypes_mod.c_uint32,
        ctypes_mod.c_void_p, ctypes_mod.c_uint32, ctypes_mod.c_uint32,
        ctypes_mod.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes_mod.c_void_p
    kernel32.GetFileInformationByHandle.argtypes = [
        ctypes_mod.c_void_p, ctypes_mod.POINTER(ByHandleFileInformation),
    ]
    kernel32.GetFileInformationByHandle.restype = ctypes_mod.c_int
    kernel32.CloseHandle.argtypes = [ctypes_mod.c_void_p]
    kernel32.CloseHandle.restype = ctypes_mod.c_int

    share = WIN_SHARE_READ | WIN_SHARE_WRITE | WIN_SHARE_DELETE
    win_path = os.path.abspath(path)
    if os.name == "nt" and not win_path.startswith("\\\\?\\"):
        win_path = (
            "\\\\?\\UNC\\" + win_path[2:] if win_path.startswith("\\\\")
            else "\\\\?\\" + win_path
        )
    handle = kernel32.CreateFileW(
        win_path,
        WIN_FILE_READ_ATTRIBUTES,
        share,
        None,
        WIN_OPEN_EXISTING,
        WIN_FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if not handle or handle == ctypes_mod.c_void_p(-1).value:
        return None
    handed_off = False
    try:
        info = ByHandleFileInformation()
        if not kernel32.GetFileInformationByHandle(handle, ctypes_mod.byref(info)):
            return None
        if info.dwFileAttributes & WIN_FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        fd = msvcrt_mod.open_osfhandle(handle, os.O_RDONLY)
        handed_off = True
        return fd
    except (OSError, ValueError, OverflowError):
        return None
    finally:
        if not handed_off:
            kernel32.CloseHandle(handle)


def supports_dir_fd() -> bool:
    """True when POSIX dir_fd stat/open/unlink can anchor path traversal."""
    return (
        hasattr(os, "O_DIRECTORY")
        and hasattr(os, "supports_dir_fd")
        and hasattr(os, "supports_follow_symlinks")
        and os.stat in os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
        and os.open in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


def open_parent_dir(root_fd: int, parts: tuple[str, ...]) -> int | None:
    """Open a real directory under root_fd via dir_fd, refusing symlinks."""
    fd = root_fd
    owned: list[int] = []
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        for part in parts:
            st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode):
                return None
            nxt = os.open(part, flags, dir_fd=fd)
            owned.append(nxt)
            fd = nxt
        owned.clear()  # ownership transferred to caller (may be root_fd)
        return fd
    except OSError:
        return None
    finally:
        for owned_fd in owned:
            os.close(owned_fd)


def evict_group(
    group: InodeGroup,
    now: float,
    min_age_s: float,
    log_fn=log,
    *,
    root: str | None = None,
    root_fd: int | None = None,
    windows: bool | None = None,
) -> tuple[bool, int]:
    """Remove all links of an exclusive group; return (freed_bytes_claim, removed).

    On POSIX, traversal and unlink are anchored to directory fds opened from
    the validated target root with O_DIRECTORY | O_NOFOLLOW, so a parent
    directory swapped to a symlink cannot redirect the unlink. Holds an fd to
    each inode across unlink (O_NOFOLLOW | O_NONBLOCK where available),
    revalidates the fd and the entry immediately before unlink, and claims
    freed bytes only when fstat(fd).st_nlink reaches the expected count
    afterwards. Residual same-UID race: an already-open scanned directory may
    be renamed outside target/ before unlink, removing the scanned inode at
    its moved location (never an unrelated inode, no privilege escalation).
    Platforms without dir_fd fall back to best-effort lstat with a wider
    same-UID parent-swap race.
    """
    removed = 0
    is_windows = (os.name == "nt") if windows is None else windows
    anchored = root_fd is not None and root is not None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    for index, path in enumerate(group.paths):
        parent_fd: int | None = None
        try:
            if anchored:
                parts = os.path.relpath(path, root).split(os.sep)
                name = parts[-1]
                parent_fd = open_parent_dir(root_fd, tuple(parts[:-1]))
                if parent_fd is None:
                    log_fn(f"WARN: {path} parent changed since scan — skipping inode")
                    return False, removed
                open_kw = {"dir_fd": parent_fd}
                unlink_kw = {"dir_fd": parent_fd}
            else:
                name = path
                open_kw = {}
                unlink_kw = {}
            try:
                if is_windows:
                    fd = open_windows_artifact(path)
                    if fd is None:
                        log_fn(f"WARN: cannot open {path} with delete sharing — skipping inode")
                        return False, removed
                else:
                    fd = os.open(name, flags, **open_kw)
            except OSError as exc:
                log_fn(f"WARN: cannot open {path}: {exc}")
                return False, removed
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != group.key:
                    log_fn(f"WARN: {path} changed since scan — skipping inode")
                    return False, removed
                if now - st.st_mtime < min_age_s:
                    log_fn(f"WARN: {path} mtime became recent — skipping inode")
                    return False, removed
                if st.st_nlink != len(group.paths) - index:
                    log_fn(f"WARN: {path} gained a link outside target/ — skipping inode")
                    return False, removed
                try:
                    if anchored:
                        at_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    else:
                        at_path = os.lstat(name)
                except OSError as exc:
                    log_fn(f"WARN: cannot stat {path}: {exc}")
                    return False, removed
                if (
                    not stat.S_ISREG(at_path.st_mode)
                    or (is_windows and is_reparse_or_link(path, at_path))
                    or (at_path.st_dev, at_path.st_ino) != (st.st_dev, st.st_ino)
                    or at_path.st_mtime != st.st_mtime
                    or at_path.st_nlink != st.st_nlink
                ):
                    log_fn(f"WARN: {path} was replaced after open — skipping inode")
                    return False, removed
                os.unlink(name, **unlink_kw)
                removed += 1
                expected_after = len(group.paths) - index - 1
                if os.fstat(fd).st_nlink != expected_after:
                    log_fn(f"WARN: {path} is still linked after unlink — not claiming freed bytes")
                    return False, removed
            except OSError as exc:
                log_fn(f"WARN: cannot remove {path}: {exc}")
                return False, removed
            finally:
                os.close(fd)
        finally:
            if parent_fd is not None and parent_fd != root_fd:
                os.close(parent_fd)
    return True, removed


def gc(
    target: str,
    max_bytes: int,
    min_age_s: float,
    dry_run: bool,
    *,
    now: float | None = None,
    ps_output: str | None = None,
    windows: bool | None = None,
    log_fn=log,
) -> GCResult:
    """Run one GC pass. Never raises on ordinary cleanup failures."""
    empty = GCResult(0, 0, 0)
    try:
        valid = (
            math.isfinite(max_bytes) and math.isfinite(min_age_s)
            and max_bytes >= 0 and min_age_s >= 0
        )
    except (OverflowError, TypeError):
        valid = False
    if not valid:
        log_fn("refusing invalid threshold or min-age values")
        return empty

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not is_safe_target(target, repo_root):
        log_fn(f"refusing unsafe target dir {os.path.abspath(target)}")
        return empty
    target_real = os.path.realpath(os.path.abspath(target))

    lock_fd = acquire_lock(target_real, log_fn=log_fn, windows=windows)
    if lock_fd is None:
        return empty

    root_fd: int | None = None
    if supports_dir_fd():
        try:
            root_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
            root_fd = os.open(target_real, root_flags)
        except OSError as exc:
            log_fn(f"cannot anchor target root {target_real}: {exc} — refusing to delete")
            release_lock(lock_fd, target_real, windows=windows)
            return GCResult(0, 0, 0)

    try:
        groups, total = collect_groups(target_real)
        npaths = sum(len(g.paths) for g in groups)
        log_fn(
            f"{target_real}: {total / GIB:.2f} GiB in {len(groups)} inodes "
            f"({npaths} paths), limit {max_bytes / GIB:g} GiB, dry_run={dry_run}"
        )
        if total <= max_bytes:
            log_fn("below threshold — nothing to do")
            return GCResult(total, 0, 0)

        ps = read_process_list() if ps_output is None else ps_output
        if ps is None:
            log_fn("cannot inspect running processes — refusing to delete")
            return GCResult(total, 0, 0)
        if build_running(ps, windows=windows):
            log_fn("build process detected or command guard ambiguous — refusing to delete")
            return GCResult(total, 0, 0)

        when = time.time() if now is None else now
        chosen, skipped_external = choose_evictions(
            groups, total, max_bytes, when, min_age_s
        )
        freed = 0
        removed = 0
        for group in chosen:
            if dry_run:
                freed += group.size
                removed += len(group.paths)
                continue
            claimed, count = evict_group(
                group, when, min_age_s, log_fn, root=target_real, root_fd=root_fd,
                windows=windows,
            )
            removed += count
            if claimed:
                freed += group.size  # one inode, counted once

        # Empty directories are intentionally left in place: they use negligible
        # space and path-based rmdir would be unsafe under parent swaps.
        remaining = total - freed
        log_fn(
            f"{'would free' if dry_run else 'freed'} {freed / GIB:.2f} GiB "
            f"({removed} files); remaining ~{remaining / GIB:.2f} GiB"
        )
        if remaining > max_bytes:
            log_fn(
                "note: still above threshold — remaining files are recent, "
                "hardlinked outside target/, or the build is active; rerun later"
            )
        if skipped_external:
            log_fn(f"skipped {skipped_external} inode(s) hardlinked outside target/")
        return GCResult(total, freed, removed, skipped_external)
    finally:
        try:
            if root_fd is not None:
                try:
                    os.close(root_fd)
                except OSError as exc:
                    log_fn(f"WARN: cannot close target root fd: {exc}")
        finally:
            release_lock(lock_fd, target_real, windows=windows)


def nonnegative_float(name: str):
    """argparse type for finite, non-negative numbers (rejects NaN/Inf/negative)."""
    def parse(text: str) -> float:
        try:
            value = float(text)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError(
                f"{name} must be a finite non-negative number, got {text!r}"
            )
        if not math.isfinite(value) or value < 0:
            raise argparse.ArgumentTypeError(
                f"{name} must be a finite non-negative number, got {text!r}"
            )
        return value
    return parse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    try:
        default_max = nonnegative_float("TARGET_GC_MAX_GB")(
            os.environ.get("TARGET_GC_MAX_GB", str(DEFAULT_MAX_GB))
        )
    except argparse.ArgumentTypeError as exc:
        print(f"target-gc: {exc}", file=sys.stderr)
        return 2
    parser.add_argument(
        "--max-gb",
        type=nonnegative_float("--max-gb"),
        default=default_max,
        help="threshold in GiB (default: $TARGET_GC_MAX_GB or 5)",
    )
    parser.add_argument(
        "--min-age-days",
        type=nonnegative_float("--min-age-days"),
        default=DEFAULT_MIN_AGE_DAYS,
        help="never evict files whose mtime is younger (default 1)",
    )
    parser.add_argument(
        "--target-dir",
        default=None,
        help="default: $CARGO_TARGET_DIR or <repo>/target",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    max_bytes_f = args.max_gb * GIB
    if not math.isfinite(max_bytes_f):
        print("target-gc: --max-gb is too large", file=sys.stderr)
        return 2
    min_age_s = args.min_age_days * 86400
    if not math.isfinite(min_age_s):
        print("target-gc: --min-age-days is too large", file=sys.stderr)
        return 2
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target = args.target_dir or os.environ.get("CARGO_TARGET_DIR") or os.path.join(repo_root, "target")
    gc(
        target,
        max_bytes=int(max_bytes_f),
        min_age_s=min_age_s,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
