# ================================== CLAUDE ===================================
# Copying a project's git history between the host and the sandbox.
#
# A .git is never copied. The sandbox's could run programs on the host, named in
# its configuration and hooks, while the host's may hold credentials. Instead
# the history travels as a bundle, which holds nothing but commits, files and
# the names of branches and tags. At the destination, git puts these into a
# repository which it has newly made. On the host, it also checks them.
# =============================================================================
from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from lean_lsp_box.archive import NOT_IMPORTED, ArchiveError

# ================================== CLAUDE ===================================
# Exports from the container. The output is the current branch (empty if there is
# none), core.autocrlf and core.eol, each on a line, and then the bundle.
#
# References are given by their full names, since git silently leaves out a
# branch and a tag which share a short name. The comparison guards against any
# other reason for which it might omit one.
# =============================================================================
BUNDLE_SCRIPT = """
set -e
cd /project
[ -d .git ] && git rev-parse -q --verify HEAD > /dev/null || { echo 'There are no commits.' >&2; exit 1; }
{ echo HEAD; git for-each-ref --format='%(refname)' refs/heads refs/tags; } > /tmp/wanted
git bundle create -q /tmp/bundle --stdin < /tmp/wanted
git bundle list-heads /tmp/bundle | cut -d ' ' -f 2- | sort > /tmp/packed
sort /tmp/wanted | cmp - /tmp/packed >&2 || { echo 'Some branches or tags could not be packed.' >&2; exit 1; }
git symbolic-ref -q HEAD || echo
git config --get core.autocrlf || echo
git config --get core.eol || echo
exec cat /tmp/bundle
"""
# ================================== CLAUDE ===================================
# Imports into the container, from the archive written by Bundle.send. The
# arguments are the identity for commits, the current branch, the values of
# SETTINGS, and what to fetch.
# =============================================================================
UNBUNDLE_SCRIPT = """
set -e
mkdir /tmp/in
tar --extract --directory=/tmp/in --no-same-owner
cd /project
git init -q -b main --template=
git config user.name "$1"
git config user.email "$2"
branch=$3
shift 3
for name in core.fileMode core.symlinks core.autocrlf core.eol; do
    [ -z "$1" ] || git config "$name" "$1"
    shift
done
mkdir -p .git/info
cp /tmp/in/exclude /tmp/in/attributes .git/info/
git fetch -q --no-tags --no-recurse-submodules --update-head-ok --no-write-fetch-head /tmp/in/bundle "$@"
git symbolic-ref HEAD "$branch"
git read-tree HEAD
"""
STATUS = ["status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"]
# CLAUDE:  Without these, files could seem modified merely because they were copied. No other setting is carried over.
SETTINGS = ("core.fileMode", "core.symlinks", "core.autocrlf", "core.eol")
CONVERSIONS = {"core.autocrlf": {"true", "false", "input"}, "core.eol": {"lf", "crlf", "native"}}
PLAIN_IMPORT = "Import it without --history instead."
DETACHED_BRANCH = "refs/heads/detached-head"
# CLAUDE:  Far beyond any real directory. Git needs to hold only one in memory at a time, and so do we.
MAX_TREE_BYTES = 64 * 1024 * 1024


# ================================== CLAUDE ===================================
# The environment for the host's git. Variables such as GIT_DIR, which are set
# when called from a hook, would direct it to some other repository. Those which
# say where the user's settings are must be kept.
#
# Never throws.
# =============================================================================
def environment() -> dict[str, str]:
    kept = {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}
    return {name: value for name, value in os.environ.items() if name in kept or not name.startswith("GIT_")}


# ================================== CLAUDE ===================================
# Runs the host's git on a repository.
#
# repository: the directory which contains, or will contain, the .git.
# arguments: the arguments for git.
# stdin: data for its standard input.
# Returns its standard output.
# Throws ArchiveError if it fails, which for `fetch` means that the history is
# damaged or was refused by git's checks.
# =============================================================================
def git(repository: Path, *arguments: str, stdin: bytes = b"") -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repository), "-c", "gc.auto=0", "-c", "maintenance.auto=false", *arguments],
        env=environment(),
        input=stdin,
        capture_output=True,
    )
    if result.returncode != 0:
        # CLAUDE:  The message may quote names from the sandbox, so it is stripped of terminal control sequences.
        detail = ascii(result.stderr.decode("utf-8", "replace").strip()[-1000:])
        raise ArchiveError(f"The git history could not be copied: {detail}")
    return result.stdout


# ================================== CLAUDE ===================================
# Reads one of the user's git settings.
#
# repository: the repository to which it applies.
# name: the setting's name.
# kind: how git should interpret it, for example "path" to expand "~".
# Returns "" if it is not set.
# Throws ArchiveError if the value is invalid.
# =============================================================================
def setting(repository: Path, name: str, kind: str = "") -> str:
    # CLAUDE:  With a default, git succeeds if there is no such setting, so any failure is a real one.
    options = [f"--type={kind}"] if kind else ["--default="]
    try:
        return os.fsdecode(git(repository, "config", *options, "--get", name)).strip()
    except ArchiveError:
        if kind:
            return ""
        raise


# ================================== CLAUDE ===================================
# Chooses the branch which will be current at the destination, and what to fetch.
#
# branch: the full name of the current branch, or "" if there is none, in which
#     case the current commit is given a branch of its own.
# existing: the full names of all branches and tags.
# Never throws.
# =============================================================================
def references(branch: str, existing: list[str]) -> tuple[str, list[str]]:
    result = ["refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
    if branch:
        return branch, result
    branch, number = DETACHED_BRANCH, 1
    # CLAUDE:  Git stores names as paths, so "a" cannot exist beside "a/b" either.
    while any(name == branch or name.startswith(f"{branch}/") for name in existing):
        number += 1
        branch = f"{DETACHED_BRANCH}-{number}"
    return branch, [*result, f"HEAD:{branch}"]


# ================================== CLAUDE ===================================
# Finds out whether any directory in the history contains something called HEAD.
# If checked out, such a directory might itself pass for a git repository, whose
# configuration git would obey when run inside it. Git does not check for this.
#
# Every directory is examined, rather than the paths listed by `git rev-list`,
# since that lists identical files only once, under a single name.
#
# repository: the directory which contains the .git.
# Throws ArchiveError if a directory is absurdly large, or if git fails.
# =============================================================================
def contains_head(repository: Path) -> bool:
    objects = git(repository, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)")
    trees = [line[5:] for line in objects.splitlines() if line.startswith(b"tree ")]
    # CLAUDE:  The names go through a file, as writing and reading pipes in turn could make both sides wait for ever.
    with tempfile.TemporaryFile() as names:
        names.write(b"\n".join(trees) + b"\n")
        names.seek(0)
        process = subprocess.Popen(
            ["git", "-C", str(repository), "cat-file", "--batch=%(objectsize)"],
            env=environment(),
            stdin=names,
            stdout=subprocess.PIPE,
        )
        assert process.stdout is not None
        try:
            for _ in trees:
                # CLAUDE:  Each object is preceded by a line with its size, and followed by a newline.
                size = process.stdout.readline(100).strip()
                if not size.isdigit() or int(size) > MAX_TREE_BYTES:
                    raise ArchiveError("The git history could not be copied: it is damaged, or has an absurdly large directory.")
                tree = process.stdout.read(int(size) + 1)
                entry = 0
                while entry < int(size):
                    # CLAUDE:  An entry is "MODE NAME", a zero byte, and then a hash of 20 bytes.
                    zero = tree.index(b"\0", entry)
                    if tree[entry:zero].partition(b" ")[2].lower() == b"head":
                        return True
                    entry = zero + 21
        finally:
            process.kill()
            process.stdout.close()
            process.wait()
    return False


# ================================== CLAUDE ===================================
# The history of a repository on the host, ready to be imported.
#
# file: the bundle.
# branch: the full name of the branch to make current.
# fetch: what to fetch from the bundle.
# settings: the values of SETTINGS, "" meaning unset.
# exclude: the user's private rules on what to ignore. Without them, Claude might
#     commit files which the user never meant to be committed.
# attributes: the user's private rules on line endings.
# changed: the files which git considers changed or untracked; see changes.
# =============================================================================
@dataclass(frozen=True)
class Bundle:
    file: Path
    branch: str
    fetch: list[str]
    settings: list[str]
    exclude: bytes
    attributes: bytes
    changed: set[bytes]

    # ================================ CLAUDE =================================
    # The arguments for UNBUNDLE_SCRIPT, apart from the identity.
    #
    # Never throws.
    # =========================================================================
    def arguments(self) -> list[str]:
        return [self.branch, *self.settings, *self.fetch]

    # ================================ CLAUDE =================================
    # Writes the input for UNBUNDLE_SCRIPT.
    #
    # stream: where to write it.
    # Throws OSError if the stream is closed early.
    # =========================================================================
    def send(self, stream: BinaryIO) -> None:
        with tarfile.open(fileobj=stream, mode="w|") as archive:
            for name, content in (("exclude", self.exclude), ("attributes", self.attributes)):
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
            entry = tarfile.TarInfo("bundle")
            entry.size = self.file.stat().st_size
            with self.file.open("rb") as file:
                archive.addfile(entry, file)


# ================================== CLAUDE ===================================
# Extracts the names of changed files from the output of `git status`.
#
# status: the output of git with the arguments STATUS.
# Returns the names, except for those which are never imported.
# Never throws.
# =============================================================================
def changes(status: bytes) -> set[bytes]:
    skipped = {os.fsencode(name) for name in NOT_IMPORTED}
    # CLAUDE:  Whether a change is staged does not matter, as the imported repository begins with nothing staged.
    names = {line[3:] for line in status.split(b"\0") if line}
    return {name for name in names if not skipped & set(name.split(b"/"))}


# ================================== CLAUDE ===================================
# Collects the user's private rules of one kind.
#
# source: the repository.
# name: "exclude" or "attributes", the name of the file in .git/info.
# key: the setting which names the user's global file.
# default: the global file's name in git's configuration directory, if unset.
# Throws ArchiveError if git fails, and OSError if a file cannot be read.
# =============================================================================
def private_rules(source: Path, name: str, key: str, default: str) -> bytes:
    configuration = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    shared = source / (setting(source, key, "path") or configuration / "git" / default)
    own = source / os.fsdecode(git(source, "rev-parse", "--git-path", f"info/{name}")).rstrip("\n")
    # CLAUDE:  In this order, since later rules override earlier ones, and git gives precedence to the repository's own.
    return b"".join(path.read_bytes() + b"\n" for path in (shared, own) if path.is_file())


# ================================== CLAUDE ===================================
# Refuses repositories whose files and history would not correspond once each has
# been copied. Claude would then seem to have made changes, such as deleting
# files, which it might commit and the user might merge.
#
# source: the project's directory.
# Throws ArchiveError if the repository is unsuitable, or if git fails.
# =============================================================================
def check_repository(source: Path) -> None:
    top = None
    if os.path.lexists(source / ".git"):
        try:
            top = os.fsdecode(git(source, "rev-parse", "--show-toplevel")).rstrip("\n")
        except ArchiveError:
            pass
    # CLAUDE:  Given an invalid .git, git would silently use a repository which encloses the directory.
    if not top or not os.path.samefile(top, source):
        raise ArchiveError(f"{source} is not the top directory of a working git repository. {PLAIN_IMPORT}")
    if git(source, "rev-parse", "--show-object-format").strip() != b"sha1":
        raise ArchiveError(f"Repositories in SHA-256 format are not supported. {PLAIN_IMPORT}")
    if git(source, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ArchiveError("The repository is a shallow clone. Run `git fetch --unshallow` in it first.")
    try:
        git(source, "rev-parse", "-q", "--verify", "HEAD^{commit}")
    except ArchiveError:
        raise ArchiveError(f"The current branch has no commits. {PLAIN_IMPORT}") from None
    # CLAUDE:  "S" marks files outside a sparse checkout, and lower case those which git was told to assume unchanged.
    marks = {line[:1] for line in git(source, "ls-files", "-v", "-z").split(b"\0") if line}
    if any(mark == b"S" or mark.islower() for mark in marks):
        raise ArchiveError(f"The repository is a sparse checkout, or git disregards some of its files. {PLAIN_IMPORT}")
    entries = git(source, "ls-files", "-s", "-z") + git(source, "ls-tree", "-r", "-z", "HEAD")
    if any(line.startswith(b"160000 ") for line in entries.split(b"\0")):
        raise ArchiveError(f"The repository has submodules, in which git would not see Claude's changes. {PLAIN_IMPORT}")
    attributes = git(source, "check-attr", "-z", "--stdin", "filter", stdin=git(source, "ls-files", "-z")).split(b"\0")
    if set(attributes[2::3]) - {b"unspecified", b"unset"}:
        raise ArchiveError(f"The repository uses Git LFS or another filter, which the sandbox lacks. {PLAIN_IMPORT}")


# ================================== CLAUDE ===================================
# Packs the history of a repository on the host, having checked that it can be
# both imported and exported again.
#
# source: the project's directory.
# directory: a temporary directory for the bundle.
# Throws ArchiveError if the repository is unsuitable or git fails, and OSError
# if a file cannot be read or written.
# =============================================================================
def create_bundle(source: Path, directory: Path) -> Bundle:
    check_repository(source)
    file = directory / "bundle"
    names = git(source, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags")
    git(source, "bundle", "create", "-q", str(file), "--stdin", stdin=b"HEAD\n" + names)
    packed = {line.partition(b" ")[2] for line in git(source, "bundle", "list-heads", str(file)).splitlines()}
    if packed != {b"HEAD", *names.splitlines()}:
        raise ArchiveError(f"Git could not pack all branches and tags. {PLAIN_IMPORT}")

    current = git(source, "rev-parse", "--symbolic-full-name", "HEAD").strip()
    try:
        # CLAUDE:  Podman passes arguments on as JSON, which cannot represent anything else.
        branch = "" if current == b"HEAD" else current.decode("utf-8")
    except UnicodeDecodeError:
        raise ArchiveError(f"The name of the current branch is not valid UTF-8. {PLAIN_IMPORT}") from None
    rehearsal = directory / "rehearsal"
    rehearsal.mkdir()
    try:
        add_history(rehearsal, file, branch)
    except ArchiveError as error:
        raise ArchiveError(f"This history could be imported but never exported again. {PLAIN_IMPORT}\n{error}") from None

    target, fetch = references(branch, [os.fsdecode(name) for name in names.splitlines()])
    return Bundle(
        file,
        target,
        fetch,
        [setting(source, name) for name in SETTINGS],
        private_rules(source, "exclude", "core.excludesFile", "ignore"),
        private_rules(source, "attributes", "core.attributesFile", "attributes"),
        changes(git(source, "--no-optional-locks", *STATUS)),
    )


# ================================== CLAUDE ===================================
# Gives exported files a repository with the project's history. The files are
# left as they are, so uncommitted changes appear as such in `git status`.
#
# directory: the exported files, which cannot include a .git.
# bundle: the bundle made by BUNDLE_SCRIPT.
# branch: the full name of the current branch according to the sandbox, or "".
# conversions: values for the settings in CONVERSIONS according to the sandbox.
#     Without them, all files might seem to have changed line endings.
# Throws ArchiveError if the history is damaged or unsafe.
# =============================================================================
def add_history(directory: Path, bundle: Path, branch: str, conversions: dict[str, str] | None = None) -> None:
    # CLAUDE:  The empty template avoids installing hooks which the user may have configured for new repositories.
    git(directory, "init", "-q", "--template=")
    # CLAUDE:  Links in old commits could point anywhere on the host. This checks them out as plain text files.
    git(directory, "config", "core.symlinks", "false")
    # CLAUDE:  Exported files are never executable, which would otherwise appear as a change to every script.
    git(directory, "config", "core.fileMode", "false")
    for name, value in (conversions or {}).items():
        if value in CONVERSIONS[name]:
            git(directory, "config", name, value)
    heads = [os.fsdecode(line.partition(b" ")[2]) for line in git(directory, "bundle", "list-heads", str(bundle)).splitlines()]
    target, fetch = references(branch, heads)
    # CLAUDE:  fsckObjects rejects malformed objects, and files which would end up inside .git.
    options = ["-q", "--no-tags", "--no-recurse-submodules", "--update-head-ok", "--no-write-fetch-head"]
    git(directory, "-c", "fetch.fsckObjects=true", "fetch", *options, str(bundle), *fetch)
    if contains_head(directory):
        raise ArchiveError(
            "The git history could not be copied: it contains a file or directory called HEAD, which could make git "
            "run untrusted programs. Export without --history instead."
        )

    branches = os.fsdecode(git(directory, "for-each-ref", "--format=%(refname)", "refs/heads")).splitlines()
    if target not in branches:
        raise ArchiveError("The git history could not be copied: its current branch is missing.")
    git(directory, "symbolic-ref", "HEAD", target)
    git(directory, "read-tree", "HEAD")
