# ================================== CLAUDE ===================================
# End-to-end tests against real containers. They need images built by
# `lean-lsp-box build-image`, both with and without Mathlib, and are run with
# `uv run pytest -m integration -n 4`.
#
# Every test keeps its projects in a store of its own, never in the user's.
# =============================================================================
import asyncio
import getpass
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

pytestmark = pytest.mark.integration

# CLAUDE:  The time limit of file tools is shortened to keep the test of a stuck file server quick.
PROGRAM = [
    sys.executable,
    "-c",
    "from lean_lsp_box import cli, server; server.FILE_TOOL_TIMEOUT = 8; cli.main()",
]


# ================================== CLAUDE ===================================
# Provides an unused store, and afterwards deletes the projects made in it.
#
# Throws CalledProcessError if a project is still in use, meaning that a
# container was left running.
# =============================================================================
@pytest.fixture
def store():
    name = f"itest-{secrets.token_hex(4)}"
    yield name
    volumes = subprocess.run(["podman", "volume", "ls", "-q"], capture_output=True, text=True, check=True).stdout
    for volume in volumes.split():
        if volume.startswith(f"{name}-project-"):
            subprocess.run(["podman", "volume", "rm", volume], check=True, capture_output=True)


# ================================== CLAUDE ===================================
# Starts the server as an MCP client would.
#
# store: the store to use.
# options: further arguments for the server.
# Yields a function which calls a tool and returns whether it failed, and its
# text. The client is available as its attribute.
# Throws whatever the client library does if the server fails.
# =============================================================================
@asynccontextmanager
async def serving(store, *options):
    parameters = StdioServerParameters(
        command=PROGRAM[0], args=[*PROGRAM[1:], "serve", "--store", store, *options], env=dict(os.environ)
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


# ================================== CLAUDE ===================================
# Lists the containers which use projects of a store.
#
# store: the store.
# project: restricts the list to one project.
# Throws CalledProcessError if Podman fails.
# =============================================================================
def containers(store, project=""):
    listing = subprocess.run(["podman", "ps", "-a", "--format=json"], capture_output=True, text=True, check=True)
    prefix = f"{store}-project-{project}"
    found = []
    for name in [entry["Names"][0] for entry in json.loads(listing.stdout)]:
        details = subprocess.run(["podman", "inspect", name], capture_output=True, text=True)
        # CLAUDE:  Containers of tests running in parallel may vanish between the two commands.
        if details.returncode == 0 and any(
            mount.get("Name", "").startswith(prefix) for mount in json.loads(details.stdout)[0]["Mounts"]
        ):
            found.append(name)
    return found


# ================================== CLAUDE ===================================
# Runs one of the user's commands.
#
# arguments: the command line.
# Returns the exit status, and everything printed.
# Throws TimeoutExpired if it hangs.
# =============================================================================
def run(*arguments):
    result = subprocess.run([*PROGRAM, *map(str, arguments)], capture_output=True, text=True, timeout=120)
    print(result.stdout, result.stderr)
    return result.returncode, result.stdout + result.stderr


# ================================== CLAUDE ===================================
# Runs a shell script from Lean, in the way that malicious code might.
#
# call: the function yielded by serving.
# script: the script, without double quotes.
# Returns everything printed.
# Throws whatever call does.
# =============================================================================
async def shell(call, script):
    code = f'import Lean\n#eval do IO.println (← IO.Process.output {{cmd := "sh", args := #["-c", "{script}"]}}).stdout'
    return (await call("lean_run_code", code=code))[1]


def test_proof(store):
    async def scenario():
        async with serving(store) as call:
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
            assert "Built ItestProof" in text and "module system" not in text

    asyncio.run(scenario())


def test_search(store):
    async def scenario():
        async with serving(store) as call:
            assert not (await call("create_project", name="itest-search"))[0]
            failed, text = await call("lean_loogle", query="Nat.add_comm")
            assert not failed and "Fin.cast_addNat" in text
            _, text = await call("lean_local_search", query="add_comm")
            assert "add_comm" in text
            _, text = await call("Grep", pattern="to_additive", path="/project/.lake/packages/mathlib/Mathlib/Algebra")
            assert "/Mathlib/Algebra/" in text
            assert "No files" in (await call("Grep", pattern="to_additive"))[1]

            # CLAUDE:  Lean code must not have its changes to a file overwritten unseen.
            file = "/project/ItestSearch.lean"
            assert not (await call("Read", file_path=file, limit=5.0))[0]
            await shell(call, "echo changed > /project/ItestSearch.lean")
            failed, text = await call("Write", file_path=file, content="x")
            assert failed and "modified since" in text

    asyncio.run(scenario())


def test_switching(store):
    async def scenario():
        async with serving(store) as call:
            assert (await call("Read", file_path="/project/x"))[0]
            assert (await call("lean_goal", file_path="/project/x", line=1))[0]
            assert not (await call("create_project", name="itest-one"))[0]
            assert (await call("create_project", name="itest-one"))[0]
            assert (await call("open_project", name="../itest-one"))[0]
            assert (await call("open_project", name="missing"))[0]
            assert len(containers(store)) == 1
            assert not (await call("create_project", name="itest_two", mathlib=False))[0]
            assert containers(store, "itest-one") == [] and len(containers(store, "itest_two")) == 1
            failed, text = await call("lean_build")
            assert not failed and "error:" not in text
            assert (await call("list_projects"))[1].split() == ["itest-one", "itest_two"]
            assert not (await call("close_project"))[0]
            assert containers(store) == []
            assert not (await call("open_project", name="itest-one"))[0]
        assert containers(store) == []

    asyncio.run(scenario())


def test_containment(store, tmp_path):
    marker = tmp_path / "escaped"

    async def scenario():
        async with serving(store) as call:
            assert not (await call("create_project", name="other", mathlib=False))[0]
            assert not (await call("Write", file_path="/project/secret", content="hunter2"))[0]
            assert not (await call("create_project", name="itest-box", mathlib=False))[0]

            # CLAUDE:  A positive control: without it, broken code would look like successful containment.
            assert "itworks" in await shell(call, "echo it''works")

            text = await shell(
                call,
                "ls /sys/class/net; ls -a /home /root /mnt /project; id -u; grep -E 'CapEff|NoNewPrivs' /proc/self/status; "
                "cat /project/../*/secret; mount | grep -v overlay; echo x > /opt/box/box_server.py && echo TAMPERED",
            )
            assert "eth0" not in text and "tap0" not in text and "lo" in text
            assert "0000000000000000" in text and "hunter2" not in text and "TAMPERED" not in text
            assert f"{Path.home()}/lean" not in text and "/mnt/c" not in text
            text = await shell(call, "curl -sS -m 5 https://example.com 2>&1; echo code=$?")
            assert "code=" in text and "code=0" not in text

            await shell(call, "ln -s /etc/passwd /project/link")
            _, text = await call("Read", file_path="/project/link")
            assert "root:" in text and getpass.getuser() not in text
            assert (await call("Write", file_path="/project/link", content="x"))[0]

            # CLAUDE:  Poses as a git repository in both ways which used to run a program on the host.
            await shell(
                call,
                "cd /project; mkdir -p objects refs .git; echo 'ref: refs/heads/main' > HEAD; "
                f"printf '[core]\\n repositoryformatversion=0\\n worktree=.\\n fsmonitor=touch {marker}\\n' > config; "
                "cp -r HEAD config objects refs .git/; chmod +x ItestBox.lean; echo ready",
            )

    asyncio.run(scenario())
    out = tmp_path / "out"
    status, text = run("export", "itest-box", out, "--store", store)
    assert status == 0 and "'./link'" in text and "'./HEAD'" in text
    assert "fsmonitor" in (out / "config").read_text()
    assert not any((out / name).exists() for name in (".git", "HEAD", "link", ".lake"))
    assert not (out / "ItestBox.lean").stat().st_mode & 0o111
    environment = os.environ | {"GIT_CEILING_DIRECTORIES": str(tmp_path)}
    assert subprocess.run(["git", "status"], cwd=out, env=environment, capture_output=True).returncode != 0
    assert not marker.exists()

    # CLAUDE:  A project whose metadata became a link must be refused without repeating what it links to.
    async def relink():
        async with serving(store) as call:
            assert not (await call("open_project", name="itest-box"))[0]
            await shell(call, "ln -sf /etc/passwd /project/lean-toolchain")
            failed, text = await call("open_project", name="itest-box")
            assert failed and "root:" not in text

    asyncio.run(relink())


def test_import_and_export(store, tmp_path):
    source = tmp_path / "my-project"
    (source / "Sub").mkdir(parents=True)
    (source / ".git").mkdir()
    (source / ".git/config").write_text("token")
    (source / "lean-toolchain").write_text("leanprover/lean4:v4.37.1\n")
    (source / "lakefile.toml").write_text('name = "p"\ndefaultTargets = ["Sub"]\n[[lean_lib]]\nname = "Sub"\n')
    (source / "Sub/A.lean").write_text("private theorem a : 1 + 1 = 2 := rfl\n")
    (source / "Sub.lean").write_text("import Sub.A\nimport Sub.Twin\n")
    # CLAUDE:  Hard links and read-only directories both used to be mishandled.
    os.link(source / "Sub/A.lean", source / "Sub/Twin.lean")
    (source / "sealed").mkdir()
    (source / "sealed/note").write_text("x")
    (source / "sealed").chmod(0o555)
    assert run("import", tmp_path, "--store", store)[0] != 0
    assert run("import", source, "--store", store)[0] == 0
    assert run("import", source, "--store", store)[0] != 0

    async def scenario():
        async with serving(store) as call:
            assert (await call("list_projects"))[1] == "my-project"
            assert not (await call("open_project", name="my-project"))[0]
            failed, text = await call("lean_build")
            assert not failed and '"success": true' in text
            assert not (await call("Write", file_path="/project/Sub/B.lean", content="-- new\n"))[0]
            assert "does not exist" in (await call("Glob", pattern="/project/.git/*"))[1]
            # CLAUDE:  Exporting must also work while the project is open.
            assert (await asyncio.to_thread(run, "export", "my-project", tmp_path / "out", "--store", store))[0] == 0

    asyncio.run(scenario())
    assert (tmp_path / "out/Sub/B.lean").read_text() == "-- new\n"
    assert not (tmp_path / "out/.lake").exists()
    assert run("export", "my-project", tmp_path / "out", "--store", store)[0] != 0
    assert run("export", "missing", tmp_path / "out2", "--store", store)[0] != 0
    assert (source / ".git/config").read_text() == "token" and not (source / "Sub/B.lean").exists()
    assert containers(store) == []


def test_cancelling_leaves_nothing(store):
    async def scenario():
        async with serving(store) as call:
            assert not (await call("create_project", name="itest-cancel"))[0]
            assert not (await call("close_project"))[0]
            # CLAUDE:  Different delays, so as to interrupt different stages of opening.
            for delay in (0.3, 0.8, 1.3, 1.8, 2.5):
                with anyio.move_on_after(delay):
                    await call("open_project", name="itest-cancel")
            assert not (await call("open_project", name="itest-cancel"))[0]
            assert len(containers(store)) == 1
            with anyio.move_on_after(1.0):
                await call("open_project", name="itest-cancel")
            assert not (await call("close_project"))[0]
            assert containers(store) == []

    asyncio.run(scenario())


def test_cancelled_creation_leaves_nothing_unusable(store):
    async def scenario():
        async with serving(store) as call:
            for number, delay in enumerate((0.15, 0.25, 0.35, 0.45, 0.55, 0.7)):
                name = f"itest-c{number}"
                with anyio.move_on_after(delay):
                    await call("create_project", name=name, mathlib=False)
                # CLAUDE:  Either nothing exists and it can be created, or it is complete and can be opened.
                failed, text = await call("create_project", name=name, mathlib=False)
                if failed:
                    assert "already exists" in text
                    assert not (await call("open_project", name=name))[0]

    asyncio.run(scenario())


def test_interrupted_import(store, tmp_path):
    source = tmp_path / "big"
    source.mkdir()
    (source / "lean-toolchain").write_text("leanprover/lean4:v4.37.1\n")
    (source / "lakefile.toml").write_text('name = "p"\n')
    # CLAUDE:  Sparse, so it costs nothing here, yet takes long enough to copy that the import is sure to be interrupted.
    with (source / "f").open("wb") as file:
        file.truncate(8 * 1024**3)
    # CLAUDE:  A process group of its own, so that the signal reaches podman too, as Ctrl-C in a terminal does.
    process = subprocess.Popen(
        [*PROGRAM, "import", source, "--store", store], start_new_session=True, stderr=subprocess.PIPE, text=True
    )
    for _ in range(100):
        listing = subprocess.run(["podman", "volume", "ls", "-q"], capture_output=True, text=True, check=True).stdout
        if store in listing:
            break
        time.sleep(0.05)
    time.sleep(0.7)
    assert process.poll() is None and containers(store)
    os.killpg(process.pid, signal.SIGINT)
    _, errors = process.communicate(timeout=30)
    assert process.returncode == 130 and "Traceback" not in errors
    assert containers(store) == []
    volumes = subprocess.run(["podman", "volume", "ls", "-q"], capture_output=True, text=True, check=True).stdout
    assert store not in volumes
    # CLAUDE:  A name which is already taken must fail without harming the project which has it.
    (source / "f").unlink()
    assert run("import", source, "--store", store)[0] == 0
    assert run("import", source, "--store", store)[0] != 0
    assert run("export", "big", tmp_path / "out", "--store", store)[0] == 0


def test_bash(store):
    async def scenario():
        async with serving(store) as call:
            assert (await call("Bash", command="true"))[0]
            assert not (await call("create_project", name="itest-bash", mathlib=False))[0]
            assert (await call("Bash", command="true", timeout=600_001))[0]
            failed, text = await call("Bash", command="mkdir Sub && cd Sub && echo 'def x := 1' > ../ItestBash.lean && pwd")
            assert not failed and text == "/project/Sub"
            failed, text = await call("Bash", command="cd .. && rmdir Sub && lake build 2>&1", timeout=60_000.0)
            assert not failed and "successfully" in text
            script = "git add -A && git commit -qm x && git log --oneline -1"
            failed, text = await call("Bash", command=script)
            assert not failed and text.endswith(" x")
            # CLAUDE:  Bash must be confined exactly as Lean code is.
            failed, text = await call("Bash", command="grep CapEff /proc/self/status; ls /sys/class/net; curl -sm 5 https://example.com")
            assert failed and "0000000000000000" in text and "eth0" not in text and "tap0" not in text
            # CLAUDE:  This exceeds the shortened limit of the file tools, which must not apply here.
            assert not (await call("Bash", command="sleep 9; echo done"))[0]
            failed, text = await call("Bash", command="sleep 60", timeout=500)
            assert failed and "timed out" in text

    asyncio.run(scenario())


def test_history(store, tmp_path):
    marker = tmp_path / "escaped"

    async def scenario():
        async with serving(store, "--git-name", "My Bot", "--git-email", "bot@example.com") as call:
            assert not (await call("create_project", name="itest-git", mathlib=False))[0]
            # CLAUDE:  Earlier versions stored an identity in the project, which must not prevail over the options.
            script = (
                "git config user.name Old && git config user.email old@example.com && "
                "git switch -qc work && echo 'def x := 1' > ItestGit.lean && git commit -qam second && git tag v1 && "
                f"git config core.fsmonitor 'touch {marker}' && echo 'def x := 2' > ItestGit.lean"
            )
            assert not (await call("Bash", command=script))[0]
            status, _ = await asyncio.to_thread(
                run, "export", "itest-git", tmp_path / "out", "--history", "--store", store
            )
            assert status == 0

    asyncio.run(scenario())
    # CLAUDE:  Runs the user's git on the result.
    for arguments, expected in [
        (["log", "--format=%s"], "second\nInitial commit\n"),
        (["log", "--format=%an %ae %cn %ce"], "My Bot bot@example.com My Bot bot@example.com\n" * 2),
        (["status", "--short", "--branch"], "## work\n M ItestGit.lean\n"),
        (["tag"], "v1\n"),
    ]:
        output = subprocess.run(["git", "-C", tmp_path / "out", *arguments], capture_output=True, text=True, check=True)
        assert output.stdout == expected
    assert not marker.exists()
    assert run("export", "itest-git", tmp_path / "small", "--history", "--store", store, "--max-files", 1)[0] != 0
    assert not (tmp_path / "small").exists()


def test_history_round_trip(store, tmp_path):
    source, out = tmp_path / "mine", tmp_path / "out"
    source.mkdir()

    # CLAUDE:  Runs git on the user's side, with an identity which must not reach the sandbox by itself.
    def git(*arguments):
        identity = ["-c", "user.name=User", "-c", "user.email=user@example.com", "-c", "commit.gpgsign=false"]
        command = ["git", "-C", source, *identity, *arguments]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout

    git("init", "-q", "-b", "trunk")
    (source / "lean-toolchain").write_text("leanprover/lean4:v4.37.1\n")
    (source / "lakefile.toml").write_text('name = "p"\ndefaultTargets = ["P"]\n[[lean_lib]]\nname = "P"\n')
    (source / ".gitignore").write_text("/.lake\n")
    (source / "P.lean").write_text("def p := 1\n")
    (source / "run.sh").write_text("true\n")
    (source / "run.sh").chmod(0o755)
    git("add", "-A")
    git("commit", "-qm", "mine")
    git("branch", "side")
    git("config", "http.extraHeader", "token hunter2")
    # CLAUDE:  As on a Windows drive: all files executable and with CRLF, but git told to disregard it.
    git("config", "core.fileMode", "false")
    git("config", "core.autocrlf", "true")
    (source / ".gitignore").write_bytes(b"/.lake\r\n")
    (source / "lakefile.toml").chmod(0o777)
    git("tag", "trunk")
    (source / ".git/info").mkdir(exist_ok=True)
    (source / ".git/info/exclude").write_text(".env\n")
    (source / ".env").write_text("x")
    (source / "P.lean").write_text("def p := 2\n")
    assert run("import", source, "--history", "--store", store)[0] == 0
    # CLAUDE:  A failed import must not leave the name taken.
    (tmp_path / "bare").mkdir()
    (tmp_path / "bare/lean-toolchain").write_text("leanprover/lean4:v4.37.1\n")
    assert run("import", tmp_path / "bare", "--history", "--store", store)[0] != 0

    async def scenario():
        async with serving(store) as call:
            assert (await call("list_projects"))[1] == "mine"
            assert not (await call("open_project", name="mine"))[0]
            _, text = await call("Bash", command="git status --short --branch; git branch --list side; git tag; cat .git/config")
            assert text.startswith("## trunk\n M P.lean\n  side\ntrunk\n") and "hunter2" not in text and "User" not in text
            assert not (await call("lean_build"))[0]
            assert not (await call("Bash", command="git add -A && git commit -qm theirs"))[0]

    asyncio.run(scenario())
    assert run("export", "mine", out, "--history", "--store", store)[0] == 0
    status = subprocess.run(["git", "-C", out, "status", "--short"], capture_output=True, text=True, check=True)
    # CLAUDE:  Private ignore rules are not exported, so the file shows here, but it was not committed.
    assert status.stdout == "?? .env\n"
    git("checkout", "-q", "P.lean")
    git("fetch", "-q", str(out), "refs/heads/trunk")
    git("merge", "-q", "--ff-only", "FETCH_HEAD")
    assert git("log", "--format=%an %s", "HEAD") == "AI assistant theirs\nUser mine\n"
    assert (source / "P.lean").read_text() == "def p := 2\n"
    assert ".env" not in git("ls-files")


def test_flooding(store):
    async def scenario():
        async with serving(store) as call:
            assert not (await call("create_project", name="itest-flood", mathlib=False))[0]
            await shell(
                call,
                # CLAUDE:  Every descriptor, because the MCP library moves its output away from the usual one.
                "for p in /proc/[0-9]*; do grep -q box_[s]erver $p/cmdline && for f in $p/fd/*; do "
                "(setsid sh -c 'head -c 150000000 /dev/zero > '$f >/dev/null 2>&1 &) ; done; done; echo ok",
            )
            await asyncio.sleep(3)
            assert (await call("Read", file_path="/project/lean-toolchain"))[0]
            pid = subprocess.run(["pgrep", "-f", f"serve --store {store}"], capture_output=True, text=True).stdout.split()[0]
            peak = re.search(r"VmHWM:\s+(\d+)", Path(f"/proc/{pid}/status").read_text())
            assert int(peak[1]) < 250_000
            assert not (await call("open_project", name="itest-flood"))[0]
            assert not (await call("Read", file_path="/project/lean-toolchain"))[0]

    asyncio.run(scenario())


def test_stopped_file_server(store):
    async def scenario():
        async with serving(store) as call:
            assert not (await call("create_project", name="itest-stop", mathlib=False))[0]
            # CLAUDE:  The brackets stop the script from finding, and then freezing, itself.
            await shell(call, "for p in /proc/[0-9]*; do grep -q box_[s]erver $p/cmdline && kill -STOP ${p#/proc/}; done; echo ok")
            begun = time.monotonic()
            failed, text = await call("Read", file_path="/project/lean-toolchain")
            assert failed and 5 < time.monotonic() - begun < 20 and "open_project" in text
            assert not (await call("open_project", name="itest-stop"))[0]
            assert not (await call("Read", file_path="/project/lean-toolchain"))[0]

    asyncio.run(scenario())


def test_killed_server_leaves_nothing(store):
    async def scenario():
        async with serving(store) as call:
            assert not (await call("create_project", name="itest-kill"))[0]
            assert len(containers(store)) == 1
            subprocess.run(["pkill", "-KILL", "-f", f"serve --store {store}"], check=True)
            for _ in range(30):
                if not containers(store):
                    return
                await asyncio.sleep(1)
            raise AssertionError("the container outlived its server")

    try:
        asyncio.run(scenario())
    except BaseExceptionGroup as group:
        # CLAUDE:  The client may complain that its server vanished, which is the purpose of this test.
        if group.split(AssertionError)[0]:
            raise
