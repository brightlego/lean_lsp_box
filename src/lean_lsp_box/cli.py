# ================================== CLAUDE ===================================
# The command line. Apart from `serve`, these commands are for the user alone:
# they access the network or
# the host's files, and Claude has no tool with which to call them.
# =============================================================================
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, BinaryIO

from mcp.client import Client

from lean_lsp_box import archive, history, podman, projects
from lean_lsp_box.archive import ArchiveError
from lean_lsp_box.podman import PodmanError, Store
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
        *podman.LEAN_SERVER_COMMAND,
    ]
    async with Client(podman.mcp_server(arguments)) as client:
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
        volume = await options.store.find(options.from_project)
        requirements = await podman.inspect(volume, (await podman.require_images())[0])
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
    print(f"Built {tag}. Restart your MCP client if this was the first image.")


# ================================== CLAUDE ===================================
# The fetch command. It runs the project's Lake configuration with network
# access, which is why it is left to the user.
#
# options: the parsed command line.
# Throws ProjectError or PodmanError on failure.
# =============================================================================
async def fetch(options: argparse.Namespace) -> None:
    volume = await options.store.find(options.name)
    images = await podman.require_images()
    # CLAUDE:  Only the toolchain matters here. The manifest may be the very thing which needs updating.
    inspection = await podman.run_helper(volume, images[0], "inspect", {})
    image = podman.choose_image(images, projects.Requirements(projects.parse_toolchain(inspection.get("toolchain"))))
    if image is None:
        raise ProjectError(
            f"No image exists for this project. Run: lean-lsp-box build-image --from-project {options.name}"
        )
    for package in options.update:
        if not projects.PACKAGE.fullmatch(package):
            raise ProjectError(f"{package!r} is not a valid package name.")
    if options.update or inspection.get("manifest") is None:
        resolve = ["lake", "update", *options.update]
    else:
        resolve = ["lake", "resolve-deps"]

    # ================================ CLAUDE =================================
    # Runs a command on the project, in a container with network access.
    #
    # command: the command and its arguments.
    # Throws PodmanError if it fails.
    # =========================================================================
    def run(command: list[str]) -> None:
        base = podman.base_arguments(podman.container_name(options.name), podman.DEFAULT_MEMORY, network=True)
        podman_visibly([*base, *podman.volume_arguments(volume), image.identifier, *command])

    run(resolve)
    if (await podman.inspect(volume, image)).mathlib:
        run(["lake", "exe", "cache", "get"])
    print("Done.")


# ================================== CLAUDE ===================================
# Lists what an import or export left out, if anything.
#
# heading: explains the list.
# entries: the names, already made safe for display.
# Never throws.
# =============================================================================
def print_skipped(heading: str, entries: list[str]) -> None:
    if not entries:
        return
    print(heading)
    print("\n".join(f"  {entry}" for entry in entries[:50]))
    if len(entries) > 50:
        print(f"  ... and {len(entries) - 50} more")


# ================================== CLAUDE ===================================
# Runs a command on a project, in a container, with input supplied by a function.
# This blocks, so it must be run in a thread for the program to stay responsive
# to Ctrl-C.
#
# volume: the volume holding the project.
# image: any image.
# command: the command to run in the container.
# send: is given the stream to which to write the input.
# Returns whatever send returns.
# Throws PodmanError if the command fails, and whatever send throws.
# =============================================================================
def copy_in(volume: str, image: podman.Image, command: list[str], send: Callable[[BinaryIO], Any]) -> Any:
    arguments = [*podman.base_arguments(podman.container_name("import"), "4g"), *podman.volume_arguments(volume)]
    process = subprocess.Popen(
        ["podman", *arguments, image.identifier, *command], env=podman.environment(), stdin=subprocess.PIPE
    )
    assert process.stdin is not None
    result, complete = None, False
    try:
        result = send(process.stdin)
        process.stdin.close()
        complete = True
    except BrokenPipeError:
        # CLAUDE:  The command stopped early. It has printed the reason, and its status is checked below.
        pass
    except BaseException:
        process.kill()
        raise
    finally:
        status = process.wait()
        # CLAUDE:  Discards what is still buffered, as Python would otherwise complain when it cannot be written.
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()
    if status != 0 or not complete:
        raise PodmanError("The project could not be copied; see the output above.")
    return result


# ================================== CLAUDE ===================================
# The import command.
#
# options: the parsed command line.
# Throws ProjectError if the directory is no Lean project or the name is taken,
# and PodmanError or OSError if copying fails. In all cases nothing is left.
# =============================================================================
async def import_project(options: argparse.Namespace) -> None:
    source = options.path.expanduser().resolve()
    if not (source / "lean-toolchain").is_file():
        raise ProjectError(f"{source} is not a Lean project: it has no lean-toolchain file.")
    name = projects.check_name(options.name or source.name)
    image = (await podman.require_images())[0]

    with tempfile.TemporaryDirectory(prefix="lean-lsp-box-") as temporary:
        # CLAUDE:  Before creating the project, as this is the step most likely to be refused.
        bundle = await asyncio.to_thread(history.create_bundle, source, Path(temporary)) if options.history else None

        # ============================== CLAUDE ===============================
        # Fills the new project.
        #
        # volume: its volume.
        # Returns what was copied, and what the project needs.
        # Throws ProjectError, PodmanError or OSError if anything is amiss.
        # =====================================================================
        async def fill(volume: str) -> tuple[archive.Packed, projects.Requirements]:
            # CLAUDE:  The option stops tar from trying to restore owners, for which the container lacks the privilege.
            tar = ["tar", "--extract", "--directory=/project", "--no-same-owner"]
            packed = await asyncio.to_thread(copy_in, volume, image, tar, lambda stream: archive.pack(source, stream))
            if bundle is not None:
                unbundle = ["sh", "-c", history.UNBUNDLE_SCRIPT, "sh", *bundle.arguments()]
                await asyncio.to_thread(copy_in, volume, image, unbundle, bundle.send)
                status = [*podman.base_arguments(podman.container_name("import"), "4g"), *podman.volume_arguments(volume)]
                status += [image.identifier, "git", *history.STATUS]
                # CLAUDE:  A safeguard against any other peculiarity of a repository which would invent changes.
                invented = history.changes(await podman.podman(status)) - bundle.changed
                if invented:
                    raise ArchiveError(
                        "Git sees changes in the imported files which it does not see in the original, for example in "
                        f"{ascii(os.fsdecode(min(invented)))}. {history.PLAIN_IMPORT}"
                    )
            return packed, await podman.inspect(volume, image)

        packed, requirements = await options.store.create_filled(name, fill)
        large = packed.exceeds_limits or (bundle is not None and bundle.file.stat().st_size > archive.MAX_BYTES)
    print(f"Imported {source} as {name!r}. The original is unchanged, and the two are not kept in step.")

    print_skipped("Skipped special files:", packed.skipped)
    if options.history:
        print("The git history is included, but not git settings, hooks, stashes or remotes.")
    if large:
        print("Exporting this project will need the options --max-size or --max-files, as it is unusually large.")

    best = podman.choose_image(await podman.list_images(), requirements)
    if best is None:
        print(f"Before opening it, run: lean-lsp-box build-image --from-project {name}")
    if requirements.missing and not (best and best.provides(requirements)):
        print(f"Before opening it, run: lean-lsp-box fetch {name}")


# ================================== CLAUDE ===================================
# Runs a command on a project, in a container which cannot change it, and hands
# its output to a function.
#
# volume: the volume holding the project.
# image: any image.
# command: the command to run in the container.
# receive: is given the output as a stream, and should read all of it.
# Returns whatever receive returns.
# Throws PodmanError if the command fails, and whatever receive throws.
# =============================================================================
async def copy_out(volume: str, image: podman.Image, command: list[str], receive: Callable[[BinaryIO], Any]) -> Any:
    container = podman.container_name("export")
    arguments = [*podman.base_arguments(container, "4g"), *podman.volume_arguments(volume, read_only=True)]
    process = subprocess.Popen(
        ["podman", *arguments, image.identifier, *command],
        env=podman.environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    try:
        result = receive(process.stdout)
        # CLAUDE:  Lets tar finish writing its padding, as it would otherwise fail on the closed pipe.
        process.stdout.read(archive.MIB)
    except BaseException:
        process.kill()
        await podman.uninterrupted(podman.remove_container(container))
        raise
    finally:
        process.stdout.close()
        status = process.wait()
    if status != 0:
        raise PodmanError("Copying from the sandbox failed; see the output above.")
    return result


# ================================== CLAUDE ===================================
# The export command.
#
# options: the parsed command line.
# Throws ProjectError if there is no such project, ArchiveError if its contents
# are unsafe or too large, and PodmanError or OSError if copying fails.
# =============================================================================
async def export_project(options: argparse.Namespace) -> None:
    volume = await options.store.find(options.name)
    image = (await podman.require_images())[0]
    destination = options.path.expanduser().absolute()
    max_bytes = options.max_size * archive.MIB

    with tempfile.TemporaryDirectory(prefix="lean-lsp-box-") as temporary:
        bundle = Path(temporary) / "bundle"

        # ============================== CLAUDE ===============================
        # Saves the output of history.BUNDLE_SCRIPT.
        #
        # stream: the output.
        # Returns the name of the current branch and the settings for line
        # endings, none of them checked yet.
        # Throws ArchiveError if the history is too large.
        # =====================================================================
        def receive_history(stream: BinaryIO) -> tuple[str, dict[str, str]]:
            branch, *values = [os.fsdecode(stream.readline(1000)).rstrip("\n") for _ in range(3)]
            with bundle.open("wb") as file:
                shutil.copyfileobj(archive.LimitedReader(stream, max_bytes), file)
            return branch, dict(zip(history.CONVERSIONS, values))

        finish = lambda _: None  # noqa: E731
        if options.history:
            # CLAUDE:  This comes first, so that a project without commits fails before its files are copied.
            branch, conversions = await copy_out(volume, image, ["sh", "-c", history.BUNDLE_SCRIPT], receive_history)
            finish = lambda directory: history.add_history(directory, bundle, branch, conversions)  # noqa: E731
        # CLAUDE:  The exclusions merely save time. What may reach the host is decided by archive.unpack.
        tar = ["tar", "--create", "--directory=/project", "--hard-dereference", "--exclude=.lake", "--exclude=.git", "."]
        skipped = await copy_out(
            volume,
            image,
            tar,
            lambda stream: archive.unpack(stream, destination, max_bytes, options.max_files, finish),
        )
    print(f"Exported {options.name!r} to {destination}.")
    print_skipped("Skipped links, and names which are special to git or Lake:", skipped)
    if options.history:
        print("The git history is included, but not git settings, hooks, stashes or remotes.")
    print("Review the files before opening them in an editor or running lake, as either executes the project's code.")


# ================================== CLAUDE ===================================
# Parses a number which must be positive.
#
# value: the text given by the user.
# Throws argparse.ArgumentTypeError if it is not.
# =============================================================================
def positive(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) == 0:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return int(value)


# ================================== CLAUDE ===================================
# Runs a command, then waits for clean-up which it left behind. After Ctrl-C,
# asyncio would otherwise end the program with the clean-up half done.
#
# command: the command's coroutine.
# Throws whatever the command throws.
# =============================================================================
async def completely(command: Coroutine[Any, Any, None]) -> None:
    try:
        await command
    finally:
        await podman.settle()


# ================================== CLAUDE ===================================
# Parses a name or email address for commits.
#
# value: the text given by the user.
# Throws ArgumentTypeError if git would alter or refuse it, which would otherwise
# only become apparent at the first commit.
# =============================================================================
def identifier(value: str) -> str:
    # CLAUDE:  Git strips these characters from both ends, and angle brackets and line breaks from anywhere.
    if not value.isprintable() or set(value) & set("<>") or not value.strip(" .,:;\"\\'"):
        raise argparse.ArgumentTypeError(f"{value!r} is not usable by git as a name or email address")
    return value


# ================================== CLAUDE ===================================
# Parses the option which names the store.
#
# value: the text given by the user.
# Throws argparse.ArgumentTypeError if it cannot be part of a volume's name.
# =============================================================================
def parse_store(value: str) -> Store:
    if not projects.NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("use letters, digits, hyphens and underscores, starting with a letter")
    return Store(value)


# ================================== CLAUDE ===================================
# The entry point.
#
# Throws SystemExit, with a message, for expected failures.
# =============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(prog="lean-lsp-box", description="Sandboxed Lean projects for AI assistants")
    commands = parser.add_subparsers(dest="command", required=True)

    serving = commands.add_parser("serve", help="run the MCP server on stdin and stdout")
    serving.add_argument("--memory", default=podman.DEFAULT_MEMORY, help="memory limit of a sandbox (default: 12g)")
    serving.add_argument(
        "--git-name", type=identifier, default=podman.IDENTITY[0], help="author of commits (default: %(default)s)"
    )
    serving.add_argument(
        "--git-email", type=identifier, default=podman.IDENTITY[1], help="their email address (default: %(default)s)"
    )

    building = commands.add_parser("build-image", help="build a sandbox image")
    source = building.add_mutually_exclusive_group()
    source.add_argument("--mathlib-tag", default=DEFAULT_MATHLIB_TAG, help="Mathlib release (default: %(default)s)")
    source.add_argument("--from-project", metavar="NAME", help="match the versions used by this project")
    building.add_argument("--no-mathlib", action="store_true", help="include only the toolchain of that release")

    fetching = commands.add_parser("fetch", help="download a project's dependencies, running its Lake files ONLINE")
    fetching.add_argument("name")
    fetching.add_argument("--update", action="append", default=[], metavar="PACKAGE", help="add or update a dependency")

    importing = commands.add_parser("import", help="copy a project from a directory into the sandbox")
    importing.add_argument("path", type=Path)
    importing.add_argument("--name", help="the project's new name (default: that of the directory)")
    importing.add_argument("--history", action="store_true", help="include the git history")

    exporting = commands.add_parser("export", help="copy a project from the sandbox into a new directory")
    exporting.add_argument("name")
    exporting.add_argument("path", type=Path, help="the directory to create")
    exporting.add_argument("--history", action="store_true", help="include the git history, as a new repository")
    exporting.add_argument(
        "--max-size", type=positive, default=archive.MAX_BYTES // archive.MIB, metavar="MIB", help="default: %(default)s"
    )
    exporting.add_argument(
        "--max-files", type=positive, default=archive.MAX_ENTRIES, metavar="N", help="default: %(default)s"
    )

    for command in (serving, building, fetching, importing, exporting):
        command.add_argument(
            "--store", type=parse_store, default=Store(), help="use a separate set of projects (default: lean-lsp-box)"
        )

    options = parser.parse_args()
    actions = {"build-image": build_image, "fetch": fetch, "import": import_project, "export": export_project}
    try:
        if options.command == "serve":
            asyncio.run(serve(options.store, options.memory, (options.git_name, options.git_email)))
        else:
            asyncio.run(completely(actions[options.command](options)))
    except (ProjectError, PodmanError, ArchiveError, OSError) as error:
        sys.exit(f"lean-lsp-box: {error}")
    except KeyboardInterrupt:
        sys.exit(130)
