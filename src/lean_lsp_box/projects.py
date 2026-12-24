# ================================== CLAUDE ===================================
# Validation and inspection of projects, on the host.
#
# Everything inside a project directory may have been written by untrusted Lean
# code from an earlier session. This module is therefore the only host code to
# look inside one, and it never follows symlinks while doing so.
# =============================================================================
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ROOT = Path.home() / "lean-projects"
MAX_METADATA_BYTES = 1024 * 1024

# CLAUDE:  A leading letter rules out "..", hidden directories and names which look like options to Podman.
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
TOOLCHAIN = re.compile(r"leanprover/lean4:[A-Za-z0-9][A-Za-z0-9.-]{0,63}")
REVISION = re.compile(r"[0-9a-f]{40}")
PACKAGE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")

# CLAUDE:  A root module with one of these names would clash with a library, giving baffling import errors.
RESERVED_MODULES = {
    "aesop", "batteries", "cli", "importgraph", "init", "lake", "lean", "leansearchclient",
    "mathlib", "plausible", "proofwidgets", "qq", "std", "template",
}  # fmt: skip


class ProjectError(Exception):
    """An expected failure, whose message is meant for Claude or the user."""


# ================================== CLAUDE ===================================
# What a project needs from an image.
#
# toolchain: the contents of lean-toolchain.
# packages: revisions of the locked Git dependencies, by package name.
# shareable: whether an image's packages could stand in for the project's own.
#     False if there are local dependencies or a non-standard packages directory.
# =============================================================================
@dataclass(frozen=True)
class Requirements:
    toolchain: str
    packages: dict[str, str] = field(default_factory=dict)
    shareable: bool = True

    @property
    def mathlib(self) -> str | None:
        return self.packages.get("mathlib")


# ================================== CLAUDE ===================================
# Checks a project's name, and nothing else.
#
# name: the name supplied by Claude or the user.
# Throws ProjectError if it is not acceptable.
# =============================================================================
def check_name(name: str) -> str:
    if not NAME.fullmatch(name):
        raise ProjectError(
            "Invalid project name: use up to 64 letters, digits, hyphens and underscores, starting with a letter."
        )
    return name


# ================================== CLAUDE ===================================
# Derives the root module from a project's name, for example "my-proof" gives
# "MyProof", following Lean's naming convention.
#
# name: a valid project name.
# Throws ProjectError if the module would clash with a library.
# =============================================================================
def module_name(name: str) -> str:
    module = "".join(part[0].upper() + part[1:] for part in re.split(r"[-_]+", name) if part)
    if module.lower() in RESERVED_MODULES:
        raise ProjectError(f"The name {name!r} would clash with an existing Lean library. Choose another.")
    return module


# ================================== CLAUDE ===================================
# Reads a small file from a project without trusting it in any way.
#
# O_NOFOLLOW stops a symlink from exposing another host file, O_NONBLOCK stops a
# FIFO from hanging the server, and the limit stops a vast file from exhausting
# memory.
#
# path: the file, whose parent must be a checked project directory.
# Returns None if the file does not exist.
# Throws ProjectError if it is anything but a small regular UTF-8 file.
# =============================================================================
def read_untrusted(path: Path) -> str | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise ProjectError(f"{path.name} must be a readable, regular file.") from None
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ProjectError(f"{path.name} must be a readable, regular file.")
        data = file.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ProjectError(f"{path.name} is too large.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ProjectError(f"{path.name} is not valid UTF-8.") from None


# ================================== CLAUDE ===================================
# Describes what kind of file is at a path, without following symlinks.
#
# path: the path to examine.
# Returns "missing", "directory", "file", "symlink" or "other".
# Throws OSError if the parent directory is inaccessible.
# =============================================================================
def kind(path: Path) -> str:
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    return "file" if stat.S_ISREG(mode) else "other"


# ================================== CLAUDE ===================================
# Finds an existing project.
#
# root: the projects directory.
# name: the project's name.
# Throws ProjectError if the name is invalid, if there is no such directory, or
# if the project, its .git or its .lake is a symlink. A symlink could redirect a
# mount to some other part of the host.
# =============================================================================
def find_project(root: Path, name: str) -> Path:
    path = root.resolve() / check_name(name)
    found = kind(path)
    if found == "missing":
        raise ProjectError(f"There is no project called {name!r}.")
    if found != "directory":
        raise ProjectError(f"{name!r} is not a plain directory. Symlinked projects are not supported.")
    if kind(path / ".git") not in ("missing", "directory", "file"):
        raise ProjectError(f"The .git of {name!r} is not a plain file or directory, so it cannot be protected.")
    if kind(path / ".lake") not in ("missing", "directory"):
        raise ProjectError(f"The .lake of {name!r} is not a plain directory.")
    return path


# ================================== CLAUDE ===================================
# Lists the Lean projects in the projects directory.
#
# root: the projects directory, which need not exist yet.
# Returns pairs of name and toolchain, the latter being None if unreadable.
# Throws OSError if the directory is inaccessible.
# =============================================================================
def list_projects(root: Path) -> list[tuple[str, str | None]]:
    if not root.is_dir():
        return []
    result = []
    for path in sorted(root.iterdir()):
        if not NAME.fullmatch(path.name) or kind(path) != "directory" or kind(path / "lean-toolchain") == "missing":
            continue
        try:
            result.append((path.name, read_toolchain(path)))
        except ProjectError:
            result.append((path.name, None))
    return result


# ================================== CLAUDE ===================================
# Reads a project's toolchain.
#
# path: a project directory.
# Throws ProjectError if there is none or it is not an official Lean 4 release.
# The invalid value is not repeated, as it may not be what it claims to be.
# =============================================================================
def read_toolchain(path: Path) -> str:
    text = read_untrusted(path / "lean-toolchain")
    if text is None:
        raise ProjectError("This is not a Lean project: it has no lean-toolchain file.")
    if not TOOLCHAIN.fullmatch(text.strip()):
        raise ProjectError("lean-toolchain does not name an official toolchain (leanprover/lean4:...).")
    return text.strip()


# ================================== CLAUDE ===================================
# Extracts the locked dependencies from the text of a manifest.
#
# text: the contents of lake-manifest.json.
# Returns the package revisions, and whether they may be shared; see
# Requirements.
# Throws ProjectError if the manifest is malformed.
# =============================================================================
def parse_manifest(text: str) -> tuple[dict[str, str], bool]:
    packages: dict[str, str] = {}
    try:
        manifest = json.loads(text)
        shareable = manifest.get("packagesDir", ".lake/packages") == ".lake/packages"
        for package in manifest["packages"]:
            if package.get("type") != "git":
                shareable = False
                continue
            # CLAUDE:  Lean quotes names which are not identifiers, such as «doc-gen4», but directories lack the quotes.
            name, revision = package["name"].strip("«»"), package["rev"]
            if not PACKAGE.fullmatch(name) or not REVISION.fullmatch(revision):
                raise ValueError
            packages[name] = revision
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ProjectError("lake-manifest.json is malformed.") from None
    return packages, shareable


# ================================== CLAUDE ===================================
# Determines what a project needs.
#
# path: a project directory.
# Throws ProjectError if its toolchain or manifest is missing or malformed.
# =============================================================================
def read_requirements(path: Path) -> Requirements:
    toolchain = read_toolchain(path)
    if kind(path / "lakefile.toml") != "file" and kind(path / "lakefile.lean") != "file":
        raise ProjectError("This is not a Lean project: it has no lakefile.")
    text = read_untrusted(path / "lake-manifest.json")
    # CLAUDE:  A project without dependencies may legitimately lack a manifest.
    packages, shareable = parse_manifest(text) if text is not None else ({}, True)
    return Requirements(toolchain, packages, shareable)


# ================================== CLAUDE ===================================
# Lists locked packages which have not been downloaded into the project.
#
# path: a project directory.
# requirements: the result of read_requirements.
# Throws OSError if the project is inaccessible.
# =============================================================================
def missing_packages(path: Path, requirements: Requirements) -> list[str]:
    directory = path / ".lake" / "packages"
    return sorted(name for name in requirements.packages if kind(directory / name) != "directory")
