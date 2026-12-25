# ================================== CLAUDE ===================================
# Everything that concerns Podman: the command lines, the images, the volumes
# which hold the projects, and running one-off commands.
#
# The isolation of untrusted code rests on base_arguments and volume_arguments,
# so all containers must be started through them. No directory of the host is
# ever mounted: only two read-only files of this program.
# =============================================================================
from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.client.stdio import StdioServerParameters

from lean_lsp_box.projects import ProjectError, Requirements, check_name, parse_requirements

SOURCES = Path(__file__).parent
INNER_FILES = ("box_helper.py", "box_server.py")
HELPER_COMMAND = ["/usr/bin/python3", "-I", "/opt/box/box_helper.py"]
FILE_SERVER_COMMAND = ["/opt/venv/bin/python", "/opt/box/box_server.py"]
LEAN_SERVER_COMMAND = ["lean-lsp-mcp"]

REPOSITORY = "localhost/lean-lsp-box"
LABEL_TOOLCHAIN = "lean-lsp-box.toolchain"
LABEL_PACKAGES = "lean-lsp-box.packages"

DEFAULT_STORE = "lean-lsp-box"
DEFAULT_MEMORY = "12g"
# ================================== CLAUDE ===================================
# The default name and email address for commits, as git refuses to commit
# without them. The user's own are private, and would misattribute the commits.
# No address under .invalid can ever belong to anyone.
# =============================================================================
IDENTITY = ("AI assistant", "assistant@lean-lsp-box.invalid")
ONE_OFF_TIMEOUT = 120
# CLAUDE:  These send queries to online services, which containers cannot reach.
ONLINE_TOOLS = ("lean_leansearch", "lean_leanfinder", "lean_hammer_premise")
# CLAUDE:  A hostile container must not be able to exhaust the host's memory through its output.
MAX_REPLY_BYTES = 64 * 1024 * 1024

# CLAUDE:  asyncio keeps only weak references to tasks, so clean-up in progress must be held on to here.
_cleanups: set[asyncio.Task[Any]] = set()


class PodmanError(Exception):
    """Podman, or a command run through it, failed."""


# ================================== CLAUDE ===================================
# An image made by `lean-lsp-box build-image`.
#
# identifier: Podman's identifier, which, unlike a tag, cannot change meaning.
# toolchain: the toolchain it contains.
# packages: revisions of the packages it contains, by name.
# =============================================================================
@dataclass(frozen=True)
class Image:
    identifier: str
    toolchain: str
    packages: dict[str, str]

    # ================================ CLAUDE =================================
    # Whether this image's packages can replace the project's own. They may be
    # a superset, since Lake ignores directories which no manifest mentions.
    #
    # requirements: the needs of the project.
    # Never throws.
    # =========================================================================
    def provides(self, requirements: Requirements) -> bool:
        return (
            requirements.shareable
            and bool(requirements.packages)
            and requirements.packages.items() <= self.packages.items()
        )

    # ================================ CLAUDE =================================
    # Whether the image's Loogle index is valid for the project. If it were not,
    # Loogle would rebuild it on opening, needing some 13 GiB of memory.
    #
    # requirements: the needs of the project.
    # Never throws.
    # =========================================================================
    def indexes(self, requirements: Requirements) -> bool:
        return requirements.mathlib is not None and requirements.mathlib == self.packages.get("mathlib")


# ================================== CLAUDE ===================================
# Runs clean-up work so that it completes even if the caller is cancelled. The
# MCP library cancels a request by interrupting every await in it, including any
# in a `finally` block, which could otherwise leave a container running.
#
# work: the coroutine to run.
# Returns its result, if the caller survives to receive it.
# Throws whatever the coroutine throws.
# =============================================================================
async def uninterrupted(work: Coroutine[Any, Any, Any]) -> Any:
    task = asyncio.create_task(work)
    _cleanups.add(task)
    task.add_done_callback(_cleanups.discard)
    # CLAUDE:  Marks any failure as seen, or asyncio would print a traceback for one which happens after the caller has gone.
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    # CLAUDE:  Cancelling wait() leaves the task running, whereas awaiting the task itself would cancel it.
    await asyncio.wait([task])
    return task.result()


# ================================== CLAUDE ===================================
# Waits for clean-up which outlived its caller.
#
# Never throws: failures belong to the calls which started the work.
# =============================================================================
async def settle() -> None:
    if _cleanups:
        await asyncio.wait(set(_cleanups))


# ================================== CLAUDE ===================================
# The environment for Podman processes. Rootless Podman needs the two session
# variables, which the MCP client library would otherwise strip.
#
# Never throws.
# =============================================================================
def environment() -> dict[str, str]:
    names = ("HOME", "PATH", "USER", "LOGNAME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    return {name: os.environ[name] for name in names if name in os.environ}


# ================================== CLAUDE ===================================
# Picks the best image for a project.
#
# images: the candidates, newest first.
# requirements: the needs of the project.
# Returns None if no image has the right toolchain. Compiled Lean files are
# specific to a toolchain, so there can be no approximate match.
# Never throws.
# =============================================================================
def choose_image(images: list[Image], requirements: Requirements) -> Image | None:
    candidates = [image for image in images if image.toolchain == requirements.toolchain]
    # CLAUDE:  max() returns the first of equals, so newer images win ties.
    return max(
        candidates, key=lambda image: (image.provides(requirements), image.indexes(requirements)), default=None
    )


# ================================== CLAUDE ===================================
# Options common to all containers.
#
# There is no --user: rootless Podman maps the container's root to the
# unprivileged host user. Mapping some other user with --userns=keep-id could
# make Podman copy the entire image.
#
# name: the container's name.
# memory: the limit, in Podman's notation.
# network: whether to allow network access. Only ever true for `fetch`.
# Never throws.
# =============================================================================
def base_arguments(name: str, memory: str, network: bool = False) -> list[str]:
    arguments = [
        "run",
        "--rm",
        "--interactive",
        "--init",
        f"--name={name}",
        "--pull=never",
        "--cap-drop=all",
        "--security-opt=no-new-privileges",
        "--pids-limit=1024",
        f"--memory={memory}",
    ]
    if not network:
        arguments.append("--network=none")
    return arguments


# ================================== CLAUDE ===================================
# Mounts for a project and for the programs which run beside it.
#
# volume: the volume holding the project.
# read_only: whether to protect the project from changes.
# Never throws.
# =============================================================================
def volume_arguments(volume: str, read_only: bool = False) -> list[str]:
    return [
        f"--mount=type=volume,source={volume},destination=/project,readonly={'true' if read_only else 'false'}",
        *(
            f"--mount=type=bind,source={SOURCES / file},destination=/opt/box/{file},readonly=true"
            for file in INNER_FILES
        ),
    ]


# ================================== CLAUDE ===================================
# The complete command for a project's container, whose main process is
# lean-lsp-mcp. The file server is started in it separately.
#
# name: the container's name.
# volume: the volume holding the project.
# image: the image chosen for the project.
# requirements: the needs of the project.
# memory: the memory limit.
# identity: the name and email address for commits.
# Never throws.
# =============================================================================
def server_arguments(
    name: str,
    volume: str,
    image: Image,
    requirements: Requirements,
    memory: str,
    identity: tuple[str, str] = IDENTITY,
) -> list[str]:
    arguments = [*base_arguments(name, memory), *volume_arguments(volume)]
    if image.provides(requirements):
        # CLAUDE:  Lake insists on writing lock files here. rw=true sends writes to an overlay which is then discarded.
        arguments.append(
            f"--mount=type=image,source={image.identifier},destination=/project/.lake/packages,"
            "subpath=/opt/template/.lake/packages,rw=true"
        )
    return [
        *arguments,
        "--env=LEAN_PROJECT_PATH=/project",
        "--env=LEAN_LOG_LEVEL=WARNING",
        f"--env=LEAN_MCP_DISABLED_TOOLS={','.join(ONLINE_TOOLS)}",
        f"--env=LEAN_LOOGLE_LOCAL={'true' if image.indexes(requirements) else 'false'}",
        "--env=LEAN_LOOGLE_LOCAL_ONLY=true",
        # ============================== CLAUDE ===============================
        # Git treats these as if given with -c. They thus apply to every
        # project, whatever its own settings say, and are not stored in it.
        # =====================================================================
        "--env=GIT_CONFIG_COUNT=2",
        "--env=GIT_CONFIG_KEY_0=user.name",
        f"--env=GIT_CONFIG_VALUE_0={identity[0]}",
        "--env=GIT_CONFIG_KEY_1=user.email",
        f"--env=GIT_CONFIG_VALUE_1={identity[1]}",
        image.identifier,
        *LEAN_SERVER_COMMAND,
    ]


# ================================== CLAUDE ===================================
# Makes up a container name which will not collide with that of another server.
#
# project: a valid project name.
# Never throws.
# =============================================================================
def container_name(project: str) -> str:
    return f"lean-lsp-box-{project}-{secrets.token_hex(4)}"


# ================================== CLAUDE ===================================
# Describes how to start an MCP server through Podman, with a limit on the size
# of its messages; see relay.py.
#
# arguments: the arguments for Podman.
# Never throws.
# =============================================================================
def mcp_server(arguments: list[str]) -> StdioServerParameters:
    relay = ["-I", "-S", str(SOURCES / "relay.py"), str(MAX_REPLY_BYTES), "podman"]
    return StdioServerParameters(command=sys.executable, args=[*relay, *arguments], env=environment())


# ================================== CLAUDE ===================================
# Reads a stream to its end.
#
# stream: the output of a process.
# Throws PodmanError once the limit is exceeded, whereas communicate() would
# accept any amount.
# =============================================================================
async def _read(stream: asyncio.StreamReader) -> bytes:
    chunks, size = [], 0
    while chunk := await stream.read(65536):
        size += len(chunk)
        if size > MAX_REPLY_BYTES:
            raise PodmanError("The container produced too much output.")
        chunks.append(chunk)
    return b"".join(chunks)


# ================================== CLAUDE ===================================
# Writes all input to a process and closes it.
#
# stream: the process's standard input.
# data: what to write.
# Never throws if the process ends early, as its exit status explains matters
# better than a broken pipe would.
# =============================================================================
async def _write(stream: asyncio.StreamWriter, data: bytes) -> None:
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    stream.close()


# ================================== CLAUDE ===================================
# Runs a Podman command to completion.
#
# arguments: the arguments for Podman.
# stdin: data for its standard input.
# timeout: the number of seconds to allow.
# Returns its standard output.
# Throws PodmanError if it fails, takes too long or produces too much output.
# =============================================================================
async def podman(arguments: list[str], stdin: bytes = b"", timeout: float = ONE_OFF_TIMEOUT) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "podman",
        *arguments,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment(),
    )
    assert process.stdin and process.stdout and process.stderr
    try:
        async with asyncio.timeout(timeout):
            output, errors, _ = await asyncio.gather(
                _read(process.stdout), _read(process.stderr), _write(process.stdin, stdin)
            )
            status = await process.wait()
    except TimeoutError:
        raise PodmanError(f"podman {arguments[0]} took longer than {timeout:.0f} seconds.") from None
    finally:
        if process.returncode is None:
            process.kill()
    if status != 0:
        detail = errors.decode("utf-8", "replace").strip()[-4000:]
        raise PodmanError(detail or f"podman {arguments[0]} failed with status {status}")
    return output


# ================================== CLAUDE ===================================
# Lists the images made by `lean-lsp-box build-image`, newest first.
#
# Throws PodmanError if Podman fails.
# =============================================================================
async def list_images() -> list[Image]:
    output = await podman(["images", f"--filter=label={LABEL_TOOLCHAIN}", "--no-trunc", "--format=json"])
    found = sorted(json.loads(output or b"[]"), key=lambda entry: entry["Created"], reverse=True)
    return [
        Image(entry["Id"], entry["Labels"][LABEL_TOOLCHAIN], json.loads(entry["Labels"][LABEL_PACKAGES]))
        for entry in found
    ]


# ================================== CLAUDE ===================================
# Lists the images, insisting that there be one.
#
# Throws ProjectError if none has been built, and PodmanError if Podman fails.
# =============================================================================
async def require_images() -> list[Image]:
    images = await list_images()
    if not images:
        raise ProjectError("No sandbox image exists yet. The user must run: lean-lsp-box build-image")
    return images


# ================================== CLAUDE ===================================
# Removes a container, if it still exists.
#
# name: the container's name.
# Throws PodmanError if Podman cannot remove it.
# =============================================================================
async def remove_container(name: str) -> None:
    await podman(["rm", "--force", "--ignore", "--time=2", name])


# ================================== CLAUDE ===================================
# The projects, each of which is a Podman volume.
#
# name: the prefix of the volumes' names. Tests use one of their own, so that
#     they cannot affect the user's projects.
# =============================================================================
@dataclass(frozen=True)
class Store:
    name: str = DEFAULT_STORE

    # ================================ CLAUDE =================================
    # The volume belonging to a project, whether or not it exists.
    #
    # project: the project's name.
    # Throws ProjectError if the name is invalid.
    # =========================================================================
    def volume(self, project: str) -> str:
        return f"{self.name}-project-{check_name(project)}"

    # ================================ CLAUDE =================================
    # Lists the names of all projects.
    #
    # Throws PodmanError if Podman fails.
    # =========================================================================
    async def list(self) -> list[str]:
        prefix = f"{self.name}-project-"
        volumes = (await podman(["volume", "ls", "--format={{.Name}}"])).decode().split()
        return sorted(volume.removeprefix(prefix) for volume in volumes if volume.startswith(prefix))

    # ================================ CLAUDE =================================
    # Finds an existing project's volume. Without this check, Podman would
    # silently create an empty volume when asked to mount a missing one.
    #
    # project: the project's name.
    # Throws ProjectError if the name is invalid or there is no such project.
    # =========================================================================
    async def find(self, project: str) -> str:
        volume = self.volume(project)
        if project not in await self.list():
            raise ProjectError(f"There is no project called {project!r}.")
        return volume

    # ================================ CLAUDE =================================
    # Creates an empty project. Podman refuses to create a volume twice, so two
    # simultaneous attempts cannot both succeed.
    #
    # project: the project's name.
    # Throws ProjectError if the name is invalid or taken, and PodmanError if
    # Podman fails.
    # =========================================================================
    async def create(self, project: str) -> str:
        volume = self.volume(project)
        if project in await self.list():
            raise ProjectError(f"{project!r} already exists. Choose another name, or open it.")
        await podman(["volume", "create", volume])
        return volume

    # ================================ CLAUDE =================================
    # Deletes a project, first removing any container which still uses it. Only
    # used to undo a creation which failed.
    #
    # project: the project's name.
    # Throws PodmanError if Podman fails.
    # =========================================================================
    async def discard(self, project: str) -> None:
        await podman(["volume", "rm", "--force", "--time=2", self.volume(project)])

    # ================================ CLAUDE =================================
    # Creates a project and fills it, or else leaves no trace of it.
    #
    # All of this happens in a task which cancellation does not reach, because
    # an interrupted `podman volume create` would leave it unknown whether the
    # volume now exists, and is ours to delete.
    #
    # project: the project's name.
    # fill: a function which is given the volume and puts files into it.
    # Returns the result of fill.
    # Throws ProjectError if the name is invalid or taken, in which case the
    # existing project is not touched, and otherwise whatever fill throws.
    # =========================================================================
    async def create_filled(self, project: str, fill: Callable[[str], Awaitable[Any]]) -> Any:
        abandoned = asyncio.Event()

        # ============================== CLAUDE ===============================
        # The part which must run to completion.
        #
        # Throws as described above.
        # =====================================================================
        async def work() -> Any:
            # CLAUDE:  Outside the try, since after a failure here there is nothing of ours to delete.
            volume = await self.create(project)
            try:
                result = await fill(volume)
                if abandoned.is_set():
                    raise ProjectError("The request was cancelled.")
            except BaseException:
                await self.discard(project)
                raise
            return result

        try:
            return await uninterrupted(work())
        except asyncio.CancelledError:
            abandoned.set()
            raise


# ================================== CLAUDE ===================================
# Carries out one operation of box_helper.py in a container of its own. No code
# from the project is run, and there is no other process to interfere.
#
# volume: the volume holding the project.
# image: any image, or for "create" the one whose template to use.
# operation: the name of the operation.
# arguments: its arguments.
# Throws PodmanError if it fails or the reply is not a JSON object.
# =============================================================================
async def run_helper(volume: str, image: Image, operation: str, arguments: dict[str, Any]) -> dict:
    name = container_name("helper")
    command = [
        *base_arguments(name, "1g"),
        *volume_arguments(volume, read_only=operation == "inspect"),
        image.identifier,
        *HELPER_COMMAND,
    ]
    try:
        output = await podman(command, json.dumps({"op": operation, "args": arguments}).encode())
    except BaseException:
        # CLAUDE:  Ending the podman command does not necessarily end the container which it started.
        await uninterrupted(remove_container(name))
        raise
    try:
        reply = json.loads(output)
    except (ValueError, RecursionError):
        reply = None
    if not isinstance(reply, dict):
        raise PodmanError("The container returned an invalid reply.")
    if "error" in reply:
        raise PodmanError(str(reply["error"]))
    return reply


# ================================== CLAUDE ===================================
# Determines what a project needs.
#
# volume: the volume holding the project.
# image: any image.
# Throws ProjectError if the project is unsuitable, and PodmanError if the
# container fails.
# =============================================================================
async def inspect(volume: str, image: Image) -> Requirements:
    return parse_requirements(await run_helper(volume, image, "inspect", {}))
