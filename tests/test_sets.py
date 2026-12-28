"""Sets of copies (dlui.queue.dupes.sets): which file of each is kept, and which go with it."""

from __future__ import annotations

import random

from dlui.alike import Likeness
from dlui.queue.dupes.sets import File, sets_of

ALIKE = Likeness(0.9, 0.9, 0.9)
EXACT = Likeness(1.0, 1.0, 1.0, exact=True)
NAMED = Likeness(None, 1.0, None)  # (by their names alone: what one looks like isn't known yet)
MB = 1_000_000


def _pairs(*pairs: tuple[str, str, Likeness]) -> dict[str, dict[str, Likeness]]:
    """Files' copies, both ways."""
    found: dict[str, dict[str, Likeness]] = {}
    for a, b, likeness in pairs:
        found.setdefault(a, {})[b] = likeness
        found.setdefault(b, {})[a] = likeness
    return found


def _sized(**sizes: int) -> dict[str, File]:
    """Downloaded files so many MB big."""
    return {key: File(size * MB, None, True) for key, size in sizes.items()}


def _kept(**files: File) -> str:
    """Which of these files, all copies of each other, is kept."""
    names = list(files)
    pairs = [(a, b, ALIKE) for n, a in enumerate(names) for b in names[n + 1 :]]
    [one] = sets_of(_pairs(*pairs), files)
    assert {extra.key for extra in one.extras} == files.keys() - {one.kept}
    return one.kept


def test_the_best_of_a_set_is_kept():
    """The one with the most pixels, however big it is; then the biggest; one that's downloaded,
    unless one still to come is clearly bigger (a size that isn't known says nothing of it)."""
    small, big = 640 * 480, 4000 * 3000
    assert _kept(a=File(9 * MB, small, True), b=File(2 * MB, big, True)) == "b"
    assert _kept(a=File(2 * MB, big, True), b=File(3 * MB, big, True)) == "b"
    assert _kept(a=File(2 * MB, None, True), b=File(3 * MB, None, True)) == "b"
    # one still to come
    assert _kept(a=File(5 * MB, big, True), b=File(5_300_000, None, False)) == "a"
    assert _kept(a=File(5 * MB, big, True), b=File(9 * MB, None, False)) == "b"
    assert _kept(a=File(5 * MB, None, True), b=File(None, None, False)) == "a"
    assert _kept(a=File(None, None, False), b=File(1, None, False)) == "b"
    # what the pixels rule out is out, whatever the others' aren't known to be
    files = {"a": File(9 * MB, small, True), "b": File(5 * MB, big, True)}
    assert _kept(**files, c=File(5_200_000, None, False)) == "b"
    # the same, twice: the one of the plainer name (also while one alone has been looked at)
    assert _kept(a=File(MB, big, True, "sun (1).jpg"), b=File(MB, big, True, "sun.jpg")) == "b"
    twin = File(MB, None, True, "sun.jpg", "bytes")
    assert _kept(a=File(MB, big, True, "sun (1).jpg", "bytes"), b=twin) == "b"
    assert _kept(a=File(None, None, False, "sun.jpg"), b=File(None, None, False, "Sun!.jpg")) == "a"


def test_each_file_of_a_set_is_a_copy_of_the_one_kept():
    """Files each like the next alone (a burst's) are as many sets as that takes: no file is in
    one for being like another copy in it. One like two that are kept is in both."""
    pairs = _pairs(("a", "b", ALIKE), ("b", "c", ALIKE), ("c", "d", ALIKE), ("d", "e", ALIKE))
    files = _sized(a=9, b=1, c=8, d=1, e=7)
    sets = {one.kept: [extra.key for extra in one.extras] for one in sets_of(pairs, files)}
    assert sets == {"a": ["b"], "c": ["b", "d"], "e": ["d"]}
    # the best of a chain isn't at its end: one set, then
    files |= _sized(b=20)
    sets = {one.kept: {extra.key for extra in one.extras} for one in sets_of(pairs, files)}
    assert sets == {"b": {"a", "c"}, "e": {"d"}}


def test_copies_by_their_names_alone_tell_nothing_of_which_is_kept():
    """A bigger file of the same name, that may be another picture, isn't kept for it; it's in
    the set all the same, not known to be alike. Files of which nothing more is known are sets
    too."""
    pairs = _pairs(("a", "b", ALIKE), ("a", "c", NAMED), ("b", "c", NAMED), ("d", "e", NAMED))
    sets = {one.kept: one.extras for one in sets_of(pairs, _sized(a=3, b=2, c=50, d=1, e=4))}
    assert sets.keys() == {"a", "e"}
    assert {extra.key: extra.overall for extra in sets["a"]} == {"b": 0.9, "c": None}
    assert [(extra.key, extra.overall, extra.size) for extra in sets["e"]] == [("d", None, MB)]


def test_the_same_bytes_twice_in_a_set_are_told_apart():
    """A copy that's the same bytes as a file before it in the set (the one kept, or another
    copy) says which: the first of them. What's said not to be copies isn't."""
    pairs = _pairs(
        ("best", "a", ALIKE),
        ("best", "b", ALIKE),
        ("best", "c", ALIKE),
        ("best", "same", EXACT),
        ("a", "b", EXACT),
        ("a", "c", EXACT),
        ("b", "c", EXACT),
        ("a", "same", ALIKE),
    )
    files = _sized(best=9, same=9, a=1, b=1, c=1)
    [one] = sets_of(pairs, files)
    assert [(extra.key, extra.twin) for extra in one.extras] == [
        ("same", 0),
        ("a", None),
        ("b", 2),
        ("c", 2),
    ]
    del pairs["a"]["b"], pairs["b"]["a"]  # (ignored)
    [one] = sets_of(pairs, files)
    assert [(extra.key, extra.twin) for extra in one.extras] == [
        ("same", 0),
        ("a", None),
        ("b", None),
        ("c", 2),
    ]


def test_every_file_that_has_copies_is_in_a_set():
    """Whatever the files: each that has copies is in a set, with all of its own if it's kept; and
    no two that are kept are known to be alike."""
    rng = random.Random(1)
    for _ in range(100):
        keys = [f"{'p' if rng.random() < 0.6 else 'j'}:{n}" for n in range(rng.randrange(2, 60))]
        files = {
            key: File(
                rng.choice([None, rng.randrange(1, 9)]),
                rng.choice([None, 1, 2]),
                key.startswith("p:"),
            )
            for key in keys
        }
        some = [rng.sample(keys, 2) for _ in range(rng.randrange(1, 90))]
        pairs = _pairs(*((a, b, rng.choice([ALIKE, EXACT, NAMED])) for a, b in some))
        sets = sets_of(pairs, files)
        for one in sets:
            assert {extra.key for extra in one.extras} == pairs[one.kept].keys()
        kept = [one.kept for one in sets]
        assert {key for one in sets for key in (one.kept, *(e.key for e in one.extras))} == set(
            pairs
        )
        for n, a in enumerate(kept):
            assert all(pairs[a].get(b, NAMED).overall is None for b in kept[n + 1 :])
