import json
import os

import pytest

from lean_lsp_box import projects
from lean_lsp_box.projects import ProjectError

REV = "a" * 40


# CLAUDE:  Creates a minimal valid project, which individual tests then spoil in one respect.
def make(root, name="demo", toolchain="leanprover/lean4:v4.37.1\n", packages=()):
    path = root / name
    path.mkdir()
    (path / "lean-toolchain").write_text(toolchain)
    (path / "lakefile.toml").write_text(f'name = "{name}"\n')
    (path / "lake-manifest.json").write_text(json.dumps({"packages": list(packages)}))
    return path


@pytest.mark.parametrize("name", ["", ".", "..", "../x", "a/b", "/etc", "-rf", ".hidden", "a b", "a,b", "a\n", "é", "a" * 65])
def test_bad_names(name):
    with pytest.raises(ProjectError):
        projects.check_name(name)


def test_module_name():
    assert projects.module_name("my-proof_two") == "MyProofTwo"
    with pytest.raises(ProjectError):
        projects.module_name("mathlib")


def test_symlinks_are_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(ProjectError):
        projects.find_project(root, "link")
    for name in (".git", ".lake"):
        path = make(root, "p" + name[1:])
        (path / name).symlink_to(outside)
        with pytest.raises(ProjectError):
            projects.find_project(root, path.name)


def test_metadata_symlink_does_not_leak(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    path = make(tmp_path)
    (path / "lean-toolchain").unlink()
    (path / "lean-toolchain").symlink_to(secret)
    with pytest.raises(ProjectError) as error:
        projects.read_toolchain(path)
    assert "hunter2" not in str(error.value)


def test_hostile_metadata(tmp_path):
    path = make(tmp_path, toolchain="evil/fork:v1 --flag")
    with pytest.raises(ProjectError) as error:
        projects.read_toolchain(path)
    assert "evil" not in str(error.value)
    (path / "lean-toolchain").unlink()
    # CLAUDE:  This would hang, rather than fail, if FIFOs were opened in blocking mode.
    os.mkfifo(path / "lean-toolchain")
    with pytest.raises(ProjectError):
        projects.read_toolchain(path)


@pytest.mark.parametrize(
    "text",
    [
        "{", "[]", "{}", "[" * 100_000, '{"packages": [1]}',
        json.dumps({"packages": [{"type": "git", "name": "../x", "rev": REV}]}),
        json.dumps({"packages": [{"type": "git", "name": "x", "rev": "master"}]}),
    ],
)  # fmt: skip
def test_malformed_manifests(text):
    with pytest.raises(ProjectError):
        projects.parse_manifest(text)


def test_requirements(tmp_path):
    path = make(tmp_path, packages=[{"type": "git", "name": "mathlib", "rev": REV}])
    needs = projects.read_requirements(path)
    assert needs.mathlib == REV and needs.shareable
    assert projects.missing_packages(path, needs) == ["mathlib"]
    (path / ".lake/packages/mathlib").mkdir(parents=True)
    assert projects.missing_packages(path, needs) == []
    assert projects.list_projects(tmp_path) == [("demo", "leanprover/lean4:v4.37.1")]
    assert projects.parse_manifest('{"packages": [{"type": "path", "name": "x"}]}') == ({}, False)
