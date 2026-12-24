import json

import pytest

from lean_lsp_box import projects
from lean_lsp_box.projects import ProjectError

REV = "a" * 40
TOOLCHAIN = "leanprover/lean4:v4.37.1"


# ================================== CLAUDE ===================================
# Builds the reply of the "inspect" operation for a valid project.
#
# changes: fields to replace, by which tests spoil it in one respect.
# Never throws.
# =============================================================================
def inspection(**changes):
    return {"toolchain": TOOLCHAIN + "\n", "manifest": None, "lakefile": True, "present": []} | changes


@pytest.mark.parametrize("name", ["", ".", "..", "../x", "a/b", "/etc", "-rf", ".hidden", "a b", "a,b", "a\n", "é", "a" * 65])
def test_bad_names(name):
    with pytest.raises(ProjectError):
        projects.check_name(name)


def test_module_name():
    assert projects.module_name("my-proof_two") == "MyProofTwo"
    with pytest.raises(ProjectError):
        projects.module_name("mathlib")


@pytest.mark.parametrize("text", [None, "", 5, "hunter2", "evil/fork:v1", TOOLCHAIN + " --flag", TOOLCHAIN + "\nhunter2"])
def test_bad_toolchains_are_not_echoed(text):
    with pytest.raises(ProjectError) as error:
        projects.parse_toolchain(text)
    assert "hunter2" not in str(error.value) and "evil" not in str(error.value)


@pytest.mark.parametrize(
    "text",
    [
        5, "{", "[]", "{}", "[" * 100_000, '{"packages": [1]}',
        json.dumps({"packages": [{"type": "git", "name": "../x", "rev": REV}]}),
        json.dumps({"packages": [{"type": "git", "name": "x", "rev": "master"}]}),
    ],
)  # fmt: skip
def test_malformed_manifests(text):
    with pytest.raises(ProjectError):
        projects.parse_manifest(text)


def test_requirements():
    manifest = json.dumps({"packages": [{"type": "git", "name": "mathlib", "rev": REV}]})
    needs = projects.parse_requirements(inspection(manifest=manifest))
    assert needs.toolchain == TOOLCHAIN and needs.mathlib == REV and needs.shareable and needs.missing == ("mathlib",)
    assert projects.parse_requirements(inspection(manifest=manifest, present=["mathlib"])).missing == ()
    assert projects.parse_manifest('{"packages": [{"type": "path", "name": "x"}]}') == ({}, False)
    for spoilt in ({"lakefile": False}, {"present": None}, {"toolchain": None}):
        with pytest.raises(ProjectError):
            projects.parse_requirements(inspection(**spoilt))
