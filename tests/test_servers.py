# CLAUDE:  Tests of the two servers' own logic, without containers.
import asyncio
import sys

import pytest
from mcp import types

from lean_lsp_box import box_helper, podman
from lean_lsp_box.server import Box, with_integers

# CLAUDE:  Inside the container box_helper is a top-level module, which box_server therefore imports as such.
sys.modules["box_helper"] = box_helper
from lean_lsp_box.box_server import Files  # noqa: E402


# ================================== CLAUDE ===================================
# Calls a tool of the inner server.
#
# files: the server.
# name: the tool's name.
# arguments: its arguments.
# Returns whether it failed, and the text of the result.
# Throws nothing for expected failures.
# =============================================================================
async def call(files, name, **arguments):
    result = await files.call(None, types.CallToolRequestParams(name=name, arguments=arguments))
    return bool(result.is_error), getattr(result.content[0], "text", "")


def test_inner_server_tracks_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(box_helper, "PROJECT", tmp_path.resolve())
    (tmp_path / "a").write_text("one\n")

    async def scenario():
        files = Files()
        assert (await call(files, "Edit", file_path="a", old_string="one", new_string="two"))[0]
        assert not (await call(files, "Read", file_path="a"))[0]
        # CLAUDE:  Whatever the order of overlapping calls, the last edit must still count as seen.
        results = await asyncio.gather(
            call(files, "Read", file_path="a"),
            call(files, "Edit", file_path="a", old_string="one", new_string="two"),
            call(files, "Read", file_path="a"),
            call(files, "Edit", file_path="a", old_string="two", new_string="three"),
        )
        assert not any(failed for failed, _ in results)
        assert (tmp_path / "a").read_text() == "three\n"
        assert (await call(files, "Read", file_path="missing"))[0]
        assert (await call(files, "Nonsense"))[0]
        assert await call(files, "Glob", pattern="a") == (False, str(tmp_path.resolve() / "a"))

    asyncio.run(scenario())


def test_arguments():
    async def scenario():
        box = Box(podman.Store("unit"), "1g", [])
        grep = box.own_schemas["Grep"]
        assert with_integers({"pattern": "x", "head_limit": 5.0}, grep) == {"pattern": "x", "head_limit": 5}
        assert isinstance(with_integers({"head_limit": 5.0}, grep)["head_limit"], int)
        for name, arguments in [("Read", {}), ("Read", {"file_path": "a", "limit": 1.5}), ("Grep", {"pattern": "a", "x": 1}), ("nope", {})]:
            assert (await box.call(name, arguments)).is_error
        assert "No project is open" in (await box.call("Read", {"file_path": "a"})).content[0].text

    asyncio.run(scenario())
