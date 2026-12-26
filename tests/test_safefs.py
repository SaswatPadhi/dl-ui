"""dl-ui's own work in folders the tools write too (``dlui.safefs``): never through a link a tool
could have put there, never out of the folder dl-ui trusts, never at a pipe or a device, and
never more of a tool's file than so much."""

from __future__ import annotations

import ctypes
import errno
import os
import stat
from pathlib import Path

import pytest

from dlui import safefs
from dlui.safefs import LINKS, STRICT


@pytest.fixture
def tree(tmp_path: Path) -> tuple[Path, Path]:
    """A folder the tools write (``root``), and dl-ui's database, out of it."""
    root, config = tmp_path / "root", tmp_path / "config"
    (root / "a" / "b").mkdir(parents=True)
    config.mkdir()
    (config / "dlui.db").write_bytes(b"secret")
    return root, config / "dlui.db"


def test_reads_never_through_a_link(tree):
    root, db = tree
    (root / "a" / "ok.txt").write_text("fine")
    assert safefs.read(root / "a" / "ok.txt", root) == b"fine"
    assert safefs.text(root / "a" / "ok.txt", root) == "fine"
    (root / "a" / "db").symlink_to(db)  # at its end
    (root / "c").symlink_to(db.parent, target_is_directory=True)  # on its way
    (root / "zero").symlink_to("/dev/zero")  # endless
    (root / "inside").symlink_to(root / "a" / "ok.txt")  # in the folder
    for path in (root / "a" / "db", root / "c" / "dlui.db", root / "zero", root / "nothing"):
        assert safefs.read(path, root) is None, path
        assert safefs.read(path, root, resolve=LINKS) is None, path
    assert safefs.read(root / "inside", root) is None  # (STRICT: none at all)
    assert safefs.read(root / "inside", root, resolve=LINKS) == b"fine"
    assert safefs.read(root / "a" / ".." / ".." / "config" / "dlui.db", root) is None  # (out of it)
    os.mkfifo(root / "pipe")  # (it doesn't block)
    assert safefs.read(root / "pipe", root) is None
    assert safefs.read(root / "a", root) is None  # (a folder)
    (root / "big").write_bytes(b"x" * 1001)
    with pytest.raises(OSError) as raised:
        safefs.read(root / "big", root, limit=1000)
    assert raised.value.errno == errno.EFBIG
    with pytest.raises(ValueError):
        safefs.read(db, root)  # (not in it, as written)


def test_reads_on_what_was_added(tree):
    """A file that's only added to, read on from where it was read to: what was added alone; all
    of it, once it's another file, or shorter. As any is read: never through a link."""
    root, db = tree
    record = root / "a" / "done.txt"
    assert safefs.read_on(record, root) == (b"", (0, 0))  # (not there yet)
    record.write_bytes(b"one\ntw")
    file = record.stat().st_ino
    assert safefs.read_on(record, root) == (b"one\ntw", (file, 0))
    safefs.append(record, root, b"o\n")
    assert safefs.read_on(record, root, (file, 4)) == (b"two\n", (file, 4))
    assert safefs.read_on(record, root, (file, 8)) == (b"", (file, 8))
    record.write_bytes(b"new\n")  # (the same file, shorter)
    assert safefs.read_on(record, root, (file, 8)) == (b"new\n", (file, 0))
    safefs.write(record, root, b"another one\n")
    assert safefs.read_on(record, root, (file, 4)) == (b"another one\n", (record.stat().st_ino, 0))
    with pytest.raises(OSError) as raised:
        safefs.read_on(record, root, limit=11)
    assert raised.value.errno == errno.EFBIG
    record.unlink()
    record.symlink_to(db)
    os.mkfifo(root / "pipe")
    for path in (record, root / "pipe", root / "a"):
        assert safefs.read_on(path, root) == (b"", (0, 0)), path


def test_writes_replace_a_link_never_through_it(tree):
    root, db = tree
    (root / "a" / "sel.json").symlink_to(db)
    safefs.write(root / "a" / "sel.json", root, '{"x": 1}')
    assert db.read_bytes() == b"secret"
    assert not (root / "a" / "sel.json").is_symlink()
    assert (root / "a" / "sel.json").read_text() == '{"x": 1}'
    assert sorted(os.listdir(root / "a")) == ["b", "sel.json"]  # (no file of its own left)
    (root / "c").symlink_to(db.parent, target_is_directory=True)
    with pytest.raises(OSError):
        safefs.write(root / "c" / "dlui.db", root, b"gone")
    assert db.read_bytes() == b"secret"
    with pytest.raises(OSError):  # a folder there: as it is
        safefs.write(root / "a" / "b", root, b"x")
    assert (root / "a" / "b").is_dir() and sorted(os.listdir(root / "a")) == ["b", "sel.json"]
    safefs.write(root / "new.txt", root, b"made")  # (in root itself)
    assert (root / "new.txt").read_bytes() == b"made"


def test_appends_only_to_a_regular_file(tree):
    root, db = tree
    safefs.append(root / "done.txt", root, "a\n")
    safefs.append(root / "done.txt", root, "b\n")
    assert (root / "done.txt").read_text() == "a\nb\n"
    (root / "gone.txt").symlink_to(db)
    with pytest.raises(OSError):
        safefs.append(root / "gone.txt", root, "x\n")
    assert db.read_bytes() == b"secret"
    os.mkfifo(root / "pipe")
    with pytest.raises(OSError):  # (no one reading it: never blocks)
        safefs.append(root / "pipe", root, "x\n")


def test_made_folders_never_through_a_link(tree):
    root, db = tree
    safefs.makedirs(root / "x" / "y" / "z", root)
    assert (root / "x" / "y" / "z").is_dir()
    safefs.makedirs(root / "x" / "y" / "z", root)  # (there: as it is)
    (root / "evil").symlink_to(db.parent, target_is_directory=True)
    for resolve in (STRICT, LINKS):
        with pytest.raises(OSError):
            safefs.makedirs(root / "evil" / "made", root, resolve=resolve)
    assert sorted(os.listdir(db.parent)) == ["dlui.db"]
    (root / "here").symlink_to(root / "x", target_is_directory=True)  # in the folder
    with pytest.raises(OSError):
        safefs.makedirs(root / "here" / "made", root)
    safefs.makedirs(root / "here" / "made", root, resolve=LINKS)
    assert (root / "x" / "made").is_dir()
    # dl-ui's own folders: a link there is taken away (never what it points to), and made one
    safefs.makedirs(root / "evil" / "made", root, own=True)
    assert (root / "evil").is_dir() and not (root / "evil").is_symlink()
    assert (root / "evil" / "made").is_dir() and sorted(os.listdir(db.parent)) == ["dlui.db"]
    (root / "file").write_text("")
    with pytest.raises(NotADirectoryError):
        safefs.makedirs(root / "file" / "made", root, own=True)


def test_what_is_there_never_through_a_link(tree):
    root, db = tree
    (root / "a" / "f").write_text("x")
    (root / "a" / "db").symlink_to(db)
    (root / "c").symlink_to(root / "a", target_is_directory=True)
    assert safefs.exists(root / "a" / "f", root)
    assert not safefs.exists(root / "a" / "db", root)  # (a link)
    assert stat.S_ISLNK(safefs.lstat(root / "a" / "db", root).st_mode)
    assert safefs.lstat(root / "c" / "f", root) is None  # (through a link)
    assert safefs.exists(root / "c" / "f", root, resolve=LINKS)  # (one in the folder)
    assert safefs.lstat(root / "nothing" / "f", root) is None
    assert safefs.names(root / "a", root) == {"b", "f", "db"}
    assert safefs.names(root / "c", root) == safefs.names(root / "nothing", root) == set()
    assert safefs.create(root / "a" / "new", root) and not safefs.create(root / "a" / "new", root)
    assert not safefs.create(root / "a" / "db", root)  # (a link counts)
    assert db.read_bytes() == b"secret"


def test_taken_away_and_moved_never_through_a_link(tree):
    root, db = tree
    (root / "a" / "db").symlink_to(db)
    safefs.unlink(root / "a" / "db", root)  # the link alone
    assert not (root / "a" / "db").is_symlink() and db.exists()
    (root / "c").symlink_to(db.parent, target_is_directory=True)
    safefs.unlink(root / "c" / "dlui.db", root)  # (not reached: nothing done)
    safefs.unlink(root / "nothing", root)
    assert db.exists()
    (root / "a" / "f").write_text("x")
    with pytest.raises(OSError):
        safefs.rename(root / "a" / "f", root / "c" / "dlui.db", root)
    assert db.read_bytes() == b"secret"
    (root / "a" / "to").symlink_to(db)
    safefs.rename(root / "a" / "f", root / "a" / "to", root)  # (the link replaced)
    assert (root / "a" / "to").read_text() == "x" and db.read_bytes() == b"secret"


def test_linked_in_place_unless_something_is_there(tree, monkeypatch):
    root, db = tree
    for name, content in (("p1", "one"), ("p2", "two"), ("p3", "three")):
        (root / "a" / name).write_text(content)
    assert safefs.link(root / "a" / "p1", root / "a" / "b" / "pic.jpg", root)
    assert (root / "a" / "b" / "pic.jpg").read_text() == "one"
    assert not (root / "a" / "p1").exists()  # (gone after)
    assert not safefs.link(root / "a" / "p2", root / "a" / "b" / "pic.jpg", root)  # (stays)
    assert (root / "a" / "b" / "pic.jpg").read_text() == "one" and not (root / "a" / "p2").exists()
    (root / "a" / "b" / "db.jpg").symlink_to(db)  # a link counts: it stays, untouched
    assert not safefs.link(root / "a" / "p3", root / "a" / "b" / "db.jpg", root)
    assert db.read_bytes() == b"secret"
    (root / "c").symlink_to(db.parent, target_is_directory=True)
    (root / "a" / "p4").write_text("four")
    with pytest.raises(OSError):
        safefs.link(root / "a" / "p4", root / "c" / "x.jpg", root, resolve=LINKS)
    assert sorted(os.listdir(db.parent)) == ["dlui.db"]

    # A file system without hard links: moved there, over a file made for it first
    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, "no hard links here")

    monkeypatch.setattr(os, "link", no_links)
    (root / "a" / "p5").write_text("five")
    assert safefs.link(root / "a" / "p5", root / "a" / "b" / "moved.jpg", root)
    assert (root / "a" / "b" / "moved.jpg").read_text() == "five" and not (
        root / "a" / "p5"
    ).exists()
    (root / "a" / "p6").write_text("six")
    assert not safefs.link(root / "a" / "p6", root / "a" / "b" / "moved.jpg", root)
    assert (root / "a" / "b" / "moved.jpg").read_text() == "five"


@pytest.mark.parametrize("way", ["renameat2", "no renameat2", "not on this file system"])
def test_moved_never_over_anything(tree, monkeypatch, way):
    """A move never replaces what's there (a link counts, and stays a link): asked of the file
    system where it can be (renameat2), else looked for first."""
    root, db = tree
    if way == "no renameat2":
        monkeypatch.setattr(safefs, "_renameat2", None)
    elif way == "not on this file system":

        def unsupported(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        monkeypatch.setattr(safefs, "_renameat2", unsupported)
    (root / "a" / "f").write_text("f")
    (root / "a" / "b" / "g").write_text("g")
    (root / "a" / "b" / "db").symlink_to(db)
    with safefs.folder(root / "a", root) as a, safefs.folder(root / "a" / "b", root) as b:
        for there in ("g", "db"):
            with pytest.raises(FileExistsError):
                safefs.rename_new(a, "f", b, there)
        assert (root / "a" / "b" / "g").read_text() == "g" and db.read_bytes() == b"secret"
        assert (root / "a" / "b" / "db").is_symlink() and (root / "a" / "f").exists()
        safefs.rename_new(a, "f", b, "f")
        assert (root / "a" / "b" / "f").read_text() == "f" and not (root / "a" / "f").exists()
        safefs.rename_new(b, "db", a, "db")  # (a link: itself)
        assert (root / "a" / "db").is_symlink() and db.read_bytes() == b"secret"
        with pytest.raises(FileNotFoundError):
            safefs.rename_new(a, "nothing", b, "nothing")


def test_a_file_served_as_it_is_where_it_really_is(tree):
    root, db = tree
    (root / "a" / "f.txt").write_text("hi")
    (root / "link").symlink_to(root / "a", target_is_directory=True)  # (in the folder)
    fd, info, real = safefs.served(root / "link" / "f.txt", root)
    try:
        assert os.read(fd, 10) == b"hi" and info.st_size == 2
        assert real == str((root / "a" / "f.txt").resolve())
    finally:
        os.close(fd)
    (root / "out").symlink_to(db.parent, target_is_directory=True)
    (root / "db").symlink_to(db)
    os.mkfifo(root / "pipe")
    for path in (root / "out" / "dlui.db", root / "db", root / "pipe", root / "a", root / "no"):
        with pytest.raises(FileNotFoundError):
            safefs.served(path, root)
    with pytest.raises(FileNotFoundError):  # (none at all)
        safefs.served(root / "link" / "f.txt", root, resolve=STRICT)
