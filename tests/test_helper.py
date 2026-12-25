import json
import os
import subprocess

import pytest

from lean_lsp_box import box_helper as box
from lean_lsp_box.box_helper import ToolError


# CLAUDE:  The helper normally sees the project at /project, so the tests point it elsewhere.
@pytest.fixture
def project(tmp_path, monkeypatch):
    path = tmp_path.resolve() / "project"
    path.mkdir()
    monkeypatch.setattr(box, "PROJECT", path)
    return path


# CLAUDE:  Reads a file and returns the record of having seen it, as the server would keep it.
def seen(path):
    result = box.op_read(str(path))
    return {result["path"]: result["sha256"]}


def test_read_numbers_and_pages(project):
    (project / "a").write_text("".join(f"l{n}\n" for n in range(1, 11)))
    assert box.op_read("a", 9)["text"] == "     9\tl9\n    10\tl10"
    page = box.op_read("a", 2, 2)["text"]
    assert page.startswith("     2\tl2\n     3\tl3\n") and "offset=4" in page
    assert "only 10 lines" in box.op_read("a", 11)["text"]


def test_read_caps_output(project):
    (project / "a").write_text(("x" * 1000 + "\n") * 500)
    text = box.op_read("a")["text"]
    assert len(text) < box.MAX_OUTPUT_CHARS + 500 and "to continue" in text


def test_read_refuses(project):
    (project / "binary").write_bytes(b"\xff\xfe\x00\xff\x00")
    (project / "nul").write_bytes(b"a\0b")
    os.mkfifo(project / "fifo")
    for name in ("missing", ".", "fifo", "nul"):
        with pytest.raises(ToolError):
            box.op_read(name)


def test_read_image_and_empty(project):
    (project / "a.png").write_bytes(b"\x89PNG")
    assert box.op_read("a.png")["mime"] == "image/png"
    (project / "e").write_text("")
    assert "empty" in box.op_read("e")["text"]


def test_write_requires_fresh_read(project):
    box.op_write("sub/new.lean", "one\n", {})
    path = project / "sub/new.lean"
    with pytest.raises(ToolError, match="not been read"):
        box.op_write(str(path), "two\n", {})
    record = seen(path)
    path.write_text("changed\n")
    with pytest.raises(ToolError, match="modified since"):
        box.op_write(str(path), "two\n", record)
    with pytest.raises(ToolError, match="modified since"):
        box.op_edit(str(path), "changed", "x", record)
    assert path.read_text() == "changed\n"
    path.chmod(0o640)
    box.op_write(str(path), "two\n", seen(path))
    assert path.read_text() == "two\n" and path.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in path.parent.iterdir()] == ["new.lean"]


def test_write_stays_in_project(project):
    (project / "link").symlink_to(project.parent)
    (project / "loop").symlink_to("loop")
    for name in ("/etc/x", "../x", "link/x", ".git/config", ".lake/x", ".", "loop/x"):
        with pytest.raises((ToolError, OSError)):
            box.op_write(name, "x", {})
    assert not (project.parent / "x").exists()


def test_edit(project):
    path = project / "a"
    path.write_text("α\nb\nb\n")
    with pytest.raises(ToolError, match="2 matches"):
        box.op_edit("a", "b", "c", seen(path))
    with pytest.raises(ToolError, match="not found"):
        box.op_edit("a", "zzz", "c", seen(path))
    with pytest.raises(ToolError, match="exactly the same"):
        box.op_edit("a", "b", "b", seen(path))
    result = box.op_edit("a", "α", "β\nγ", seen(path))
    assert "     2\tγ" in result["text"]
    # CLAUDE:  The returned hash must permit a second edit without another read.
    box.op_edit("a", "b", "c", {result["path"]: result["sha256"]}, replace_all=True)
    assert path.read_text() == "β\nγ\nc\nc\n"
    box.op_edit("fresh", "", "hello", {})
    assert (project / "fresh").read_text() == "hello"
    with pytest.raises(ToolError, match="already exists"):
        box.op_edit("a", "", "x", seen(path))


@pytest.mark.parametrize("prefix,codec", [(b"", "utf-8"), (b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")])
def test_encoding_and_crlf_survive(project, prefix, codec):
    path = project / "a"
    path.write_bytes(prefix + "a\r\nb\r\n".encode(codec))
    box.op_edit("a", "a\nb", "a\nx\nb", seen(path))
    assert path.read_bytes() == prefix + "a\r\nx\r\nb\r\n".encode(codec)
    box.op_write("a", "p\nq\n", seen(path))
    assert path.read_bytes() == prefix + "p\r\nq\r\n".encode(codec)


@pytest.mark.parametrize(
    "before,old,new,after",
    [
        (b"a\r\nb\nc\n", "c", "d", b"a\r\nb\nd\n"),
        (b"a\r\nb\nc\n", "a\nb", "a\nx", b"a\r\nx\nc\n"),
        # CLAUDE:  The quoted lines around an insertion keep their own endings.
        (b"a\r\nb\nc\n", "a\nb\nc", "a\nnew\nb\nc", b"a\r\nnew\r\nb\nc\n"),
        (b"a\nb\nc\r\nd\n", "b\nc\nd", "c\nd", b"a\nc\r\nd\n"),
    ],
)
def test_mixed_endings(project, before, old, new, after):
    path = project / "a"
    path.write_bytes(before)
    box.op_edit("a", old, new, seen(path))
    assert path.read_bytes() == after


def test_inspect(project):
    assert box.op_inspect() == {"toolchain": None, "manifest": None, "lakefile": False, "present": []}
    (project / "lean-toolchain").write_text("t\n")
    (project / "lakefile.lean").write_text("")
    (project / ".lake/packages/m").mkdir(parents=True)
    result = box.op_inspect()
    assert result["toolchain"] == "t\n" and result["lakefile"] and result["present"] == ["m"]
    (project / "lean-toolchain").unlink()
    os.mkfifo(project / "lean-toolchain")
    with pytest.raises(ToolError):
        box.op_inspect()


# CLAUDE:  Two modules of differing age, plus one in .lake, which is ignored by git as in real projects.
@pytest.fixture
def tree(project):
    (project / ".gitignore").write_text("/.lake\n")
    (project / ".lake/packages/m").mkdir(parents=True)
    (project / "src/deep").mkdir(parents=True)
    (project / "src/deep/skipped.txt").write_text("")
    for age, name in enumerate(["src/New.lean", "Old.lean", ".lake/packages/m/M.lean"]):
        (project / name).write_text("theorem foo\nfoo bar\nend\n")
        os.utime(project / name, (1000 - age, 1000 - age))
    return project


def test_glob(tree):
    assert box.op_glob("**/*.lean")["text"].split("\n") == [f"{tree}/src/New.lean", f"{tree}/Old.lean"]
    assert box.op_glob(f"{tree}/src/*.lean")["text"] == f"{tree}/src/New.lean"
    # CLAUDE:  A single-level pattern must not descend, whether it is absolute or relative.
    assert box.op_glob(f"{tree}/src/*.txt")["text"] == box.op_glob("src/*.txt")["text"] == "No files found"
    inner = f"{tree}/.lake/packages/m/M.lean"
    assert box.op_glob("**/*.lean", f"{tree}/.lake/packages")["text"] == inner
    assert box.op_glob(f"{tree}/.lake/**/*.lean")["text"] == inner
    assert box.op_glob("*.py")["text"] == "No files found"
    with pytest.raises(ToolError):
        box.op_glob("*", "missing")


def test_grep_modes(tree):
    assert box.op_grep("foo")["text"].split("\n") == [f"{tree}/src/New.lean", f"{tree}/Old.lean"]
    assert sorted(box.op_grep("foo", output_mode="count")["text"].split("\n")) == [f"{tree}/Old.lean:2", f"{tree}/src/New.lean:2"]
    old = f"{tree}/Old.lean"
    content = {"path": old, "output_mode": "content"}
    assert box.op_grep("BAR", **content, **{"-i": True})["text"] == f"{old}:2:foo bar"
    assert box.op_grep("bar", **content, **{"-n": False})["text"] == f"{old}:foo bar"
    assert box.op_grep("bar", **content, **{"-B": 1})["text"].startswith(f"{old}-1-theorem foo")
    assert box.op_grep("foo.foo", **content, multiline=True)["text"].count("\n") == 1
    paged = box.op_grep("foo", **content, head_limit=1)["text"]
    assert paged.startswith(f"{old}:1:") and "truncated" in paged
    assert box.op_grep("foo", **content, offset=1)["text"] == f"{old}:2:foo bar"


def test_grep_filters(tree):
    assert box.op_grep("foo", glob="*.py")["text"] == "No files found"
    assert box.op_grep("foo", type="lean", head_limit=0)["text"].count("\n") == 1
    assert "M.lean" in box.op_grep("foo", f"{tree}/.lake/packages")["text"]
    with pytest.raises(ToolError, match="regex"):
        box.op_grep("(")
    # CLAUDE:  A pattern resembling an option must be searched for, not obeyed.
    assert box.op_grep("--files")["text"] == "No files found"


def test_create(project, tmp_path, monkeypatch):
    template = tmp_path / "template"
    template.mkdir()
    monkeypatch.setattr(box, "TEMPLATE", template)
    (template / "lean-toolchain").write_text("t\n")
    (template / "lakefile.toml").write_text('name = "template"\n\n[[require]]\nname = "mathlib"\n')
    (template / "lake-manifest.json").write_text('{"name": "template", "packages": []}')
    # CLAUDE:  The developer's own git settings must not influence the test.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    box.op_create("my-proof", "MyProof", ["C", "c@example.com"])
    log = ["git", "log", "--format=%an %ae %s %D"]
    output = subprocess.run(log, cwd=project, capture_output=True, text=True).stdout
    assert output == "C c@example.com Initial commit HEAD -> main\n"
    assert subprocess.run(["git", "status", "--short"], cwd=project, capture_output=True).stdout == b""
    assert json.loads((project / "lake-manifest.json").read_text())["name"] == "«my-proof»"
    assert '[[require]]\nname = "mathlib"' in (project / "lakefile.toml").read_text()
    assert "\nallowNonModules = true\n\n[[lean_lib]]" in (project / "lakefile.toml").read_text()
    assert (project / "MyProof.lean").read_text() == "import Mathlib\n"
    with pytest.raises(ToolError):
        box.op_create("my-proof", "MyProof", ["C", "c@example.com"])
