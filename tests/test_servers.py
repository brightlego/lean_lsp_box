# CLAUDE:  Tests of the two servers' own logic, without containers.
import asyncio
import subprocess
import sys
import time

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


def test_cancelled_edits_cannot_overwrite_later_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(box_helper, "PROJECT", tmp_path.resolve())
    (tmp_path / "a").write_text("one two three\n")
    original, delays = box_helper.replace_file, [0.3]

    # ================================ CLAUDE =================================
    # Replaces a file, slowly the first time.
    #
    # path, data: as for the original.
    # Throws as the original does.
    # =========================================================================
    def slow(path, data):
        if delays:
            time.sleep(delays.pop())
        original(path, data)

    monkeypatch.setattr(box_helper, "replace_file", slow)

    async def scenario():
        files = Files()
        await call(files, "Read", file_path="a")
        running = asyncio.create_task(call(files, "Edit", file_path="a", old_string="one", new_string="1"))
        waiting = asyncio.create_task(call(files, "Edit", file_path="a", old_string="two", new_string="2"))
        await asyncio.sleep(0.1)
        running.cancel()
        waiting.cancel()
        assert await call(files, "Edit", file_path="a", old_string="three", new_string="3") != (True, "")
        await asyncio.sleep(0.4)
        # CLAUDE:  The first had begun, so it completes. The second had not, so it must never happen.
        assert (tmp_path / "a").read_text() == "1 two 3\n"
        assert not files.tasks

    asyncio.run(scenario())


def test_relay():
    relay = [sys.executable, "-I", "-S", str(podman.SOURCES / "relay.py"), "100000"]
    script = "import sys; sys.stdout.write((sys.stdin.read() + '\\n') * 5); sys.exit(3)"
    result = subprocess.run([*relay, sys.executable, "-c", script], input="x" * 90_000, capture_output=True, text=True)
    assert result.returncode == 3 and result.stdout == ("x" * 90_000 + "\n") * 5
    # CLAUDE:  This would never end by itself, nor would the client's memory suffice.
    result = subprocess.run([*relay, "cat", "/dev/zero"], capture_output=True, timeout=20)
    assert result.returncode == 1 and len(result.stdout) <= 100_000 and b"oversized" in result.stderr
    result = subprocess.run([*relay, "sh", "-c", "head -c 30000000 /dev/zero >&2; echo end"], capture_output=True)
    assert result.returncode == 0 and result.stdout == b"end\n"
    assert len(result.stderr) < 11_000_000 and b"discarded" in result.stderr


def test_bash(tmp_path, monkeypatch):
    project = tmp_path.resolve() / "project"
    (project / "sub").mkdir(parents=True)
    monkeypatch.setattr(box_helper, "PROJECT", project)

    async def scenario():
        files = Files()
        assert await call(files, "Bash", command="echo out; echo err >&2") == (False, "out\nerr")
        assert await call(files, "Bash", command="echo 'a \"b\" $x'; exit 3") == (True, "Exit code 3\na \"b\" $x")
        assert (await call(files, "Bash", command="if"))[0]
        assert "without output" in (await call(files, "Bash", command="cat"))[1]

        # CLAUDE:  The directory persists, even after exit, but not outside the project or once deleted.
        assert not (await call(files, "Bash", command="cd sub; X=1; exit 0"))[0]
        assert await call(files, "Bash", command="echo $PWD$X") == (False, str(project / "sub"))
        assert "reset" in (await call(files, "Bash", command="cd /"))[1]
        await call(files, "Bash", command="cd sub")
        await call(files, "Bash", command="rmdir ../sub")
        assert await call(files, "Bash", command="pwd") == (False, str(project))

        _, text = await call(files, "Bash", command="echo first; head -c 5000000 /dev/zero | tr '\\0' x; echo last")
        assert text.startswith("first") and text.endswith("last") and "omitted" in text and len(text) < 31_000

        begun = time.monotonic()
        failed, text = await call(files, "Bash", command="echo partial; sleep 30", timeout=300)
        assert failed and "timed out" in text and "partial" in text
        assert not (await call(files, "Bash", command="sleep 31 & echo started"))[0]
        # CLAUDE:  This one escapes from the process group, so it survives, but must not delay the reply.
        assert not (await call(files, "Bash", command="setsid sleep 4 & sleep 0.2"))[0]
        running = asyncio.create_task(call(files, "Bash", command="sleep 32; touch late"))
        await asyncio.sleep(0.2)
        running.cancel()
        await asyncio.wait([running])
        assert time.monotonic() - begun < 5
        await asyncio.sleep(0.1)
        assert subprocess.run(["pgrep", "-xf", "sleep 3[012]"], capture_output=True).returncode == 1

        # CLAUDE:  Changes made by a command must count as unseen by Write.
        await call(files, "Write", file_path="a", content="1")
        await call(files, "Bash", command="echo 2 > a")
        assert "modified since" in (await call(files, "Write", file_path="a", content="3"))[1]

    asyncio.run(scenario())
