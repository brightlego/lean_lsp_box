# ================================== CLAUDE ===================================
# The file server, which runs INSIDE the project container beside lean-lsp-mcp
# and provides Read, Write, Edit, Glob, Grep and Bash over MCP.
#
# It runs for as long as the project is open, so it can itself remember which
# version of each file Claude has seen. Lean code in the same container could
# interfere with it, but would gain nothing: that code can change the project's
# files anyway, and the host treats all replies as untrusted.
#
# It must be run with the Python of /opt/venv, which has the MCP library.
# =============================================================================
from __future__ import annotations

import asyncio
import os
import signal
import tempfile
from pathlib import Path
from typing import Any

import box_helper
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


DEFAULT_TIMEOUT_MS = 120_000
MAX_OUTPUT_BYTES = 30_000
# CLAUDE:  A trap, rather than a command at the end, so that the directory is also recorded if the command calls exit.
SHELL_SCRIPT = """trap 'pwd -P > "$0"' EXIT; eval "$1" """


# ================================== CLAUDE ===================================
# Collects the output of a command, keeping only its beginning and end. The end
# matters most when a build fails, and the beginning when a listing is long.
# =============================================================================
class Output:
    def __init__(self) -> None:
        self.head = b""
        self.tail = b""
        self.size = 0

    # ================================ CLAUDE =================================
    # Reads a stream until it ends. Everything is consumed, as the command would
    # otherwise block, but memory use stays constant.
    #
    # stream: the command's output.
    # Throws nothing but cancellation, which loses nothing collected so far.
    # =========================================================================
    async def collect(self, stream: asyncio.StreamReader) -> None:
        half = MAX_OUTPUT_BYTES // 2
        while block := await stream.read(65536):
            self.size += len(block)
            room = half - len(self.head)
            self.head += block[:room]
            self.tail = (self.tail + block[room:])[-half:]

    # ================================ CLAUDE =================================
    # The output as text, stating how much was left out, if anything.
    #
    # Never throws.
    # =========================================================================
    def text(self) -> str:
        omitted = self.size - len(self.head) - len(self.tail)
        middle = f"\n\n... [{omitted} bytes omitted] ...\n\n".encode() if omitted else b""
        return (self.head + middle + self.tail).decode("utf-8", "replace").rstrip()


# ================================== CLAUDE ===================================
# The state and behaviour of the file server.
# =============================================================================
class Files:
    def __init__(self) -> None:
        # CLAUDE:  Hashes of files as Claude last saw them, by resolved path. A new container starts afresh.
        self.seen: dict[str, str] = {}
        # ============================== CLAUDE ===============================
        # Clients may issue calls in parallel. Reads take the lock as well as
        # writes: one which overlapped an edit could otherwise finish last, and
        # replace the record of the new version with that of the old.
        # =====================================================================
        self.lock = asyncio.Lock()
        # CLAUDE:  asyncio keeps only weak references to tasks, so those which outlive their caller are held here.
        self.tasks: set[asyncio.Task[dict]] = set()
        # CLAUDE:  Where the next Bash command starts. As in Claude Code, `cd` persists but variables do not.
        self.directory = box_helper.PROJECT

    # ================================ CLAUDE =================================
    # The Bash tool.
    #
    # command: the command to run.
    # timeout: the time limit in milliseconds.
    # description: only for the user's benefit, so ignored here.
    # Returns the output, as an error if the exit status is not zero.
    # Throws ToolError if the time limit is reached, and OSError if Bash cannot
    # be started.
    # =========================================================================
    async def bash(self, command: str, timeout: int = DEFAULT_TIMEOUT_MS, description: str = "") -> dict:
        if not self.directory.is_dir():
            self.directory = box_helper.PROJECT
        with tempfile.NamedTemporaryFile() as record:
            process = await asyncio.create_subprocess_exec(
                *["bash", "-c", SHELL_SCRIPT, record.name, command],
                cwd=self.directory,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            assert process.stdout is not None
            output = Output()
            collecting = asyncio.create_task(output.collect(process.stdout))
            expired = False
            try:
                await asyncio.wait_for(process.wait(), timeout / 1000)
            except TimeoutError:
                expired = True
            finally:
                # ========================== CLAUDE ===========================
                # Also ends background processes, for which there is no other
                # tool. It must not await, so as to work when cancelled too.
                # =============================================================
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            # CLAUDE:  A process which left the group may hold the pipe open for ever, hence the limit.
            await asyncio.wait([collecting], timeout=1)
            collecting.cancel()
            directory = Path(os.fsdecode(Path(record.name).read_bytes()).removesuffix("\n"))

        text = output.text()
        if expired:
            raise box_helper.ToolError(f"Command timed out after {timeout / 1000:g} seconds.\n{text}".rstrip())
        if directory.is_relative_to(box_helper.PROJECT) and directory.is_dir():
            self.directory = directory
        elif directory.is_absolute():
            self.directory = box_helper.PROJECT
            text = f"{text}\nShell cwd was reset to {box_helper.PROJECT}".lstrip()
        if process.returncode:
            return {"error": f"Exit code {process.returncode}\n{text}".rstrip()}
        return {"text": text or "(The command succeeded without output.)"}

    # ================================ CLAUDE =================================
    # Runs an operation which depends on, or changes, the record of versions.
    #
    # A thread cannot be interrupted. So that the lock is held until it really
    # has finished, this runs in a task of its own, which is not cancelled along
    # with the request once `started` is set. Otherwise an edit which was given
    # up could still overwrite a later one.
    #
    # operation: a function of box_helper.py.
    # arguments: its arguments.
    # started: set when it is too late to cancel.
    # Throws ToolError or OSError for expected failures.
    # =========================================================================
    async def exclusively(self, operation: Any, arguments: dict[str, Any], started: asyncio.Event) -> dict:
        async with self.lock:
            started.set()
            result = await asyncio.to_thread(operation, **arguments)
            self.seen[result["path"]] = result["sha256"]
        return result

    # ================================ CLAUDE =================================
    # Runs a tool.
    #
    # name: the tool's name.
    # arguments: its arguments, already validated by the host.
    # Returns the fields described in box_helper.py.
    # Throws ToolError or OSError for expected failures.
    # =========================================================================
    async def run(self, name: str, arguments: dict[str, Any]) -> dict:
        if name == "Glob":
            return await asyncio.to_thread(box_helper.op_glob, **arguments)
        if name == "Grep":
            return await asyncio.to_thread(box_helper.op_grep, **arguments)
        if name == "Bash":
            return await self.bash(**arguments)
        if name == "Read":
            operation = box_helper.op_read
        elif name in ("Write", "Edit"):
            operation = box_helper.op_write if name == "Write" else box_helper.op_edit
            arguments = arguments | {"seen": self.seen}
        else:
            raise box_helper.ToolError(f"Unknown tool: {name}")

        started = asyncio.Event()
        task = asyncio.create_task(self.exclusively(operation, arguments, started))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        try:
            # CLAUDE:  Cancelling wait() leaves the task running, whereas awaiting the task itself would cancel it.
            await asyncio.wait([task])
        except asyncio.CancelledError:
            if not started.is_set():
                task.cancel()
            raise
        return task.result()

    # ================================ CLAUDE =================================
    # Answers an MCP request to call a tool.
    #
    # _context: the request's context, which is not needed.
    # parameters: the tool's name and arguments.
    # Throws only on bugs, which the MCP library reports to the client.
    # =========================================================================
    async def call(self, _context: Any, parameters: types.CallToolRequestParams) -> types.CallToolResult:
        try:
            result = await self.run(parameters.name, parameters.arguments or {})
        except box_helper.ToolError as error:
            result = {"error": str(error)}
        except OSError as error:
            result = {"error": f"{error.strerror or error}: {error.filename or ''}".rstrip(": ")}
        if "image" in result:
            content = {"type": "image", "data": result["image"], "mimeType": result["mime"]}
        else:
            content = {"type": "text", "text": result.get("error") or result["text"]}
        return types.CallToolResult.model_validate({"content": [content], "isError": "error" in result})


# ================================== CLAUDE ===================================
# Serves MCP on standard input and output until the host disconnects.
#
# Throws OSError if the streams fail.
# =============================================================================
async def main() -> None:
    server = Server("lean-lsp-box-files", on_call_tool=Files().call)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
