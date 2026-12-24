import subprocess

import pytest

from lean_lsp_box import history
from lean_lsp_box.archive import ArchiveError


# ================================== CLAUDE ===================================
# Runs git in a test repository, with a fixed identity.
#
# path: the repository.
# arguments: the arguments for git.
# stdin: text for its standard input.
# Returns its output, without the final newline.
# Throws CalledProcessError if it fails.
# =============================================================================
def git(path, *arguments, stdin=""):
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com", "-c", "commit.gpgsign=false"]
    command = ["git", "-C", str(path), *identity, *arguments]
    return subprocess.run(command, input=stdin, capture_output=True, text=True, check=True).stdout.rstrip("\n")


# ================================== CLAUDE ===================================
# A repository like one from the sandbox: two commits, a second branch, a tag,
# and a configuration which runs a program.
#
# Throws CalledProcessError if git fails.
# =============================================================================
@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    for number in ("one", "two"):
        (path / "a").write_text(number)
        git(path, "add", "a")
        git(path, "commit", "-qm", number)
    git(path, "branch", "other", "HEAD~1")
    git(path, "tag", "v1")
    return path


# ================================== CLAUDE ===================================
# Exports the history of a repository.
#
# source: the repository.
# branch: what the sandbox claims to be the current branch.
# Returns the new repository, which has one uncommitted change.
# Throws ArchiveError if the history is refused.
# =============================================================================
def export(source, branch="refs/heads/main"):
    out, bundle = source.parent / "out", source.parent / "bundle"
    out.mkdir()
    (out / "a").write_text("three")
    git(source, "bundle", "create", "-q", str(bundle), "HEAD", "--branches", "--tags")
    history.add_history(out, bundle, branch)
    return out


def test_history_is_complete(source):
    out = export(source)
    assert git(out, "log", "--format=%s") == "two\none"
    assert git(out, "rev-parse", "main", "other", "v1") == git(source, "rev-parse", "main", "other", "v1")
    assert git(out, "status", "--short", "--branch") == "## main\n M a"
    git(out, "fsck", "--strict")


def test_detached_head(source):
    git(source, "checkout", "-q", "--detach", "HEAD~1")
    out = export(source, "")
    assert git(out, "log", "--format=%s") == "one"
    assert git(out, "symbolic-ref", "HEAD") == history.DETACHED_BRANCH


def test_configuration_stays_behind(source):
    marker = source.parent / "escaped"
    git(source, "config", "core.fsmonitor", f"touch {marker}; false")
    hook = source / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    out = export(source)
    marker.unlink(missing_ok=True)
    git(out, "status")
    git(out, "checkout", "-qf", "other")
    assert not marker.exists() and "fsmonitor" not in (out / ".git/config").read_text()


# CLAUDE:  Each is a tree which an ordinary `git add` would not produce, but which a hostile sandbox can.
@pytest.mark.parametrize("name", ["HEAD", "head", ".git", ".GIT"])
def test_unsafe_names_are_refused(source, name):
    # CLAUDE:  The same contents also have a harmless name, so that a check of `git rev-list` could be deceived.
    blob = git(source, "rev-parse", "HEAD:a")
    inner = git(source, "mktree", stdin=f"100644 blob {blob}\t{name}\n")
    tree = git(source, "mktree", stdin=f"100644 blob {blob}\ta\n040000 tree {inner}\tsub\n")
    commit = git(source, "commit-tree", tree, "-m", "x")
    # CLAUDE:  Hidden in the past of a branch, which the current files do not show.
    git(source, "update-ref", "refs/heads/other", git(source, "commit-tree", "main^{tree}", "-p", commit, "-m", "y"))
    with pytest.raises(ArchiveError):
        export(source)


def test_links_are_not_created(source):
    blob = git(source, "hash-object", "-w", "--stdin", stdin="/etc/passwd")
    tree = git(source, "mktree", stdin=f"120000 blob {blob}\tlink\n")
    git(source, "update-ref", "refs/heads/other", git(source, "commit-tree", tree, "-m", "x"))
    out = export(source)
    git(out, "checkout", "-qf", "other")
    assert not (out / "link").is_symlink() and (out / "link").read_text() == "/etc/passwd"


def test_damage_and_lies_are_refused(source):
    with pytest.raises(ArchiveError, match="branch is missing"):
        export(source, "refs/heads/../../x")
    other = source.parent / "other"
    other.mkdir()
    (source.parent / "bundle").write_bytes(b"\x1b[31mnot a bundle")
    with pytest.raises(ArchiveError) as error:
        history.add_history(other, source.parent / "bundle", "refs/heads/main")
    assert "\x1b" not in str(error.value)


def test_scripts_do_not_appear_changed(source):
    (source / "run.sh").write_text("x")
    (source / "run.sh").chmod(0o755)
    git(source, "add", "run.sh")
    git(source, "commit", "-qm", "script")
    (source.parent / "bundle").touch()
    out = export(source)
    (out / "run.sh").write_text("x")
    assert "run.sh" not in git(out, "status", "--short")


def test_bundling_the_users_repository(source):
    bundle = source.parent / "mine"
    assert history.create_bundle(source, bundle) == "refs/heads/main"
    assert len(git(source, "bundle", "list-heads", str(bundle)).splitlines()) == 4
    assert not history.contains_head(source)
    git(source, "checkout", "-q", "--detach")
    assert history.create_bundle(source, bundle) == ""

    (source / "sub").mkdir()
    with pytest.raises(ArchiveError, match="top directory"):
        history.create_bundle(source / "sub", bundle)
    empty = source.parent / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    with pytest.raises(ArchiveError, match="no commits"):
        history.create_bundle(empty, bundle)
    git(source.parent, "clone", "-q", "--depth=1", f"file://{source}", "shallow")
    with pytest.raises(ArchiveError, match="unshallow"):
        history.create_bundle(source.parent / "shallow", bundle)
