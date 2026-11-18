"""Install manifests: the files an install wrote, with content hashes and stat fingerprints.

An install records every directory, regular file, and symlink beneath the program's
install directory in `.rookery-manifest.json`. `doctor` compares the tree on disk with it
to find missing and modified files.

A file whose stat fingerprint (size, mtime, ctime, inode) matches the record passes
without being read; ctime cannot be set from userspace, so a rewrite that restores mtime
still changes it. A changed fingerprint has the file hashed, and the hash decides. Racy
entries, whose timestamps fall within the timestamp granularity of the pass that
recorded them, are hashed on every check, since a same-size write in that window leaves
the fingerprint as recorded.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections.abc import (
    Iterable,
    Iterator,
)
from concurrent.futures import ThreadPoolExecutor
from dataclasses import (
    dataclass,
    field,
    replace,
)
from pathlib import Path
from typing import (
    Any,
    Literal,
)

from rookery.file_io import (
    atomic_write_text,
    discard_path,
    is_temp_name,
    temp_name_for,
)
from rookery.state import (
    STATE_FILENAME,
    utc_now_iso,
)


MANIFEST_FILENAME = ".rookery-manifest.json"
SCHEMA_VERSION = 1
ALGORITHM = "sha256"
# Names rookery writes beside the payload, which change after the install by design
EXCLUDED_NAMES = frozenset({".version", STATE_FILENAME, MANIFEST_FILENAME, ".package_name"})
EXCLUDED_DIRS = frozenset({"__pycache__"})
# Hashing threads share the process; hashlib releases the GIL while digesting
MAX_HASH_WORKERS = 8
# A file whose stat keeps moving across this many reads is reported as changing
STABLE_READ_ATTEMPTS = 3
# Margin below a pass's start time within which a timestamp counts as racy: a filesystem
# stamping whole seconds (FAT, some network mounts) gets two seconds; others get two
# ticks of the kernel's coarse timestamp clock at its slowest (HZ=100)
COARSE_MARGIN_NS = 2_000_000_000
FINE_MARGIN_NS = 20_000_000
_DIGEST_HEADER = b"rookery-tree-v1\0"

type EntryType = Literal["file", "dir", "symlink"]


@dataclass(frozen=True)
class Fingerprint:
    """
    The stat fields that change whenever a file's contents are rewritten.

    Attributes
    ----------
    size : int
        File size in bytes.
    mtime_ns : int
        Modification time in nanoseconds.
    ctime_ns : int
        Inode change time in nanoseconds, which userspace cannot set.
    ino : int
        Inode number, which changes when a file is replaced by rename.
    """

    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int

    @classmethod
    def of(cls, st: os.stat_result) -> Fingerprint:
        """
        Take the fingerprint fields from a stat result.

        Parameters
        ----------
        st : os.stat_result
            Result of an lstat call.

        Returns
        -------
        Fingerprint
            The file's fingerprint.
        """
        return cls(size=st.st_size, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns, ino=st.st_ino)


@dataclass(frozen=True)
class Entry:
    """
    One recorded path beneath an install directory.

    Attributes
    ----------
    type : EntryType
        "file", "dir", or "symlink".
    mode : int
        Permission bits (``st_mode & 0o7777``); 0 for symlinks, whose bits Linux ignores.
    size : int
        File size in bytes; 0 for directories and symlinks.
    sha256 : str
        Hex SHA-256 of a file's contents; empty for directories and symlinks.
    target : str
        A symlink's target as written; empty otherwise.
    fingerprint : Fingerprint | None
        A file's stat fingerprint when it was last verified; None otherwise.
    racy : bool
        True when the fingerprint was taken too close to the file's last write to
        vouch for its contents, so checks hash the file until a later pass clears it.
    """

    type: EntryType
    mode: int = 0
    size: int = 0
    sha256: str = ""
    target: str = ""
    fingerprint: Fingerprint | None = None
    racy: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict."""
        data: dict[str, Any] = {"type": self.type}
        if self.type == "symlink":
            data["target"] = self.target
            return data
        data["mode"] = self.mode
        if self.type == "file":
            data["size"] = self.size
            data["sha256"] = self.sha256
            if self.fingerprint is not None:
                data["mtime_ns"] = self.fingerprint.mtime_ns
                data["ctime_ns"] = self.fingerprint.ctime_ns
                data["ino"] = self.fingerprint.ino
            data["racy"] = self.racy
        return data

    @classmethod
    def from_dict(cls, data: Any) -> Entry:
        """
        Build from a parsed JSON value, validating every field.

        Parameters
        ----------
        data : Any
            Parsed JSON value for one entry.

        Returns
        -------
        Entry
            The validated entry.

        Raises
        ------
        ValueError
            The value is not a well-formed entry.
        """
        if not isinstance(data, dict):
            raise ValueError("entry is not an object")
        kind = data.get("type")
        if kind == "symlink":
            return cls(type="symlink", target=_require(data, "target", str))
        if kind == "dir":
            return cls(type="dir", mode=_require(data, "mode", int))
        if kind != "file":
            raise ValueError(f"unknown entry type {kind!r}")
        digest = _require(data, "sha256", str)
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("sha256 is not a hex digest")
        size = _require(data, "size", int)
        fingerprint = None
        if "mtime_ns" in data:
            fingerprint = Fingerprint(
                size=size,
                mtime_ns=_require(data, "mtime_ns", int),
                ctime_ns=_require(data, "ctime_ns", int),
                ino=_require(data, "ino", int),
            )
        return cls(
            type="file",
            mode=_require(data, "mode", int),
            size=size,
            sha256=digest,
            fingerprint=fingerprint,
            racy=bool(data.get("racy", False)),
        )


@dataclass
class Manifest:
    """
    Every recorded path of one install, keyed by POSIX path relative to the install dir.

    Attributes
    ----------
    version : str
        Program version the install recorded.
    upstream_id : str
        Upstream identity (release tag) the install recorded.
    origin : str
        "install" for a manifest written by an install, "adopted" for one recorded from
        files already on disk.
    created_at : str
        ISO 8601 time the manifest was first written.
    entries : dict[str, Entry]
        Recorded paths.
    """

    version: str
    upstream_id: str
    origin: str
    created_at: str
    entries: dict[str, Entry] = field(default_factory=dict)

    @property
    def content_sha256(self) -> str:
        """The digest naming this install's contents, independent of stat timestamps."""
        digest = hashlib.sha256(_DIGEST_HEADER)
        for path in sorted(self.entries, key=os.fsencode):
            entry = self.entries[path]
            content = entry.target if entry.type == "symlink" else entry.sha256
            for part in (entry.type, path, str(entry.mode), str(entry.size), content):
                digest.update(os.fsencode(part) + b"\0")
        return digest.hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict."""
        return {
            "schema_version": SCHEMA_VERSION,
            "algorithm": ALGORITHM,
            "version": self.version,
            "upstream_id": self.upstream_id,
            "origin": self.origin,
            "created_at": self.created_at,
            "content_sha256": self.content_sha256,
            "entries": {path: entry.to_dict() for path, entry in self.entries.items()},
        }

    @classmethod
    def from_dict(cls, data: Any) -> Manifest:
        """
        Build from parsed JSON, validating the schema and every entry path.

        Parameters
        ----------
        data : Any
            Parsed manifest JSON.

        Returns
        -------
        Manifest
            The validated manifest.

        Raises
        ------
        ValueError
            The data is not a manifest this version of rookery reads.
        """
        if not isinstance(data, dict):
            raise ValueError("manifest is not an object")
        if data.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"unsupported manifest schema {data.get('schema_version')!r}")
        if data.get("algorithm") != ALGORITHM:
            raise ValueError(f"unsupported digest algorithm {data.get('algorithm')!r}")
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, dict):
            raise ValueError("manifest entries are not an object")
        entries: dict[str, Entry] = {}
        for path, raw in raw_entries.items():
            if not _is_relative_posix(path):
                raise ValueError(f"entry path {path!r} is not a relative path inside the install")
            entries[path] = Entry.from_dict(raw)
        return cls(
            version=_require(data, "version", str),
            upstream_id=_require(data, "upstream_id", str),
            origin=_require(data, "origin", str),
            created_at=_require(data, "created_at", str),
            entries=entries,
        )


@dataclass
class Verification:
    """
    Differences between an install directory and its manifest.

    Attributes
    ----------
    missing : list[str]
        Recorded paths absent on disk.
    modified : list[str]
        Recorded paths whose type, mode, size, link target, or contents differ.
    extra : list[str]
        Paths on disk the manifest does not record.
    changing : list[str]
        Files whose stat moved during every attempt to read them.
    unreadable : list[str]
        Paths that could not be read, with the error appended.
    hashed : int
        Number of files whose contents were read.
    refreshed : dict[str, Entry]
        Entries whose contents matched, with the fingerprint and racy mark the
        verification observed, for a caller that rewrites the manifest.
    """

    missing: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    changing: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    hashed: int = 0
    refreshed: dict[str, Entry] = field(default_factory=dict)


def manifest_path(install_dir: Path) -> Path:
    """
    Return the manifest path for an install directory.

    Parameters
    ----------
    install_dir : Path
        Program install directory.

    Returns
    -------
    Path
        Path of `.rookery-manifest.json` inside it.
    """
    return install_dir / MANIFEST_FILENAME


def read_manifest(install_dir: Path) -> Manifest | None:
    """
    Read and validate an install's manifest.

    Parameters
    ----------
    install_dir : Path
        Program install directory.

    Returns
    -------
    Manifest | None
        The manifest, or None when the install has none.

    Raises
    ------
    ValueError
        The manifest exists but is not valid JSON or fails validation.
    OSError
        The manifest exists but cannot be read.
    """
    path = manifest_path(install_dir)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"manifest is not valid JSON: {error}") from None
    return Manifest.from_dict(data)


def write_manifest(install_dir: Path, manifest: Manifest) -> None:
    """
    Write a manifest atomically into its install directory.

    Parameters
    ----------
    install_dir : Path
        Program install directory.
    manifest : Manifest
        Manifest to write.
    """
    atomic_write_text(manifest_path(install_dir), json.dumps(manifest.to_dict(), separators=(",", ":")) + "\n")


def build_manifest(install_dir: Path, version: str, upstream_id: str, origin: str = "install") -> Manifest:
    """
    Record every path beneath an install directory with content hashes.

    Parameters
    ----------
    install_dir : Path
        Program install directory, in its final location.
    version : str
        Version installed.
    upstream_id : str
        Upstream identity installed.
    origin : str
        "install" or "adopted", by default "install".

    Returns
    -------
    Manifest
        The recorded manifest.

    Raises
    ------
    RuntimeError
        A file kept changing while it was read.
    OSError
        A path could not be read.
    """
    # The install wrote these files moments ago; waiting out the timestamp granularity
    # first leaves only files written during the pass inside the racy window
    cutoff = racy_cutoff(install_dir, settle=True)
    walked = dict(_walk(install_dir))
    entries: dict[str, Entry] = {}
    files: list[tuple[str, os.stat_result]] = []
    for path, st in walked.items():
        if stat.S_ISLNK(st.st_mode):
            entries[path] = Entry(type="symlink", target=str((install_dir / path).readlink()))
        elif stat.S_ISDIR(st.st_mode):
            entries[path] = Entry(type="dir", mode=stat.S_IMODE(st.st_mode))
        elif stat.S_ISREG(st.st_mode):
            files.append((path, st))
    hashes = _hash_files(install_dir, files)
    for path, _ in files:
        result = hashes[path]
        if result is None:
            raise RuntimeError(f"{install_dir / path} kept changing while it was recorded")
        if isinstance(result, OSError):
            raise result
        digest, final = result
        entries[path] = Entry(
            type="file",
            mode=stat.S_IMODE(final.st_mode),
            size=final.st_size,
            sha256=digest,
            fingerprint=Fingerprint.of(final),
            racy=_is_racy(final, cutoff),
        )
    return Manifest(
        version=version,
        upstream_id=upstream_id,
        origin=origin,
        created_at=utc_now_iso(),
        entries=entries,
    )


def verify_manifest(install_dir: Path, manifest: Manifest, deep: bool, cutoff: int | None = None) -> Verification:
    """
    Compare an install directory with its manifest.

    Parameters
    ----------
    install_dir : Path
        Program install directory.
    manifest : Manifest
        The install's manifest.
    deep : bool
        True hashes every file; False hashes only files whose fingerprint moved or whose
        entry is racy.
    cutoff : int | None
        Racy cutoff from `racy_cutoff`, taken by a caller that will rewrite the
        manifest, so `refreshed` carries racy marks against it. None keeps each entry's
        recorded mark.

    Returns
    -------
    Verification
        Every difference found.
    """
    result = Verification()
    try:
        walked = dict(_walk(install_dir))
    except OSError as error:
        result.unreadable.append(f"{install_dir}: {error.strerror}")
        return result

    to_hash: list[tuple[str, os.stat_result]] = []
    for path, entry in manifest.entries.items():
        st = walked.get(path)
        if st is None:
            result.missing.append(path)
            continue
        kind = _entry_type(st)
        if kind != entry.type:
            result.modified.append(path)
            continue
        if kind == "symlink":
            try:
                if str((install_dir / path).readlink()) != entry.target:
                    result.modified.append(path)
            except OSError as error:
                result.unreadable.append(f"{path}: {error.strerror}")
            continue
        if stat.S_IMODE(st.st_mode) != entry.mode:
            result.modified.append(path)
            continue
        if kind == "dir":
            continue
        if st.st_size != entry.size:
            result.modified.append(path)
            continue
        if deep or entry.racy or entry.fingerprint != Fingerprint.of(st):
            to_hash.append((path, st))

    hashes = _hash_files(install_dir, to_hash)
    result.hashed = len(to_hash)
    for path, _ in to_hash:
        outcome = hashes[path]
        entry = manifest.entries[path]
        if outcome is None:
            result.changing.append(path)
        elif isinstance(outcome, OSError):
            result.unreadable.append(f"{path}: {outcome.strerror}")
        else:
            digest, final = outcome
            if digest != entry.sha256:
                result.modified.append(path)
            else:
                racy = entry.racy if cutoff is None else _is_racy(final, cutoff)
                result.refreshed[path] = replace(entry, fingerprint=Fingerprint.of(final), racy=racy)

    result.extra = sorted(path for path in walked if path not in manifest.entries)
    for paths in (result.missing, result.modified, result.changing):
        paths.sort()
    return result


def racy_cutoff(install_dir: Path, settle: bool = False) -> int:
    """
    Take the time, by the install filesystem's clock, before which timestamps are safe.

    A probe file written in the install directory gives the filesystem's current time
    at its own granularity. Timestamps at or after the probe time less a margin count as
    racy: a write that lands in the same timestamp tick as a read leaves the stat
    unchanged. The probe precedes every read of the pass, so the rule is conservative
    for each file the pass reads.

    Parameters
    ----------
    install_dir : Path
        Program install directory, which must exist.
    settle : bool
        Wait one margin and probe again, so files written before the call fall outside
        the window. By default False.

    Returns
    -------
    int
        Cutoff in nanoseconds since the epoch.
    """
    now = _probe_time(install_dir)
    margin = COARSE_MARGIN_NS if now % 1_000_000_000 == 0 else FINE_MARGIN_NS
    if settle:
        time.sleep(margin / 1_000_000_000)
        now = _probe_time(install_dir)
    return now - margin


def _probe_time(install_dir: Path) -> int:
    """
    Read the filesystem's current time from a probe file's modification time.

    Parameters
    ----------
    install_dir : Path
        Directory to probe in.

    Returns
    -------
    int
        Probe mtime in nanoseconds since the epoch.
    """
    probe = temp_name_for(install_dir / "probe")
    try:
        probe.write_bytes(b"")
        return probe.lstat().st_mtime_ns
    finally:
        discard_path(probe)


def _is_racy(st: os.stat_result, cutoff: int) -> bool:
    """
    Report whether a file's timestamps fall inside the racy window.

    Parameters
    ----------
    st : os.stat_result
        The file's stat at hashing time.
    cutoff : int
        Cutoff from `racy_cutoff`.

    Returns
    -------
    bool
        True when either timestamp is at or after the cutoff.
    """
    return st.st_mtime_ns >= cutoff or st.st_ctime_ns >= cutoff


def _walk(install_dir: Path) -> Iterator[tuple[str, os.stat_result]]:
    """
    Yield every recordable path beneath an install directory with its lstat.

    Symlinks are reported and never followed, at any depth, so a directory replaced by
    a symlink shows up as a type change with its recorded contents missing.

    Parameters
    ----------
    install_dir : Path
        Program install directory.

    Yields
    ------
    tuple[str, os.stat_result]
        POSIX path relative to the install dir, and the path's lstat.
    """
    pending = [""]
    while len(pending) > 0:
        relative = pending.pop()
        with os.scandir(install_dir / relative if relative != "" else install_dir) as listing:
            for item in listing:
                name = item.name
                if is_temp_name(name) or (relative == "" and name in EXCLUDED_NAMES):
                    continue
                st = item.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode) and name in EXCLUDED_DIRS:
                    continue
                path = f"{relative}/{name}" if relative != "" else name
                yield path, st
                if stat.S_ISDIR(st.st_mode):
                    pending.append(path)


def _entry_type(st: os.stat_result) -> EntryType | None:
    """
    Classify a stat result as a recordable entry type.

    Parameters
    ----------
    st : os.stat_result
        Result of an lstat call.

    Returns
    -------
    EntryType | None
        The entry type, or None for sockets, devices, and FIFOs.
    """
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return None


type HashOutcome = tuple[str, os.stat_result] | OSError | None


def _hash_files(install_dir: Path, files: Iterable[tuple[str, os.stat_result]]) -> dict[str, HashOutcome]:
    """
    Hash files on a bounded thread pool, largest first, reusing hashes across hardlinks.

    Parameters
    ----------
    install_dir : Path
        Program install directory.
    files : Iterable[tuple[str, os.stat_result]]
        Relative paths with the lstat taken when they were found.

    Returns
    -------
    dict[str, HashOutcome]
        Per path: the digest and the stat bracketing a stable read, None when the file
        kept changing, or the OSError that stopped the read.
    """
    by_inode: dict[tuple[int, int], list[str]] = {}
    sizes: dict[tuple[int, int], int] = {}
    for path, st in files:
        key = (st.st_dev, st.st_ino)
        by_inode.setdefault(key, []).append(path)
        sizes[key] = st.st_size
    order = sorted(by_inode, key=lambda key: sizes[key], reverse=True)
    workers = max(1, min(MAX_HASH_WORKERS, os.cpu_count() or 1, len(order)))
    outcomes: dict[str, HashOutcome] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = pool.map(lambda key: _stable_hash(install_dir / by_inode[key][0]), order)
        for key, outcome in zip(order, results, strict=True):
            for path in by_inode[key]:
                outcomes[path] = outcome
    return outcomes


def _stable_hash(path: Path) -> HashOutcome:
    """
    Hash a file, retrying while its stat moves during the read.

    Parameters
    ----------
    path : Path
        File to hash.

    Returns
    -------
    HashOutcome
        The hex digest with the stat taken after the read, None when the stat moved on
        every attempt, or the OSError that stopped the read.
    """
    try:
        for _ in range(STABLE_READ_ATTEMPTS):
            before = path.lstat()
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                digest = hashlib.file_digest(handle, ALGORITHM).hexdigest()
            after = path.lstat()
            if Fingerprint.of(before) == Fingerprint.of(after) and before.st_mode == after.st_mode:
                return digest, after
    except OSError as error:
        return error
    return None


def _require[T](data: dict[str, Any], key: str, kind: type[T]) -> T:
    """
    Read a required field of a given type from parsed JSON.

    Parameters
    ----------
    data : dict[str, Any]
        Parsed JSON object.
    key : str
        Field name.
    kind : type[T]
        Expected Python type.

    Returns
    -------
    T
        The field value.

    Raises
    ------
    ValueError
        The field is absent or has another type.
    """
    value = data.get(key)
    # bool is a subclass of int, which a numeric field must not accept
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ValueError(f"field {key!r} is missing or not a {kind.__name__}")
    return value


def _is_relative_posix(path: Any) -> bool:
    """
    Report whether a manifest key names a path strictly inside the install directory.

    Parameters
    ----------
    path : Any
        Manifest entry key.

    Returns
    -------
    bool
        True for a non-empty relative POSIX path without "." or ".." components.
    """
    if not isinstance(path, str) or path == "" or path.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))
