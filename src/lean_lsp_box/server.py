# ================================== CLAUDE ===================================
# The MCP server with which the MCP client communicates. It runs on the host and
# is trusted, so it never reads, let alone executes, anything from a project.
#
# Each open project has one container with two MCP servers: lean-lsp-mcp, and
# box_server.py for the file tools. This server only passes calls on to them.
#
# Standard output carries the protocol, so diagnostics must go to stderr.
# =============================================================================
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import jsonschema
from mcp import types
from mcp.client import Client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from lean_lsp_box import podman, projects
from lean_lsp_box.podman import PodmanError, Store
from lean_lsp_box.projects import ProjectError
from lean_lsp_box.schemas import DEFAULT_BASH_TIMEOUT, FILE_TOOLS, PROJECT_TOOLS

TOOLS_FILE = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "lean-lsp-box/tools.json"
OPEN_TIMEOUT = 600
CLOSE_TIMEOUT = 20
FILE_TOOL_TIMEOUT = 60
# CLAUDE:  Bash enforces its own time limit. This is what it gets on top, so that its explanation arrives first.
BASH_MARGIN = 30

INSTRUCTIONS = """\
Work on Lean 4 projects in a sandbox. Start with open_project or create_project; one project is open at a time, and \
appears at /project. Use Read, Write, Edit, Glob and Grep for files, Bash for anything else such as moving or deleting them, and the lean_* tools to check proofs, passing \
paths such as /project/Foo.lean. The sandbox has no network access, so new dependencies cannot be downloaded: ask the \
user to run the `lean-lsp-box` command which the error message suggests. Projects are stored inside the sandbox; the \
user can copy them in and out with `lean-lsp-box import` and `lean-lsp-box export`. Do not run `lake clean`, or `lean_build` with \
clean=true, as it deletes the compiled Mathlib until the project is reopened."""

NOT_OPEN = "No project is open. Call open_project or create_project first."


# ================================== CLAUDE ===================================
# Builds a tool result holding a single piece of text.
#
# message: the text.
# error: whether to mark the result as a failure.
# Never throws.
# =============================================================================
def reply(message: str, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult.model_validate(
        {"content": [{"type": "text", "text": message}], "isError": error}
    )


# ================================== CLAUDE ===================================
# Converts whole numbers such as 5.0 to integers. JSON schema regards them as
# integers, and clients do send them, but Python's slices reject them.
#
# arguments: arguments which have passed validation.
# schema: the schema of the tool.
# Never throws.
# =============================================================================
def with_integers(arguments: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    return {
        name: int(value) if schema["properties"][name]["type"] == "integer" else value
        for name, value in arguments.items()
    }


# ================================== CLAUDE ===================================
# The connections to the two servers in one container.
#
# The client library requires a connection to be opened and closed by the same
# task, whereas opening and closing are requested by different tool calls. Hence
# a dedicated task owns the connections, and the methods merely signal to it.
#
# project: the project's name.
# container: the container's name.
# arguments: the Podman arguments which start the container.
# =============================================================================
class Session:
    def __init__(self, project: str, container: str, arguments: list[str]):
        self.project = project
        self.container = container
        self.arguments = arguments
        self.lean: Client | None = None
        self.files: Client | None = None
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._closing = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # ================================ CLAUDE =================================
    # Prepares a connection to a server started through Podman.
    #
    # arguments: the arguments for Podman.
    # Never throws; failures arise on entering the client.
    # =========================================================================
    @staticmethod
    def _client(arguments: list[str]) -> Client:
        # CLAUDE:  Validation is off because results are forwarded unchanged, for the final client to judge.
        return Client(podman.mcp_server(arguments), validate_tool_results=False)

    # ================================ CLAUDE =================================
    # Owns the connections from beginning to end.
    #
    # Throws nothing but cancellation; a failure to connect is passed on
    # through _ready.
    # =========================================================================
    async def _own(self) -> None:
        inner = ["exec", "--interactive", self.container, *podman.FILE_SERVER_COMMAND]
        try:
            # CLAUDE:  In this order, since the second runs inside the container which the first one starts.
            async with self._client(self.arguments) as lean, self._client(inner) as files:
                self.lean, self.files = lean, files
                if not self._ready.done():
                    self._ready.set_result(None)
                await self._closing.wait()
        except Exception as error:
            if self._ready.done():
                print(f"lean-lsp-box: the session ended with an error: {error!r}", file=sys.stderr)
            else:
                self._ready.set_exception(PodmanError(f"The sandbox failed to start: {error}"))
        finally:
            self.lean = self.files = None

    # ================================ CLAUDE =================================
    # Starts the container and waits until its servers are ready. If this fails
    # or is cancelled, the caller must still call close.
    #
    # Throws PodmanError if it fails to start, and TimeoutError if it is too
    # slow.
    # =========================================================================
    async def start(self) -> None:
        self._task = asyncio.create_task(self._own())
        await asyncio.wait_for(asyncio.shield(self._ready), OPEN_TIMEOUT)

    # ================================ CLAUDE =================================
    # Stops the container. Closing the connections normally suffices, but the
    # container is also removed by force, as its contents are not trusted to
    # react to a polite request.
    #
    # Throws PodmanError if Podman cannot remove the container.
    # =========================================================================
    async def close(self) -> None:
        self._closing.set()
        if self._task is not None:
            if not self._ready.done():
                # CLAUDE:  While still connecting, the task cannot notice _closing.
                self._task.cancel()
            _, pending = await asyncio.wait([self._task], timeout=CLOSE_TIMEOUT)
            if pending:
                self._task.cancel()
                await asyncio.wait([self._task], timeout=CLOSE_TIMEOUT)
        # CLAUDE:  Marks the outcome as seen, or asyncio would complain about an exception which nobody awaited.
        if self._ready.done():
            self._ready.exception()
        await podman.remove_container(self.container)


# ================================== CLAUDE ===================================
# The state and behaviour of the server.
#
# store: where the projects are.
# memory: the memory limit for containers.
# lean_tools: definitions of the lean_* tools, as saved by build-image.
# identity: the name and email address for commits.
# =============================================================================
class Box:
    def __init__(
        self, store: Store, memory: str, lean_tools: list[types.Tool], identity: tuple[str, str] = podman.IDENTITY
    ):
        self.store = store
        self.memory = memory
        self.lean_tools = lean_tools
        self.identity = identity
        self.session: Session | None = None
        # CLAUDE:  Clients may issue calls in parallel. Two simultaneous openings must not leave two containers.
        self.project_lock = asyncio.Lock()
        self.own_schemas = {tool.name: tool.input_schema for tool in [*PROJECT_TOOLS, *FILE_TOOLS]}
        self.file_names = {tool.name for tool in FILE_TOOLS}
        self.lean_names = {tool.name for tool in lean_tools}

    # ================================ CLAUDE =================================
    # Closes the open project, if any.
    #
    # Returns the name of the project closed, or None.
    # Throws PodmanError if the container cannot be removed.
    # =========================================================================
    async def close(self) -> str | None:
        # CLAUDE:  An earlier, cancelled call may still be stopping a container. Two must not run at once.
        await podman.settle()
        session, self.session = self.session, None
        if session is None:
            return None
        await podman.uninterrupted(session.close())
        return session.project

    # ================================ CLAUDE =================================
    # Opens a project, first closing the previous one. The caller must hold
    # project_lock.
    #
    # name: the project's name.
    # Returns a description for Claude.
    # Throws ProjectError if the project is unsuitable or needs something which
    # only the user can provide, and PodmanError if the container fails.
    # =========================================================================
    async def open(self, name: str) -> str:
        volume = await self.store.find(name)
        images = await podman.require_images()
        requirements = await podman.inspect(volume, images[0])
        image = podman.choose_image(images, requirements)
        if image is None:
            raise ProjectError(
                f"No sandbox image exists for {requirements.toolchain}. Ask the user to run this command, which can "
                f"take a long time: lean-lsp-box build-image --from-project {name}"
            )
        if requirements.missing and not image.provides(requirements):
            raise ProjectError(
                f"These dependencies have not been downloaded: {', '.join(requirements.missing)}. "
                f"Ask the user to run: lean-lsp-box fetch {name}"
            )

        # CLAUDE:  Only now, so that a mistaken request does not cost Claude the project already open.
        await self.close()
        container = podman.container_name(name)
        session = Session(
            name,
            container,
            podman.server_arguments(container, volume, image, requirements, self.memory, self.identity),
        )
        try:
            await session.start()
        except BaseException:
            await podman.uninterrupted(session.close())
            raise
        self.session = session

        message = f"Opened {name} at /project, using {requirements.toolchain}."
        if not image.indexes(requirements):
            message += " lean_loogle is unavailable, as this project does not use the preinstalled Mathlib."
        return message

    # ================================ CLAUDE =================================
    # Creates a project and opens it. The caller must hold project_lock.
    #
    # name: the project's name.
    # mathlib: whether it should depend on Mathlib.
    # Returns a description for Claude.
    # Throws ProjectError if the name is unsuitable or taken, or if there is no
    # suitable image, and PodmanError if a container fails.
    # =========================================================================
    async def create(self, name: str, mathlib: bool) -> str:
        module = projects.module_name(projects.check_name(name))
        # CLAUDE:  The template of a Mathlib image depends on Mathlib, so it cannot serve for a project without it.
        images = [image for image in await podman.list_images() if ("mathlib" in image.packages) == mathlib]
        if not images:
            option = "" if mathlib else " --no-mathlib"
            raise ProjectError(f"No suitable sandbox image exists. Ask the user to run: lean-lsp-box build-image{option}")
        # CLAUDE:  A cancelled attempt to create the same project may still be tidying up.
        await podman.settle()
        request = {"name": name, "module": module, "identity": self.identity}
        created = await self.store.create_filled(
            name, lambda volume: podman.run_helper(volume, images[0], "create", request)
        )
        return f"Created {name}, with these files:\n{created.get('text')}\n\n{await self.open(name)}"

    # ================================ CLAUDE =================================
    # Passes a call on to one of the servers in the container.
    #
    # name: the tool's name.
    # arguments: its arguments.
    # progress: called with progress notifications.
    # Throws whatever the client library does if the connection is lost or, for
    # file tools, if there is no timely answer. The lean_* tools have no limit
    # here, since they set their own and builds can take very long.
    # =========================================================================
    async def forward(self, name: str, arguments: dict[str, Any], progress: Any) -> types.CallToolResult:
        session = self.session
        for_files = name in self.file_names
        client = session and (session.files if for_files else session.lean)
        if client is None:
            return reply(NOT_OPEN, error=True)
        limit = None
        if for_files:
            limit = arguments.get("timeout", DEFAULT_BASH_TIMEOUT) / 1000 + BASH_MARGIN if name == "Bash" else FILE_TOOL_TIMEOUT
        return await client.call_tool(
            name,
            arguments,
            read_timeout_seconds=limit,
            progress_callback=progress,
        )

    # ================================ CLAUDE =================================
    # Dispatches a tool call. All failures become error results, since one bad
    # call must not end the server.
    #
    # name: the tool's name.
    # arguments: its arguments, not yet validated.
    # progress: called with progress notifications.
    # Throws nothing but cancellation.
    # =========================================================================
    async def call(self, name: str, arguments: dict[str, Any], progress: Any = None) -> types.CallToolResult:
        try:
            if name in self.lean_names:
                return await self.forward(name, arguments, progress)
            schema = self.own_schemas.get(name)
            if schema is None:
                return reply(f"Unknown tool: {name}", error=True)
            jsonschema.validate(arguments, schema)
            arguments = with_integers(arguments, schema)
            if name in self.file_names:
                return await self.forward(name, arguments, progress)
            if name == "list_projects":
                return reply("\n".join(await self.store.list()) or "There are no projects yet.")
            async with self.project_lock:
                if name == "open_project":
                    return reply(await self.open(arguments["name"]))
                if name == "create_project":
                    return reply(await self.create(arguments["name"], arguments.get("mathlib", True)))
                closed = await self.close()
                return reply(f"Closed {closed}." if closed else "No project was open.")
        except jsonschema.ValidationError as error:
            return reply(f"Invalid arguments: {error.message}", error=True)
        except (ProjectError, PodmanError) as error:
            return reply(str(error), error=True)
        except Exception as error:
            print(f"lean-lsp-box: {name} failed: {error!r}", file=sys.stderr)
            return reply(
                f"{name} failed: {error or type(error).__name__}. "
                "If this persists, the sandbox may have stopped; call open_project again.",
                error=True,
            )


# ================================== CLAUDE ===================================
# Loads the definitions of the lean_* tools. They are read from a file, rather
# than from a container on opening a project, because the client asks for the
# list once at the start and may not notice later changes.
#
# Returns an empty list if no image has been built yet.
# Throws ValueError if the file is corrupt.
# =============================================================================
def load_lean_tools() -> list[types.Tool]:
    if not TOOLS_FILE.exists():
        print("lean-lsp-box: no lean_* tools yet. Run `lean-lsp-box build-image`, then restart.", file=sys.stderr)
        return []
    return [types.Tool.model_validate(tool) for tool in json.loads(TOOLS_FILE.read_text())]


# ================================== CLAUDE ===================================
# Serves MCP on standard input and output until the client disconnects.
#
# store: where the projects are.
# memory: the memory limit for containers.
# identity: the name and email address for commits.
# Throws ValueError if the saved tool definitions are corrupt.
# =============================================================================
async def serve(store: Store, memory: str, identity: tuple[str, str]) -> None:
    box = Box(store, memory, load_lean_tools(), identity)

    # ================================ CLAUDE =================================
    # Answers an MCP request to list the tools.
    #
    # _context, _parameters: not needed, as the list is always the same.
    # Never throws.
    # =========================================================================
    async def list_tools(_context: Any, _parameters: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[*PROJECT_TOOLS, *FILE_TOOLS, *box.lean_tools])

    # ================================ CLAUDE =================================
    # Answers an MCP request to call a tool.
    #
    # context: the request's context, used to report progress.
    # parameters: the tool's name and arguments.
    # Throws nothing but cancellation.
    # =========================================================================
    async def call_tool(context: Any, parameters: types.CallToolRequestParams) -> types.CallToolResult:
        return await box.call(parameters.name, parameters.arguments or {}, context.session.report_progress)

    server = Server("lean-lsp-box", instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        await box.close()
        await podman.settle()
