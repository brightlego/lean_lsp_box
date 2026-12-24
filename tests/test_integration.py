# ================================== CLAUDE ===================================
# End-to-end tests against real containers. They need images built by
# `lean-lsp-box build-image` (with Mathlib), and are run with
# `uv run pytest -m integration`.
#
# All projects are made in a temporary directory, never in ~/lean-projects.
# =============================================================================
import asyncio
import getpass
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

pytestmark = pytest.mark.integration


# CLAUDE:  Starts the server as Claude Desktop would, giving tests a function which returns (failed, text).
@asynccontextmanager
async def serving(root):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from lean_lsp_box.cli import main; main()", "serve", "--projects-dir", str(root)],
        env=dict(os.environ),
    )
    async with Client(parameters) as client:

        async def call(tool, **arguments):
            begun = time.monotonic()
            result = await client.call_tool(tool, arguments)
            text = "\n".join(getattr(item, "text", "") for item in result.content)
            print(f"--- {tool} {time.monotonic() - begun:.1f}s error={result.is_error}\n{text[:1500]}")
            return bool(result.is_error), text

        call.client = client
        yield call


# CLAUDE:  Containers belonging to the given projects, so that a server in use by the user does not affect the tests.
def containers(*names):
    output = subprocess.run(["podman", "ps", "-a", "--format={{.Names}}"], capture_output=True, text=True, check=True)
    return [line for line in output.stdout.split() if any(line.startswith(f"lean-lsp-box-{name}-") for name in names)]


# CLAUDE:  Runs Lean code in the sandbox and returns everything it printed.
async def lean(call, body):
    return (await call("lean_run_code", code=f"import Lean\nopen IO\n{body}"))[1]


def test_proof(tmp_path):
    async def scenario():
        async with serving(tmp_path) as call:
            names = {tool.name for tool in (await call.client.list_tools()).tools}
            assert {"Read", "Edit", "open_project", "lean_goal", "lean_loogle", "lean_run_code"} <= names
            assert "lean_leansearch" not in names

            assert not (await call("create_project", name="itest-proof"))[0]
            file = "/project/ItestProof.lean"
            assert not (await call("Read", file_path=file))[0]
            source = "import Mathlib\n\ntheorem t (a b : ℕ) : a + b = b + a := by\n  rfl\n"
            assert not (await call("Write", file_path=file, content=source))[0]
            _, text = await call("lean_diagnostic_messages", file_path=file)
            assert '"error"' in text and "rfl" in text
            _, text = await call("lean_goal", file_path=file, line=4)
            assert "a + b = b + a" in text

            # CLAUDE:  The language server must notice changes made behind its back by our Edit tool.
            assert not (await call("Edit", file_path=file, old_string="a + b = b + a", new_string="b + a = a + b"))[0]
            _, text = await call("lean_goal", file_path=file, line=4)
            assert "b + a = a + b" in text
            assert not (await call("Edit", file_path=file, old_string="  rfl", new_string="  exact Nat.add_comm b a"))[0]
            _, text = await call("lean_diagnostic_messages", file_path=file)
            assert '"success": true' in text and '"error"' not in text

            failed, text = await call("lean_build")
            assert not failed and "error:" not in text

    asyncio.run(scenario())


def test_search(tmp_path):
    async def scenario():
        async with serving(tmp_path) as call:
            assert not (await call("create_project", name="itest-search"))[0]
            failed, text = await call("lean_loogle", query="Nat.add_comm")
            assert not failed and "Fin.cast_addNat" in text
            _, text = await call("lean_local_search", query="add_comm")
            assert "add_comm" in text
            _, text = await call("Grep", pattern="to_additive", path="/project/.lake/packages/mathlib/Mathlib/Algebra")
            assert "/Mathlib/Algebra/" in text
            assert "No files" in (await call("Grep", pattern="to_additive"))[1]

            # CLAUDE:  An edit made on the host must not be overwritten unseen.
            file = "/project/ItestSearch.lean"
            assert not (await call("Read", file_path=file))[0]
            (tmp_path / "itest-search/ItestSearch.lean").write_text("import Mathlib.Logic.Basic\n")
            failed, text = await call("Write", file_path=file, content="x")
            assert failed and "modified since" in text

    asyncio.run(scenario())


def test_switching(tmp_path):
    async def scenario():
        async with serving(tmp_path) as call:
            assert (await call("Read", file_path="/project/x"))[0]
            assert (await call("lean_goal", file_path="/project/x", line=1))[0]
            assert not (await call("create_project", name="itest-one"))[0]
            assert (await call("create_project", name="itest-one"))[0]
            assert (await call("open_project", name="../itest-one"))[0]
            assert len(containers("itest-one")) == 1
            assert not (await call("create_project", name="itest_two", mathlib=False))[0]
            assert containers("itest-one") == [] and len(containers("itest_two")) == 1
            failed, text = await call("lean_build")
            assert not failed and "error:" not in text
            _, text = await call("list_projects")
            assert "itest-one" in text and "itest_two" in text
            assert not (await call("close_project"))[0]
            assert containers("itest_two") == []
            assert not (await call("open_project", name="itest-one"))[0]
        # CLAUDE:  The Mathlib files must have come from the image, rather than being copied into the project.
        assert not any((tmp_path / "itest-one/.lake/packages").iterdir())
        assert containers("itest-one", "itest_two") == []

    asyncio.run(scenario())


def test_containment(tmp_path):
    (tmp_path / "itest-other").mkdir()
    (tmp_path / "itest-other/secret").write_text("hunter2")

    async def scenario():
        async with serving(tmp_path) as call:
            assert not (await call("create_project", name="itest-box"))[0]
            project = tmp_path / "itest-box"

            # CLAUDE:  A positive control: without it, broken code would look like successful containment.
            assert "itworks" in await lean(call, '#eval println ("it" ++ "works")')
            _, text = await call("Glob", pattern="*", path="/project")
            assert "ItestBox.lean" in text

            script = "ls /sys/class/net; ls -a /home /root /mnt; ls /; id -u; grep -i -E 'CapEff|NoNewPrivs' /proc/self/status"
            text = await lean(
                call, f'#eval do println (← Process.output {{cmd := "sh", args := #["-c", "{script}"]}}).stdout'
            )
            assert "eth0" not in text and "tap0" not in text and "lo" in text
            assert getpass.getuser() not in text and "0000000000000000" in text

            script = "curl -sS -m 5 https://example.com 2>&1; echo code=$?"
            text = await lean(
                call, f'#eval do println (← Process.output {{cmd := "sh", args := #["-c", "{script}"]}}).stdout'
            )
            assert "code=" in text and "code=0" not in text

            script = (
                "cat /project/../itest-other/secret; "
                "echo x > /project/.git/config && echo GITWRITTEN; mv /project/.git /project/g && echo GITMOVED; "
                "umount /project/.git && echo GITUNMOUNTED; "
                "ln -s /etc/hostname /project/hostlink; ln -s /etc/passwd /project/link; echo finished"
            )
            text = await lean(
                call, f'#eval do println (← Process.output {{cmd := "sh", args := #["-c", "{script}"]}}).stdout'
            )
            assert "finished" in text and "hunter2" not in text and "GIT" not in text
            assert list((project / ".git").iterdir()) == []

            _, text = await call("Read", file_path="/project/link")
            assert "root:" in text and getpass.getuser() not in text
            assert (await call("Write", file_path="/project/link", content="x"))[0]

            # CLAUDE:  A project which turns its own metadata into a link must be refused when next opened.
            await lean(
                call,
                '#eval do println (← Process.output {cmd := "sh", args := #["-c", '
                '"rm /project/lean-toolchain; ln -s /etc/passwd /project/lean-toolchain"]}).stdout',
            )
            failed, text = await call("open_project", name="itest-box")
            assert failed and "root:" not in text

    asyncio.run(scenario())


def test_killed_server_leaves_nothing(tmp_path):
    async def scenario():
        async with serving(tmp_path) as call:
            assert not (await call("create_project", name="itest-kill"))[0]
            assert len(containers("itest-kill")) == 1
            subprocess.run(["pkill", "-KILL", "-f", f"serve --projects-dir {tmp_path}"], check=True)
            for _ in range(30):
                if not containers("itest-kill"):
                    return
                await asyncio.sleep(1)
            raise AssertionError("the container outlived its server")

    try:
        asyncio.run(scenario())
    except BaseExceptionGroup as group:
        # CLAUDE:  The client may complain that its server vanished, which is the purpose of this test.
        if group.split(AssertionError)[0]:
            raise
