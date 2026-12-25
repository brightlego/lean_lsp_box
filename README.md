# lean-lsp-box

An [MCP](https://modelcontextprotocol.io) server which lets an AI assistant create, open and work on Lean 4 projects through
[lean-lsp-mcp](https://github.com/oOo0oOo/lean-lsp-mcp). Since that executes arbitrary code, every project runs in its
own rootless Podman container, without network access or any directory of the host. Projects are kept in Podman volumes,
and you copy them in and out with `import` and `export`. Mathlib, Loogle and its index are built into the image.

```
MCP client -> lean-lsp-box serve -+-> lean-lsp-mcp    lean_* tools
              (trusted, on host)  +-> box_server.py   Read, Write, Edit, Glob, Grep, Bash
                                      (both in the project's container)
```

It should work with any MCP client which can start a local (stdio) server, but has only been used with Claude Desktop on
Windows, running in WSL 2. Reports of how it fares elsewhere are welcome.

## Setup

Requires Linux (or WSL 2 on Windows) with rootless Podman, [uv](https://docs.astral.sh/uv/) and git. Run all commands in a
clone of this repository.

It has not been tested where SELinux is enforced, as it is by default on Fedora and RHEL. Containers there may well be denied
access to the server's own files, which are mounted from the clone.

1. Build the images:

   ```bash
   uv run lean-lsp-box build-image                # Mathlib v4.37.1, about 12 GB
   uv run lean-lsp-box build-image --no-mathlib   # optional, for projects without Mathlib
   ```

2. Add the server to your MCP client. Many clients accept this format, but see your client's documentation:

   ```json
   {
     "mcpServers": {
       "lean": {
         "command": "/path/to/uv",
         "args": ["run", "--directory", "/path/to/lean_lsp_box", "lean-lsp-box", "serve"]
       }
     }
   }
   ```

   Use absolute paths, as clients often do not search the same directories as your shell; `command -v uv` prints that of uv.
   If the file already has other settings, add to them rather than replacing the file.

3. Restart the client. It should now list a server called `lean`.

### Windows clients

If the client runs on Windows and this server in WSL, start it through `wsl.exe`. The paths are those inside WSL, and
`wsl --list` prints the names of your distributions:

```json
"command": "wsl.exe",
"args": ["-d", "DISTRIBUTION", "--exec", "/path/to/uv", "run", "--directory", "/path/to/lean_lsp_box", "lean-lsp-box", "serve"]
```

### Claude Desktop

The configuration file is opened from Settings > Local MCP servers > "Edit config" (in older versions, Settings > Developer).
Quit Claude Desktop completely afterwards, including from the system tray, and open it again. If the server does not start,
"View logs" on the same page shows why.

## Use

The assistant can create projects, and open any which exist. One project is open at a time. To move projects in and out:

```bash
uv run lean-lsp-box import ~/code/my-project                             # the current files
uv run lean-lsp-box import ~/code/my-project --history                   # and all git commits, branches and tags
uv run lean-lsp-box export my-project ~/code/my-project-copy             # the current files
uv run lean-lsp-box export my-project ~/code/my-project-copy --history   # and all git commits, branches and tags
```

Both make a copy, and the copies are not kept in step. `export` refuses projects of more than 512 MiB or 50,000 files
unless told otherwise with `--max-size` and `--max-files`. `import` leaves out `.git` and `.lake`. `export` needs a new
directory, and also leaves out links and anything called `HEAD`; see Security. To bring changes back into a git repository,
export beside it, compare, and copy over what you want.

With `--history`, the copy is a new git repository, in which uncommitted changes remain uncommitted. If a project is both
imported and exported with it, the assistant's commits continue your own history, and can be fetched into the original:

```bash
uv run lean-lsp-box export my-project /tmp/my-project --history
cd ~/code/my-project
git fetch /tmp/my-project main
git diff HEAD...FETCH_HEAD      # review this before merging
git merge FETCH_HEAD
```

`import --history` refuses repositories which would not survive the round trip, such as those with submodules, Git LFS,
sparse checkouts or files called `HEAD`; plain `import` still works for them. Your rules for line endings, file permissions
and ignored files, including the global ones, are carried over.

Projects which the assistant creates are git repositories from the start. Commits made in the sandbox are attributed to
"AI assistant <assistant@lean-lsp-box.invalid>", and not to you. To change this for all projects, add options to the end of
`args` in your client's configuration, for example `"--git-name", "Claude", "--git-email", "noreply@anthropic.com"`.
Anything you put there is visible to the assistant and to sandboxed code.

Some things need the network, or run for long, and are therefore left to you. The assistant is told when they are needed, and should pass this on:

| Situation | Command |
|---|---|
| The project uses another version of Lean or Mathlib | `uv run lean-lsp-box build-image --from-project NAME` |
| The project's dependencies have not been downloaded | `uv run lean-lsp-box fetch NAME` |
| A dependency was added to the lakefile, or needs updating | `uv run lean-lsp-box fetch NAME --update PACKAGE` |

Projects exist only in Podman, as volumes called `lean-lsp-box-project-NAME`. **Export what you want to keep**:
`podman volume prune` and `podman system reset` delete them. To delete one deliberately, use
`podman volume rm lean-lsp-box-project-NAME`.

If a project's locked packages all match the image, the image's copies are used. Otherwise the project needs its own copy
of every package, including several gigabytes for Mathlib.

Tools: `list_projects`, `create_project`, `open_project`, `close_project`; `Read`, `Write`, `Edit`, `Glob`, `Grep` and `Bash`,
which are modelled on those of Claude Code, except that `Bash` cannot run commands in the background; and the `lean_*` tools,
except the three which depend on online services (`lean_leansearch`, `lean_leanfinder`, `lean_hammer_premise`).

## Security

Sandboxed code has no network, no capabilities, and limits on memory and processes. It sees the open project, and no files
of the host. Everything the host receives from it is treated as untrusted, and is limited in size.

`export` is the one way for files to reach the host. It creates plain, non-executable files in a new directory, and skips
links, `.git`, `.lake` and `HEAD`. The last is because git treats any directory containing `HEAD`, `objects` and `refs` as a
repository, and runs programs named in its configuration.

`export --history` does not copy the sandbox's `.git` either. Git in the sandbox packs the commits into a bundle, from which
the host's git makes a new repository after checking them. Settings, hooks, stashes and remotes stay behind. A history with
anything called `HEAD` in it is refused, and links in old commits are checked out as text files.

Be aware of what remains:

- **An exported project is still untrusted code.** Opening it in an editor, or running `lake` on it outside the sandbox,
  executes it. Review it first, including the lakefile and any editor settings.
- `import` copies everything else in the directory, so files such as `.env` become visible to the assistant and to sandboxed code.
  With `--history`, so does everything ever committed, including secrets which were deleted since.
- The assistant (through `Bash`) and sandboxed code can change or delete anything in the open project. There is no undo, other than
  through git commits made in the sandbox.
- `fetch` runs the project's Lake configuration **with** network access, so it could send out the project's contents.
- Containers share the kernel of the host (or of WSL), so the isolation is weaker than that of a virtual machine.

## Development

```bash
uv run pytest                  # unit tests
uv run pytest -m integration -n 4   # real containers, in about a minute; needs both images
```

## AI Acknowledgement

The code in this project was primarily developed using Anthropic's Claude Opus 5.6. 

## Licence

Copyright 2026 brightlego. Licensed under the [Apache License, Version 2.0](LICENSE).

The images contain other software, such as Lean, Mathlib, Loogle and lean-lsp-mcp, under licences of its own.
