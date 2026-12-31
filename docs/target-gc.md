# Cargo target/ size limit

`scripts/target-gc.py` bounds `<repo>/target` with a dependency-free, standard-library
Python post-build cleanup. `scripts/check` invokes it **once in its EXIT trap**, after
all Cargo commands (including when an earlier stage fails); GC's own status never
masks the check's exit code.

## Policy

- Threshold: `TARGET_GC_MAX_GB`, default **5 GiB** (matching the sibling Rust repos).
  Override with `--max-gb N` for a single run.
- Age guard: `--min-age-days N`, default **1 day**. Only files whose every link has
  an mtime at least that old are candidates; files with a younger mtime are never
  evicted. Both `--max-gb` and `--min-age-days` must be finite and >= 0
  (`--max-gb 0` is allowed for testing).
- Target: `$CARGO_TARGET_DIR` or `<repo>/target`, overridden with `--target-dir DIR`.
- Eviction: whole files, oldest mtime first, until the target is below the threshold.
  Cargo tolerates missing build artefacts and incremental pieces by rebuilding them.
- `--dry-run` reports what would be freed and changes nothing.

```sh
python3 scripts/target-gc.py --dry-run
python3 scripts/target-gc.py --max-gb 5 --min-age-days 1
python3 scripts/test_target_gc.py
```

## Target containment (fail-closed)

GC refuses to run unless the target is a real directory—not a symlink or
Windows junction/reparse point—carrying Cargo's `CACHEDIR.TAG` signature and a
real `debug/` or `release/` directory:

- `realpath` + `lstat` classify the target root and Cargo cache marker;
  `os.walk(followlinks=False)` plus `lstat` scan files, and POSIX `dir_fd`
  traversal anchors eviction (see below). A symlinked or reparse-point
  `--target-dir` / `CARGO_TARGET_DIR` root is refused, and symlinks inside the
  target are never followed or deleted. On Windows, directory junctions and
  reparse points are pruned from the walk explicitly (because `os.walk` follows
  junctions even with `followlinks=False`); `CreateFileW` opens final entries
  with `FILE_FLAG_OPEN_REPARSE_POINT`, then the GC rejects handles reporting the
  reparse-point attribute before unlinking.
- The checkout root, any ancestor of it, and arbitrary directories without
  Cargo's cache marker are refused. The root/ancestor comparison is by
  directory identity (device + inode), not path spelling, so a case-variant
  alias on a case-insensitive filesystem cannot disguise the checkout or an
  ancestor containing it as a cargo target; the identically-spelled ancestor
  check is kept for bind mounts. Legitimate custom `CARGO_TARGET_DIR` paths
  are accepted when they carry the marker.
- `.git`, `Cargo.toml`, `CACHEDIR.TAG`, and `.rustc_info.json` are never evicted.

## Hardlink accounting

Storage is grouped by `(device, inode)`, never by path:

- One inode's bytes are counted once in the target total and can be reported as
  freed at most once, even when several paths inside `target/` are hardlinked to it.
- An inode group is only evictable when `st_nlink` equals the number of links inside
  `target/` (no external links). Deleting a link to a file that also lives outside
  `target/` frees no disk space, so such groups are skipped, reported separately, and
  never contribute to the freed estimate.
- Each unlink holds an fd to the inode (`O_NOFOLLOW | O_NONBLOCK` on POSIX;
  `CreateFileW` with `FILE_SHARE_READ|WRITE|DELETE`, `FILE_READ_ATTRIBUTES`,
  `FILE_FLAG_OPEN_REPARSE_POINT` and `msvcrt.open_osfhandle` on Windows, so
  `os.unlink` succeeds while `os.fstat` still reports `st_nlink`), revalidates
  inode, mtime and `st_nlink` on that fd and on the directory entry immediately
  before unlink, and claims freed bytes only when `fstat(fd).st_nlink` reaches
  the expected count after unlink (0 on the final link). If a file is replaced
  (including by a FIFO) before the final metadata check, touched recently, or
  gains an external hardlink even in the final unlink window, the group is
  abandoned and no bytes are claimed freed.
- On POSIX, traversal and unlink are anchored to directory fds opened from the
  validated target root with `O_DIRECTORY | O_NOFOLLOW` via `dir_fd`, so swapping
  a parent directory to a symlink cannot redirect an unlink. Empty directories
  are never pruned (negligible space; path-based `rmdir` would be unsafe under
  parent swaps), leaving `debug/` and `release/` intact for later GC.
- Residual same-UID race: `dir_fd` anchoring is not an absolute barrier to
  outside unlinks. A same-UID process can rename an already-open scanned
  directory out of `target/` before unlink; the anchored unlink then removes
  that scanned inode at its moved location. A second same-UID swap of the final
  directory entry between metadata check and unlink could instead remove the
  replacement entry; it cannot redirect through a symlink. Both residual races
  grant no privilege escalation—the same-UID actor already has write access.
  Platforms without both `dir_fd` and `follow_symlinks=False` support fall back
  to best-effort `lstat` with a wider same-UID parent-swap race.

## Other safety guards (fail-closed)

- `.target-gc.lock` is created with `O_EXCL`. An existing lock is **never** reclaimed
  automatically: GC skips and explains manual recovery (remove the lock only after
  confirming no GC process is active). Release captures the lock inode with `fstat`
  and compares it with `lstat` before unlink, closing the fd first on Windows (its
  CRT fd lacks `FILE_SHARE_DELETE`); a same-UID swap in the final check-to-unlink
  window can still replace the lock name, affecting coordination only.
- If any `cargo`, `rustc`, `cargo-nextest`, `rustdoc`, or `rustup` process is
  running, GC refuses to delete anything. The platform process-list guard uses
  full `args=` on Unix (`ps -axo pid=,args=`, leading executable parsed with
  `shlex` plus bounded path-with-spaces joining of up to 16 leading tokens), and
  CSV image names on Windows
  (`tasklist /FO CSV /NH`, e.g. `cargo.exe`). If the process-list command fails
  or times out, GC fails closed. This is intentionally conservative: relative
  build paths would otherwise hide an active build from a path-based check.

## Honest limitations

This is a **post-build soft threshold, not a hard cap during a build**. A single Cargo
invocation can exceed `TARGET_GC_MAX_GB` while it runs; the next GC pass brings it
back down. Likewise, if all large files have a recent mtime, are hardlinked outside
`target/`, or a lock/process guard fires, GC reports that it skipped and leaves those
files alone until a later run. `Cargo.toml`'s `line-tables-only` dev profile reduces
new build output; it is unchanged by this policy.
