import io
import os
import subprocess
import tarfile

import pytest

from lean_lsp_box import archive
from lean_lsp_box.archive import ArchiveError


# ================================== CLAUDE ===================================
# Builds an archive in memory.
#
# entries: pairs of a name and its contents or, for special entries, a
#     dictionary of attributes of TarInfo.
# Never throws.
# =============================================================================
def build(*entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            if isinstance(content, dict):
                for key, value in content.items():
                    setattr(info, key, value)
                tar.addfile(info)
            else:
                info.size, info.mode = len(content), 0o4777
                tar.addfile(info, io.BytesIO(content))
    stream.seek(0)
    return stream


def test_round_trip(tmp_path):
    source = tmp_path / "source"
    for name in ("Foo.lean", "src/Bar.lean", ".git/config", ".lake/build/x", "sub/.git/config", "empty/.keep"):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(name)
    (source / "link").symlink_to("/etc/passwd")
    os.link(source / "Foo.lean", source / "Twin.lean")
    os.mkfifo(source / "fifo")
    stream = io.BytesIO()
    packed = archive.pack(source, stream)
    assert packed.skipped == ["'fifo'"] and packed.entries == 8 and not packed.exceeds_limits
    stream.seek(0)
    assert archive.unpack(stream, tmp_path / "out") == ["'link'"]
    found = sorted(str(path.relative_to(tmp_path / "out")) for path in (tmp_path / "out").rglob("*") if path.is_file())
    assert (tmp_path / "out/Twin.lean").read_text() == "Foo.lean"
    assert found == ["Foo.lean", "Twin.lean", "empty/.keep", "src/Bar.lean"]


# CLAUDE:  Each of these made the user's git run a program in the previous, shared-directory design.
def test_no_repository_can_be_exported(tmp_path):
    marker = tmp_path / "escaped"
    config = f'[core]\n\trepositoryformatversion = 0\n\tworktree = .\n\tfsmonitor = "touch {marker}; false"\n'.encode()
    entries = [(".git", b"gitdir: ./.gitdata\n"), ("sub/.GIT/config", config)]
    for prefix in ("", ".gitdata/", "sub/bare/"):
        entries += [(f"{prefix}HEAD", b"ref: refs/heads/main\n"), (f"{prefix}config", config)]
        entries += [(f"{prefix}{name}", {"type": tarfile.DIRTYPE, "mode": 0o755}) for name in ("objects", "refs")]
    out = tmp_path / "out"
    archive.unpack(build(*entries), out)
    environment = os.environ | {"GIT_CEILING_DIRECTORIES": str(tmp_path)}
    for directory in (out, out / ".gitdata", out / "sub/bare"):
        assert (directory / "config").exists()
        result = subprocess.run(["git", "status"], cwd=directory, env=environment, capture_output=True)
        assert result.returncode != 0
    assert not marker.exists()


def test_links_and_devices_are_skipped(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    stream = build(
        ("dir", {"type": tarfile.SYMTYPE, "linkname": str(outside)}),
        ("dir/file", b"x"),
        ("hard", {"type": tarfile.LNKTYPE, "linkname": "/etc/passwd"}),
        ("device", {"type": tarfile.CHRTYPE}),
        ("ok", b"x"),
    )
    assert archive.unpack(stream, tmp_path / "out") == ["'dir'", "'hard'", "'device'"]
    assert list(outside.iterdir()) == []
    assert (tmp_path / "out/dir/file").read_bytes() == b"x"
    # CLAUDE:  The archive claimed that this file is executable and set-uid.
    assert (tmp_path / "out/ok").stat().st_mode & 0o7111 == 0


@pytest.mark.parametrize(
    "entries",
    [
        [("../x", b"x")], [("/tmp/x", b"x")], [("a/../../x", b"x")],
        [("a", b"x"), ("a", b"y")], [("a", b"x"), ("a/b", b"y")],
    ],
)  # fmt: skip
def test_malicious_archives_leave_nothing(tmp_path, entries):
    with pytest.raises(ArchiveError):
        archive.unpack(build(*entries), tmp_path / "out")
    assert list(tmp_path.iterdir()) == []


def test_limits(tmp_path):
    with pytest.raises(ArchiveError, match="--max-size"):
        archive.unpack(build(("a", b"x" * 60_000)), tmp_path / "out", max_bytes=50_000)
    with pytest.raises(ArchiveError, match="--max-files"):
        archive.unpack(build(("a", b""), ("b", b""), ("c", b"")), tmp_path / "out", max_entries=2)
    with pytest.raises(ArchiveError):
        archive.unpack(io.BytesIO(b"not a tar archive" * 100), tmp_path / "out")
    assert list(tmp_path.iterdir()) == []
    assert archive.Packed(size=archive.MAX_BYTES + 1).exceeds_limits
    assert archive.Packed(entries=archive.MAX_ENTRIES + 1).exceeds_limits


def test_permissions_are_made_usable(tmp_path):
    source = tmp_path / "source"
    (source / "sealed").mkdir(parents=True)
    (source / "sealed/a").write_text("x")
    (source / "sealed/a").chmod(0o444)
    (source / "sealed").chmod(0o555)
    stream = io.BytesIO()
    archive.pack(source, stream)
    (source / "sealed").chmod(0o755)
    stream.seek(0)
    with tarfile.open(fileobj=stream) as tar:
        assert {entry.name: entry.mode for entry in tar} == {"sealed": 0o755, "sealed/a": 0o644}


def test_existing_destination_is_refused(tmp_path):
    (tmp_path / "out").symlink_to(tmp_path / "nowhere")
    with pytest.raises(ArchiveError, match="already exists"):
        archive.unpack(build(("a", b"")), tmp_path / "out")
