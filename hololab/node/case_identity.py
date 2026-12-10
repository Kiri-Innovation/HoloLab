"""Bounded, fail-closed evidence for bytes observed on an execution node."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path

MAX_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = 16_384
MAX_DEPTH = 32
MAX_SECONDS = 12
LOCAL_FILESYSTEMS = {"ext4", "xfs", "btrfs", "zfs", "f2fs", "tmpfs"}


def observe_paths(paths: list[str]) -> dict[str, str] | None:
    """Digest regular files and directory trees, including their change witnesses.

    The witness includes ctime and inode so a replacement or write restored
    to identical bytes does not certify an earlier job. Symlinks and special
    files are deliberately unsupported. A second metadata traversal checks
    that entries read early in a tree remained stable through the byte scan.
    """
    remaining_bytes = MAX_BYTES
    visits = 0
    deadline = time.monotonic() + MAX_SECONDS
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
        trusted_devices = {
            line.split()[2]
            for line in mounts
            if line.split(" - ", 1)[1].split()[0] in LOCAL_FILESYSTEMS
        }
    except (OSError, IndexError):
        return None

    def count():
        nonlocal visits
        visits += 1
        if visits > 2 * MAX_ENTRIES or time.monotonic() > deadline:
            raise ValueError("identity scan limit exceeded")

    def stamp(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    def walk(path, parent_fd, entries, relative=(), *, hash_bytes):
        nonlocal remaining_bytes
        count()
        if len(relative) > MAX_DEPTH:
            raise ValueError("identity scan depth exceeded")
        info = os.stat(path, dir_fd=parent_fd, follow_symlinks=False)
        if f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}" not in trusted_devices:
            raise ValueError("filesystem change evidence is unavailable")
        is_directory = stat.S_ISDIR(info.st_mode)
        if not (is_directory or stat.S_ISREG(info.st_mode)):
            raise ValueError("unsupported input or output object")
        fd = os.open(path, flags | (os.O_DIRECTORY if is_directory else 0), dir_fd=parent_fd)
        try:
            before = stamp(info)
            if stamp(os.fstat(fd)) != before:
                raise ValueError("path changed before identity read")
            checksum = ""
            if is_directory:
                with os.scandir(fd) as items:
                    names = []
                    for item in items:
                        if len(names) >= MAX_ENTRIES or time.monotonic() > deadline:
                            raise ValueError("identity scan limit exceeded")
                        names.append(item.name)
                for name in sorted(names):
                    walk(name, fd, entries, (*relative, name), hash_bytes=hash_bytes)
            elif hash_bytes:
                remaining_bytes -= info.st_size
                if remaining_bytes < 0:
                    raise ValueError("identity byte limit exceeded")
                digest = hashlib.sha256()
                read = 0
                while block := os.read(fd, 1024 * 1024):
                    read += len(block)
                    if read > info.st_size or time.monotonic() > deadline:
                        raise ValueError("file changed or identity scan timed out")
                    digest.update(block)
                if read != info.st_size:
                    raise ValueError("file changed during identity read")
                checksum = digest.hexdigest()
            if stamp(os.fstat(fd)) != before:
                raise ValueError("path changed during identity read")
            entries[relative] = (before, checksum)
        finally:
            os.close(fd)

    result = {}
    observed = {}
    try:
        for raw in dict.fromkeys(paths):
            path = Path(raw)
            if not path.is_absolute() or path.resolve(strict=True) != path:
                return None
            entries = {}
            walk(path, None, entries, hash_bytes=True)
            observed[raw] = entries
        for raw, entries in observed.items():
            path = Path(raw)
            verified = {}
            walk(path, None, verified, hash_bytes=False)
            if path.resolve(strict=True) != path or verified != {
                name: (entry[0], "") for name, entry in entries.items()
            }:
                return None
            digest = hashlib.sha256()
            for name, (metadata, checksum) in entries.items():
                digest.update(repr((name, metadata, checksum)).encode("utf-8", "surrogateescape"))
                digest.update(b"\0")
            result[raw] = digest.hexdigest()
    except (OSError, ValueError, RuntimeError):
        return None
    return result
