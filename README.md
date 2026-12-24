# lean-lsp-box

An MCP server which lets Claude Desktop create, open and work on Lean 4 projects through
[lean-lsp-mcp](https://github.com/oOo0oOo/lean-lsp-mcp). Since that executes arbitrary code, every project runs in its
own rootless Podman container, without network access and with nothing but the project mounted. Mathlib, Loogle and its
index are built into the image.

```
Claude Desktop -> wsl.exe -> lean-lsp-box serve -> podman run -> lean-lsp-mcp
                             (trusted, on the host)              (sandboxed)
```

## Setup

Requires Podman and uv.

1. Build the images:

   ```bash
   uv run lean-lsp-box build-image                # Mathlib v4.37.1, about 12 GB
   uv run lean-lsp-box build-image --no-mathlib   # optional, for projects without Mathlib
   ```

2. In Claude Desktop, open Settings > Developer > Edit Config, add the following, and restart Claude Desktop:

   ```json
   {"mcpServers": {"lean": {"command": "wsl.exe", "args": ["-d", "FedoraLinux-44", "--exec", "/home/YOUR-NAME/.local/bin/uv", "run", "--directory", "/home/YOUR-NAME/code/lean_lsp_box", "lean-lsp-box", "serve"]}}}
   ```

## Use

Projects live in `~/lean-projects` (change this with `--projects-dir`). Claude can create projects there, or open
existing ones which you place there. One project is open at a time.

Some things need the network, or run for long, and are therefore left to you. Claude will tell you when they are needed:

| Situation | Command |
|---|---|
| The project uses another version of Lean or Mathlib | `uv run lean-lsp-box build-image --from-project NAME` |
| The project's dependencies have not been downloaded | `uv run lean-lsp-box fetch NAME` |
| A dependency was added to the lakefile, or needs updating | `uv run lean-lsp-box fetch NAME --update PACKAGE` |

If a project's locked packages all match the image, the image's copies are used. Otherwise the project needs its own copy
of every package, including several gigabytes for Mathlib.

Tools: `list_projects`, `create_project`, `open_project`, `close_project`; `Read`, `Write`, `Edit`, `Glob` and `Grep`, which
behave like Claude Code's; and the `lean_*` tools, except the three which depend on online services
(`lean_leansearch`, `lean_leanfinder`, `lean_hammer_premise`).

## Security

Sandboxed code has no network, no capabilities, and limits on memory and processes. It sees only the open project, whose
`.git` is read-only. Be aware of what remains:

- **Do not trust a project on the host merely because it was sandboxed.** Opening it in an editor, or running `lake`
  outside the sandbox, executes its code. Review the changes first, and delete `.lake/build`, which could have been tampered with.
- Sandboxed code can change or delete anything in the open project, apart from `.git`. Commit regularly.
- Only the top-level `.git` is protected. Beware of running git inside subdirectories which contain their own.
- `fetch` runs the project's Lake configuration **with** network access.
- Containers share the kernel of WSL, so the isolation is weaker than that of a virtual machine.

Opening a project without a `.git` leaves an empty `.git` directory behind. This is harmless, and `git init` works as usual.

## Development

```bash
uv run pytest                  # unit tests
uv run pytest -m integration   # real containers; needs both images
```
