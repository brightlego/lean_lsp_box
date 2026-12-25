import argparse
import asyncio
import os

import pytest

from lean_lsp_box import cli, podman
from lean_lsp_box.podman import Image
from lean_lsp_box.projects import ProjectError, Requirements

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


def test_isolation_flags():
    arguments = podman.server_arguments("n", "volume", MATHLIB, Requirements(T, {"mathlib": "a"}), "12g")
    options = arguments[: arguments.index("mathlib")]
    for flag in ("--network=none", "--cap-drop=all", "--security-opt=no-new-privileges", "--memory=12g", "--rm"):
        assert flag in options
    assert "--env=LEAN_LOOGLE_LOCAL=true" in options and "--env=LEAN_LOOGLE_LOCAL_ONLY=true" in options
    # CLAUDE:  Guards against a future option sharing a directory of the host with the sandbox.
    binds = [option for option in options if "type=bind" in option]
    assert len(binds) == 2 and all(f"source={podman.SOURCES}/box_" in bind and "readonly=true" in bind for bind in binds)
    assert not any(option.startswith(("-v", "--volume", "--privileged")) for option in options)


def test_volume_names():
    assert podman.Store("s").volume("a") == "s-project-a"
    with pytest.raises(ProjectError):
        podman.Store().volume("a,readonly=false")


def test_uninterrupted_survives_cancellation():
    finished = []

    async def work():
        await asyncio.sleep(0.05)
        finished.append(True)

    async def scenario():
        caller = asyncio.create_task(podman.uninterrupted(work()))
        await asyncio.sleep(0.01)
        caller.cancel()
        await asyncio.wait([caller])
        assert caller.cancelled() and not finished
        await podman.settle()
        assert finished

    asyncio.run(scenario())


def test_timeout(tmp_path, monkeypatch):
    fake = tmp_path / "podman"
    fake.write_text("#!/bin/sh\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with pytest.raises(podman.PodmanError, match="longer than"):
        asyncio.run(podman.podman(["x"], timeout=0.2))


@pytest.mark.parametrize("value", ["", " ", "...", "a <b>", "a\nb"])
def test_unusable_identifiers(value):
    with pytest.raises(argparse.ArgumentTypeError):
        cli.identifier(value)
