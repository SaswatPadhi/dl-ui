"""How alike files are, and which are copies of which (``dlui.alike``)."""

from __future__ import annotations

import asyncio
import itertools
import json
import random
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dlui import alike
from dlui.alike import Clip, Index, Likeness, Print, Rules, compare, name_of, named
from dlui.queue.dupes import copies as queue_copies
from dlui.queue.dupes.copies import Copies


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
    """By what they look like, three times as much as by their names (or as Settings has it); less
    as their shapes or, videos, their lengths differ (unless Settings says not). Exact copies are
    alike whatever else; a picture and a video are never compared; what isn't known yet, isn't."""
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
    even = Rules(weight=0.5, shapes=False, lengths=False)
    unnamed = Print("b", False, "x", picture=0, width=1600, height=600)
    assert (compare(one, unnamed, even).overall, compare(one, unnamed).overall) == (0.5, 0.375)
    later = replace(video, key="b", duration=120)
    assert (compare(video, later, even).overall, compare(video, later).overall) == (1, 0.5)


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
    wider = compare(video((far(1),)), video((far(1) ^ 0b111,)), Rules(frame_apart=3))
    assert wider.visual == 1 - 3 / 32  # (twins, as Settings has them)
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
    name over its own (Settings' thresholds)."""
    assert Likeness(0.1, 0, 0.1, exact=True).copy()
    assert Likeness(0.8, 0.5, 0.725).copy() and not Likeness(0.8, 0.4, 0.69).copy()
    assert Likeness(None, 0.9, None).copy() and not Likeness(None, 0.8, None).copy()
    assert not Likeness(0.2, 1, 0.4).copy()  # (looked at: not, however alike its name)
    strict = Rules(overall=0.75, named=0.95)
    assert not Likeness(0.8, 0.5, 0.725).copy(strict) and not Likeness(None, 0.9, None).copy(strict)


def test_rules_as_saved():
    """Settings' duplicates as saved: what's missing, or no longer one Settings offers, is as by
    default; saved by an older dl-ui, or not at all, all are."""
    saved = json.dumps({"overall": 0.8, "weight": 2, "crop": "x", "gone": 1})
    assert Rules.loaded(saved) == Rules(overall=0.8)
    assert Rules.loaded("{") == Rules.loaded(None) == Rules.loaded("[]") == alike.DEFAULT
    for wrong in (
        {"fingerprints": 0},
        {"checksums": True},
        {"named": float("nan")},
        {"named_most": 4},
        {"crop": 0.3},
    ):
        with pytest.raises(ValueError):
            alike.DEFAULT.changed(wrong)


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


def every_pair(files: list[Print], rules: Rules) -> dict[str, dict[str, Likeness]]:
    """Each file's copies, by comparing every pair: but those alike by their names alone, where
    one's name matches too many files."""
    pairs = [(p, q) for p in files for q in files if p.key != q.key and p.video == q.video]
    matches = Counter(p.key for p, q in pairs if named(p.name, q.name) >= rules.named)
    found: dict[str, dict[str, Likeness]] = {p.key: {} for p in files}
    for p, q in pairs:
        likeness = compare(p, q, rules)
        told = likeness.visual is not None or (
            max(matches[p.key], matches[q.key]) <= rules.named_most
        )
        if likeness.copy(rules) and told:
            found[p.key][q.key] = likeness
    return found


RULES = {
    "default": alike.DEFAULT,
    "strict": Rules(overall=0.95, weight=0.9, named=0.6, crop=0, picture_apart=2, frame_apart=0),
    "names": Rules(overall=0.5, weight=0, named=0.55, named_most=20, shapes=False),
    "looks": Rules(weight=1, named_most=100, lengths=False, crop=0.2, frame_apart=6),
    "loose": Rules(overall=0.6, weight=0.8, named=0.5, named_most=5, frame_apart=4),
}


@pytest.mark.parametrize("rules", RULES.values(), ids=RULES)
def test_copies_are_found_without_comparing_every_pair(rules):
    """What could be a copy (candidates) takes in every copy, there are few others, and those
    found are those comparing every pair finds, as files are added and removed: whatever Settings
    has (what makes a copy; how far apart pictures are looked for by what they look like changes
    only how)."""
    files = prints(random.Random(7), 400)
    index = Index(rules)
    for p in files:
        index.add(p)
    assert max(map(len, index._same.values())) < alike.MANY
    assert {p.key: index.copies(p) for p in files} == every_pair(files, rules)
    looked = sum(len(index.candidates(p)) for p in files)
    assert looked < len(files) ** 2 / 4  # (most pairs never compared)
    gone, kept = files[::2], files[1::2]
    for p in gone:
        index.remove(p.key)
    assert {p.key: index.copies(p) for p in kept} == every_pair(kept, rules)
    for p in kept:
        index.remove(p.key)
    left = (index._looks, index._numbered, index._frames, index._names, index._same, index.prints)
    assert left == ({},) * 6


@pytest.mark.parametrize("many", [alike.MANY, 2], ids=["", "groups"])
@pytest.mark.parametrize("rules", RULES.values(), ids=RULES)
def test_copies_are_kept_up_as_files_come_and_go(rules, many, monkeypatch):
    """Each file's copies, both ways, as files come, change and go (``queue.dupes``), are those
    comparing every pair of them finds in the end: whichever way they came, and whoever else's
    copies that changed (those of a name that matches too many files, or no longer does; those
    that are all the same, once they're many, a group). So are how many there are, and the sets
    they make, but for those said not to be copies."""

    def kept(many: int) -> Copies:
        monkeypatch.setattr(alike, "MANY", many)
        rng, copies = random.Random(11), Copies(None)
        copies.choose(rules)
        files, changed = prints(rng, 300), prints(random.Random(12), 300)
        for n in range(0, 300, 2):  # (what it looks like alone, as it's known, say)
            changed[n] = replace(files[n], picture=changed[n].picture)
        for n in rng.sample(range(300), 600, counts=[2] * 300):
            copies._from_jobs[key] = (changed if (key := str(n)) in copies._from_jobs else files)[n]
            copies._show(key)
        for key in rng.sample(sorted(copies._from_jobs), 100):
            del copies._from_jobs[key]
            copies._show(key)
        return copies

    copies = kept(many)
    left = every_pair(list(copies._from_jobs.values()), rules)
    grouped = [key for key, p in copies.index.prints.items() if copies.index.group(p)]
    assert len(grouped) > 30 if many == 2 else not grouped
    for _ in range(2):
        assert {key: copies.copies_of(key) for key in left} == left
        counts = {key: [1 + len(them), 0] if them else None for key, them in left.items()}
        assert {key: copies.counts(key) for key in left} == counts
        rng = random.Random(3)
        some = [key for key in left if left[key]]
        pairs = {tuple(sorted((a, rng.choice(list(left[a]))))) for a in rng.sample(some, 20)}
        copies.ignore(pairs)  # (and once more)
        for a, b in pairs:
            del left[a][b], left[b][a]
    assert not {key for key, them in copies.pairs.items() if them} - left.keys()


def test_many_files_that_are_all_the_same_are_a_group(monkeypatch):
    """Files of the same bytes, or pictures that look just the same, are copies of each other each,
    up to MANY; one more, and they're a group, told once: none is among another's copies then. One
    that's in two groups has both. Each time, it's told whose copies that changes."""
    monkeypatch.setattr(alike, "MANY", 3)
    index = Index()
    bytes_ = [Print(f"b{n}", False, f"file {n}", checksum="x") for n in range(4)]
    looks = [Print(f"l{n}", False, f"other {n + 9}", picture=7) for n in range(4)]
    for files in (bytes_, looks):
        *few, last = files
        keys = {p.key for p in files}
        for p in few:
            assert index.add(p) == set()
        assert index.copies(few[0]).keys() == keys - {few[0].key, last.key}
        assert not index.group(few[0])
        assert index.add(last) == keys - {last.key}
        assert [set(index.group(p)) for p in files] == [keys] * 4
        assert not any(index.copies(p) for p in files)
        assert index.group(few[0]) is index.group(last)  # (told once)
        assert index.remove(last.key) == keys - {last.key}
        assert index.copies(few[0]).keys() == keys - {few[0].key, last.key}
        index.add(last)
    index.add(both := Print("both", False, "one more", picture=7, checksum="x"))
    assert set(index.group(both)) == {p.key for p in (*bytes_, *looks, both)}
    index.add(more := Print("more", False, "yet another", picture=7))
    assert set(index.group(both)) == {p.key for p in (*bytes_, *looks, both, more)}
    index.remove("more")
    assert set(index.group(both)) == {p.key for p in (*bytes_, *looks, both)}
    assert set(index.group(looks[0])) == {p.key for p in (*looks, both)}


@pytest.mark.parametrize("rules", RULES.values(), ids=RULES)
def test_sets_of_files_that_are_all_the_same(rules, monkeypatch):
    """The sets files make are the same whether those that are all the same are each a copy of each,
    or, being many, a group; but for those said not to be copies."""
    found = []
    for many in (10_000, 2):
        monkeypatch.setattr(alike, "MANY", many)
        copies = Copies(None)
        copies.choose(rules)
        rng = random.Random(5)
        for p in prints(rng, 250):
            key = f"p:{p.key}.jpg"
            if rng.random() < 0.1:  # (these look just the same; some are the same bytes as others)
                p = replace(p, picture=1, width=None, height=None)
            elif p.checksum and p.width:  # (the same bytes: of the same size)
                p = replace(p, width=800)
            copies._from_jobs[key] = replace(p, key=key)
            copies._listed[key] = (f"{p.name}.jpg", rng.choice([None, 5, 9]))
            copies._show(key)
        assert any(copies.index.group(p) for p in copies.index.prints.values()) == (many == 2)
        found.append(asyncio.run(copies.sets()))
        one = max(found[-1], key=lambda one: len(one.extras))
        keys = [extra.key for extra in one.extras]
        apart = [(one.kept, key) for key in rng.sample(keys, 3)]
        apart += [rng.sample(keys, 2) for _ in range(20)]
        copies.ignore({tuple(sorted(pair)) for pair in apart})
        found.append(asyncio.run(copies.sets()))
    assert found[0] != found[1] and found[:2] == found[2:]


def test_a_set_is_updated_as_a_copy_is_found(monkeypatch):
    """A set of copies is updated as another of them is found, or is found to be one that only may
    have been, by its name; one of files that are all the same too, too many to be each one's. Not
    as anything else of them changes, nor as one goes."""
    monkeypatch.setattr(alike, "MANY", 4)
    found = itertools.count(1)  # (each time something is)
    monkeypatch.setattr(queue_copies, "time", SimpleNamespace(time=lambda: next(found)))
    copies = Copies(None)

    def updated(key: str, **known) -> float | None:
        """A file as it is now (no longer there, if nothing's known of it): the set's, by that."""
        copies._from_jobs[key] = Print(key, False, "harbour", **known) if known else None
        copies._show(key)
        sets = asyncio.run(copies.sets())
        return copies.updated(sets[0]) if sets else None

    assert updated("a", width=9, height=6) is None
    assert updated("b", width=9, height=6) == 1  # (by their names alone)
    assert updated("a", width=9, height=6, picture=1) == 1  # (what b looks like isn't known)
    assert updated("b", width=9, height=6, picture=1) == 2
    assert updated("a", width=9, height=6, picture=1, checksum="x") == 2
    assert updated("c", width=9, height=6, picture=1, checksum="x") == 3
    assert updated("b") == 3
    for n, key in enumerate("defgh", start=4):  # (from f on, they're MANY)
        assert updated(key, checksum="x") == n
    assert updated("d", checksum="x", width=9, height=6) == 8
    assert updated("h") == 7  # (the last of those there)
    assert [updated(key) for key in "gfe"] == [6, 5, 5]  # (from f on, they're not)


def test_a_name_that_matches_many_files_says_nothing_of_them():
    """A name that matches more files than Settings has it ("01.jpg", in every gallery) makes copies
    of none of them by itself, nor does a name like it; what they look like still does. As one
    goes, or has another name, it's told whose copies that changes: they're found by it again."""
    index = Index(Rules(named_most=5))
    *few, last = (Print(f"k{n}", False, "photo of 1") for n in range(7))
    keys = {p.key for p in few}
    for p in few:
        assert index.add(p) == set()
    assert index.copies(few[0]).keys() == keys - {"k0"}
    assert index.add(last) == keys
    assert not any(index.copies(p) for p in (*few, last))
    for n in (0, 1):  # (seen since: nearly the same picture)
        assert index.add(replace(few[n], picture=n)) == set()
    assert index.copies(index.prints["k0"]).keys() == {"k1"}
    assert index.add(replace(last, name="sunset")) == keys
    assert index.copies(few[2]).keys() == keys - {"k2"}
    assert index.add(Print("like", False, "photos of 1")) == keys
    assert not index.copies(few[2])
    assert index.remove("like") == index.add(last) == index.remove("k6") == keys
    assert index.copies(few[2]).keys() == keys - {"k2"}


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
    index.add(copy := Print("c", True, "x", clips=(*clips(2), Clip((twin,)))))
    assert "7" in index.candidates(copy)


@pytest.mark.parametrize(
    ("rules", "one", "other", "bits"),
    [
        (Rules(picture_apart=0), "cat 1", "dog 2", (0, 63)),
        (alike.DEFAULT, "red barn", "barn owl", (0, 9, 18, 27, 37, 46, 55)),
        (Rules(overall=0.75, weight=1), "cat 1", "dog 2", range(0, 64, 8)),
    ],
    ids=["by looks", "by the name too", "by looks alone"],
)
def test_copies_at_the_edges_of_what_is_looked_at(rules, one, other, bits):
    """A copy whose name has other numbers is found by what it looks like, as far apart as that
    alone makes it one, however its bits are spread (names may count for nothing: further then).
    One whose name makes up for how unlike it looks is found though no part of their fingerprints
    is the same."""
    a = Print("a", False, name_of(one), picture=0)
    b = Print("b", False, name_of(other), picture=sum(1 << bit for bit in bits))
    assert compare(a, b, rules).copy(rules)
    index = Index(rules)
    index.add(a)
    index.add(b)
    assert set(index.copies(a)) == {"b"} and set(index.copies(b)) == {"a"}


def test_a_thumbnails_size_isnt_the_files():
    """A thumbnail's size (a site's picture of a file not downloaded) isn't the file's: its shape
    counts for nothing overall. One of another shape than the picture it's compared with (more
    than Settings' crop off) is cropped: what it looks like tells nothing then, and they're copies
    by their names alone, as while it isn't known. Two of the same shape are compared by what they
    look like."""
    far = (1 << 20) - 1  # (20 bits apart: unlike)
    photo = Print("a", False, name_of("sunset.jpg"), picture=0, width=4032, height=3024)
    thumb = Print("b", False, name_of("lake.jpg"), picture=0, width=150, height=115, own=False)
    assert compare(photo, thumb).overall == (3 + named(photo.name, thumb.name)) / 4  # (not cut)
    assert compare(photo, thumb, Rules(crop=0.02)).visual is None  # (2.2% off its shape)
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
