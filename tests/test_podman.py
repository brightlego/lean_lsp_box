from lean_lsp_box import podman
from lean_lsp_box.podman import Image
from lean_lsp_box.projects import Requirements

T = "leanprover/lean4:v4.37.1"
PLAIN = Image("plain", T, {})
MATHLIB = Image("mathlib", T, {"mathlib": "a", "batteries": "b"})
OLD = Image("old", "leanprover/lean4:v4.36.0", {"mathlib": "a", "batteries": "b"})


def test_choose_image():
    images = [OLD, PLAIN, MATHLIB]
    full = Requirements(T, {"mathlib": "a", "batteries": "b"})
    extra = Requirements(T, {"mathlib": "a", "batteries": "b", "other": "c"})
    assert podman.choose_image(images, full) is MATHLIB and MATHLIB.provides(full)
    # CLAUDE:  An extra package prevents sharing, but the Loogle index still applies.
    assert podman.choose_image(images, extra) is MATHLIB
    assert not MATHLIB.provides(extra) and MATHLIB.indexes(extra)
    assert podman.choose_image(images, Requirements(T)) is PLAIN
    assert podman.choose_image(images, Requirements("leanprover/lean4:v4.1.0")) is None
    changed = Requirements(T, {"mathlib": "z"})
    assert not MATHLIB.provides(changed) and not MATHLIB.indexes(changed)


def test_isolation_flags(tmp_path):
    needs = Requirements(T, {"mathlib": "a"})
    arguments = podman.server_arguments("n", tmp_path, MATHLIB, needs, "12g")
    options = arguments[: arguments.index("mathlib")]
    for flag in ("--network=none", "--cap-drop=all", "--security-opt=no-new-privileges", "--memory=12g", "--rm"):
        assert flag in options
    assert f"--mount=type=bind,source={tmp_path},destination=/project" in options
    assert "--mount=type=tmpfs,destination=/project/.git,readonly=true" in options
    assert "--env=LEAN_LOOGLE_LOCAL=true" in options and "--env=LEAN_LOOGLE_LOCAL_ONLY=true" in options
    # CLAUDE:  Guards against a future option quietly widening what the sandbox can reach.
    assert sum("type=bind" in option for option in options) == 2
    assert not any("privileged" in option and "no-new" not in option for option in options)


def test_existing_git_is_read_only(tmp_path):
    (tmp_path / ".git").mkdir()
    arguments = podman.project_arguments(tmp_path, PLAIN, False)
    assert f"--mount=type=bind,source={tmp_path}/.git,destination=/project/.git,readonly=true" in arguments
    assert not any("type=image" in argument for argument in arguments)
