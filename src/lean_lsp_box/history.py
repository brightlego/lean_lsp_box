# ================================== CLAUDE ===================================
# Bringing a project's git history from the sandbox to the host.
#
# The sandbox's .git is never copied, because git runs programs named in its
# configuration and hooks. The history arrives as a bundle, which holds nothing
# but commits, files and the names of branches and tags. The host's own git puts
# these into a repository which it has newly made, checking them as it does so.
# =============================================================================
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from lean_lsp_box.archive import ArchiveError

# CLAUDE:  Run in the container. The first line of output is the current branch, or empty if there is none.
BUNDLE_SCRIPT = """
cd /project && [ -d .git ] && git rev-parse -q --verify HEAD > /dev/null || { echo 'There are no commits.' >&2; exit 1; }
git symbolic-ref -q HEAD || echo
exec git bundle create -q - HEAD --branches --tags
"""
DETACHED_BRANCH = "refs/heads/detached-head"


# ================================== CLAUDE ===================================
# Runs the host's git on the new repository.
#
# repository: the directory which contains, or will contain, the .git.
# arguments: the arguments for git.
# stdin: data for its standard input.
# Returns its standard output.
# Throws ArchiveError if it fails, which for `fetch` means that the history is
# damaged or was refused by git's checks.
# =============================================================================
def git(repository: Path, *arguments: str, stdin: bytes = b"") -> bytes:
    # CLAUDE:  Variables such as GIT_DIR, set when called from a hook, would direct git to some other repository.
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    result = subprocess.run(
        ["git", "-C", str(repository), "-c", "gc.auto=0", "-c", "maintenance.auto=false", *arguments],
        env=environment,
        input=stdin,
        capture_output=True,
    )
    if result.returncode != 0:
        # CLAUDE:  The message may quote names from the sandbox, so it is stripped of terminal control sequences.
        detail = ascii(result.stderr.decode("utf-8", "replace").strip()[-1000:])
        raise ArchiveError(f"The git history could not be exported: {detail}")
    return result.stdout


# ================================== CLAUDE ===================================
# Refuses a history in which any directory contains something called HEAD. If
# checked out, such a directory might itself pass for a git repository, whose
# configuration git would obey when run inside it. Git does not check for this.
#
# Every directory is examined, rather than the paths listed by `git rev-list`,
# since that lists identical files only once, under a single name.
#
# repository: the directory which contains the .git.
# Throws ArchiveError if there is one, or if git fails.
# =============================================================================
def refuse_nested_repositories(repository: Path) -> None:
    objects = git(repository, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)")
    trees = [line[5:] for line in objects.splitlines() if line.startswith(b"tree ")]
    data = git(repository, "cat-file", "--batch=%(objectsize)", stdin=b"\n".join(trees) + b"\n")
    position = 0
    for _ in trees:
        # CLAUDE:  Each object is preceded by a line with its size, and followed by a newline.
        start = data.index(b"\n", position) + 1
        end = start + int(data[position : start - 1])
        entry = start
        while entry < end:
            # CLAUDE:  An entry is "MODE NAME", a zero byte, and then a hash of 20 bytes.
            zero = data.index(b"\0", entry)
            if data[entry:zero].partition(b" ")[2].lower() == b"head":
                raise ArchiveError(
                    "The git history could not be exported: it contains a file or directory called HEAD, which could "
                    "make git run untrusted programs. Export without --history instead."
                )
            entry = zero + 21
        position = end + 1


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
    references = ["refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
    if not branch:
        references.append(f"HEAD:{DETACHED_BRANCH}")
    # CLAUDE:  fsckObjects rejects malformed objects, and files which would end up inside .git.
    options = ["-q", "--no-tags", "--no-recurse-submodules", "--update-head-ok", "--no-write-fetch-head"]
    git(directory, "-c", "fetch.fsckObjects=true", "fetch", *options, str(bundle), *references)
    refuse_nested_repositories(directory)

    branch = branch or DETACHED_BRANCH
    branches = git(directory, "for-each-ref", "--format=%(refname)", "refs/heads").decode().splitlines()
    if branch not in branches:
        raise ArchiveError("The git history could not be exported: its current branch is missing.")
    git(directory, "symbolic-ref", "HEAD", branch)
    git(directory, "read-tree", "HEAD")
