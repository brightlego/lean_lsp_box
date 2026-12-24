# ================================== CLAUDE ===================================
# Everything that concerns Podman: the command lines, the images and running
# one-off commands. The isolation of untrusted code rests on base_arguments and
# project_arguments, so all containers must be started through them.
# =============================================================================
from __future__ import annotations

import asyncio
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from lean_lsp_box.projects import Requirements, kind

HELPER = Path(__file__).with_name("box_helper.py")
HELPER_COMMAND = ["/usr/bin/python3", "-I", "/opt/box/box_helper.py"]
SERVER_COMMAND = ["lean-lsp-mcp"]

REPOSITORY = "localhost/lean-lsp-box"
LABEL_TOOLCHAIN = "lean-lsp-box.toolchain"
LABEL_PACKAGES = "lean-lsp-box.packages"

DEFAULT_MEMORY = "12g"
# CLAUDE:  These send queries to online services, which containers cannot reach.
ONLINE_TOOLS = ("lean_leansearch", "lean_leanfinder", "lean_hammer_premise")
# CLAUDE:  A hostile container must not be able to exhaust the host's memory through its output.
MAX_REPLY_BYTES = 64 * 1024 * 1024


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
# unprivileged host user, so files in the project keep their owner. Mapping some
# other user with --userns=keep-id could make Podman copy the entire image.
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
# Mounts for a project.
#
# path: a directory returned by find_project.
# image: supplies the packages.
# share_packages: whether to mount the image's packages over the project's.
# Throws OSError if the project is inaccessible.
# =============================================================================
def project_arguments(path: Path, image: Image, share_packages: bool) -> list[str]:
    arguments = [
        f"--mount=type=bind,source={path},destination=/project",
        f"--mount=type=bind,source={HELPER},destination=/opt/box/box_helper.py,readonly=true",
    ]
    # ================================ CLAUDE =================================
    # Git runs programs named in .git/config and .git/hooks. Were .git writable,
    # or could it be created, sandboxed code could thus have the user's next git
    # command run something outside the sandbox.
    # =========================================================================
    if kind(path / ".git") == "missing":
        arguments.append("--mount=type=tmpfs,destination=/project/.git,readonly=true")
    else:
        arguments.append(f"--mount=type=bind,source={path}/.git,destination=/project/.git,readonly=true")
    if share_packages:
        # CLAUDE:  Lake insists on writing lock files here. rw=true sends writes to an overlay which is then discarded.
        arguments.append(
            f"--mount=type=image,source={image.identifier},destination=/project/.lake/packages,"
            "subpath=/opt/template/.lake/packages,rw=true"
        )
    return arguments


# ================================== CLAUDE ===================================
# The complete command for a project's lean-lsp-mcp server.
#
# name: the container's name.
# path: a directory returned by find_project.
# image: the image chosen for the project.
# requirements: the needs of the project.
# memory: the memory limit.
# Throws OSError if the project is inaccessible.
# =============================================================================
def server_arguments(name: str, path: Path, image: Image, requirements: Requirements, memory: str) -> list[str]:
    return [
        *base_arguments(name, memory),
        *project_arguments(path, image, image.provides(requirements)),
        "--env=LEAN_PROJECT_PATH=/project",
        "--env=LEAN_LOG_LEVEL=WARNING",
        f"--env=LEAN_MCP_DISABLED_TOOLS={','.join(ONLINE_TOOLS)}",
        f"--env=LEAN_LOOGLE_LOCAL={'true' if image.indexes(requirements) else 'false'}",
        "--env=LEAN_LOOGLE_LOCAL_ONLY=true",
        image.identifier,
        *SERVER_COMMAND,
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
# Runs a Podman command to completion.
#
# arguments: the arguments for Podman.
# stdin: data for its standard input.
# Returns its standard output.
# Throws PodmanError if it fails, or if its output is unreasonably large.
# =============================================================================
async def podman(arguments: list[str], stdin: bytes = b"") -> bytes:
    process = await asyncio.create_subprocess_exec(
        "podman",
        *arguments,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment(),
    )
    assert process.stdin and process.stdout and process.stderr

    # CLAUDE:  Reads up to a limit and then kills, whereas communicate() would accept any amount.
    async def read(stream: asyncio.StreamReader) -> bytes:
        chunks, size = [], 0
        while chunk := await stream.read(65536):
            size += len(chunk)
            if size > MAX_REPLY_BYTES:
                process.kill()
                raise PodmanError("The container produced too much output.")
            chunks.append(chunk)
        return b"".join(chunks)

    async def write() -> None:
        try:
            process.stdin.write(stdin)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            # CLAUDE:  The process ended early. Its exit status explains matters better than this would.
            pass
        process.stdin.close()

    try:
        output, errors, _ = await asyncio.gather(read(process.stdout), read(process.stderr), write())
        status = await process.wait()
    except BaseException:
        if process.returncode is None:
            process.kill()
        raise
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
# Removes a container, if it still exists.
#
# name: the container's name.
# Throws PodmanError if Podman cannot remove it.
# =============================================================================
async def remove_container(name: str) -> None:
    await podman(["rm", "--force", "--ignore", "--time=2", name])


# ================================== CLAUDE ===================================
# Interprets the output of box_helper.py. Lean code in the same container could
# tamper with it, so its shape is checked, and its contents count merely as text.
#
# output: what the helper printed.
# Throws PodmanError if it is not a JSON object.
# =============================================================================
def parse_reply(output: bytes) -> dict:
    try:
        reply = json.loads(output)
    except (ValueError, RecursionError):
        reply = None
    if not isinstance(reply, dict):
        raise PodmanError("The container returned an invalid reply.")
    return reply


# ================================== CLAUDE ===================================
# Carries out a file operation in a running container.
#
# name: the container's name.
# operation: an operation of box_helper.py.
# arguments: its arguments.
# Throws PodmanError if the container has stopped or the helper crashed.
# Expected failures are instead reported in the reply's "error" field.
# =============================================================================
async def run_helper(name: str, operation: str, arguments: dict) -> dict:
    request = json.dumps({"op": operation, "args": arguments}).encode()
    return parse_reply(await podman(["exec", "--interactive", name, *HELPER_COMMAND], request))


# ================================== CLAUDE ===================================
# Fills a new project directory from an image's template, in a container of its
# own because the project cannot be opened before it has a lakefile.
#
# path: the new, empty directory.
# image: the image whose template to use.
# name: the package's name.
# module: the root module's name.
# Throws PodmanError if this fails.
# =============================================================================
async def create_from_template(path: Path, image: Image, name: str, module: str) -> dict:
    request = json.dumps({"op": "create", "args": {"name": name, "module": module}}).encode()
    arguments = [
        *base_arguments(container_name(name), "1g"),
        f"--mount=type=bind,source={path},destination=/project",
        f"--mount=type=bind,source={HELPER},destination=/opt/box/box_helper.py,readonly=true",
        image.identifier,
        *HELPER_COMMAND,
    ]
    reply = parse_reply(await podman(arguments, request))
    if "error" in reply:
        raise PodmanError(str(reply["error"]))
    return reply
