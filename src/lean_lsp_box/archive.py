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
from pathlib import Path
from typing import BinaryIO

MAX_BYTES = 512 * 1024 * 1024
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
# Limits how much can be read from a stream, since the headers of a tar archive
# are read into memory whole, whatever size they claim to be.
#
# stream: the stream to read from.
# =============================================================================
class LimitedReader:
    def __init__(self, stream: BinaryIO):
        self.stream = stream
        self.remaining = MAX_BYTES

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
            raise ArchiveError(f"The project is larger than {MAX_BYTES // 1024**2} MiB.")
        return data


# ================================== CLAUDE ===================================
# Writes a project to a stream. Git data is left out because the sandbox has no
# use for it, and it may hold credentials. Build products are left out because
# the sandbox makes its own.
#
# source: the project's directory on the host.
# stream: where to write the archive.
# Throws OSError if a file cannot be read or the stream is closed early.
# =============================================================================
def pack(source: Path, stream: BinaryIO) -> None:
    # ================================ CLAUDE =================================
    # Decides whether an entry is packed, and removes the host user's identity.
    #
    # entry: the entry about to be packed.
    # Returns None to leave it out, including everything beneath it.
    # Never throws.
    # =========================================================================
    def select(entry: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if Path(entry.name).name in NOT_IMPORTED or not (entry.isfile() or entry.isdir() or entry.issym()):
            return None
        entry.uid = entry.gid = 0
        entry.uname = entry.gname = ""
        return entry

    with tarfile.open(fileobj=stream, mode="w|") as archive:
        # CLAUDE:  The entries are added singly, as adding "." would also transfer the directory's own permissions.
        for path in sorted(source.iterdir()):
            archive.add(path, arcname=path.name, filter=select)


# ================================== CLAUDE ===================================
# Creates a directory from an untrusted archive.
#
# Links are skipped, so no later entry can be written through one. File modes
# are ignored, so nothing arrives executable. All is first written to a private
# temporary directory, so that a rejected archive leaves nothing behind.
#
# stream: the archive.
# destination: the directory to create, which must not exist.
# Returns the names of entries which were skipped, quoted for safe display.
# Throws ArchiveError if the archive is malformed, malicious or too large, and
# OSError if the destination cannot be written.
# =============================================================================
def unpack(stream: BinaryIO, destination: Path) -> list[str]:
    if os.path.lexists(destination):
        raise ArchiveError(f"{destination} already exists. Export to a new directory.")
    skipped: list[str] = []
    written = 0
    temporary = Path(tempfile.mkdtemp(prefix=".lean-lsp-box-", dir=destination.parent))
    try:
        with tarfile.open(fileobj=LimitedReader(stream), mode="r|") as archive:
            for count, entry in enumerate(archive):
                if count >= MAX_ENTRIES:
                    raise ArchiveError(f"The project has more than {MAX_ENTRIES} files.")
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
                if written > MAX_BYTES:
                    raise ArchiveError(f"The project is larger than {MAX_BYTES // 1024**2} MiB.")
                target.parent.mkdir(parents=True, exist_ok=True)
                contents = archive.extractfile(entry)
                assert contents is not None
                # CLAUDE:  Mode "x" refuses duplicates, which honest archives do not contain.
                with target.open("xb") as file:
                    shutil.copyfileobj(contents, file)
        temporary.chmod(0o755)
        # CLAUDE:  Unlike a move, rename cannot place the result inside a directory created in the meantime.
        os.rename(temporary, destination)
    except (tarfile.TarError, FileExistsError, NotADirectoryError, ValueError) as error:
        raise ArchiveError(f"The archive is malformed: {error}") from None
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return skipped
