"""The domain that a host name is part of."""

from __future__ import annotations

# Second levels that country codes register sites under, as in "bbc.co.uk".
_SECOND_LEVELS = frozenset({"ac", "co", "com", "edu", "go", "gob", "gov", "ne", "net", "or", "org"})


def domain_of(host: str) -> str:
    """The domain a host is part of: "debian.org" of "cdimage.debian.org", "bbc.co.uk" of
    "www.bbc.co.uk". IP addresses stay as they are."""
    labels = host.split(".")
    if labels[-1].isdigit() or ":" in host:
        return host
    under_country = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVELS
    return ".".join(labels[-3:] if under_country else labels[-2:])
