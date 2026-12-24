# ================================== CLAUDE ===================================
# The MCP server with which Claude Desktop communicates. It runs on the host and
# is trusted, so it never executes, or imports, anything from a project.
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
from mcp.client.stdio import StdioServerParameters
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from lean_lsp_box import podman, projects
from lean_lsp_box.podman import PodmanError
from lean_lsp_box.projects import ProjectError
from lean_lsp_box.schemas import FILE_TOOLS, PROJECT_TOOLS

TOOLS_FILE = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "lean-lsp-box/tools.json"
OPEN_TIMEOUT = 600
CLOSE_TIMEOUT = 20

INSTRUCTIONS = """\
Work on Lean 4 projects in a sandbox. Start with open_project or create_project; one project is open at a time, and \
appears at /project. Use Read, Write, Edit, Glob and Grep for files and the lean_* tools to check proofs, passing \
paths such as /project/Foo.lean. The sandbox has no network access, so new dependencies cannot be downloaded: ask the \
user to run the `lean-lsp-box` command which the error message suggests. Do not run `lean_build` with clean=true, as \
it deletes the compiled Mathlib until the project is reopened."""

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
# A connection to the lean-lsp-mcp server in one container.
#
# The client library requires a connection to be opened and closed by the same
# task, whereas opening and closing are requested by different tool calls. Hence
# a dedicated task owns the connection, and the methods merely signal to it.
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
        # CLAUDE:  Hashes of files as Claude last saw them. Living here, they are forgotten when the project closes.
        self.seen: dict[str, str] = {}
        self.client: Client | None = None
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._closing = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # ================================ CLAUDE =================================
    # Owns the connection from beginning to end.
    #
    # Throws nothing; a failure to connect is passed on through _ready.
    # =========================================================================
    async def _own(self) -> None:
        parameters = StdioServerParameters(command="podman", args=self.arguments, env=podman.environment())
        try:
            # CLAUDE:  Validation is off because results are forwarded unchanged, for the final client to judge.
            async with Client(parameters, validate_tool_results=False) as client:
                self.client = client
                if not self._ready.done():
                    self._ready.set_result(None)
                await self._closing.wait()
        except Exception as error:
            if self._ready.done():
                print(f"lean-lsp-box: the session ended with an error: {error!r}", file=sys.stderr)
            else:
                self._ready.set_exception(PodmanError(f"The sandbox failed to start: {error}"))
        finally:
            self.client = None

    # ================================ CLAUDE =================================
    # Starts the container and waits until its server is ready.
    #
    # Throws PodmanError if it fails to start, and TimeoutError if it is too
    # slow. In either case nothing is left running.
    # =========================================================================
    async def start(self) -> None:
        self._task = asyncio.create_task(self._own())
        try:
            await asyncio.wait_for(asyncio.shield(self._ready), OPEN_TIMEOUT)
        except BaseException:
            await self.close()
            raise

    # ================================ CLAUDE =================================
    # Stops the container. Closing the connection normally suffices, but the
    # container is also removed by force, as its contents are not trusted to
    # react to a polite request.
    #
    # Throws PodmanError if Podman cannot remove the container.
    # =========================================================================
    async def close(self) -> None:
        self._closing.set()
        if self._task is not None:
            _, pending = await asyncio.wait([self._task], timeout=CLOSE_TIMEOUT)
            if pending:
                self._task.cancel()
                await asyncio.wait([self._task], timeout=CLOSE_TIMEOUT)
        # CLAUDE:  Marks the outcome as seen, or asyncio would complain about an exception which nobody awaited.
        if self._ready.done() and not self._ready.cancelled():
            self._ready.exception()
        await podman.remove_container(self.container)


# ================================== CLAUDE ===================================
# The state and behaviour of the server.
#
# root: the projects directory.
# memory: the memory limit for containers.
# lean_tools: definitions of the lean_* tools, as saved by build-image.
# =============================================================================
class Box:
    def __init__(self, root: Path, memory: str, lean_tools: list[types.Tool]):
        self.root = root
        self.memory = memory
        self.lean_tools = lean_tools
        self.session: Session | None = None
        # CLAUDE:  Clients may issue calls in parallel. Two simultaneous openings must not leave two containers.
        self.project_lock = asyncio.Lock()
        # CLAUDE:  Without this, two parallel edits of one file could both pass the staleness check, losing one.
        self.file_lock = asyncio.Lock()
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
        session, self.session = self.session, None
        if session is None:
            return None
        await session.close()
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
        path = projects.find_project(self.root, name)
        requirements = projects.read_requirements(path)
        image = podman.choose_image(await podman.list_images(), requirements)
        if image is None:
            raise ProjectError(
                f"No sandbox image exists for {requirements.toolchain}. Ask the user to run this command, which can "
                f"take a long time: lean-lsp-box build-image --from-project {name}"
            )
        shared = image.provides(requirements)
        missing = [] if shared else projects.missing_packages(path, requirements)
        if missing:
            raise ProjectError(
                f"These dependencies have not been downloaded: {', '.join(missing)}. "
                f"Ask the user to run: lean-lsp-box fetch {name}"
            )

        # CLAUDE:  Only now, so that a mistaken request does not cost Claude the project already open.
        await self.close()
        # ============================== CLAUDE ===============================
        # The closed container may have been this very project's, with its code
        # still running during the checks above. Check again now that nothing
        # can interfere, as a symlink could have been swapped in.
        # =====================================================================
        path = projects.find_project(self.root, name)
        container = podman.container_name(name)
        session = Session(
            name, container, podman.server_arguments(container, path, image, requirements, self.memory)
        )
        await session.start()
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
        image = images[0]
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root.resolve() / name
        try:
            path.mkdir()
        except FileExistsError:
            raise ProjectError(f"{name!r} already exists. Use open_project, or choose another name.") from None
        try:
            created = await podman.create_from_template(path, image, name, module)
        except BaseException:
            # CLAUDE:  Frees the name for another attempt. rmdir fails harmlessly should anything have been written.
            try:
                path.rmdir()
            except OSError:
                pass
            raise
        return f"Created {name}, with these files:\n{created.get('text')}\n\n{await self.open(name)}"

    # ================================ CLAUDE =================================
    # Carries out one of the file tools.
    #
    # name: the tool's name.
    # arguments: its validated arguments.
    # Throws PodmanError if the container has stopped.
    # =========================================================================
    async def file_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        session = self.session
        if session is None:
            return reply(NOT_OPEN, error=True)
        writes = name in ("Write", "Edit")
        if writes:
            async with self.file_lock:
                result = await podman.run_helper(
                    session.container, name.lower(), arguments | {"seen": session.seen}
                )
                self.remember(session, result)
        else:
            result = await podman.run_helper(session.container, name.lower(), arguments)
            self.remember(session, result)
        if "error" in result:
            return reply(str(result["error"]), error=True)
        if "image" in result:
            return types.CallToolResult.model_validate(
                {"content": [{"type": "image", "data": result["image"], "mimeType": result["mime"]}]}
            )
        return reply(str(result.get("text", "")))

    # ================================ CLAUDE =================================
    # Records the version of a file which Claude has now seen.
    #
    # session: the session in which it was seen.
    # result: a reply from the helper.
    # Never throws.
    # =========================================================================
    @staticmethod
    def remember(session: Session, result: dict) -> None:
        if isinstance(result.get("path"), str) and isinstance(result.get("sha256"), str):
            session.seen[result["path"]] = result["sha256"]

    # ================================ CLAUDE =================================
    # Forwards a call to lean-lsp-mcp.
    #
    # name: the tool's name.
    # arguments: its arguments, which lean-lsp-mcp validates itself.
    # progress: called with progress notifications.
    # Throws whatever the client library does if the connection is lost.
    # =========================================================================
    async def lean_tool(self, name: str, arguments: dict[str, Any], progress: Any) -> types.CallToolResult:
        session = self.session
        if session is None or session.client is None:
            return reply(NOT_OPEN, error=True)
        return await session.client.call_tool(name, arguments, progress_callback=progress)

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
                return await self.lean_tool(name, arguments, progress)
            if name not in self.own_schemas:
                return reply(f"Unknown tool: {name}", error=True)
            jsonschema.validate(arguments, self.own_schemas[name])
            if name in self.file_names:
                return await self.file_tool(name, arguments)
            if name == "list_projects":
                found = projects.list_projects(self.root)
                lines = [f"{project} ({toolchain or 'unreadable lean-toolchain'})" for project, toolchain in found]
                return reply("\n".join(lines) or "There are no projects yet.")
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
# root: the projects directory.
# memory: the memory limit for containers.
# Throws ValueError if the saved tool definitions are corrupt.
# =============================================================================
async def serve(root: Path, memory: str) -> None:
    box = Box(root, memory, load_lean_tools())

    async def list_tools(_context: Any, _parameters: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[*PROJECT_TOOLS, *FILE_TOOLS, *box.lean_tools])

    async def call_tool(context: Any, parameters: types.CallToolRequestParams) -> types.CallToolResult:
        return await box.call(parameters.name, parameters.arguments or {}, context.session.report_progress)

    server = Server("lean-lsp-box", instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        await box.close()
