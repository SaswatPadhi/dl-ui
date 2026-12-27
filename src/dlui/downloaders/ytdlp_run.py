"""yt-dlp, as its own command, but that it says a link that a page leads to, and doesn't ask for it:
its ``extract_flat``, whole. (Its ``--flat-playlist`` is that for a playlist's links alone, not for
the only one that a page has.)

    python -I ytdlp_run.py [OPTION...]

For a page behind a password: yt-dlp tells a player of another site's which page it's in, by that
page's link, password and all.
"""

import yt_dlp

_parsed = yt_dlp.parse_options


def _flat(argv=None):
    parsed = _parsed(argv)
    parsed.ydl_opts["extract_flat"] = True
    return parsed


if __name__ == "__main__":
    yt_dlp.parse_options = _flat
    yt_dlp.main()
