# ================================== CLAUDE ===================================
# The file server, which runs INSIDE the project container beside lean-lsp-mcp
# and provides Read, Write, Edit, Glob and Grep over MCP.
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
from typing import Any

import box_helper
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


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
