# ================================== CLAUDE ===================================
# Runs a command, passing on its output unless a single line grows too long.
#
# The MCP library collects each line of a server's output in memory, however
# long it is. Sandboxed code can write to the output of the servers beside it,
# and so could exhaust the memory of the host. This program stands between the
# two: it holds only one small block at a time, and ends the command when the
# limit is exceeded, which the library then sees as a lost connection.
#
# Error messages end up in the client's log file, so their total is limited as
# well. Beyond the limit they are discarded, but the command may continue.
#
# It is started anew for every connection, so it only imports what it must.
#
# Usage: relay.py LIMIT COMMAND [ARGUMENT...]
# =============================================================================
import os
import signal
import subprocess
import sys
import threading

MAX_ERROR_BYTES = 10 * 1024 * 1024


# ================================== CLAUDE ===================================
# Passes on error messages until the limit is reached. It goes on reading after
# that, as the command would otherwise block on a full pipe.
#
# descriptor: the reading end of the command's standard error.
# Never throws if our own standard error is closed.
# =============================================================================
def relay_errors(descriptor: int) -> None:
    remaining = MAX_ERROR_BYTES
    while block := os.read(descriptor, 65536):
        if remaining <= 0:
            continue
        try:
            os.write(2, block[:remaining])
        except OSError:
            remaining = 0
        remaining -= len(block)
        if remaining <= 0:
            print("\nlean-lsp-box: further messages from the sandbox are discarded.", file=sys.stderr)


# ================================== CLAUDE ===================================
# Copies the output of the command given on the command line.
#
# Returns the exit status to use.
# Throws OSError if the command cannot be started.
# =============================================================================
def main() -> int:
    limit = int(sys.argv[1])
    # CLAUDE:  The command inherits standard input directly, so it notices by itself when the client disconnects.
    process = subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.stdout is not None and process.stderr is not None
    errors = threading.Thread(target=relay_errors, args=[process.stderr.fileno()], daemon=True)
    errors.start()
    signal.signal(signal.SIGTERM, lambda *_: process.terminate())
    length = 0
    while block := os.read(process.stdout.fileno(), 65536):
        newline = block.rfind(b"\n")
        length = length + len(block) if newline < 0 else len(block) - newline - 1
        if length > limit:
            process.kill()
            print("lean-lsp-box: the sandbox sent an oversized message and was disconnected.", file=sys.stderr)
            return 1
        try:
            view = memoryview(block)
            while view:
                view = view[os.write(1, view) :]
        except BrokenPipeError:
            process.terminate()
            break
    # CLAUDE:  The last messages often explain a failure, but a stray process holding the pipe must not delay us for long.
    errors.join(2)
    return process.wait()


if __name__ == "__main__":
    sys.exit(main())
