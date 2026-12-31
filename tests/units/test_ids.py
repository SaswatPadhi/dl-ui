"""The IDs in links, and in the names of what's downloaded from them (``dlui.downloaders.ids``)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dlui.downloaders import ids

PATCH = Path(__file__).parents[2] / "scripts" / "megatools" / "ids.patch"
DROPBOX = "https://www.dropbox.com/scl/fo/6rtuuvcnhe8e0oivnfqtx/AO-LDPRIE_wqGhz8ZyLPWY0"
UUID = "85a6e246-3f24-48fc-8c3c-7fb748be82c6"
MEGA = "https://mega.nz/folder/yAkimbjQ#Ijoqfoqzesat1LDq5NKc-Q"


@pytest.mark.parametrize(
    ("link", "its"),
    [
        (MEGA, "yAkimbjQ"),
        (f"{MEGA}/file/bFtTwQ6a", "bFtTwQ6a"),
        (f"{DROPBOX}?rlkey=zbjcf274goirtfak2prmizi5p", "6rtuuvcnhe8e0oivnfqtx"),
        ("https://drive.google.com/drive/u/0/folders/1k8pgIaGw6Pr?usp=sharing", "1k8pgIaGw6Pr"),
        ("https://drive.google.com/uc?export=download&id=1F0YBsnQRvrM", "1F0YBsnQRvrM"),
        ("https://photos.google.com/share/AF1QipAbCd/photo/AF1QipZyXw?key=S3cr", "AF1QipZyXw"),
        ("https://1drv.ms/v/s!AtOM4nXMml6LhVtwL9LE?e=294Cws", "s!AtOM4nXMml6LhVtwL9LE"),
        ("https://gofile.io/d/pZLspCZv", "pZLspCZv"),
        ("https://cloud.mail.ru/public/d1LR/hMBXG2mFo", "d1LR_hMBXG2mFo"),
        ("https://www.mediafire.com/?511jd1358yxvf26", "511jd1358yxvf26"),
        ("https://k00.fr/sngg51ex?password=756626", "sngg51ex"),
    ],
)
def test_the_id_in_a_link_never_its_key(link, its):
    """Of the sites known here: nothing else has it."""
    assert (ids.of(link), ids.known(link)) == (its, True)


@pytest.mark.parametrize(
    ("link", "its"),
    [
        (f"{DROPBOX}/IMG_1.jpg?rlkey=zbjcf274goirtfak2", "6rtuuvcnhe8e0oivnfqtx"),  # (its folder's)
        # Of other sites, the last part of the link that looks like one, if there is one
        ("https://a.test/album/57737/brandy-and-soda-set-35/", "57737"),
        (f"https://a.test/watch/{UUID}.html", UUID),
        ("https://a.test/i/oeNlKhNfXWdF7HP7/IMG_0001.jpg", "oeNlKhNfXWdF7HP7"),
        ("https://a.test/2026/05/moby-dick/chapter-91", None),
        ("https://a.test/user/petite1810/videos", None),
        ("https://a.test/", None),
        ("https://[a.test/", None),
    ],
)
def test_the_id_in_a_link_that_may_not_be_its_own(link, its):
    assert (ids.of(link), ids.known(link)) == (its, False)


@pytest.mark.parametrize(
    ("name", "named"),
    [
        ("Holiday video.mp4", "Holiday video [AbC12].mp4"),
        ("Mr. Bean", "Mr. Bean [AbC12]"),
        ("Clip [abc12][1080p].mp4", "Clip [abc12][1080p].mp4"),  # (as its tool has it already)
        ("é" * 150 + ".mp4", "é" * 94 + " [AbC12].mp4"),  # (200 bytes at most)
        # An archive's parts are found by their names, and each one's link has an ID of its own
        *[
            (f"film.{ext}", f"film.{ext}")
            for ext in ("part2.rar", "R00", "z01", "7z.001", "tar.gz")
        ],
    ],
)
def test_a_files_name_with_an_id(name, named):
    assert ids.named(name, "AbC12") == named


@pytest.mark.skipif(not PATCH.is_file(), reason="needs scripts/, which the image is without")
def test_megatools_and_dl_ui_know_the_same_archives():
    """dl-ui looks for one's ID beside it where megatools puts it there."""
    said = re.search(r"is_archive\(const gchar \*name\)\n(?:\+.*\n)*?\+\}", PATCH.read_text())
    assert "".join(re.findall(r'"([^"]*)"', said[0])) == rf"\\.(?:{ids.ARCHIVE})$"


def test_a_folders_name_with_an_id():
    assert (named := ids.named("Photos v1.2", "AbC12", folder=True)) == "Photos v1.2 [AbC12]"
    assert ids.without(named, "AbC12") == ids.without("Photos v1.2", None) == "Photos v1.2"
