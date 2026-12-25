"""Makes the sets of fonts for the browsers' desktops (``src/dlui_browser/desktops.json``): those
that Ubuntu's desktop comes with, in two of its releases, each with its own rules for fontconfig,
and each again with the DejaVu ones that Java's runtime brings along. With exactly these, a page
measures the text sizes that so many of Linux's Firefox users have; one font more or less, and
hardly anyone has them.

    fonts.py FOLDER    makes FOLDER/<set>.conf (what FONTCONFIG_FILE names), and what they name

Run as the image is built, on Ubuntu (apt, dpkg-deb), with fontconfig.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ARCHIVE = "http://archive.ubuntu.com/ubuntu"  # (its packages are signed, whatever the way)
KEYS = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"
JAVA = "fonts-dejavu-extra"

# What `apt install ubuntu-desktop-minimal` brings, and LibreOffice's symbols
RELEASES = {
    "noble": """
        fontconfig-config fonts-dejavu-core fonts-dejavu-mono fonts-droid-fallback
        fonts-liberation fonts-liberation-sans-narrow fonts-noto-cjk fonts-noto-color-emoji
        fonts-noto-core fonts-noto-mono fonts-opensymbol fonts-ubuntu fonts-ubuntu-classic
        fonts-urw-base35
    """.split(),
    "jammy": """
        fontconfig-config fonts-beng fonts-beng-extra fonts-dejavu-core fonts-deva
        fonts-deva-extra fonts-droid-fallback fonts-freefont-ttf fonts-gargi fonts-gubbi
        fonts-gujr fonts-gujr-extra fonts-guru fonts-guru-extra fonts-indic fonts-kacst
        fonts-kacst-one fonts-kalapi fonts-khmeros-core fonts-knda fonts-lao fonts-liberation
        fonts-liberation2 fonts-lklug-sinhala fonts-lohit-beng-assamese
        fonts-lohit-beng-bengali fonts-lohit-deva fonts-lohit-gujr fonts-lohit-guru
        fonts-lohit-knda fonts-lohit-mlym fonts-lohit-orya fonts-lohit-taml
        fonts-lohit-taml-classical fonts-lohit-telu fonts-mlym fonts-nakula fonts-navilu
        fonts-noto-cjk fonts-noto-color-emoji fonts-noto-mono fonts-opensymbol fonts-orya
        fonts-orya-extra fonts-pagul fonts-sahadeva fonts-samyak-deva fonts-samyak-gujr
        fonts-samyak-mlym fonts-samyak-taml fonts-sarai fonts-sil-abyssinica fonts-sil-padauk
        fonts-smc fonts-smc-anjalioldlipi fonts-smc-chilanka fonts-smc-dyuthi
        fonts-smc-gayathri fonts-smc-karumbi fonts-smc-keraleeyam fonts-smc-manjari
        fonts-smc-meera fonts-smc-rachana fonts-smc-raghumalayalamsans fonts-smc-suruma
        fonts-smc-uroob fonts-taml fonts-telu fonts-telu-extra fonts-teluguvijayam
        fonts-thai-tlwg fonts-tibetan-machine fonts-tlwg-garuda fonts-tlwg-garuda-ttf
        fonts-tlwg-kinnari fonts-tlwg-kinnari-ttf fonts-tlwg-laksaman fonts-tlwg-laksaman-ttf
        fonts-tlwg-loma fonts-tlwg-loma-ttf fonts-tlwg-mono fonts-tlwg-mono-ttf
        fonts-tlwg-norasi fonts-tlwg-norasi-ttf fonts-tlwg-purisa fonts-tlwg-purisa-ttf
        fonts-tlwg-sawasdee fonts-tlwg-sawasdee-ttf fonts-tlwg-typewriter
        fonts-tlwg-typewriter-ttf fonts-tlwg-typist fonts-tlwg-typist-ttf fonts-tlwg-typo
        fonts-tlwg-typo-ttf fonts-tlwg-umpush fonts-tlwg-umpush-ttf fonts-tlwg-waree
        fonts-tlwg-waree-ttf fonts-ubuntu fonts-urw-base35 fonts-yrsa-rasa
    """.split(),
}
NOT_HERE = ("50-user.conf", "51-local.conf")  # (a user's own rules, and a machine's)

CONF = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
{folders}
  <include>{rules}</include>
  <cachedir>{cache}</cachedir>
  <config><rescan><int>0</int></rescan></config>
</fontconfig>
"""


def unpacked(release: str, packages: list[str], work: Path) -> Path:
    """These packages of a release, unpacked side by side, nothing of them run."""
    debs, tree = work / "debs", work / "tree"
    for folder in (debs, tree, work / "state/lists/partial", work / "cache/archives/partial"):
        folder.mkdir(parents=True, exist_ok=True)
    suites = [release, f"{release}-updates", f"{release}-security"]
    line = f"deb [arch=amd64 signed-by={KEYS}] {ARCHIVE} {{}} main universe\n"
    (work / "sources.list").write_text("".join(map(line.format, suites)))
    (work / "status").touch()
    apt = ["apt-get", "-qq", "-o", f"Dir::State={work}/state", "-o", f"Dir::Cache={work}/cache"]
    apt += ["-o", f"Dir::State::status={work}/status", "-o", "Dir::Etc::sourceparts=-"]
    apt += ["-o", f"Dir::Etc::sourcelist={work}/sources.list", "-o", "APT::Sandbox::User=root"]
    subprocess.run([*apt, "update"], check=True)
    subprocess.run([*apt, "download", *packages], check=True, cwd=debs)
    for deb in debs.iterdir():
        subprocess.run(["dpkg-deb", "-x", deb, tree], check=True)
        deb.unlink()
    return tree


def followed(path: Path, tree: Path) -> Path:
    """What a link of a package's leads to, in the packages as unpacked."""
    while path.is_symlink():
        to = Path(os.readlink(path))
        path = tree / to.relative_to("/") if to.is_absolute() else path.parent / to
        path = Path(os.path.normpath(path))
    return path


def copied(tree: Path, to: Path) -> None:
    """The fonts, links as what they lead to."""
    fonts = tree / "usr/share/fonts"
    for path in sorted(fonts.rglob("*")):
        if path.is_symlink() or path.is_file():
            target = to / path.relative_to(fonts)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(followed(path, tree), target)


def main(folder: Path) -> None:
    for release, packages in RELEASES.items():
        with tempfile.TemporaryDirectory() as work:
            tree = unpacked(release, packages, Path(work) / "stock")
            java = unpacked(release, [JAVA], Path(work) / "java")
            copied(tree, folder / release)
            copied(java, folder / f"{release}-java")
            rules = folder / "rules" / release
            rules.mkdir(parents=True)
            for rule in (tree / "etc/fonts/conf.d").glob("*.conf"):
                if rule.name not in NOT_HERE:
                    shutil.copyfile(followed(rule, tree), rules / rule.name)
        for name in (release, f"{release}-java"):
            parts = dict.fromkeys((release, name))
            folders = "\n".join(f"  <dir>{folder}/{part}</dir>" for part in parts)
            text = CONF.format(folders=folders, rules=rules, cache=folder / "cache")
            (folder / f"{name}.conf").write_text(text)
    # A folder's cache is good for as long as its time is what it was, and an image keeps no more
    # of that than its seconds
    for path in folder.rglob("*"):
        os.utime(path, (1_600_000_000, 1_600_000_000))
    for conf in folder.glob("*.conf"):
        subprocess.run(["fc-cache"], check=True, env={**os.environ, "FONTCONFIG_FILE": str(conf)})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
