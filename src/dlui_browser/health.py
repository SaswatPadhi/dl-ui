"""Whether the container is of use to dl-ui, for its image's HEALTHCHECK: what its driver answers
(``__main__.Driver.health``), printed; exit code 0 if that's ``ok``."""

from __future__ import annotations

import socket
import sys

ASKED = "/tmp/health.sock"  # where it's asked
OK = "ok"


def main() -> int:
    try:
        with socket.socket(socket.AF_UNIX) as asking:
            asking.settimeout(4)  # (within the HEALTHCHECK's own)
            asking.connect(ASKED)
            said = asking.makefile(encoding="utf-8").read()
    except OSError as exc:
        said = f"The driver does not answer: {exc.strerror or exc}"
    print(said)
    return 0 if said == OK else 1


if __name__ == "__main__":
    sys.exit(main())
