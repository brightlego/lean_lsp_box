# ================================== CLAUDE ===================================
# File operations, executed INSIDE a container.
#
# Doing this work in the container, rather than on the host, means that a
# symlink planted by untrusted Lean code can only ever resolve to a file of the
# container.
#
# The file tools are called by box_server.py. The remaining operations are for
# projects which are not open: run as a program, this module reads one JSON
# object {"op": ..., "args": {...}} from stdin, and prints one holding either
# "error" or the fields of the result. It only uses the standard library, so
# that this works with the system's Python.
# =============================================================================
from __future__ import annotations

import base64
import codecs
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from itertools import islice
from pathlib import Path

PROJECT = Path("/project")
TEMPLATE = Path("/opt/template")

DEFAULT_LINES = 2000
MAX_LINE_CHARS = 2000
# CLAUDE:  Roughly 25,000 tokens, the limit which Claude Code applies to its own Read tool.
MAX_OUTPUT_CHARS = 100_000
MAX_TEXT_BYTES = 10 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
GLOB_LIMIT = 100
GREP_LIMIT = 250

IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

NOT_READ = "File has not been read yet. Read it first before writing to it."
STALE = (
    "File has been modified since read, either by the user or by a program. "
    "Read it again before attempting to write it."
)


class ToolError(Exception):
    """An expected failure, whose message is meant for Claude."""


# ================================== CLAUDE ===================================
# Turns a path supplied by Claude into an absolute path. Relative paths are
# accepted, although the tools document absolute ones, because the lean_* tools
# return paths relative to the project.
#
# path: the path as supplied.
# Never throws.
# =============================================================================
def absolute(path: str) -> Path:
    return Path(os.path.normpath(PROJECT / path))


# ================================== CLAUDE ===================================
# Reads the bytes of a regular file.
#
# path: the file to read.
# limit: the greatest permitted size in bytes.
# Throws ToolError if the file is missing, is not a regular file (reading a FIFO
# would block for ever) or is too large.
# =============================================================================
def read_bytes(path: Path, limit: int) -> bytes:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        raise ToolError(f"File does not exist: {path}") from None
    if stat.S_ISDIR(info.st_mode):
        raise ToolError(f"{path} is a directory. Use Glob to list its files.")
    if not stat.S_ISREG(info.st_mode):
        raise ToolError(f"{path} is not a regular file.")
    if info.st_size > limit:
        raise ToolError(
            f"{path} is too large ({info.st_size} bytes; the limit is {limit}). Use Grep to search it."
        )
    return path.read_bytes()


# ================================== CLAUDE ===================================
# Decodes a text file, remembering its encoding so that an edit can restore it.
#
# data: the contents of the file.
# path: used in error messages only.
# Returns the text and the codec, which for files with a byte order mark is one
# that writes the mark back.
# Throws ToolError if the file is not text.
# =============================================================================
def decode(data: bytes, path: Path) -> tuple[str, str]:
    codec = "utf-8"
    if data.startswith(codecs.BOM_UTF8):
        codec = "utf-8-sig"
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        codec = "utf-16"
    try:
        text = data.decode(codec)
    except UnicodeDecodeError:
        raise ToolError(f"{path} is a binary file and cannot be read as text.") from None
    if "\0" in text:
        raise ToolError(f"{path} is a binary file and cannot be read as text.")
    # CLAUDE:  The generic utf-16 codec always writes little-endian, which would alter a big-endian file.
    if data.startswith(codecs.BOM_UTF16_BE):
        codec = "utf-16-be-bom"
    return text, codec


# ================================== CLAUDE ===================================
# The inverse of decode.
#
# text: the text to encode.
# codec: a codec name returned by decode.
# Throws ToolError if the text holds unpaired surrogates, which JSON can carry
# but a file cannot.
# =============================================================================
def encode(text: str, codec: str) -> bytes:
    try:
        if codec == "utf-16-be-bom":
            return codecs.BOM_UTF16_BE + text.encode("utf-16-be")
        return text.encode(codec)
    except UnicodeEncodeError:
        raise ToolError("The new content contains characters which cannot be encoded.") from None


# ================================== CLAUDE ===================================
# Whether every line of the text ends in CRLF. Files with mixed endings are
# deliberately excluded: normalising them would change lines which the edit
# was not meant to touch.
#
# text: the decoded contents of a file.
# Never throws.
# =============================================================================
def is_crlf(text: str) -> bool:
    return "\r\n" in text and text.count("\n") == text.count("\r\n")


# ================================== CLAUDE ===================================
# Hashes contents, to detect a file changing between calls. A hash is used rather than the modification time because Lean code can set the
# latter at will, and because builds may touch files without changing them.
#
# data: the contents of the file.
# Never throws.
# =============================================================================
def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ================================== CLAUDE ===================================
# Formats lines in the manner of `cat -n`.
#
# lines: the lines, without their endings.
# first: the number of the first line.
# Never throws.
# =============================================================================
def number(lines: list[str], first: int) -> str:
    return "\n".join(f"{n:6d}\t{line}" for n, line in enumerate(lines, first))


# ================================== CLAUDE ===================================
# The Read tool.
#
# file_path: the file to read.
# offset: the first line to return, counted from 1.
# limit: the greatest number of lines to return.
# Throws ToolError if the file cannot be read as text or as an image.
# =============================================================================
def op_read(file_path: str, offset: int = 1, limit: int = DEFAULT_LINES) -> dict:
    path = absolute(file_path)
    mime = IMAGE_TYPES.get(path.suffix.lower())
    data = read_bytes(path, MAX_IMAGE_BYTES if mime else MAX_TEXT_BYTES)
    result = {"path": str(path.resolve()), "sha256": digest(data)}
    if mime:
        return result | {"image": base64.b64encode(data).decode(), "mime": mime}

    text, _ = decode(data, path)
    if not text:
        return result | {"text": "Warning: the file exists but its contents are empty."}
    # CLAUDE:  splitlines() is avoided because it also splits on characters such as U+2028, unlike Lean and cat.
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    first = max(offset, 1)
    if first > len(lines):
        return result | {
            "text": f"Warning: the file has only {len(lines)} lines, fewer than the offset ({first})."
        }

    shown: list[str] = []
    size = 0
    for line in lines[first - 1 : first - 1 + limit]:
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + "... [line truncated]"
        size += len(line) + 8
        if shown and size > MAX_OUTPUT_CHARS:
            break
        shown.append(line)
    output = number(shown, first)
    following = first + len(shown)
    if following <= len(lines):
        output += (
            f"\n\n[Showing lines {first}-{following - 1} of {len(lines)}. "
            f"Use offset={following} to continue.]"
        )
    return result | {"text": output}


# ================================== CLAUDE ===================================
# Checks that a file may be written, resolving symlinks first so that the check
# applies to the file which would really change.
#
# file_path: the path as supplied by Claude.
# Returns the resolved path.
# Throws ToolError outside the project, and within .git (which is never
# exported) and .lake (where changes to shared packages would vanish on closing).
# =============================================================================
def writable(file_path: str) -> Path:
    try:
        path = absolute(file_path).resolve()
    except (OSError, RuntimeError) as error:
        raise ToolError(f"Cannot resolve {file_path}: {error}") from None
    if not path.is_relative_to(PROJECT) or path == PROJECT:
        raise ToolError(f"{path} is outside the project. Files can only be written below {PROJECT}.")
    if path.relative_to(PROJECT).parts[0] in (".git", ".lake"):
        raise ToolError(f"{path} is managed by git or Lake and must not be written.")
    return path


# ================================== CLAUDE ===================================
# Replaces a file atomically, so that neither a crash nor a concurrently running
# Lean server can observe a half-written file.
#
# path: a path returned by writable.
# data: the new contents.
# Throws OSError if the file system refuses.
# =============================================================================
def replace_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # CLAUDE:  mkstemp creates files with mode 0600, hence the explicit mode for new files.
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".lean-lsp-box-")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


# ================================== CLAUDE ===================================
# Loads a file which is about to be changed, enforcing that Claude has seen its
# current contents.
#
# path: a path returned by writable.
# seen: hashes of the files which Claude has read, by resolved path.
# Throws ToolError if the file was never read, or has changed since.
# =============================================================================
def load_seen(path: Path, seen: dict[str, str]) -> bytes:
    data = read_bytes(path, MAX_TEXT_BYTES)
    if str(path) not in seen:
        raise ToolError(NOT_READ)
    if seen[str(path)] != digest(data):
        raise ToolError(STALE)
    return data


# ================================== CLAUDE ===================================
# The Write tool.
#
# file_path: the file to create or overwrite.
# content: the complete new contents.
# seen: see load_seen; required only when overwriting.
# Throws ToolError if the path is not writable, or if load_seen does.
# =============================================================================
def op_write(file_path: str, content: str, seen: dict[str, str]) -> dict:
    path = writable(file_path)
    codec = "utf-8"
    existed = path.exists()
    if existed:
        text, codec = decode(load_seen(path, seen), path)
        if is_crlf(text) and "\r\n" not in content:
            content = content.replace("\n", "\r\n")
    data = encode(content, codec)
    replace_file(path, data)
    verb = "updated" if existed else "created"
    return {"path": str(path), "sha256": digest(data), "text": f"File {verb} successfully at: {path}"}


# ================================== CLAUDE ===================================
# Gives replacement text the line endings of the text which it replaces, so that
# an edit does not alter lines which Claude merely quoted as context.
#
# new: the replacement, whose own endings are disregarded.
# old: the text being replaced, as it is in the file.
# text: the whole file, consulted if old is a single line.
# Never throws.
# =============================================================================
def with_endings(new: str, old: str, text: str) -> str:
    endings = re.findall(r"\r?\n", old)
    old_lines, new_lines = re.split(r"\r?\n", old), re.split(r"\r?\n", new)
    default = endings[0] if endings else "\r\n" if is_crlf(text) else "\n"
    result = [default] * (len(new_lines) - 1)
    shared = min(len(endings), len(result))
    # CLAUDE:  An ending belongs to the line before it when counting from the top, and vice versa from the bottom.
    for index in range(shared):
        if old_lines[index] != new_lines[index]:
            break
        result[index] = endings[index]
    for index in range(1, shared + 1):
        if old_lines[-index] != new_lines[-index]:
            break
        result[-index] = endings[-index]
    return "".join(line + ending for line, ending in zip(new_lines, [*result, ""]))


# ================================== CLAUDE ===================================
# The Edit tool.
#
# file_path: the file to change.
# old_string: the exact text to replace. Empty means "create this file", as it
#     does in Claude Code.
# new_string: its replacement.
# replace_all: replace every occurrence, rather than requiring exactly one.
# seen: see load_seen.
# Throws ToolError if old_string is absent, ambiguous or equal to new_string, or
# if the file is not writable or load_seen refuses it.
# =============================================================================
def op_edit(
    file_path: str, old_string: str, new_string: str, seen: dict[str, str], replace_all: bool = False
) -> dict:
    if old_string == new_string:
        raise ToolError("No changes to make: old_string and new_string are exactly the same.")
    path = writable(file_path)
    if not old_string:
        if path.exists() and path.stat().st_size:
            raise ToolError("Cannot create the file, as it already exists. Provide old_string to edit it.")
        return op_write(file_path, new_string, seen)

    text, codec = decode(load_seen(path, seen), path)
    # CLAUDE:  Read shows every ending as a plain newline, so Claude cannot know which one to put into old_string.
    lines = re.split(r"\r?\n", old_string)
    matches = list(re.finditer(r"\r?\n".join(re.escape(line) for line in lines), text))
    if not matches:
        raise ToolError(f"String to replace not found in file.\nString: {old_string}")
    if len(matches) > 1 and not replace_all:
        raise ToolError(
            f"Found {len(matches)} matches of the string to replace, but replace_all is false. To replace all "
            "occurrences, set replace_all to true. To replace only one, provide more context to identify "
            f"it uniquely.\nString: {old_string}"
        )

    pieces, position = [], 0
    for match in matches:
        pieces += [text[position : match.start()], with_endings(new_string, match.group(), text)]
        position = match.end()
    updated = "".join([*pieces, text[position:]])
    data = encode(updated, codec)
    replace_file(path, data)

    message = f"The file {path} has been updated."
    if replace_all:
        message += f" All {len(matches)} occurrence(s) were replaced."
    else:
        start = text.count("\n", 0, matches[0].start())
        begin = max(start - 4, 0)
        end = start + new_string.count("\n") + 5
        snippet = number(updated.replace("\r\n", "\n").split("\n")[begin:end], begin + 1)
        if len(snippet) <= MAX_OUTPUT_CHARS:
            message += f" Here is a snippet of the result:\n{snippet}"
    return {"path": str(path), "sha256": digest(data), "text": message}


# ================================== CLAUDE ===================================
# Runs ripgrep, stopping it early once enough lines have been produced, so that
# a broad search through Mathlib cannot exhaust memory.
#
# arguments: arguments for ripgrep.
# cwd: the directory in which to run it.
# wanted: the number of lines to collect, or None for all.
# Throws ToolError if ripgrep reports a failure, such as an invalid pattern.
# =============================================================================
def ripgrep(arguments: list[str], cwd: Path, wanted: int | None) -> list[str]:
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            ["rg", "--color=never", *arguments], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors
        )
        assert process.stdout is not None
        # CLAUDE:  Ripgrep prints raw bytes, so invalid sequences must not abort the search.
        lines = [line.decode("utf-8", "replace").rstrip("\r\n") for line in islice(process.stdout, wanted)]
        stopped = wanted is not None and len(lines) == wanted
        if stopped:
            process.kill()
        process.stdout.close()
        status = process.wait()
        # CLAUDE:  Status 2 with results means that some files were unreadable, which should not hide the others.
        if not stopped and status not in (0, 1) and not lines:
            errors.seek(0)
            raise ToolError(errors.read(4000).decode("utf-8", "replace").strip() or "ripgrep failed")
    return lines


# ================================== CLAUDE ===================================
# Checks the directory or file in which a search should take place.
#
# path: the path as supplied, or None for the whole project.
# Throws ToolError if it does not exist.
# =============================================================================
def search_root(path: str | None) -> Path:
    root = absolute(path) if path else PROJECT
    if not root.exists():
        raise ToolError(f"Path does not exist: {root}")
    return root


# ================================== CLAUDE ===================================
# Exclusions shared by Glob and Grep. Build output is hidden by default because
# Mathlib would swamp the project's own files, but naming .lake lifts this.
#
# named: the paths and patterns supplied by Claude.
# Never throws.
# =============================================================================
def exclusions(*named: str) -> list[str]:
    result = ["--glob", "!.git"]
    if any(".lake" in Path(name).parts for name in named):
        # CLAUDE:  Projects list .lake in .gitignore, which would hide everything within it.
        return ["--no-ignore", *result]
    return [*result, "--glob", "!.lake"]


# ================================== CLAUDE ===================================
# The Glob tool.
#
# pattern: a glob, relative to path. An absolute one is accepted too.
# path: the directory to search, by default the project.
# Throws ToolError if the directory does not exist or the pattern is invalid.
# =============================================================================
def op_glob(pattern: str, path: str | None = None) -> dict:
    if pattern.startswith("/"):
        # CLAUDE:  Ripgrep anchors globs to its working directory, so the literal prefix must become the path.
        parts = Path(pattern).parts
        literal = 0
        while literal < len(parts) - 1 and not re.search(r"[*?\[{]", parts[literal]):
            literal += 1
        # CLAUDE:  The leading slash is needed because a glob without any slash would match at every depth.
        path, pattern = str(Path(*parts[:literal])), "/" + "/".join(parts[literal:])
    root = search_root(path)
    if not root.is_dir():
        raise ToolError(f"{root} is not a directory.")
    files = ripgrep(
        ["--files", "--hidden", "--no-ignore", "--sortr=modified", "--glob", pattern, *exclusions(str(root), pattern)],
        root,
        GLOB_LIMIT + 1,
    )
    if not files:
        return {"text": "No files found"}
    text = "\n".join(str(root / file) for file in files[:GLOB_LIMIT])
    if len(files) > GLOB_LIMIT:
        text += "\n(Results are truncated. Consider using a more specific path or pattern.)"
    return {"text": text}


# ================================== CLAUDE ===================================
# The Grep tool. The arguments are those of Claude Code's tool; those which
# start with a dash arrive through `options`, as they are not Python names.
#
# pattern: a regular expression in ripgrep's syntax.
# path: a file or directory, by default the project.
# glob: restricts the files searched. Several may be separated by spaces.
# type: restricts the files to one of ripgrep's types.
# output_mode: "content", "files_with_matches" or "count".
# multiline: let the pattern span lines.
# head_limit: the number of lines or entries to return, 0 meaning all.
# offset: the number of lines or entries to skip first.
# options: "-A", "-B", "-C", "-n" and "-i".
# Throws ToolError if the path does not exist or ripgrep rejects an argument.
# =============================================================================
def op_grep(
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    type: str | None = None,
    output_mode: str = "files_with_matches",
    multiline: bool = False,
    head_limit: int = GREP_LIMIT,
    offset: int = 0,
    **options,
) -> dict:
    root = search_root(path)
    arguments = ["--hidden", "--max-columns=500"]
    if options.get("-i"):
        arguments.append("--ignore-case")
    if multiline:
        arguments += ["--multiline", "--multiline-dotall"]
    if output_mode == "files_with_matches":
        arguments += ["--files-with-matches", "--sortr=modified"]
    elif output_mode == "count":
        arguments += ["--count", "--with-filename"]
    else:
        arguments += ["--with-filename", "--no-heading"]
        arguments.append("--line-number" if options.get("-n", True) else "--no-line-number")
        for flag in ("-A", "-B", "-C"):
            if options.get(flag) is not None:
                arguments += [flag, str(options[flag])]
    for item in (glob or "").split():
        arguments += ["--glob", item]
    if type:
        arguments += ["--type", type]
    arguments += exclusions(str(root), glob or "")
    arguments += ["--regexp", pattern, "--", str(root)]

    # CLAUDE:  One line more than requested, to learn whether the results were cut short.
    wanted = offset + head_limit + 1 if head_limit else None
    lines = ripgrep(arguments, root if root.is_dir() else root.parent, wanted)[offset:]
    truncated = bool(head_limit) and len(lines) > head_limit
    if truncated:
        lines = lines[:head_limit]
    if not lines:
        return {"text": "No files found" if output_mode == "files_with_matches" else "No matches found"}
    text = "\n".join(lines)
    if len(text) > MAX_OUTPUT_CHARS:
        text, truncated = text[:MAX_OUTPUT_CHARS], True
    if truncated:
        text += "\n\n[Results are truncated. Use offset and head_limit to page, or narrow the search.]"
    return {"text": text}


# ================================== CLAUDE ===================================
# Fills an empty project directory from the image's template. The manifest is
# copied so that Lake need not resolve, or download, anything.
#
# name: the package's name.
# module: the name of its root module.
# identity: the name and email address for the first commit. They are not stored
#     in the project, as the server supplies them whenever it opens one.
# Throws ToolError if the directory is not empty or git fails, and OSError on
# I/O failure.
# =============================================================================
def op_create(name: str, module: str, identity: list[str]) -> dict:
    if any(PROJECT.iterdir()):
        raise ToolError("The project directory is not empty.")
    manifest = json.loads((TEMPLATE / "lake-manifest.json").read_text())
    # CLAUDE:  Lake parses this as a Lean name, in which a hyphen is only allowed between these quotes.
    manifest["name"] = f"«{name}»" if "-" in name else name
    _, _, requirements = (TEMPLATE / "lakefile.toml").read_text().partition("\n")
    requirements = requirements.strip()

    # ================================ CLAUDE =================================
    # Mathlib asks Lake to warn about every file which imports it without a
    # `module` header. That matters little outside large libraries, and the
    # warning would distract from real ones, so new projects opt out.
    # =========================================================================
    option = "allowNonModules = true\n" if requirements else ""
    lakefile = f'name = "{name}"\ndefaultTargets = ["{module}"]\n{option}\n[[lean_lib]]\nname = "{module}"\n'
    if requirements:
        lakefile += f"\n{requirements}\n"
    files = {
        "lean-toolchain": (TEMPLATE / "lean-toolchain").read_text(),
        "lake-manifest.json": json.dumps(manifest, indent=1, ensure_ascii=False) + "\n",
        "lakefile.toml": lakefile,
        ".gitignore": "/.lake\n",
        f"{module}.lean": "import Mathlib\n" if requirements else "",
    }
    for file, content in files.items():
        (PROJECT / file).write_text(content)
    for arguments in (
        ["init", "-b", "main", "--template="],
        ["add", "--all"],
        # CLAUDE:  With a first commit, there is something to compare with, and a history to export, from the start.
        ["commit", "-m", "Initial commit"],
    ):
        settings = ["-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}"]
        result = subprocess.run(["git", *settings, *arguments], cwd=PROJECT, capture_output=True, text=True)
        if result.returncode != 0:
            raise ToolError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return {"text": "\n".join(str(PROJECT / file) for file in files)}


# ================================== CLAUDE ===================================
# Reads a small text file on behalf of the host.
#
# path: the file to read.
# Returns None if the file does not exist.
# Throws ToolError if it is too large or is not a text file.
# =============================================================================
def metadata(path: Path) -> str | None:
    if not os.path.lexists(path):
        return None
    return decode(read_bytes(path, MAX_METADATA_BYTES), path)[0]


# ================================== CLAUDE ===================================
# Gathers what the host must know in order to choose an image.
#
# Throws ToolError if a file is unsuitable, and OSError on I/O failure.
# =============================================================================
def op_inspect() -> dict:
    packages = PROJECT / ".lake" / "packages"
    return {
        "toolchain": metadata(PROJECT / "lean-toolchain"),
        "manifest": metadata(PROJECT / "lake-manifest.json"),
        "lakefile": any((PROJECT / name).is_file() for name in ("lakefile.toml", "lakefile.lean")),
        "present": [path.name for path in packages.iterdir() if path.is_dir()] if packages.is_dir() else [],
    }


OPERATIONS = {"create": op_create, "inspect": op_inspect}


# ================================== CLAUDE ===================================
# Carries out the single request on stdin. Expected failures are part of the
# reply; anything else is a bug and is left to produce a traceback, which the
# host reports.
#
# Throws whatever an operation throws, except ToolError and OSError.
# =============================================================================
def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    try:
        reply = OPERATIONS[request["op"]](**request["args"])
    except ToolError as error:
        reply = {"error": str(error)}
    except OSError as error:
        reply = {"error": f"{error.strerror or error}: {error.filename or ''}".rstrip(": ")}
    sys.stdout.write(json.dumps(reply))


if __name__ == "__main__":
    main()
