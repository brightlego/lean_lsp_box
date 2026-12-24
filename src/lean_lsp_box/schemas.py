# ================================== CLAUDE ===================================
# Definitions of the tools which this server provides itself. The parameters of
# the file tools intentionally match those of Claude Code's built-in tools, so
# that Claude can use them in the way it already knows.
# =============================================================================
from __future__ import annotations

from typing import Any

from mcp import types

DEFAULT_BASH_TIMEOUT = 120_000
MAX_BASH_TIMEOUT = 600_000


# ================================== CLAUDE ===================================
# Shortens the definition of a tool.
#
# name: the tool's name.
# description: the text shown to Claude.
# required: the names of the mandatory parameters.
# read_only: whether the tool leaves the project unchanged, which clients may
#     use when deciding whether to ask the user for permission.
# properties: JSON schemas of the parameters.
# Never throws for well-formed definitions.
# =============================================================================
def tool(name: str, description: str, required: list[str], read_only: bool, properties: dict[str, Any]) -> types.Tool:
    schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
    # CLAUDE:  Built from the wire format, so as not to depend on how the library names its attributes.
    return types.Tool.model_validate(
        {"name": name, "description": description, "inputSchema": schema, "annotations": {"readOnlyHint": read_only}}
    )


# ================================== CLAUDE ===================================
# The schema of a string parameter.
#
# description: the text shown to Claude.
# extra: further JSON schema keywords, such as enum.
# Never throws.
# =============================================================================
def text(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


# ================================== CLAUDE ===================================
# The schema of an integer parameter.
#
# description: the text shown to Claude.
# minimum: the least permitted value.
# Never throws.
# =============================================================================
def integer(description: str, minimum: int = 0) -> dict[str, Any]:
    return {"type": "integer", "description": description, "minimum": minimum}


# ================================== CLAUDE ===================================
# The schema of a boolean parameter.
#
# description: the text shown to Claude.
# Never throws.
# =============================================================================
def boolean(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


PROJECT_NAME = text("The project's name: letters, digits, hyphens and underscores, starting with a letter.")

PROJECT_TOOLS = [
    tool("list_projects", "List the Lean projects which can be opened.", [], True, {}),
    tool(
        "create_project",
        "Create a new Lean project and open it, closing any open project. With Mathlib, everything is preinstalled. "
        "The project is a git repository with an initial commit.",
        ["name"],
        False,
        {"name": PROJECT_NAME, "mathlib": boolean("Whether to depend on Mathlib. Defaults to true.")},
    ),
    tool(
        "open_project",
        "Open an existing Lean project in its own sandbox, closing any open project. Only one can be open at a time. "
        "The project then appears at /project.",
        ["name"],
        False,
        {"name": PROJECT_NAME},
    ),
    tool("close_project", "Close the open project and stop its sandbox. Its files are kept.", [], False, {}),
]

FILE_TOOLS = [
    tool(
        "Read",
        "Read a file from the open project. Returns up to 2000 lines by default, numbered as by cat -n: the line "
        "number and the tab after it are not part of the file. Can also read images. To list a directory, use Glob.",
        ["file_path"],
        True,
        {
            "file_path": text("The absolute path of the file, for example /project/Foo.lean"),
            "offset": integer("The line number to start reading from. Only provide if the file is too large.", 1),
            "limit": integer("The number of lines to read. Only provide if the file is too large.", 1),
        },
    ),
    tool(
        "Write",
        "Write a file in the open project, overwriting any existing one, which must have been read with Read first. "
        "Prefer Edit for changing existing files.",
        ["file_path", "content"],
        False,
        {
            "file_path": text("The absolute path of the file, for example /project/Foo.lean"),
            "content": text("The complete contents to write"),
        },
    ),
    tool(
        "Edit",
        "Replace an exact string in a file of the open project. The file must have been read with Read first. "
        "old_string must match exactly, including indentation but without Read's line numbers, and must be unique "
        "in the file unless replace_all is true.",
        ["file_path", "old_string", "new_string"],
        False,
        {
            "file_path": text("The absolute path of the file to modify"),
            "old_string": text("The text to replace"),
            "new_string": text("The text to replace it with (must be different from old_string)"),
            "replace_all": boolean("Replace all occurrences of old_string (default false)"),
        },
    ),
    tool(
        "Glob",
        'Find files by name with patterns like "**/*.lean", most recently modified first. The .lake directory is '
        "skipped unless named; Mathlib's source is in /project/.lake/packages/mathlib.",
        ["pattern"],
        True,
        {
            "pattern": text("The glob pattern to match files against"),
            "path": text("The directory to search in. Defaults to /project."),
        },
    ),
    tool(
        "Grep",
        "Search file contents with ripgrep, using its regular expression syntax. The .lake directory is skipped "
        "unless named; Mathlib's source is in /project/.lake/packages/mathlib.",
        ["pattern"],
        True,
        {
            "pattern": text("The regular expression to search for"),
            "path": text("File or directory to search in. Defaults to /project."),
            "glob": text('Glob to filter files, for example "*.lean"'),
            "type": text('File type to search, for example "lean"'),
            "output_mode": text(
                '"content" shows matching lines, "files_with_matches" shows file paths (default), "count" shows counts',
                enum=["content", "files_with_matches", "count"],
            ),
            "-A": integer("Lines to show after each match. Only for output_mode content."),
            "-B": integer("Lines to show before each match. Only for output_mode content."),
            "-C": integer("Lines to show before and after each match. Only for output_mode content."),
            "-n": boolean("Show line numbers (default true). Only for output_mode content."),
            "-i": boolean("Case insensitive search"),
            "multiline": boolean("Let patterns span lines, with . matching newlines (default false)"),
            "head_limit": integer("Limit output to the first N lines or entries. Defaults to 250; 0 means unlimited."),
            "offset": integer("Skip the first N lines or entries before applying head_limit. Defaults to 0."),
        },
    ),
    tool(
        "Bash",
        "Run a Bash command in the sandbox and return its output, starting in /project. The working directory persists "
        "between calls, but shell variables do not. Use it for moving and deleting files, lake, git and scripts; prefer "
        "Read, Edit, Glob and Grep to cat, sed, find and grep. There is no network access. Background processes are "
        "stopped when the command ends. The user can export the project with its git history, so commits are worthwhile.",
        ["command"],
        False,
        {
            "command": text("The command to execute"),
            "timeout": integer("Optional timeout in milliseconds (default 120000, max 600000)", 1)
            | {"maximum": MAX_BASH_TIMEOUT},
            "description": text("Clear, concise description of what this command does"),
        },
    ),
]
