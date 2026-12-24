# ================================== CLAUDE ===================================
# The command line. Apart from `serve`, these commands are for the user alone:
# they access the network, and Claude has no tool with which to call them.
# =============================================================================
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from lean_lsp_box import podman, projects
from lean_lsp_box.podman import PodmanError
from lean_lsp_box.projects import ProjectError
from lean_lsp_box.server import TOOLS_FILE, serve

CONTAINERFILE = Path(__file__).parent / "container" / "Containerfile"
DEFAULT_MATHLIB_TAG = "v4.37.1"


# ================================== CLAUDE ===================================
# Runs Podman with its output visible, for commands which take a long time.
#
# arguments: the arguments for Podman.
# Throws PodmanError if it fails.
# =============================================================================
def podman_visibly(arguments: list[str]) -> None:
    if subprocess.run(["podman", *arguments], env=podman.environment()).returncode != 0:
        raise PodmanError(f"podman {arguments[0]} failed; see its output above.")


# ================================== CLAUDE ===================================
# Memory limits for building images. Indexing Mathlib needs about 13 GiB, and
# without a limit running out could make the kernel kill unrelated programs.
#
# Returns the options for Podman, leaving 1 GiB to everything else.
# Throws OSError if /proc is unavailable.
# =============================================================================
def build_limits() -> list[str]:
    fields = dict(re.findall(r"^(\w+):\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.MULTILINE))
    memory = max(int(fields["MemTotal"]) - 1024 * 1024, 1024 * 1024)
    return [f"--memory={memory}k", f"--memory-swap={memory + int(fields['SwapTotal'])}k"]


# ================================== CLAUDE ===================================
# Looks up the toolchain which a release of Mathlib requires.
#
# revision: a tag or commit of Mathlib.
# Throws ProjectError if the revision is malformed or the answer is unexpected,
# and OSError if the download fails.
# =============================================================================
def mathlib_toolchain(revision: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", revision):
        raise ProjectError(f"{revision!r} is not a valid Mathlib tag or commit.")
    url = f"https://raw.githubusercontent.com/leanprover-community/mathlib4/{revision}/lean-toolchain"
    with urllib.request.urlopen(url, timeout=30) as response:
        toolchain = response.read(1000).decode().strip()
    if not projects.TOOLCHAIN.fullmatch(toolchain):
        raise ProjectError(f"Mathlib {revision} names an unexpected toolchain.")
    return toolchain


# ================================== CLAUDE ===================================
# Saves the definitions of the lean_* tools for `serve`.
#
# image: the identifier of an image.
# Throws PodmanError or an MCP error if the server in the image does not work.
# =============================================================================
async def save_tools(image: str) -> None:
    arguments = [
        *podman.base_arguments(podman.container_name("tools"), "1g"),
        f"--env=LEAN_MCP_DISABLED_TOOLS={','.join(podman.ONLINE_TOOLS)}",
        image,
        *podman.SERVER_COMMAND,
    ]
    async with Client(StdioServerParameters(command="podman", args=arguments, env=podman.environment())) as client:
        tools = (await client.list_tools()).tools
    TOOLS_FILE.parent.mkdir(parents=True, exist_ok=True)
    definitions = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    TOOLS_FILE.write_text(json.dumps(definitions, indent=1))


# ================================== CLAUDE ===================================
# The build-image command.
#
# options: the parsed command line.
# Throws ProjectError or PodmanError on failure.
# =============================================================================
async def build_image(options: argparse.Namespace) -> None:
    if options.from_project:
        requirements = projects.read_requirements(projects.find_project(options.projects_dir, options.from_project))
        toolchain, mathlib = requirements.toolchain, requirements.mathlib
    else:
        mathlib = options.mathlib_tag
        toolchain = mathlib_toolchain(mathlib)
    if options.no_mathlib:
        mathlib = None

    target = "mathlib" if mathlib else "plain"
    tag = f"{podman.REPOSITORY}:{toolchain.partition(':')[2]}-{mathlib[:12] if mathlib else 'plain'}"
    print(f"Building {tag}. This downloads several gigabytes.", flush=True)
    arguments = ["build", *build_limits(), f"--target={target}", f"--tag={tag}", f"--build-arg=LEAN_TOOLCHAIN={toolchain}"]
    if mathlib:
        arguments.append(f"--build-arg=MATHLIB_REV={mathlib}")
    podman_visibly([*arguments, f"--file={CONTAINERFILE}", str(CONTAINERFILE.parent)])

    # CLAUDE:  The revisions are known only after building, so the labels are added by a second, trivial build.
    manifest = await podman.podman(["run", "--rm", "--network=none", tag, "cat", "/opt/template/lake-manifest.json"])
    packages, _ = projects.parse_manifest(manifest.decode())
    with tempfile.TemporaryDirectory() as empty:
        file = Path(empty) / "Containerfile"
        file.write_text(f"FROM {tag}\n")
        podman_visibly(
            [
                "build",
                f"--tag={tag}",
                f"--label={podman.LABEL_TOOLCHAIN}={toolchain}",
                f"--label={podman.LABEL_PACKAGES}={json.dumps(packages, sort_keys=True)}",
                empty,
            ]
        )
    await save_tools(tag)
    print(f"Built {tag}. Restart Claude Desktop if this was the first image.")


# ================================== CLAUDE ===================================
# The fetch command. It runs the project's Lake configuration with network
# access, which is why it is left to the user.
#
# options: the parsed command line.
# Throws ProjectError or PodmanError on failure.
# =============================================================================
async def fetch(options: argparse.Namespace) -> None:
    path = projects.find_project(options.projects_dir, options.name)
    # CLAUDE:  The manifest is not consulted, as it may be the very thing which needs updating.
    requirements = projects.Requirements(projects.read_toolchain(path))
    image = podman.choose_image(await podman.list_images(), requirements)
    if image is None:
        raise ProjectError(
            f"No image exists for this project. Run: lean-lsp-box build-image --from-project {options.name}"
        )
    for package in options.update:
        if not projects.PACKAGE.fullmatch(package):
            raise ProjectError(f"{package!r} is not a valid package name.")
    if options.update:
        resolve = ["lake", "update", *options.update]
    elif projects.kind(path / "lake-manifest.json") == "missing":
        resolve = ["lake", "update"]
    else:
        resolve = ["lake", "resolve-deps"]

    def run(command: list[str]) -> None:
        name = podman.container_name(options.name)
        base = podman.base_arguments(name, podman.DEFAULT_MEMORY, network=True)
        podman_visibly([*base, *podman.project_arguments(path, image, False), image.identifier, *command])

    run(resolve)
    if projects.read_requirements(projects.find_project(options.projects_dir, options.name)).mathlib:
        run(["lake", "exe", "cache", "get"])
    print("Done.")


# ================================== CLAUDE ===================================
# Parses an option which names the projects directory.
#
# value: the text given by the user.
# Throws argparse.ArgumentTypeError if Podman could not mount from it: a comma
# would end the path early in the syntax of --mount.
# =============================================================================
def projects_directory(value: str) -> Path:
    path = Path(value).expanduser().absolute()
    if "," in str(path.resolve()):
        raise argparse.ArgumentTypeError("the path must not contain a comma")
    return path


# ================================== CLAUDE ===================================
# The entry point.
#
# Throws SystemExit, with a message, for expected failures.
# =============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(prog="lean-lsp-box", description="Sandboxed Lean projects for Claude Desktop")
    commands = parser.add_subparsers(dest="command", required=True)

    serving = commands.add_parser("serve", help="run the MCP server on stdin and stdout")
    serving.add_argument("--memory", default=podman.DEFAULT_MEMORY, help="memory limit of a sandbox (default: 12g)")

    building = commands.add_parser("build-image", help="build a sandbox image")
    source = building.add_mutually_exclusive_group()
    source.add_argument("--mathlib-tag", default=DEFAULT_MATHLIB_TAG, help="Mathlib release (default: %(default)s)")
    source.add_argument("--from-project", metavar="NAME", help="match the versions used by this project")
    building.add_argument("--no-mathlib", action="store_true", help="include only the toolchain of that release")

    fetching = commands.add_parser("fetch", help="download a project's dependencies, running its Lake files ONLINE")
    fetching.add_argument("name")
    fetching.add_argument("--update", action="append", default=[], metavar="PACKAGE", help="add or update a dependency")

    for command in (serving, building, fetching):
        command.add_argument("--projects-dir", type=projects_directory, default=projects.DEFAULT_ROOT)

    options = parser.parse_args()
    try:
        if options.command == "serve":
            asyncio.run(serve(options.projects_dir, options.memory))
        elif options.command == "build-image":
            asyncio.run(build_image(options))
        else:
            asyncio.run(fetch(options))
    except (ProjectError, PodmanError, OSError) as error:
        sys.exit(f"lean-lsp-box: {error}")
    except KeyboardInterrupt:
        sys.exit(130)
