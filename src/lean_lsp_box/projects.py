# ================================== CLAUDE ===================================
# Validation of project names and of what a project says about itself.
#
# The host never opens a project's files. They are read by box_helper.py inside
# a container, and this module checks the text which comes back. That text may
# have been written by untrusted Lean code, so nothing here takes it on trust.
# =============================================================================
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# CLAUDE:  A leading letter rules out "..", hidden files and names which look like options to Podman.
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
# missing: locked packages which have not been downloaded into the project.
# =============================================================================
@dataclass(frozen=True)
class Requirements:
    toolchain: str
    packages: dict[str, str] = field(default_factory=dict)
    shareable: bool = True
    missing: tuple[str, ...] = ()

    # ================================ CLAUDE =================================
    # The locked revision of Mathlib, or None if the project does not use it.
    #
    # Never throws.
    # =========================================================================
    @property
    def mathlib(self) -> str | None:
        return self.packages.get("mathlib")


# ================================== CLAUDE ===================================
# Checks a project's name.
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
# Checks the text of a lean-toolchain file.
#
# text: the contents, or anything else if the file could not be read.
# Throws ProjectError if it does not name an official Lean 4 release. The value
# is not repeated, as a planted symlink can make it the text of another file.
# =============================================================================
def parse_toolchain(text: object) -> str:
    if text is None:
        raise ProjectError("This is not a Lean project: it has no lean-toolchain file.")
    if not isinstance(text, str) or not TOOLCHAIN.fullmatch(text.strip()):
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
def parse_manifest(text: object) -> tuple[dict[str, str], bool]:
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
# inspection: the reply of box_helper.py's "inspect" operation.
# Throws ProjectError if the toolchain or lakefile is missing, or if anything is
# malformed.
# =============================================================================
def parse_requirements(inspection: dict) -> Requirements:
    toolchain = parse_toolchain(inspection.get("toolchain"))
    if inspection.get("lakefile") is not True:
        raise ProjectError("This is not a Lean project: it has no lakefile.")
    manifest = inspection.get("manifest")
    # CLAUDE:  A project without dependencies may legitimately lack a manifest.
    packages, shareable = parse_manifest(manifest) if manifest is not None else ({}, True)
    present = inspection.get("present")
    if not isinstance(present, list):
        raise ProjectError("The project could not be inspected.")
    return Requirements(toolchain, packages, shareable, tuple(sorted(name for name in packages if name not in present)))
