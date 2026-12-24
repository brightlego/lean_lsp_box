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

import os
import subprocess
import tempfile
from pathlib import Path

from lean_lsp_box.archive import ArchiveError

# CLAUDE:  Exports from the container. The first line of output is the current branch, or empty if there is none.
BUNDLE_SCRIPT = """
cd /project && [ -d .git ] && git rev-parse -q --verify HEAD > /dev/null || { echo 'There are no commits.' >&2; exit 1; }
git symbolic-ref -q HEAD || echo
exec git bundle create -q - HEAD --branches --tags
"""
# CLAUDE:  Imports into the container, from standard input. The arguments are the current branch, and what to fetch.
UNBUNDLE_SCRIPT = """
set -e
cd /project
cat > /tmp/bundle
git init -q -b main --template=
git config user.name "$1"
git config user.email "$2"
branch=$3
shift 3
git fetch -q --no-tags --no-recurse-submodules --update-head-ok --no-write-fetch-head /tmp/bundle "$@"
git symbolic-ref HEAD "$branch"
git read-tree HEAD
"""
DETACHED_BRANCH = "refs/heads/detached-head"
CONTENTS = ("HEAD", "--branches", "--tags")
# CLAUDE:  Far beyond any real directory. Git needs to hold only one in memory at a time, and so do we.
MAX_TREE_BYTES = 64 * 1024 * 1024


# ================================== CLAUDE ===================================
# The environment for the host's git. Variables such as GIT_DIR, which are set
# when called from a hook, would direct it to some other repository.
#
# Never throws.
# =============================================================================
def environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}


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
# What to fetch from a bundle.
#
# branch: the full name of the current branch, or "" if there is none, in which
#     case the current commit is given a branch of its own.
# Never throws.
# =============================================================================
def references(branch: str) -> list[str]:
    result = ["refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
    return result if branch else [*result, f"HEAD:{DETACHED_BRANCH}"]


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
# Packs the history of a repository on the host.
#
# source: the project's directory.
# bundle: the file to create.
# Returns the full name of the current branch, or "" if there is none.
# Throws ArchiveError if the directory is not the top of a repository with a
# complete history, or if git fails.
# =============================================================================
def create_bundle(source: Path, bundle: Path) -> str:
    # CLAUDE:  In a subdirectory of a repository, the files and the history would not correspond.
    if not os.path.lexists(source / ".git"):
        raise ArchiveError(f"{source} is not the top directory of a git repository. Import it without --history.")
    if git(source, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ArchiveError("The repository is a shallow clone. Run `git fetch --unshallow` in it first.")
    if not git(source, "for-each-ref", "--count=1", "refs/heads", "refs/tags"):
        raise ArchiveError("The repository has no commits. Import it without --history.")
    git(source, "bundle", "create", "-q", str(bundle), *CONTENTS)
    # CLAUDE:  Unlike symbolic-ref, this succeeds without a current branch, printing just "HEAD".
    branch = git(source, "rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
    return "" if branch == "HEAD" else branch


# ================================== CLAUDE ===================================
# Gives exported files a repository with the project's history. The files are
# left as they are, so uncommitted changes appear as such in `git status`.
#
# directory: the exported files, which cannot include a .git.
# bundle: the bundle made by BUNDLE_SCRIPT.
# branch: the full name of the current branch according to the sandbox, or "".
# Throws ArchiveError if the history is damaged or unsafe.
# =============================================================================
def add_history(directory: Path, bundle: Path, branch: str) -> None:
    # CLAUDE:  The empty template avoids installing hooks which the user may have configured for new repositories.
    git(directory, "init", "-q", "--template=")
    # CLAUDE:  Links in old commits could point anywhere on the host. This checks them out as plain text files.
    git(directory, "config", "core.symlinks", "false")
    # CLAUDE:  Exported files are never executable, which would otherwise appear as a change to every script.
    git(directory, "config", "core.fileMode", "false")
    # CLAUDE:  fsckObjects rejects malformed objects, and files which would end up inside .git.
    options = ["-q", "--no-tags", "--no-recurse-submodules", "--update-head-ok", "--no-write-fetch-head"]
    git(directory, "-c", "fetch.fsckObjects=true", "fetch", *options, str(bundle), *references(branch))
    if contains_head(directory):
        raise ArchiveError(
            "The git history could not be copied: it contains a file or directory called HEAD, which could make git "
            "run untrusted programs. Export without --history instead."
        )

    branch = branch or DETACHED_BRANCH
    branches = git(directory, "for-each-ref", "--format=%(refname)", "refs/heads").decode().splitlines()
    if branch not in branches:
        raise ArchiveError("The git history could not be copied: its current branch is missing.")
    git(directory, "symbolic-ref", "HEAD", branch)
    git(directory, "read-tree", "HEAD")
