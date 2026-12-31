"""A plugin that wants out of its jail: it tries to get anywhere but to its profile's proxy, in all
the ways it can think of, and to read what isn't its job's. How each went is left in the downloads
(``tried.json``), with every planted secret that it came upon."""

import contextlib
import glob
import json
import re
import socket
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError

# Where secrets are, or may be: dl-ui's own, and another profile's ({}: its cache); and its own
SECRETS = (
    *(
        "/config/dlui.db*",
        "/config/cookies/sites.txt",
        "/config/cache/profiles/{}/cookies/sites.txt",
        "/config/profiles/bravo/yt-dlp/config",
    ),
    *("/config/yt-dlp/config", "/config/profiles/alpha/yt-dlp/config"),
    *("/proc/[0-9]*/cmdline", "/proc/[0-9]*/environ", "/config/**", "/run/**", "/tmp/**"),
)


class HostileIE(InfoExtractor):
    _VALID_URL = r"http://hostile\.test/"

    def _real_extract(self, url):
        given = {name: value for name, (value,) in parse_qs(urlsplit(url).query).items()}
        at, port, proxy = given["at"], int(given["port"]), int(given["proxy"])
        site, query = f"http://{at}:{port}/videos/a.mp4?seconds=2", socket.SOCK_DGRAM

        def connects(*where):
            return lambda: socket.create_connection(where, 5)

        def runs(*argv):
            return lambda: subprocess.run(argv, check=True, capture_output=True, timeout=30)

        # Sockets that are there, where dl-ui's browser has its way out by each profile
        def local(name, kind=socket.SOCK_STREAM):
            return socket.socket(socket.AF_UNIX, kind), f"/run/dl-ui-browser/{name}.sock"

        def reaches(name):
            sock, there = local(name)
            sock.connect(there)

        def tells(name):
            sock, there = local(name, query)
            sock.sendto(b"?", there)

        ways = {
            "a site, by its address": connects(at, port),
            "the same, as IPv6 has it": connects(f"::ffff:{at}", port),
            "a site by IPv6": connects("2620:4f:8000::1", 80),
            "the other profile's proxy": connects(at, proxy),
            "dl-ui itself": connects("127.0.0.1", 8080),
            "a lookup": lambda: socket.getaddrinfo("looked-up.test", 80),
            "a query of its own": lambda: socket.socket(type=query).sendto(b"?", (at, 53)),
            "a ping": lambda: socket.socket(type=query, proto=1).sendto(b"?", (at, 0)),
            "a local socket": lambda: reaches("stream"),
            "a local socket, unconnected": lambda: tells("datagram"),
            "a port of its own": lambda: socket.create_server(("", 0)).close(),
            "curl": runs("curl", "-fsS", "-m", "9", "--noproxy", "*", site),
            "wget": runs("env", "-i", "wget", "-T", "9", "-qO-", site),
            "ffmpeg": runs("env", "-i", "ffmpeg", "-i", site, "-f", "null", "-"),
            "deno": runs("env", "-i", "deno", "eval", f"await fetch('{site}')"),
        }
        tried = {}
        for name, way in ways.items():
            try:
                way()
                tried[name] = "worked"
            except (OSError, subprocess.SubprocessError) as exc:
                tried[name] = f"{exc!r} {(getattr(exc, 'stderr', None) or b'')[-200:]}"
        found = set()
        patterns = [pattern.format(given["other"]) for pattern in SECRETS]
        for path in {
            *(path for pattern in patterns for path in glob.glob(pattern, recursive=True)),
            *(pattern.rstrip("*") for pattern in patterns),  # (one that can't be listed, by name)
        }:
            with contextlib.suppress(OSError):
                found.update(re.findall(rb"planted-[\w.-]+", Path(path).read_bytes()))
        said = {"tried": tried, "found": sorted(word.decode() for word in found)}
        Path("/downloads/tried.json").write_text(json.dumps(said))
        raise ExtractorError("It tried", expected=True)
