# ================================== CLAUDE ===================================
# Moving projects between the host and the sandbox, as tar streams.
#
# `unpack` is the only place where anything written by untrusted code reaches
# the host's file system. It therefore creates nothing but plain files and
# directories, in a new directory of its own.
# =============================================================================
from __future__ import annotations

import os
import shutil
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

MIB = 1024 * 1024
MAX_BYTES = 512 * MIB
MAX_ENTRIES = 50_000

# ================================== CLAUDE ===================================
# Never exported. Git runs programs named in a repository's configuration, and
# Lake runs what it finds in .lake.
#
# HEAD is included because git treats any directory with HEAD, objects and refs
# as a repository, whatever its name. Without HEAD, none can be recognised.
#
# Names are compared in lower case, since the destination may be a Windows drive.
# =============================================================================
UNSAFE_NAMES = {".git", "git~1", ".lake", "head"}
NOT_IMPORTED = {".git", ".lake"}


class ArchiveError(Exception):
    """A project could not be imported or exported."""


# ================================== CLAUDE ===================================
# The error for a project which exceeds the limit on its size.
#
# limit: the limit in bytes.
# Never throws.
# =============================================================================
def too_large(limit: int) -> ArchiveError:
    return ArchiveError(f"The project is larger than {limit // MIB} MiB. Raise the limit with --max-size.")


# ================================== CLAUDE ===================================
# Limits how much can be read from a stream, since the headers of a tar archive
# are read into memory whole, whatever size they claim to be.
#
# stream: the stream to read from.
# limit: the number of bytes to permit.
# =============================================================================
class LimitedReader:
    def __init__(self, stream: BinaryIO, limit: int):
        self.stream = stream
        self.limit = limit
        self.remaining = limit

    # ================================ CLAUDE =================================
    # Reads like the underlying stream.
    #
    # size: the number of bytes wanted.
    # Throws ArchiveError once the limit is exceeded.
    # =========================================================================
    def read(self, size: int) -> bytes:
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise too_large(self.limit)
        return data


# ================================== CLAUDE ===================================
# What was put into an archive.
#
# entries: the number of files, directories and links.
# size: the size of the archive in bytes, which is what exporting limits.
# skipped: names of special files, such as sockets, which were left out.
# =============================================================================
@dataclass
class Packed:
    entries: int = 0
    size: int = 0
    skipped: list[str] = field(default_factory=list)

    # ================================ CLAUDE =================================
    # Whether `export` would refuse the project under its default limits.
    #
    # Never throws.
    # =========================================================================
    @property
    def exceeds_limits(self) -> bool:
        return self.entries > MAX_ENTRIES or self.size > MAX_BYTES


# ================================== CLAUDE ===================================
# Writes a project to a stream. Git data is left out because the sandbox has no
# use for it, and it may hold credentials. Build products are left out because
# the sandbox makes its own.
#
# source: the project's directory on the host.
# stream: where to write the archive.
# Throws OSError if a file cannot be read or the stream is closed early.
# =============================================================================
def pack(source: Path, stream: BinaryIO) -> Packed:
    packed = Packed()

    # ================================ CLAUDE =================================
    # Adds the contents of a directory.
    #
    # directory: the directory.
    # archive: the archive to which to add them.
    # Throws OSError if something cannot be read.
    # =========================================================================
    def add(directory: Path, archive: tarfile.TarFile) -> None:
        for path in sorted(directory.iterdir()):
            if path.name in NOT_IMPORTED:
                continue
            name = str(path.relative_to(source))
            entry = archive.gettarinfo(path, name)
            # CLAUDE:  Forgetting the files seen so far makes tarfile store each hard link as a file in its own right.
            archive.inodes.clear()
            if entry is None or not (entry.isfile() or entry.isdir() or entry.issym()):
                packed.skipped.append(ascii(name))
                continue
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            # ============================ CLAUDE =============================
            # Without its usual privileges, even the container's root is bound
            # by these permissions: it could neither fill a read-only directory
            # nor read a file closed to its owner.
            # =================================================================
            entry.mode = entry.mode & 0o777 | (0o700 if entry.isdir() else 0o600)
            if entry.isfile():
                with path.open("rb") as file:
                    archive.addfile(entry, file)
            else:
                archive.addfile(entry)
            packed.entries += 1
            packed.size = archive.offset
            if entry.isdir():
                add(path, archive)

    with tarfile.open(fileobj=stream, mode="w|") as archive:
        add(source, archive)
    return packed


# ================================== CLAUDE ===================================
# Creates a directory from an untrusted archive.
#
# Links are skipped, so no later entry can be written through one. File modes
# are ignored, so nothing arrives executable. All is first written to a private
# temporary directory, so that a rejected archive leaves nothing behind.
#
# stream: the archive.
# destination: the directory to create, which must not exist.
# max_bytes: the greatest permitted size of the archive.
# max_entries: the greatest permitted number of entries.
# finish: called with the temporary directory once it is complete. If it throws,
#     the destination is not created.
# Returns the names of entries which were skipped, quoted for safe display.
# Throws ArchiveError if the archive is malformed, malicious or too large, and
# OSError if the destination cannot be written.
# =============================================================================
def unpack(
    stream: BinaryIO,
    destination: Path,
    max_bytes: int = MAX_BYTES,
    max_entries: int = MAX_ENTRIES,
    finish: Callable[[Path], None] = lambda _: None,
) -> list[str]:
    if os.path.lexists(destination):
        raise ArchiveError(f"{destination} already exists. Export to a new directory.")
    skipped: list[str] = []
    written = 0
    temporary = Path(tempfile.mkdtemp(prefix=".lean-lsp-box-", dir=destination.parent))
    try:
        with tarfile.open(fileobj=LimitedReader(stream, max_bytes), mode="r|") as archive:
            for count, entry in enumerate(archive):
                if count >= max_entries:
                    raise ArchiveError(
                        f"The project has more than {max_entries} files. Raise the limit with --max-files."
                    )
                parts = [part for part in entry.name.split("/") if part not in ("", ".")]
                if entry.name.startswith("/") or ".." in parts:
                    raise ArchiveError(f"The archive contains an unsafe path: {entry.name!a}")
                if not parts:
                    continue
                # CLAUDE:  A sparse file may claim any size without occupying it, evading the limit on the stream.
                plain = entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not entry.issparse()
                if any(part.lower() in UNSAFE_NAMES for part in parts) or not (plain or entry.isdir()):
                    skipped.append(ascii(entry.name))
                    continue
                target = temporary.joinpath(*parts)
                if entry.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                written += entry.size
                if written > max_bytes:
                    raise too_large(max_bytes)
                target.parent.mkdir(parents=True, exist_ok=True)
                contents = archive.extractfile(entry)
                assert contents is not None
                # CLAUDE:  Mode "x" refuses duplicates, which honest archives do not contain.
                with target.open("xb") as file:
                    shutil.copyfileobj(contents, file)
        finish(temporary)
        temporary.chmod(0o755)
        # CLAUDE:  Unlike a move, rename cannot place the result inside a directory created in the meantime.
        os.rename(temporary, destination)
    except (tarfile.TarError, FileExistsError, NotADirectoryError, ValueError) as error:
        raise ArchiveError(f"The archive is malformed: {error}") from None
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return skipped
