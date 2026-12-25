"""Picks the image out of a whole Ubuntu: what keep.txt names is copied to an empty folder, with
the libraries that any of it is linked to, and nothing else. So the image has no init, no timers,
no startup scripts, no package manager and no shell scripts, and a package that brings one along
some day doesn't bring it here.

    pick.py KEEP FOLDER

keep.txt has a path or a pattern (``*``) a line: a folder's is all of it, but what's named after
``but`` (patterns too). One that isn't there stops the build.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import shutil
import stat
import struct
import sys
from pathlib import Path

LIBRARIES = [
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib/x86_64-linux-gnu/dri",
    "/usr/lib/x86_64-linux-gnu/pulseaudio",
    "/usr/lib/pulse-*/modules",
    "/opt/firefox",
]
# What it needs besides: a user to run as, and folders to mount (as a tmpfs takes its permissions
# from what's under it)
FILES = {
    "/etc/passwd": "root:x:0:0:root:/:/sbin/nologin\nbrowser:x:1000:1000::/runs:/sbin/nologin\n",
    "/etc/group": "root:x:0:\nbrowser:x:1000:\n",
    "/etc/nsswitch.conf": "passwd: files\ngroup: files\nhosts: files\n",
}
SHARED = ["/tmp", "/runs", "/run/dl-ui-browser"]


def needed(path: str) -> list[str]:
    """The libraries that a program or a library names (ELF's DT_NEEDED)."""
    with open(path, "rb") as file:
        if file.read(5) != b"\x7fELF\x02":
            return []
        file.seek(0)
        data = file.read()
    table, count = struct.unpack_from("<Q", data, 32)[0], struct.unpack_from("<H", data, 56)[0]
    # Each: its kind, its offset in the file, its address, and its size there
    parts = [struct.unpack_from("<I4xQQ8xQ", data, table + 56 * i) for i in range(count)]
    dynamic = next((part for part in parts if part[0] == 2), None)  # PT_DYNAMIC
    if dynamic is None:
        return []
    _, start, _, size = dynamic
    tags = [struct.unpack_from("<QQ", data, start + 16 * i) for i in range(size // 16)]
    names = next(value for tag, value in tags if tag == 5)  # DT_STRTAB: an address
    loaded = (part for part in parts if part[0] == 1)  # PT_LOAD
    offset = next(names - a + o for _, o, a, s in loaded if a <= names < a + s)
    found = [offset + value for tag, value in tags if tag == 1]  # DT_NEEDED
    return [data[at : data.index(b"\0", at)].decode() for at in found]


class Picker:
    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.libraries = [found for library in LIBRARIES for found in glob.glob(library)]
        self.done: set[str] = set()

    def put(self, path: str) -> None:
        """One path, with the folders it's in, what it links to, and the libraries it needs."""
        path = os.path.normpath(path)
        if path in self.done or path == "/":
            return
        self.done.add(path)
        parent = os.path.dirname(path)
        self.put(parent)
        real = os.path.join(os.path.realpath(parent), os.path.basename(path))
        if real != path:  # (by way of a link: /bin's, say)
            return self.put(real)
        there, to = os.lstat(path), self.folder + path
        if stat.S_ISLNK(there.st_mode):
            link = os.readlink(path)
            os.symlink(link, to)
            return self.put(os.path.join(parent, link))
        if stat.S_ISDIR(there.st_mode):
            os.mkdir(to)
        elif stat.S_ISREG(there.st_mode):
            shutil.copyfile(path, to)
            os.utime(to, ns=(there.st_mtime_ns, there.st_mtime_ns))
            for name in needed(path):
                self.library(name, path)
        else:
            return None
        os.chmod(to, stat.S_IMODE(there.st_mode) & 0o1777)  # (nothing setuid)
        return None

    def library(self, name: str, needs: str) -> None:
        for folder in self.libraries:
            if os.path.exists(f"{folder}/{name}"):
                return self.put(f"{folder}/{name}")
        sys.exit(f"{needs} needs {name}, which isn't there")

    def tree(self, top: str, but: list[str]) -> None:
        """A folder, all of it but those."""

        def kept(path: str) -> bool:
            return not any(fnmatch.fnmatch(path, pattern) for pattern in but)

        for folder, folders, files in os.walk(top):
            folders[:] = [name for name in folders if kept(f"{folder}/{name}")]
            links = [name for name in folders if os.path.islink(f"{folder}/{name}")]
            self.put(folder)
            for name in (*files, *links):
                if kept(f"{folder}/{name}"):
                    self.put(f"{folder}/{name}")

    def pick(self, line: str) -> None:
        wanted, _, but = line.partition(" but ")
        found = sorted(glob.glob(wanted.strip()))
        if not found:
            sys.exit(f"keep.txt: there's no {wanted}")
        for path in found:
            if os.path.isdir(path) and not os.path.islink(path):
                self.tree(path, but.split())
            else:
                self.put(path)

    def finish(self) -> None:
        for path, text in FILES.items():
            self.put(os.path.dirname(path))
            Path(self.folder + path).write_text(text)
        for path in SHARED:
            os.makedirs(self.folder + path, exist_ok=True)
            os.chmod(self.folder + path, 0o1777)
        # Each folder's time as it was, now that all's in it (its fonts' cache goes by it)
        for path in self.done:
            if os.path.isdir(path) and not os.path.islink(path):
                there = os.lstat(path)
                os.utime(self.folder + path, ns=(there.st_mtime_ns, there.st_mtime_ns))


def main(keep: str, folder: str) -> None:
    os.makedirs(folder, exist_ok=True)
    picker = Picker(folder)
    for link in ("/bin", "/lib", "/lib64", "/sbin"):  # (into /usr)
        picker.put(link)
    for line in Path(keep).read_text().splitlines():
        if line := line.partition("#")[0].strip():
            picker.pick(line)
    picker.finish()
    files = [path for path in Path(folder).rglob("*") if path.is_file() and not path.is_symlink()]
    print(f"{len(files)} files, {sum(path.stat().st_size for path in files) / 1e6:.0f} MB")


if __name__ == "__main__":
    main(*sys.argv[1:])
