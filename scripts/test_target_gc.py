"""Regression checks for scripts/target-gc.py (dependency-free, stdlib only).

The important invariants are hardlink honesty (one inode = one unit of storage,
never freed twice), fail-closed safety guards, and scripts/check integration.
"""
import importlib.util
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

SCRIPT = Path(__file__).with_name("target-gc.py")
SPEC = importlib.util.spec_from_file_location("target_gc", SCRIPT)
gc_mod = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gc_mod  # dataclasses in Python 3.9 look up sys.modules
SPEC.loader.exec_module(gc_mod)

MIB = 1024 ** 2
DAY = 86400
NOW = time.time()  # real epoch so both injected-now and CLI (real now) agree


def make_cargo_target(path):
    """Real Cargo output marker + a profile dir, as written by Cargo itself."""
    path.mkdir(parents=True, exist_ok=True)
    tag = path / "CACHEDIR.TAG"
    tag.write_text(
        f"Signature: {gc_mod.CACHEDIR_SIGNATURE}\n"
        "# This file is a cache directory tag created by cargo.\n"
    )
    (path / "debug").mkdir(exist_ok=True)
    for item in (tag, path / "debug"):
        os.utime(item, (NOW - 3 * DAY, NOW - 3 * DAY))


def make_file(path, size, age_s, hardlinks=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"\0" * size)
    for link in hardlinks:
        link.parent.mkdir(parents=True, exist_ok=True)
        os.link(path, link)
    stamp = NOW - age_s
    for item in (path, *hardlinks):
        os.utime(item, (stamp, stamp))


def run_gc(target, max_bytes, dry_run=False, ps_output="", **kwargs):
    make_cargo_target(target)
    messages = []
    result = gc_mod.gc(
        str(target),
        max_bytes=max_bytes,
        min_age_s=DAY,
        dry_run=dry_run,
        now=NOW,
        ps_output=ps_output,
        log_fn=messages.append,
        **kwargs,
    )
    return result, messages


class TargetGCTests(unittest.TestCase):
    def test_internal_hardlinks_are_counted_and_freed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            a = target / "debug" / "a"
            make_file(a, MIB, 3 * DAY, hardlinks=[
                target / "debug" / "b",
                target / "release" / "c",
            ])
            groups, total = gc_mod.collect_groups(str(target))
            self.assertEqual(total, MIB)
            self.assertEqual(len(groups), 1)
            self.assertEqual(len(groups[0].paths), 3)
            self.assertTrue(groups[0].exclusive)

            preview, lines = run_gc(target, MIB // 2, dry_run=True)
            self.assertEqual(preview.total_bytes, MIB)
            self.assertEqual(preview.freed_bytes, MIB)  # not 3 * MIB
            self.assertEqual(preview.removed_files, 3)
            self.assertEqual(preview.remaining_bytes, 0)
            self.assertTrue(any("would free" in line for line in lines))
            self.assertTrue(a.exists())

            result, lines = run_gc(target, MIB // 2)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertEqual(result.removed_files, 3)
            self.assertEqual(result.remaining_bytes, 0)
            self.assertTrue(any("freed" in line for line in lines))
            self.assertFalse(a.exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())
            self.assertEqual(gc_mod.collect_groups(str(target))[1], 0)
            self.assertTrue((target / "CACHEDIR.TAG").exists())  # marker preserved

    def test_hardlink_outside_target_never_claims_freed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            outside = Path(tmp) / "outside"
            inside = target / "debug" / "shared"
            make_file(inside, MIB, 3 * DAY, hardlinks=[outside / "kept.bin"])
            plain = target / "debug" / "plain"
            make_file(plain, MIB, 2 * DAY)

            groups, total = gc_mod.collect_groups(str(target))
            self.assertEqual(total, 2 * MIB)  # same inode counted once
            self.assertEqual(len(groups), 2)

            preview, _ = run_gc(target, MIB, dry_run=True)
            self.assertEqual(preview.freed_bytes, MIB)  # only the exclusive inode
            self.assertEqual(preview.skipped_external, 1)
            self.assertEqual(preview.remaining_bytes, MIB)
            self.assertTrue(inside.exists())
            self.assertTrue((outside / "kept.bin").exists())

            result, _ = run_gc(target, MIB)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertEqual(result.skipped_external, 1)
            self.assertEqual(result.remaining_bytes, MIB)
            self.assertFalse(plain.exists())
            self.assertTrue(inside.exists())
            self.assertTrue((outside / "kept.bin").exists())

    def test_only_externally_linked_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            inside = target / "debug" / "shared"
            make_file(inside, MIB, 3 * DAY, hardlinks=[Path(tmp) / "outside.bin"])
            result, _ = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, 0)
            self.assertEqual(result.remaining_bytes, MIB)
            self.assertEqual(result.skipped_external, 1)
            self.assertTrue(inside.exists())

    def test_toctou_last_second_external_link_claims_no_freed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            outside = Path(tmp) / "outside"
            outside.mkdir()
            make_cargo_target(target)
            only = target / "debug" / "only"
            make_file(only, MIB, 3 * DAY)
            real_unlink = os.unlink

            def racing_unlink(name, *args, **kwargs):
                # Created after the final pre-unlink fstat, before the real unlink.
                full = os.path.realpath(target / "debug" / name) if kwargs.get("dir_fd") is not None else name
                os.link(full, outside / "raced.bin")
                return real_unlink(name, *args, **kwargs)

            with mock.patch.object(gc_mod.os, "unlink", side_effect=racing_unlink):
                result, lines = run_gc(target, 0)

            self.assertEqual(result.freed_bytes, 0)
            self.assertEqual(result.removed_files, 1)
            self.assertFalse(only.exists())
            self.assertTrue((outside / "raced.bin").exists())
            self.assertTrue(any("still linked after unlink" in line for line in lines))

    def test_toctou_external_link_during_deletion_claims_no_freed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            outside = Path(tmp) / "outside"
            outside.mkdir()
            make_cargo_target(target)
            a = target / "debug" / "a"
            b = target / "release" / "b"
            make_file(a, MIB, 3 * DAY, hardlinks=[b])
            real_unlink = os.unlink
            calls = []

            def racing_unlink(name, *args, **kwargs):
                ret = real_unlink(name, *args, **kwargs)
                if os.path.basename(name) == "a" and not calls:
                    # Simulate another process linking the remaining path outside.
                    os.link(b, outside / "raced.bin")
                calls.append(name)
                return ret

            with mock.patch.object(gc_mod.os, "unlink", side_effect=racing_unlink):
                result, lines = run_gc(target, 0)

            self.assertEqual(result.freed_bytes, 0)
            self.assertEqual(result.removed_files, 1)
            self.assertTrue(b.exists())
            self.assertTrue((outside / "raced.bin").exists())
            self.assertTrue(any("still linked after unlink" in line for line in lines))

    def test_mac_args_with_spaces_and_rustup(self):
        for line in (
            '  400  /Users/Jane Doe/.cargo/bin/cargo clippy --locked',
            '  401  /Users/Jane Doe/.rustup/toolchains/stable/bin/rustc --crate-name hex',
            '  402  "/Users/Jane Doe/.cargo/bin/cargo-nextest" run',
            '  403  rustup run stable cargo build',
            '  404  env RUSTFLAGS=-g /Users/Jane Doe/.cargo/bin/cargo test',
            '  405  /usr/bin/xcrun -sdk macosx cargo build',
            '  406  /usr/bin/nice -n 10 cargo build',
            '  407  sudo -E cargo test',
            '  408  env -u FOO cargo build',
            '  409  time -p cargo build',
            '  410  env -u FOO /usr/bin/xcrun -sdk macosx cargo build',
            '  411  /Users/Jane Doe/My Tools/.cargo/bin/cargo build',
            '  412  /Volumes/Jane Q Public/Build Tools/bin/rustc --crate-name hex',
        ):
            with self.subTest(blocking=line):
                self.assertTrue(gc_mod.build_running(line))

        for line in (
            '  500  /Users/Jane Doe/bin/python3 scripts/check cargo nextest --note rustc',
            '  501  python3 scripts/check cargo',
            '  502  /Users/Jane Doe/bin/git status cargo',
            '  503  /Users/Jane Doe/My Tools/bin/python3 scripts/check cargo',
            '  504  /usr/bin/python3 /path/to/cargo',
            '  505  /Users/Jane Doe/My Tools/bin/python3 /path/to/cargo',
        ):
            with self.subTest(benign=line):
                self.assertFalse(gc_mod.build_running(line))

        argv_seen = []

        def fake_run(cmd, **kwargs):
            argv_seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='  400  /Users/Jane Doe/.cargo/bin/cargo build\n')

        with mock.patch.object(gc_mod.subprocess, "run", side_effect=fake_run):
            self.assertIsNotNone(gc_mod.read_build_ps())
        self.assertEqual(argv_seen, [["ps", "-axo", "pid=,args="]])

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            make_file(old, MIB, 2 * DAY)
            result, lines = run_gc(target, 0, ps_output='  400  /Users/Jane Doe/.cargo/bin/cargo build\n')
            self.assertEqual(result.freed_bytes, 0)
            self.assertTrue(old.exists())
            self.assertTrue(any("build process detected" in line for line in lines))

    @unittest.skipUnless(gc_mod.supports_dir_fd(), "dir_fd anchoring unavailable")
    def test_parent_symlink_swap_cannot_unlink_outside_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            outside = Path(tmp) / "outside"
            outside.mkdir()
            make_cargo_target(target)
            make_file(outside / "secret.bin", MIB, 3 * DAY)
            artifact = target / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            real_unlink = os.unlink
            swapped = []

            def swapping_unlink(name, *args, **kwargs):
                if os.path.basename(name) == "artifact" and kwargs.get("dir_fd") is not None and not swapped:
                    os.rename(target / "debug", target / "debug-real")
                    os.symlink(outside, target / "debug")
                    swapped.append(name)
                return real_unlink(name, *args, **kwargs)

            with mock.patch.object(gc_mod, "supports_dir_fd", return_value=True), \
                    mock.patch.object(gc_mod.os, "unlink", side_effect=swapping_unlink):
                result, _ = run_gc(target, 0)

            self.assertEqual(len(swapped), 1)
            self.assertEqual(result.freed_bytes, MIB)  # real target inode unlinked
            self.assertTrue((outside / "secret.bin").exists())  # outside path survived
            self.assertTrue((target / "debug").is_symlink())
            self.assertFalse((target / "debug-real" / "artifact").exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())

    def test_lock_write_failure_removes_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            old = target / "debug" / "old"
            make_file(old, MIB, 2 * DAY)
            with mock.patch.object(gc_mod.os, "write", side_effect=OSError("no space")):
                result, lines = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, 0)
            self.assertTrue(old.exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())
            self.assertTrue(any("cannot write lock" in line for line in lines))

    @unittest.skipUnless(gc_mod.supports_dir_fd(), "dir_fd anchoring unavailable")
    def test_root_anchor_failure_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            artifact = target / "debug" / "old"
            make_file(artifact, MIB, 2 * DAY)
            real_open = os.open
            target_real = os.path.realpath(target)

            def failing_root_open(path, flags, *args, **kwargs):
                if os.fspath(path) == target_real and flags & getattr(os, "O_DIRECTORY", 0):
                    raise PermissionError("cannot anchor target root")
                return real_open(path, flags, *args, **kwargs)

            with mock.patch.object(gc_mod, "supports_dir_fd", return_value=True), \
                    mock.patch.object(gc_mod.os, "open", side_effect=failing_root_open):
                result, lines = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, 0)
            self.assertTrue(artifact.exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())
            self.assertTrue(any("cannot anchor target root" in line for line in lines))

    @unittest.skipUnless(gc_mod.supports_dir_fd(), "dir_fd anchoring unavailable")
    def test_root_fd_close_failure_still_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            artifact = target / "debug" / "old"
            make_file(artifact, MIB, 2 * DAY)
            real_close = os.close
            root_ino = os.stat(os.path.realpath(target)).st_ino

            def failing_root_close(fd):
                if os.fstat(fd).st_ino == root_ino:
                    real_close(fd)
                    raise OSError("close failed")
                return real_close(fd)

            with mock.patch.object(gc_mod.os, "close", side_effect=failing_root_close):
                result, lines = run_gc(target, 0)

            self.assertEqual(result.freed_bytes, MIB)
            self.assertFalse(artifact.exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())
            self.assertTrue(any("cannot close target root fd" in line for line in lines))

    def test_process_list_decode_errors_fail_closed(self):
        seen_kwargs = []

        def fake_ps(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout="  1  python3 script.py cargo\n")

        with mock.patch.object(gc_mod.subprocess, "run", side_effect=fake_ps):
            self.assertIsNotNone(gc_mod.read_build_ps())
        self.assertTrue(seen_kwargs and all(k.get("errors") == "replace" for k in seen_kwargs))

        seen_windows = []

        def fake_tasklist(cmd, **kwargs):
            seen_windows.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout='"python.exe","1","Console","1","1 K"\r\n')

        with mock.patch.object(gc_mod.subprocess, "run", side_effect=fake_tasklist):
            self.assertIsNotNone(gc_mod.read_windows_tasklist())
        self.assertTrue(seen_windows and all(k.get("errors") == "replace" for k in seen_windows))

        for func in (gc_mod.read_build_ps, gc_mod.read_windows_tasklist):
            with self.subTest(func=func.__name__), mock.patch.object(
                gc_mod.subprocess, "run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
            ):
                self.assertIsNone(func())

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            make_file(old, MIB, 2 * DAY)
            with mock.patch.object(gc_mod, "read_process_list", return_value=None):
                result, lines = run_gc(target, 0, ps_output=None)
                self.assertEqual(result.freed_bytes, 0)
                self.assertTrue(old.exists())
                self.assertTrue(any("cannot inspect running processes" in line for line in lines))

    def test_profile_dirs_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            (target / "release").mkdir()
            (target / "debug" / "nested").mkdir()
            artifact = target / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            result, _ = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertTrue((target / "debug").is_dir())
            self.assertTrue((target / "release").is_dir())
            self.assertTrue((target / "debug" / "nested").is_dir())  # no rmdir pruning
            self.assertTrue(gc_mod.is_safe_target(str(target), str(Path(gc_mod.__file__).resolve().parent.parent)))
            make_file(artifact, MIB, 3 * DAY)
            result, _ = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, MIB)

    def test_dir_fd_guard_requires_nofollow_stat_support(self):
        with mock.patch.object(gc_mod.os, "supports_follow_symlinks", set()):
            self.assertFalse(gc_mod.supports_dir_fd())

    def test_fallback_without_nofollow_stat_support_uses_lstat(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            artifact = target / "debug" / "old"
            make_file(artifact, MIB, 2 * DAY)
            real_stat = os.stat
            real_lstat = os.lstat
            lstat_calls = []

            def nofollow_unsupported(path, *args, **kwargs):
                if kwargs.get("follow_symlinks") is False:
                    raise NotImplementedError("follow_symlinks=False unsupported")
                return real_stat(path, *args, **kwargs)

            def spy_lstat(path, *args, **kwargs):
                lstat_calls.append(path)
                return real_lstat(path, *args, **kwargs)

            with mock.patch.object(gc_mod, "supports_dir_fd", return_value=False), \
                    mock.patch.object(gc_mod.os, "supports_follow_symlinks", set()), \
                    mock.patch.object(gc_mod.os, "stat", side_effect=nofollow_unsupported), \
                    mock.patch.object(gc_mod.os, "lstat", side_effect=spy_lstat):
                result, _ = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertFalse(artifact.exists())
            self.assertTrue(any(os.path.basename(str(p)) == "old" for p in lstat_calls))
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())

    @unittest.skipUnless(gc_mod.supports_dir_fd(), "dir_fd anchoring unavailable")
    def test_replaced_path_after_open_is_not_unlinked(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            artifact = target / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            fresh = target / "debug" / "fresh"
            make_file(fresh, 4096, 0)  # recent replacement
            real_open = os.open
            replaced = []
            moved = target / "debug" / "moved"

            def swapping_open(path, flags, *args, **kwargs):
                fd = real_open(path, flags, *args, **kwargs)
                if kwargs.get("dir_fd") is not None and os.path.basename(path) == "artifact" and not replaced:
                    # Keep the scanned inode alive at another name so the
                    # fd-level checks pass and only the dir_fd lstat detects the swap.
                    os.rename(artifact, moved)
                    os.replace(fresh, artifact)
                    replaced.append(path)
                return fd

            with mock.patch.object(gc_mod, "supports_dir_fd", return_value=True), \
                    mock.patch.object(gc_mod.os, "open", side_effect=swapping_open):
                result, lines = run_gc(target, 0)

            self.assertEqual(replaced, ["artifact"])
            self.assertEqual(result.freed_bytes, 0)
            self.assertEqual(result.removed_files, 0)
            self.assertTrue(artifact.exists())
            self.assertEqual(os.lstat(artifact).st_size, 4096)
            self.assertTrue(moved.exists())
            self.assertTrue(any("was replaced after open" in line for line in lines))
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())

    @unittest.skipUnless(gc_mod.supports_dir_fd(), "dir_fd anchoring unavailable")
    @unittest.skipUnless(hasattr(os, "mkfifo"), "mkfifo unavailable")
    def test_fifo_replacement_does_not_hang_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            artifact = target / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            real_open = os.open
            swapped = []

            def fifo_open(path, flags, *args, **kwargs):
                if kwargs.get("dir_fd") is not None and os.path.basename(path) == "artifact" and not swapped:
                    os.unlink(artifact)
                    os.mkfifo(artifact)
                    swapped.append(path)
                return real_open(path, flags, *args, **kwargs)

            def on_alarm(_signum, _frame):
                raise TimeoutError("GC hung on FIFO replacement")

            previous = signal.signal(signal.SIGALRM, on_alarm)
            signal.setitimer(signal.ITIMER_REAL, 5)
            try:
                with mock.patch.object(gc_mod, "supports_dir_fd", return_value=True), \
                        mock.patch.object(gc_mod.os, "open", side_effect=fifo_open):
                    result, lines = run_gc(target, 0)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)

            self.assertEqual(swapped, ["artifact"])
            self.assertEqual(result.freed_bytes, 0)
            self.assertEqual(result.removed_files, 0)
            self.assertTrue(stat.S_ISFIFO(os.lstat(artifact).st_mode))
            self.assertTrue(any("changed since scan" in line for line in lines))
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())

    def test_recent_files_are_never_evicted(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            recent = target / "debug" / "recent"
            make_file(old, MIB, 2 * DAY)
            make_file(recent, MIB, 3600)
            result, _ = run_gc(target, MIB // 2)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertEqual(result.removed_files, 1)
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())

    def test_build_guard_blocks_deletion_and_fails_closed_without_ps(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            make_file(old, MIB, 2 * DAY)
            active = "  123  rustc  rustc --crate-name hex --out-dir target/debug/deps\n"
            result, lines = run_gc(target, 0, ps_output=active)
            self.assertEqual(result.freed_bytes, 0)
            self.assertTrue(old.exists())
            self.assertTrue(any("build process detected" in line for line in lines))

            # macOS truncates comm to ~16 chars of the executable path; args has full path.
            truncated = (
                '  400  /Users/florianre  /Users/florianreisinger/.cargo/bin/cargo clippy --locked\n'
                '  401  /Users/florianre  /Users/florianre/.rustup/toolchains/stable/bin/rustc --crate-name hex\n'
            )
            result, lines = run_gc(target, 0, ps_output=truncated)
            self.assertEqual(result.freed_bytes, 0)
            self.assertTrue(old.exists())
            self.assertTrue(any("build process detected" in line for line in lines))

            with mock.patch.object(gc_mod, "read_build_ps", return_value=None):
                result, lines = run_gc(target, 0, ps_output=None)
                self.assertEqual(result.freed_bytes, 0)
                self.assertTrue(old.exists())
                self.assertTrue(any("cannot inspect running processes" in line for line in lines))

            idle = "  456  python3  python3 scripts/check\n"
            result, _ = run_gc(target, 0, ps_output=idle)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertFalse(old.exists())

        for exc in (OSError("ps not found"), subprocess.TimeoutExpired("ps", 10)):
            with self.subTest(exc=exc), mock.patch.object(gc_mod.subprocess, "run", side_effect=exc):
                self.assertIsNone(gc_mod.read_build_ps())

        failed = subprocess.CompletedProcess(["ps"], returncode=1, stdout="", stderr="ps: error")
        with mock.patch.object(gc_mod.subprocess, "run", return_value=failed):
            self.assertIsNone(gc_mod.read_build_ps())
            with tempfile.TemporaryDirectory() as dir2:
                target2 = Path(dir2) / "target"
                old2 = target2 / "debug" / "old"
                make_file(old2, MIB, 2 * DAY)
                result2, lines2 = run_gc(target2, 0, ps_output=None)
                self.assertEqual(result2.freed_bytes, 0)
                self.assertTrue(old2.exists())
                self.assertTrue(any("cannot inspect running processes" in line for line in lines2))

        for line, expected in (
            ("  1  cargo  cargo clippy --locked", True),
            ("  2  cargo-nextest  cargo-nextest run", True),
            ("  3  rustdoc  rustdoc --crate-name hex", True),
            ("  4  /Users/florianre  /Users/florianreisinger/.cargo/bin/cargo build", True),
            ("  5  /Users/florianre  /Users/florianre/.rustup/toolchains/stable/bin/rustc --crate-name hex", True),
            ("  6  /usr/bin/env  env RUSTFLAGS=-g /opt/cargo/bin/cargo test", True),
            ("  7  python3  python3 scripts/check cargo nextest --note rustc", False),
            ("  8  bash  scripts/check", False),
            ("", False),
        ):
            with self.subTest(line=line):
                self.assertEqual(gc_mod.build_running(line), expected)

    def test_windows_tasklist_guard_and_fail_closed(self):
        rows = (
            '"cargo.exe","1234","Console","1","12,345 K"\r\n'
            '"python.exe","5678","Console","1","9,000 K"\r\n'
        )
        for image in ("cargo.exe", "rustc.exe", "cargo-nextest.exe", "rustdoc.exe", "CARGO.EXE"):
            with self.subTest(image=image):
                line = f'"{image}","1234","Console","1","12,345 K"\r\n'
                self.assertTrue(gc_mod.windows_build_running(line))
                self.assertTrue(gc_mod.build_running(line, windows=True))

        benign = (
            '"python.exe","5678","Console","1","9,000 K"\r\n'
            '"not-cargo.exe","9","Console","1","1,000 K"\r\n'
        )
        self.assertFalse(gc_mod.windows_build_running(benign))
        self.assertFalse(gc_mod.build_running(benign, windows=True))
        self.assertFalse(gc_mod.build_running(rows, windows=False))
        self.assertTrue(gc_mod.windows_build_running('"unterminated,"1234'))  # fail closed

        def run_windows(result=None, exc=None):
            with mock.patch.object(gc_mod.os, "name", "nt"), mock.patch.object(
                gc_mod.subprocess, "run", side_effect=exc, return_value=result
            ):
                return gc_mod.read_process_list()

        self.assertEqual(run_windows(result=subprocess.CompletedProcess(["tasklist"], 0, stdout=benign)), benign)
        self.assertIsNone(run_windows(result=subprocess.CompletedProcess(["tasklist"], 1, stdout="")))
        self.assertIsNone(run_windows(exc=OSError("tasklist missing")))
        self.assertIsNone(run_windows(exc=subprocess.TimeoutExpired("tasklist", 10)))

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            make_file(old, MIB, 2 * DAY)
            posix_open = lambda p: os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with mock.patch.object(gc_mod, "open_windows_artifact", side_effect=posix_open):
                result, _ = run_gc(target, 0, ps_output=benign, windows=True)
                self.assertEqual(result.freed_bytes, MIB)
                self.assertFalse(old.exists())

                make_file(old, MIB, 2 * DAY)
                result, _ = run_gc(target, 0, ps_output=rows, windows=True)
                self.assertEqual(result.freed_bytes, 0)
                self.assertTrue(old.exists())

                with mock.patch.object(gc_mod, "read_process_list", return_value=None):
                    result, lines = run_gc(target, 0, ps_output=None, windows=True)
                    self.assertEqual(result.freed_bytes, 0)
                    self.assertTrue(old.exists())
                    self.assertTrue(any("cannot inspect running processes" in line for line in lines))

    def test_lock_is_exclusive_and_never_auto_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            make_file(old, MIB, 2 * DAY)
            lock = target / gc_mod.LOCK_NAME

            for content in ("", "1234", f"{os.getpid()}\n"):
                with self.subTest(content=content):
                    lock.write_text(content)
                    result, lines = run_gc(target, 0)
                    self.assertEqual(result.freed_bytes, 0)
                    self.assertTrue(old.exists())
                    self.assertEqual(lock.read_text(), content)
                    self.assertTrue(any("manual" in line for line in lines))

            lock.unlink()
            fd = gc_mod.acquire_lock(str(target))
            self.assertIsNotNone(fd)
            try:
                self.assertIsNone(gc_mod.acquire_lock(str(target)))  # concurrent caller
            finally:
                gc_mod.release_lock(fd, str(target))
            self.assertFalse(lock.exists())

            fd = gc_mod.acquire_lock(str(target))
            lock.unlink()  # simulate external removal between acquire and release
            lock.write_text("replacement\n")
            gc_mod.release_lock(fd, str(target))
            self.assertEqual(lock.read_text(), "replacement\n")  # own lock only

            real_open = os.open
            messages = []
            lock_real = os.path.realpath(lock)

            def denied_open(path, flags, *args, **kwargs):
                if os.path.realpath(path) == lock_real:
                    raise PermissionError("read-only target")
                return real_open(path, flags, *args, **kwargs)

            with mock.patch.object(gc_mod.os, "open", side_effect=denied_open):
                self.assertIsNone(gc_mod.acquire_lock(str(target), log_fn=messages.append))
                result, lines = run_gc(target, 0)
                self.assertEqual(result.freed_bytes, 0)
                self.assertTrue(old.exists())
                self.assertTrue(any("cannot create lock" in line for line in lines))
            self.assertTrue(messages)

    def test_target_validation_fail_closed_and_valid_override(self):
        repo_root = Path(gc_mod.__file__).resolve().parent.parent
        real_target = repo_root / "target"
        if real_target.is_dir():  # real Cargo output when a build has run
            self.assertTrue(gc_mod.is_cargo_target_dir(str(real_target)))
            self.assertTrue(gc_mod.is_safe_target(str(real_target), str(repo_root)))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arbitrary = root / "ordinary-data"
            make_cargo_target(arbitrary)
            (arbitrary / "CACHEDIR.TAG").unlink()
            make_file(arbitrary / "debug" / "old.bin", MIB, 3 * DAY)
            self.assertFalse(gc_mod.is_safe_target(str(arbitrary), str(repo_root)))
            self.assertEqual(
                gc_mod.gc(str(arbitrary), 0, DAY, False, now=NOW, ps_output="", log_fn=lambda _m: None).freed_bytes,
                0,
            )
            self.assertTrue((arbitrary / "debug" / "old.bin").exists())

            bad_sig = root / "bad-signature"
            make_cargo_target(bad_sig)
            (bad_sig / "CACHEDIR.TAG").write_text("Signature: deadbeef\n")
            self.assertFalse(gc_mod.is_safe_target(str(bad_sig), str(repo_root)))

            no_profile = root / "no-profile"
            make_cargo_target(no_profile)
            (no_profile / "debug").rmdir()
            self.assertFalse(gc_mod.is_safe_target(str(no_profile), str(repo_root)))

            genuine = root / "genuine-cargo-target"
            make_cargo_target(genuine)
            symlink_marker = root / "symlink-marker"
            make_cargo_target(symlink_marker)
            (symlink_marker / "CACHEDIR.TAG").unlink()
            os.symlink(genuine / "CACHEDIR.TAG", symlink_marker / "CACHEDIR.TAG")
            old_data = symlink_marker / "debug" / "old.bin"
            make_file(old_data, MIB, 3 * DAY)
            self.assertFalse(gc_mod.is_safe_target(str(symlink_marker), str(repo_root)))
            self.assertEqual(
                gc_mod.gc(str(symlink_marker), 0, DAY, False, now=NOW, ps_output="", log_fn=lambda _m: None).freed_bytes,
                0,
            )
            self.assertTrue(old_data.exists())

            ancestor_link = root / "ancestor-link"
            os.symlink(repo_root.parent, ancestor_link)
            self.assertFalse(gc_mod.is_safe_target(str(ancestor_link), str(repo_root)))

            target_link = root / "target-link"
            os.symlink(real_target, target_link)
            self.assertFalse(gc_mod.is_safe_target(str(target_link), str(repo_root)))

            junction_target = root / "junction-target"
            make_cargo_target(junction_target)
            with mock.patch.object(
                gc_mod,
                "is_reparse_or_link",
                side_effect=lambda path: path == str(junction_target),
            ):
                self.assertFalse(gc_mod.is_safe_target(str(junction_target), str(repo_root)))

            for candidate in (repo_root, repo_root.parent):
                with self.subTest(candidate=str(candidate)):
                    self.assertFalse(gc_mod.is_safe_target(str(candidate), str(repo_root)))

            for name, marker in (("source-with-git", ".git"), ("source-with-cargo", "Cargo.toml")):
                with self.subTest(candidate=name):
                    candidate = root / name
                    candidate.mkdir()
                    if marker == ".git":
                        (candidate / marker).mkdir()
                    else:
                        (candidate / marker).write_text("[package]\n")
                    self.assertFalse(gc_mod.is_safe_target(str(candidate), str(repo_root)))

            custom = root / "custom-cargo-out"  # legitimate custom CARGO_TARGET_DIR
            make_cargo_target(custom)
            artifact = custom / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            self.assertTrue(gc_mod.is_safe_target(str(custom), str(repo_root)))
            env = dict(os.environ, CARGO_TARGET_DIR=str(custom), TARGET_GC_MAX_GB="0.0005")
            out = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run"],
                capture_output=True, text=True, env=env, check=True,
            ).stdout
            self.assertIn(str(custom), out)
            self.assertIn("would free 0.00 GiB (1 files)", out)
            self.assertTrue(artifact.exists())

            result, _ = run_gc(custom, 0)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertFalse(artifact.exists())

    def test_case_variant_alias_of_checkout_or_its_ancestor_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "Workspace"
            repo = workspace / "Checkout"
            make_cargo_target(workspace)
            make_cargo_target(repo)
            source = repo / "src" / "main.rs"
            make_file(source, MIB, 3 * DAY)
            target = repo / "target"
            make_cargo_target(target)

            # The ordinary descendant target is still accepted as spelled.
            self.assertTrue(gc_mod.is_safe_target(str(target), str(repo)))

            variant_workspace = root / "workspace"
            try:
                same_dir = os.stat(variant_workspace).st_ino == os.stat(workspace).st_ino
            except OSError:
                same_dir = False
            if not same_dir:
                self.skipTest("case-sensitive filesystem: no alias to refuse")
            variant_repo = workspace / "checkout"
            self.assertFalse(
                gc_mod.is_safe_target(str(variant_workspace), str(repo)),
                "a case-variant ancestor alias must not hide the checkout",
            )
            self.assertFalse(
                gc_mod.is_safe_target(str(variant_repo), str(repo)),
                "a case-variant spelling of the checkout root is still the root",
            )
            # A legitimate target spelled with a variant case stays accepted:
            # identity, not spelling, decides containment both ways.
            variant_target = root / "workspace" / "checkout" / "TARGET"
            self.assertTrue(gc_mod.is_safe_target(str(variant_target), str(repo)))
            self.assertTrue(source.exists())

    def test_unsafe_target_and_symlinks_are_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            outside = Path(tmp) / "outside"
            make_cargo_target(target)
            make_file(outside / "user-data.bin", MIB, 3 * DAY)
            make_file(target / "debug" / "artifact", MIB, 3 * DAY)
            os.symlink(outside, target / "debug" / "escape")
            os.symlink(outside / "user-data.bin", target / "debug" / "link.bin")

            result, _ = run_gc(target, 0)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertTrue((outside / "user-data.bin").exists())
            self.assertTrue((target / "debug" / "escape").is_symlink())
            self.assertTrue((target / "debug" / "link.bin").is_symlink())
            self.assertTrue(target.is_dir())  # target root remains after file eviction
            self.assertEqual(
                sorted(p.name for p in (target / "debug").iterdir()),
                ["escape", "link.bin"],
            )

    def test_invalid_numeric_inputs_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            old = target / "debug" / "old"
            make_file(old, MIB, 3 * DAY)

            for kwargs in (
                {"max_bytes": -1},
                {"max_bytes": float("nan")},
                {"max_bytes": float("inf")},
                {"min_age_s": -1},
                {"min_age_s": float("nan")},
                {"min_age_s": float("inf")},
            ):
                with self.subTest(kwargs=kwargs):
                    options = dict(max_bytes=0, dry_run=False, min_age_s=DAY, now=NOW, ps_output="", log_fn=lambda _m: None)
                    options.update(kwargs)
                    result = gc_mod.gc(str(target), **options)
                    self.assertEqual(result.freed_bytes, 0)
                    self.assertTrue(old.exists())

            for args, env_extra in (
                (["--min-age-days", "-1"], {}),
                (["--max-gb", "-1"], {}),
                (["--max-gb", "nan"], {}),
                (["--min-age-days", "inf"], {}),
                (["--max-gb", "1e308"], {}),
                (["--min-age-days", "1e308"], {}),
                ([], {"TARGET_GC_MAX_GB": "nan"}),
                ([], {"TARGET_GC_MAX_GB": "-1"}),
            ):
                with self.subTest(args=args, env_extra=env_extra):
                    env = dict(os.environ, TARGET_GC_MAX_GB="0.0005", CARGO_TARGET_DIR=str(target))
                    env.update(env_extra)
                    proc = subprocess.run(
                        [sys.executable, str(SCRIPT), "--dry-run", *args],
                        capture_output=True, text=True, env=env,
                    )
                    self.assertEqual(proc.returncode, 2)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertTrue(
                        "finite non-negative" in (proc.stderr + proc.stdout)
                        or "too large" in (proc.stderr + proc.stdout)
                    )

            self.assertTrue(old.exists())

    def test_cli_env_and_threshold_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            make_file(target / "debug" / "artifact", MIB, 3 * DAY)
            env = dict(os.environ, TARGET_GC_MAX_GB="0.0005", CARGO_TARGET_DIR=str(target))
            out = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run"],
                capture_output=True, text=True, env=env, check=True,
            ).stdout
            self.assertIn("dry_run=True", out)
            self.assertIn("would free 0.00 GiB (1 files)", out)
            self.assertTrue((target / "debug" / "artifact").exists())

            out = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run", "--target-dir", str(target),
                 "--max-gb", "0.0005", "--min-age-days", "1"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("would free 0.00 GiB (1 files)", out)
            self.assertTrue((target / "debug" / "artifact").exists())

            out = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run", "--target-dir", str(target),
                 "--max-gb", "0.0005", "--min-age-days", "10"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("would free 0.00 GiB (0 files)", out)
            self.assertIn("still above threshold", out)

            default_env = dict(os.environ)
            default_env.pop("TARGET_GC_MAX_GB", None)
            out = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run", "--target-dir", str(target)],
                capture_output=True, text=True, env=default_env, check=True,
            ).stdout
            self.assertIn("limit 5 GiB", out)
            self.assertIn("below threshold", out)

    def test_check_runs_gc_and_preserves_failure_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            check_copy = scripts / "check"
            check_copy.write_bytes((SCRIPT.parent / "check").read_bytes())
            check_copy.chmod(0o755)
            (scripts / "target-gc.py").write_bytes(SCRIPT.read_bytes())
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cargo = bin_dir / "cargo"
            cargo.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "pkgid" ]; then echo "hex 0.1.0 (/x)"; fi\n'
                'exit 1\n'
            )
            cargo.chmod(0o755)
            target = root / "target"
            make_cargo_target(target)
            artifact = target / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                CARGO_TARGET_DIR=str(target),
                TARGET_GC_MAX_GB="0.0004",
            )
            proc = subprocess.run([str(check_copy)], capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 10)  # fmt failure preserved
            self.assertIn("==> target gc", proc.stdout)
            self.assertIn("freed", proc.stdout)
            self.assertFalse(artifact.exists())


    def test_windows_artifact_helper_delete_sharing_contract(self):
        def fake_modules(real_fd, *, reparse=False, create_fails=False):
            class FakeVoidP:
                def __init__(self, value):
                    self.value = value

            class FakeStructure:
                def __init__(self):
                    for name, _ in self._fields_:
                        setattr(self, name, 0)

            class FakeFunc:
                """Callable WinDLL function stub accepting ctypes argtypes/restype."""

                def __init__(self, fn):
                    self._fn = fn
                    self.argtypes = None
                    self.restype = None

                def __call__(self, *args, **kwargs):
                    return self._fn(*args, **kwargs)

            class FakeKernel32:
                def __init__(self):
                    self.calls = []
                    self.closed = []
                    self.CreateFileW = FakeFunc(self._create_file_w)
                    self.GetFileInformationByHandle = FakeFunc(self._get_info)
                    self.CloseHandle = FakeFunc(self._close_handle)

                def _create_file_w(self, path, access, share, sa, disposition, flags, template):
                    self.calls.append((path, access, share, disposition, flags))
                    return -1 if create_fails else 0x1234

                def _get_info(self, handle, info):
                    info.dwFileAttributes = (
                        gc_mod.WIN_FILE_ATTRIBUTE_REPARSE_POINT if reparse else 0
                    )
                    return 0 if create_fails else 1

                def _close_handle(self, handle):
                    self.closed.append(handle)
                    return 1

            kernel32 = FakeKernel32()
            osf_calls = []

            class FakeMsvcrt:
                @staticmethod
                def open_osfhandle(handle, flags):
                    osf_calls.append((handle, flags))
                    return real_fd

            ctypes_mod = types.SimpleNamespace(
                c_uint32=int, c_int64=int, c_int=int, c_wchar_p=str, c_void_p=FakeVoidP,
                Structure=FakeStructure, POINTER=lambda t: t, byref=lambda x: x,
                WinDLL=lambda *a, **kw: kernel32,
            )
            return ctypes_mod, FakeMsvcrt, kernel32, osf_calls

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "artifact")
            make_file(Path(path), MIB, 3 * DAY)
            real_fd = os.open(path, os.O_RDONLY)
            try:
                ctypes_mod, msvcrt_mod, kernel32, osf_calls = fake_modules(real_fd)
                fd = gc_mod.open_windows_artifact(path, ctypes_mod=ctypes_mod, msvcrt_mod=msvcrt_mod)
                self.assertEqual(fd, real_fd)
                self.assertTrue(stat.S_ISREG(os.fstat(fd).st_mode))
                path_arg, access, share, disposition, flags = kernel32.calls[0]
                self.assertEqual(path_arg, os.path.abspath(path))
                self.assertEqual(access, gc_mod.WIN_FILE_READ_ATTRIBUTES)
                self.assertTrue(share & gc_mod.WIN_SHARE_DELETE)
                self.assertTrue(share & gc_mod.WIN_SHARE_READ and share & gc_mod.WIN_SHARE_WRITE)
                self.assertEqual(disposition, gc_mod.WIN_OPEN_EXISTING)
                self.assertTrue(flags & gc_mod.WIN_FILE_FLAG_OPEN_REPARSE_POINT)
                self.assertEqual(osf_calls, [(0x1234, os.O_RDONLY)])
                self.assertEqual(kernel32.closed, [])

                ctypes_mod, msvcrt_mod, kernel32, osf_calls = fake_modules(real_fd, reparse=True)
                self.assertIsNone(
                    gc_mod.open_windows_artifact(path, ctypes_mod=ctypes_mod, msvcrt_mod=msvcrt_mod)
                )
                self.assertEqual(kernel32.closed, [0x1234])
                self.assertEqual(osf_calls, [])

                ctypes_mod, msvcrt_mod, kernel32, osf_calls = fake_modules(real_fd, create_fails=True)
                self.assertIsNone(
                    gc_mod.open_windows_artifact(path, ctypes_mod=ctypes_mod, msvcrt_mod=msvcrt_mod)
                )
                self.assertEqual(osf_calls, [])

                ctypes_mod, msvcrt_mod, kernel32, _ = fake_modules(real_fd)
                with mock.patch.object(gc_mod.os, "name", "nt"):
                    self.assertEqual(
                        gc_mod.open_windows_artifact(path, ctypes_mod=ctypes_mod, msvcrt_mod=msvcrt_mod),
                        real_fd,
                    )
                self.assertTrue(kernel32.calls[-1][0].startswith("\\\\?\\"))
            finally:
                os.close(real_fd)

    def test_windows_by_handle_file_information_matches_win32_abi(self):
        import ctypes

        captured_types = []

        class FakeFunc:
            def __init__(self, fn):
                self.fn = fn

            def __call__(self, *args):
                return self.fn(*args)

        class FakeKernel32:
            def __init__(self):
                self.CreateFileW = FakeFunc(lambda *_args: 0x1234)
                self.GetFileInformationByHandle = FakeFunc(self.get_info)
                self.CloseHandle = FakeFunc(lambda *_args: 1)

            @staticmethod
            def get_info(_handle, info):
                captured_types.append(type(info))
                info.dwFileAttributes = 0
                return 1

        kernel32 = FakeKernel32()
        ctypes_mod = types.SimpleNamespace(
            c_uint32=ctypes.c_uint32,
            c_int=ctypes.c_int,
            c_wchar_p=ctypes.c_wchar_p,
            c_void_p=ctypes.c_void_p,
            Structure=ctypes.Structure,
            POINTER=ctypes.POINTER,
            byref=lambda value: value,
            WinDLL=lambda *_args, **_kwargs: kernel32,
        )
        msvcrt_mod = types.SimpleNamespace(open_osfhandle=lambda *_args: 42)

        self.assertEqual(
            gc_mod.open_windows_artifact(
                "artifact", ctypes_mod=ctypes_mod, msvcrt_mod=msvcrt_mod
            ),
            42,
        )
        info_type = captured_types[0]
        self.assertEqual(ctypes.sizeof(info_type), 52)
        self.assertEqual(info_type.dwVolumeSerialNumber.offset, 28)
        self.assertEqual(info_type.nNumberOfLinks.offset, 40)
        self.assertEqual(info_type.nFileIndexLow.offset, 48)

    def test_windows_lock_release_closes_fd_before_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            lock = target / gc_mod.LOCK_NAME
            fd = gc_mod.acquire_lock(str(target))
            self.assertIsNotNone(fd)
            real_unlink = os.unlink
            fd_was_closed = []

            def strict_unlink(path, *args, **kwargs):
                if os.path.basename(path) == gc_mod.LOCK_NAME:
                    try:
                        os.fstat(fd)
                    except OSError:
                        fd_was_closed.append(True)
                    else:
                        fd_was_closed.append(False)  # would be WinError 32 on Windows
                return real_unlink(path, *args, **kwargs)

            with mock.patch.object(gc_mod.os, "unlink", side_effect=strict_unlink):
                gc_mod.release_lock(fd, str(target), windows=True)
            self.assertEqual(fd_was_closed, [True])
            self.assertFalse(lock.exists())

            fd2 = gc_mod.acquire_lock(str(target))
            real_unlink(lock)
            lock.write_text("replacement\n")
            gc_mod.release_lock(fd2, str(target), windows=True)
            self.assertEqual(lock.read_text(), "replacement\n")

    def test_windows_evict_group_uses_delete_sharing_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            artifact = target / "debug" / "old"
            make_file(artifact, MIB, 2 * DAY)
            real_open = os.open
            calls = []

            def fake_win_open(path, *args, **kwargs):
                calls.append(path)
                return real_open(path, os.O_RDONLY)

            with mock.patch.object(gc_mod, "open_windows_artifact", side_effect=fake_win_open):
                result, _ = run_gc(target, 0, windows=True)

            self.assertEqual(calls, [os.path.realpath(artifact)])
            self.assertEqual(result.freed_bytes, MIB)
            self.assertFalse(artifact.exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())

    def test_windows_reparse_dirs_are_pruned_from_walk(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            make_cargo_target(target)
            real = target / "debug" / "old"
            outside_link = target / "debug" / "junction"
            make_file(real, MIB, 2 * DAY)
            make_file(outside_link / "outside.bin", MIB, 2 * DAY)
            isjunction = lambda p: os.path.basename(p) == "junction"
            posix_open = lambda p: os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with mock.patch.object(gc_mod.os, "name", "nt"), \
                    mock.patch.object(gc_mod.os.path, "isjunction", isjunction, create=True), \
                    mock.patch.object(gc_mod, "open_windows_artifact", side_effect=posix_open):
                groups, total = gc_mod.collect_groups(str(target))
                self.assertEqual(total, MIB)
                self.assertEqual([p for g in groups for p in g.paths], [str(real)])
                result, _ = run_gc(target, 0, windows=True)
            self.assertEqual(result.freed_bytes, MIB)
            self.assertFalse(real.exists())
            self.assertTrue((outside_link / "outside.bin").exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())

        fake_st = types.SimpleNamespace(st_file_attributes=gc_mod.WIN_FILE_ATTRIBUTE_REPARSE_POINT)
        with mock.patch.object(gc_mod.os, "name", "nt"), \
                mock.patch.object(gc_mod.os.path, "isjunction", return_value=False, create=True):
            self.assertTrue(gc_mod.is_reparse_or_link("/x/junction", fake_st))
            self.assertFalse(gc_mod.is_reparse_or_link("/x/regular", types.SimpleNamespace(st_file_attributes=0)))

    @unittest.skipUnless(os.name == "nt", "Windows-only end-to-end GC")
    def test_windows_end_to_end_non_dry_gc(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            artifact = target / "debug" / "artifact"
            make_file(artifact, MIB, 3 * DAY)
            result, _ = run_gc(target, 0, ps_output="")
            self.assertEqual(result.freed_bytes, MIB)
            self.assertEqual(result.removed_files, 1)
            self.assertFalse(artifact.exists())
            self.assertFalse((target / gc_mod.LOCK_NAME).exists())


if __name__ == "__main__":
    unittest.main()
