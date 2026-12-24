import subprocess
import tempfile
from pathlib import Path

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


# ================================== CLAUDE ===================================
# Keeps the developer's own git settings out of the tests.
#
# Returns the file to use for global settings.
# Never throws.
# =============================================================================
@pytest.fixture(autouse=True)
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "gitconfig").touch()


# ================================== CLAUDE ===================================
# Packs a repository in a temporary directory of its own.
#
# source: the repository.
# Throws ArchiveError if it is refused.
# =============================================================================
def pack(source):
    return history.create_bundle(source, Path(tempfile.mkdtemp(dir=source.parent)))


def test_every_reference_is_packed(source):
    git(source, "branch", "v1")
    git(source, "tag", "main")
    bundle = pack(source)
    assert bundle.branch == "refs/heads/main" and bundle.changed == set()
    heads = git(source, "bundle", "list-heads", str(bundle.file))
    assert all(f" refs/{name}\n" in heads + "\n" for name in ("heads/main", "tags/main", "heads/v1", "tags/v1", "heads/other"))


def test_detached_name_avoids_existing_ones(source):
    git(source, "branch", "detached-head")
    git(source, "branch", "detached-head-2/x")
    git(source, "checkout", "-q", "--detach")
    bundle = pack(source)
    assert bundle.branch == "refs/heads/detached-head-3" and "HEAD:refs/heads/detached-head-3" in bundle.fetch


def test_detached_head_without_branches(source):
    git(source, "checkout", "-q", "--detach")
    git(source, "tag", "-d", "v1")
    git(source, "branch", "-D", "main", "other")
    assert pack(source).branch == history.DETACHED_BRANCH


def test_rules_are_carried_over(source, tmp_path):
    (tmp_path / "gitconfig").write_text("[core]\n autocrlf = input\n excludesFile = ~/mine\n")
    (tmp_path / "mine").write_text(".env\n")
    (source / ".git/info").mkdir(exist_ok=True)
    (source / ".git/info/exclude").write_text("notes\n")
    (source / ".git/info/attributes").write_text("*.x -text\n")
    git(source, "config", "core.fileMode", "false")
    for name in (".env", "notes", "new"):
        (source / name).write_text("x")
    bundle = pack(source)
    assert bundle.exclude.split() == [b".env", b"notes"] and b"*.x -text" in bundle.attributes
    assert bundle.settings == ["false", "", "input", ""] and bundle.changed == {b"new"}


# CLAUDE:  Each function spoils a repository in a way which must be noticed before anything is imported.
def enclose(source):
    (source / "sub/.git").mkdir(parents=True)
    return source / "sub"


def orphan(source):
    git(source, "checkout", "-q", "--orphan", "new")


def shallow(source):
    git(source.parent, "clone", "-q", "--depth=1", f"file://{source}", "shallow")
    return source.parent / "shallow"


def sparse(source):
    (source / "d").mkdir()
    (source / "d/x").write_text("x")
    git(source, "add", "d")
    git(source, "commit", "-qm", "d")
    git(source, "sparse-checkout", "set", "e")


def submodule(source):
    git(source, "update-index", "--add", "--cacheinfo", f"160000,{git(source, 'rev-parse', 'HEAD')},sub")
    git(source, "commit", "-qm", "sub")


def filtered(source):
    (source / ".gitattributes").write_text("a filter=lfs\n")


def sha256(source):
    path = source.parent / "sha256"
    path.mkdir()
    git(path, "init", "-q", "--object-format=sha256")
    git(path, "commit", "-q", "--allow-empty", "-m", "x")
    return path


def malformed(source):
    text = git(source, "cat-file", "commit", "HEAD").replace("author a <", "author a<") + "\n"
    commit = git(source, "hash-object", "-t", "commit", "-w", "--literally", "--stdin", stdin=text)
    git(source, "update-ref", "refs/heads/other", commit)


def latin1(source):
    subprocess.run(["git", "-C", str(source), "checkout", "-qb", b"caf\xe9"], check=True)


@pytest.mark.parametrize(
    "spoil,message",
    [
        (enclose, "top directory"), (orphan, "no commits"), (shallow, "unshallow"), (sparse, "sparse"),
        (submodule, "submodules"), (filtered, "LFS"), (sha256, "SHA-256"), (malformed, "never exported"), (latin1, "UTF-8"),
    ],
)  # fmt: skip
def test_unsuitable_repositories(source, spoil, message):
    with pytest.raises(ArchiveError, match=message):
        pack(spoil(source) or source)
