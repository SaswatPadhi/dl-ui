"""How alike files are, and which are copies of which (``dlui.alike``)."""

from __future__ import annotations

import random
from dataclasses import replace

from dlui import alike
from dlui.alike import Clip, Index, Likeness, Print, compare, name_of, named


def test_names_as_theyre_compared():
    """A name's stem, folded, without what copies' names get; its numbers have to be the same."""
    assert name_of("IMG_4021 (1).JPG") == name_of("img-4021.jpeg") == "img 4021"
    assert name_of("Sunset [dQw4w9WgXcQ].mp4") == name_of("sunset 1080p copy.webm") == "sunset"
    assert name_of("Ｆｕｌｌ　Ｗｉｄｔｈ.png") == "full width"
    assert name_of("a/b/[abc123].jpg") == ""
    assert named(name_of("IMG_4021.jpg"), name_of("IMG_4024.jpg")) == 0  # (88% by its letters)
    assert named(name_of("Episode 07.mkv"), name_of("episode 7.mp4")) == 1
    assert named(name_of("[a].jpg"), name_of("[b].jpg")) == 0  # (nothing to go by)
    assert 0.85 < named(name_of("Summer at the lake.jpg"), name_of("Summer at a lake.jpg")) < 1


def test_how_alike_two_files_are():
    """By what they look like, three times as much as by their names; less as their shapes or,
    videos, their lengths differ. Exact copies are alike whatever else; a picture and a video
    are never compared; what isn't known yet, isn't."""
    one = Print("a", video=False, name="sunset", picture=0, width=800, height=600)
    assert compare(one, Print("b", False, "sunset", picture=0b111, width=400, height=300)) == (
        Likeness(visual=1 - 3 / 32, named=1, overall=(3 * (1 - 3 / 32) + 1) / 4)
    )
    wide = compare(one, Print("b", False, "sunset", picture=0, width=1600, height=600))
    assert wide.overall == 0.5  # (4:3 against 8:3)
    assert compare(one, Print("b", False, "x", picture=(1 << 32) - 1)).visual == 0  # (half apart)
    assert compare(one, Print("b", True, "sunset")) is None
    assert compare(one, Print("b", False, "sunset")) == Likeness(None, 1, None)
    exact = compare(Print("a", False, "x", checksum="ab"), Print("b", False, "y", checksum="ab"))
    assert exact.exact and exact.overall == 1
    video = Print("a", True, "trip", clips=(Clip((0,)),), duration=60)
    longer = compare(video, Print("b", True, "trip", clips=(Clip((0b11,)),), duration=120))
    assert longer.visual == 1 - 2 / 32 and longer.overall == (3 * longer.visual + 1) / 8


def test_how_alike_two_videos_look():
    """By the clips they share: of each clip of either, how alike its frame closest to one of the
    other's is (any of its clips', or its picture), if they're near twins; over the clips of
    both. One without counts against them only if the other has clips from the same parts of a
    video (both from the start, or both from Settings' places); a picture (a site's cover,
    maybe) counts only for them. What isn't known yet, isn't."""

    def far(n: int) -> int:  # (half their bits from each other's, and from 0's)
        return sum(1 << bit for bit in range(64) if (bit & n).bit_count() % 2)

    def video(*clips: tuple[int, ...], picture: int | None = None, start: bool = False) -> Print:
        return Print("v", True, "", picture, tuple(Clip(frames, start) for frames in clips))

    def looked(a: Print, b: Print) -> float | None:
        return compare(a, b).visual

    one, other = video((far(1), far(2)), (far(3),)), video((far(3) ^ 0b11,), (far(4), far(2)))
    assert looked(one, other) == 1 - 1 / 32  # (each clip's twin in another clip, 2 bits off)
    more = video(*(clip.frames for clip in one.clips), (far(5),))
    assert looked(more, other) == (4 - 4 / 32) / 5  # (one without a twin: against them)
    assert looked(video((far(1),)), video((far(1) ^ 0b111,))) == 0  # (3 bits: not twins)
    assert looked(video((far(1),), start=True), video((far(2),))) is None  # (other moments)
    assert looked(video((far(1),), start=True), video((far(1),))) == 1  # (twins, all the same)
    assert looked(video(picture=far(1)), video(picture=far(2))) is None  # (another cover)
    pictured = looked(video((far(3),), picture=far(1)), video((far(1),), picture=far(4)))
    assert pictured == 2 / 3  # (its cover with a twin: for; the other's without: nothing)
    assert looked(video(), video((far(1),))) is None and looked(video(picture=1), video()) is None
    outro = [far(n) for n in range(10, 15)], [far(n) for n in range(20, 25)]
    ends = [
        compare(
            *(
                Print(
                    k,
                    True,
                    "trip",
                    clips=(*map(Clip, [(f,) for f in fs[:-1]]), Clip((fs[-1], far(9)))),
                )
                for k, fs in zip("ab", outro, strict=True)
            )
        )
    ]
    assert ends[0].visual == 0.2 and not ends[0].copy()  # (an outro alike, the rest unlike)


def test_what_makes_a_copy():
    """Exact; or overall over its threshold; or, while what one looks like isn't known yet, a
    name over its own."""
    assert Likeness(0.1, 0, 0.1, exact=True).copy()
    assert Likeness(0.8, 0.5, 0.725).copy() and not Likeness(0.8, 0.4, 0.69).copy()
    assert Likeness(None, 0.9, None).copy() and not Likeness(None, 0.8, None).copy()
    assert not Likeness(0.2, 1, 0.4).copy()  # (looked at: not, however alike its name)


def prints(rng: random.Random, n: int) -> list[Print]:
    """Files around the thresholds: fingerprints a few bits from one another or not at all,
    names alike, unlike, or with other numbers, shapes and lengths of their own, a few the same
    bytes, a few of them still to be seen."""
    words = ["sunset", "beach", "summer at the lake", "summer at a lake", "trip", "cat", "dog"]
    looks = [rng.getrandbits(64) for _ in range(12)]
    made = []
    for key in range(n):
        video = rng.random() < 0.3
        name = rng.choice(words) + rng.choice(["", " 1", " 2", " 12"]) + rng.choice(["", "s"])

        def near() -> int | None:
            if rng.random() < 0.15:
                return None
            flipped = rng.sample(range(64), rng.randrange(14))
            return rng.choice(looks) ^ sum(1 << bit for bit in flipped)

        made.append(
            Print(
                str(key),
                video,
                name_of(name),
                picture=near(),
                clips=tuple(
                    Clip(frames, rng.random() < 0.2)
                    for _ in range(rng.randrange(3) if video else 0)
                    if (
                        frames := tuple(
                            f for _ in range(rng.randrange(1, 4)) if (f := near()) is not None
                        )
                    )
                ),
                checksum=rng.choice([None] * 8 + ["x", "y"]),
                width=rng.choice([None, 800, 600]),
                height=rng.choice([None, 600]),
                duration=rng.choice([None, 60, 62, 120]) if video else None,
            )
        )
    return made


def test_copies_are_found_without_comparing_every_pair():
    """What could be a copy (candidates) takes in every copy, there are few others, and those
    found are those comparing every pair finds, as files are added and removed."""
    rng = random.Random(7)
    files = prints(rng, 400)
    index = Index()
    for p in files:
        index.add(p)
    looked = 0
    for p in files:
        want = {
            q.key for q in files if q.key != p.key and (alike := compare(p, q)) and alike.copy()
        }
        assert set(index.copies(p)) == want, p
        looked += len(index.candidates(p))
    assert looked < len(files) ** 2 / 4  # (most pairs never compared)
    gone, kept = files[::2], files[1::2]
    for p in gone:
        index.remove(p.key)
    for p in kept:
        want = {q.key for q in kept if q.key != p.key and (alike := compare(p, q)) and alike.copy()}
        assert set(index.copies(p)) == want
    for p in kept:
        index.remove(p.key)
    assert (index.prints, index._looks, index._names, index._bytes) == ({}, {}, {}, {})


def test_a_videos_frames_find_its_copies_and_few_others():
    """A video has dozens of frames: each finds those near twins of it, of other videos' clips,
    wherever they are, and few others (by parts of their fingerprints of fewer bits apart than a
    picture's): most pairs are never compared."""
    rng = random.Random(3)

    def clips(n: int) -> tuple[Clip, ...]:
        return tuple(Clip(tuple(rng.getrandbits(64) for _ in range(8))) for _ in range(n))

    videos = [Print(str(n), True, f"v{n}", clips=clips(5)) for n in range(300)]
    index = Index()
    for p in videos:
        index.add(p)
    assert sum(len(index.candidates(p)) for p in videos) < len(videos) ** 2 / 100
    twin = videos[7].clips[3].frames[5] ^ 0b11  # (2 bits off: another moment of another clip)
    copy = Print("c", True, "x", clips=(*clips(2), Clip((twin,))))
    assert "7" in index.candidates(copy)


def test_a_name_too_unlike_to_be_compared_makes_no_copy():
    """Under NAME_CUTOFF, a name can't make a copy of a file more than PICTURE_APART bits from it,
    however alike else: so those aren't looked at."""
    apart = (1 << alike.PICTURE_APART + 1) - 1
    best = Likeness(alike.looks(0, apart), alike.NAME_CUTOFF - 0.01, None)
    overall = (3 * best.visual + best.named) / 4
    assert not Likeness(best.visual, best.named, overall).copy()


def test_copies_at_the_edges_of_what_is_looked_at():
    """A copy PICTURE_APART bits apart, its name under NAME_CUTOFF but alike enough, is found by
    what it looks like, however its bits are spread; one a bit further apart, by its name just
    over the cutoff, though no part of their fingerprints is the same."""
    by_looks = sum(1 << bit for bit in (0, 11, 22, 33, 44, 55))  # (each in a part of 6 of its own)
    by_name = sum(1 << bit for bit in (0, 9, 18, 27, 37, 46, 55))  # (one in each part)
    assert (by_looks.bit_count(), by_name.bit_count()) == (
        alike.PICTURE_APART,
        alike.PICTURE_APART + 1,
    )
    under, over = ("summer lake", "lake view"), ("red barn", "barn owl")
    assert named(*map(name_of, under)) < alike.NAME_CUTOFF < named(*map(name_of, over))
    for (one, other), apart in ((under, by_looks), (over, by_name)):
        a, b = (
            Print("a", False, name_of(one), picture=0),
            Print("b", False, name_of(other), picture=apart),
        )
        assert compare(a, b).copy()
        index = Index()
        index.add(a)
        index.add(b)
        assert set(index.copies(a)) == {"b"} and set(index.copies(b)) == {"a"}


def test_a_thumbnails_size_isnt_the_files():
    """A thumbnail's size (a site's picture of a file not downloaded) isn't the file's: its shape
    counts for nothing overall. One of another shape than the picture it's compared with is
    cropped: what it looks like tells nothing then, and they're copies by their names alone, as
    while it isn't known. Two of the same shape are compared by what they look like."""
    far = (1 << 20) - 1  # (20 bits apart: unlike)
    photo = Print("a", False, name_of("sunset.jpg"), picture=0, width=4032, height=3024)
    thumb = Print("b", False, name_of("lake.jpg"), picture=0, width=150, height=115, own=False)
    assert compare(photo, thumb).overall == (3 + named(photo.name, thumb.name)) / 4  # (not cut)
    square = Print("c", False, name_of("Sunset (1).jpg"), picture=far, width=150, height=150)
    square = replace(square, own=False)
    assert (compare(photo, square).visual, compare(photo, square).copy()) == (None, True)
    other = replace(square, key="d", name=name_of("lake.jpg"))
    assert not compare(photo, other).copy()
    assert compare(square, other).visual == 1  # (thumbnails both, of one shape)
    index = Index()
    for p in (photo, square, other):
        index.add(p)
    assert set(index.copies(square)) == {"a", "d"} and set(index.copies(photo)) == {"c"}
