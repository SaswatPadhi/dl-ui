"""Why a download failed, in a few words: what each tool's errors come to."""

import pytest

from dlui.reasons import ITS_OWN, MOST, checked, is_forbidden, short


@pytest.mark.parametrize(
    ("error", "words"),
    [
        # yt-dlp's
        (
            "[youtube] dQw4w9WgXcQ: Sign in to confirm you’re not a bot. Use --cookies-from-browser"
            " or --cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ",
            "Sign in required",
        ),
        ("[youtube] a: Private video. Sign in if you've been granted access", "Private video"),
        ("[youtube] a: Join this channel to get access to members-only content", "Members only"),
        ("[youtube] a: Video unavailable. The current session has been rate-limited by YouTube"
         " for up to an hour", "Too many requests"),
        ("[youtube] a: Video unavailable. The uploader has not made this video available in your"
         " country", "Not available in your country"),
        ("[youtube] a: Video unavailable. This video is no longer available because the YouTube"
         " account associated with this video has been terminated", "Taken down"),
        ("[youtube] a: This live event will begin in 3 hours.", "Not available yet"),
        ("[youtube] a: Requested format is not available. Use --list-formats for a list",
         "Quality not available"),
        ("[youtube] a: Failed to extract any player response; please report this issue on"
         "  https://github.com/yt-dlp/yt-dlp/issues?q=", "Can't read page"),
        ("[generic] a: Unable to download webpage: HTTP Error 404: Not Found (caused by <…>)",
         "Not found"),
        ("unable to download video data: HTTP Error 403: Forbidden", "Access denied"),
        ("Unable to download webpage: <urlopen error timed out>", "No answer"),
        # (gallery-dl's, of a name that DNS blocks)
        (
            "HttpError:  NewConnectionError: Failed to establish a new connection: "
            "[Errno 1] Operation not permitted",
            "No answer",
        ),
        ("Unsupported URL: https://example.com/page", "Unsupported link"),
        # gallery-dl's, curl's
        ("HttpError: '429 Too Many Requests' for 'https://x.com/i/api'", "Too many requests"),
        ("AuthorizationError: Insufficient privileges to access this resource", "Sign in required"),
        ("Failed to download b.jpg: '404 Not Found' for 'https://i/b.jpg'", "Not found"),
        ("The requested URL returned error: 503", "Server error"),
        ("Could not resolve host: x.invalid", "Site not found"),
        ("Can't complete SOCKS5 connection to a.b. (4)", "Proxy not answering"),
        # megatools'
        ("Can't list 'https://mega.nz/folder/x#y': API call 'f' failed: Server returned error"
         " ENOENT (not on MEGA: removed, or the link is wrong)", "Not found"),
        ("Download failed for /a: Data download failed: Server returned 509 (over quota)",
         "Over quota"),
        # dl-ui's own, in its current wording
        ("A web page instead of the file (the link may have expired or need a sign-in)",
         "Web page, not a file"),
        ("Killswitch blocked connect to 1.2.3.4:443", "Blocked by killswitch"),
        ("dl-ui: FFmpeg would fetch http://a.test bypassing the proxy profile; blocked",
         "Blocked by killswitch"),
        ("dl-ui's browser disconnected", "Browser not running"),
        ("dl-ui's browser is not running", "Browser not running"),
        ("The files are password-protected", "Password required"),
        ("Wrong password for these files", "Wrong password"),
        ("Could not list the files: The requested URL returned error: 403", "Access denied"),
        ("Could not list the files: Unrecognized listing format (neither MLSD nor ls -l)",
         "Can't read listing"),
        ("Could not list the files again through the job's proxy profile", "Can't list files"),
        ("The files were not listed", "Can't list files"),
        ("Not a bucket listing", "Can't read listing"),
        ("redirected elsewhere", "Redirected"),
        ("file name cannot be saved", "Name can't be saved"),
        ("no response", "No answer"),
        ("Host page: free: nothing to press", "Can't read page"),
        # dl-ui's own, as older versions worded it (jobs saved then still show it)
        ("A web page came, not the file (its link may have expired, or need a sign-in)",
         "Web page, not a file"),
        ("The killswitch refused connect to 1.2.3.4:443", "Blocked by killswitch"),
        ("dl-ui's browser went away", "Browser not running"),
        ("Its files are behind a password", "Password required"),
        ("Its files are behind a password, not the one given", "Wrong password"),
        ("Couldn't list the files: The requested URL returned error: 403", "Access denied"),
        ("Couldn't list the files: Its listing isn't one dl-ui reads (neither MLSD's nor as ls -l"
         " writes it)", "Can't read listing"),
        ("Couldn't list its files again, through its profile", "Can't list files"),
        ("a file (application/zip), not a listing", "Can't read listing"),
        ("it led elsewhere", "Redirected"),
        ("no-such-tool is not installed", "Not installed"),
        ("Its page: free: nothing to press", "Can't read page"),
        # In none of those words: its own, without its link, nor what to tell the tool
        ("[x] y: this is odd at https://a.b/c?key=1. Try --verbose", "This is odd"),
        ("gallery-dl exited with code 64", "gallery-dl exited with code 64"),
        ("https://a.b/c", "See log"),
        (None, None),
        ("", None),
    ],
)  # fmt: skip
def test_an_error_in_a_few_words(error, words):
    assert short(error) == words


def test_a_long_error_is_cut_at_a_word():
    said = short("so " + "very " * 40 + "odd")
    assert said.startswith("So very very") and said.endswith("very…") and len(said) <= MOST + 1


@pytest.mark.parametrize(
    ("error", "check", "no"),
    [
        # gallery-dl's, yt-dlp's, cyberdrop-dl's and scripts/firefox's words for a check
        ("Cloudflare challenge", True, False),
        ("DDoS-Guard challenge", True, False),
        ("[generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge; try again with"
         ' --extractor-args "generic:impersonate"', True, True),
        ("Anubis anti-bot protection detected", True, False),
        ("[dl-ui] turned down (403, a check): https://media.test/g/1", True, True),
        ("[dl-ui] turned down (405, a check): https://media.test/g/1", True, False),
        ("[dl-ui] turned down (403): https://media.test/g/1", False, True),
        # Its answer, and nothing of a check
        ("HttpError: '403 Forbidden' for 'https://media.test/g/1'", False, True),
        ("[site] 1: Unable to download webpage: HTTP Error 403: Forbidden (caused by <…>)", False,
         True),
        ("The requested URL returned error: 403", False, True),
        ("HttpError: '401 Unauthorized' for 'https://media.test/403'", False, False),
        ("[site] 1: HTTP Error 429: Too Many Requests", False, False),
        ("HttpError: '451 Unavailable For Legal Reasons' for 'https://a.test/g'", False, False),
        ("The requested URL returned error: 503", False, False),
        ("[site] 1: Unable to extract title", False, False),
    ],
)  # fmt: skip
def test_a_sites_check_is_told_from_its_no(error, check, no):
    assert (checked([error]), is_forbidden(error)) == (check, no)


@pytest.mark.parametrize(
    ("status", "words"), [(403, "Access denied"), (429, "Too many requests"), (503, "Server error")]
)
def test_what_a_site_said_before_a_404_is_why(status, words):
    for last in ("HttpError: '404 Not Found' for 'https://a.test/g'", "NotFoundError: No album"):
        assert short(f"HTTP Error {status} (before {last})") == words


def test_a_sites_no_is_no_reason_to_ask_another_tool():
    """Nor what it wants of its user."""
    assert not ITS_OWN & {short(said) for said in ("bots", "'403 Forbidden'", "log in", "captcha")}
    assert {short(said) for said in ("bots", "'403 Forbidden'", "log in", "captcha")} == {
        *("Blocked by site", "Access denied", "Sign in required", "Captcha required"),
    }
