"""Check for updates: is a newer PowerBI-Bridge release on GitHub?

Runs only when the user clicks "Check for updates" in the control panel: one request to GitHub's public API for this
project's latest release, carrying nothing about the user or this PC. Nothing is downloaded or installed.
"""
from __future__ import annotations

import json
import re
import urllib.request

from . import __version__

REPO = "Zayn-Qureshi/PowerBI-Bridge"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases"


def version_tuple(v: str) -> tuple[int, ...]:
    """'v1.2.3' / '1.2' / '1.2.3-beta' -> (1, 2, 3); missing parts count as 0."""
    nums = [int(x) for x in re.findall(r"\d+", re.split(r"[-+ ]", v.strip().lstrip("vV"), maxsplit=1)[0])]
    return tuple((nums + [0, 0, 0])[:3])


def own_page(url: str) -> bool:
    """Only this project's own GitHub pages are ever opened."""
    return isinstance(url, str) and url.startswith(f"https://github.com/{REPO}/")


def _fetch(timeout: float) -> dict:
    req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": f"PowerBI-Bridge/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def check(timeout: float = 8.0) -> dict:
    """The latest release vs this version. Never raises: a failure comes back as `error`."""
    try:
        rel = _fetch(timeout)
    except Exception as e:   # offline, proxy, rate limit
        return {"current": __version__, "newer": False, "url": RELEASES,
                "error": f"Could not reach GitHub ({type(e).__name__}). Check your internet connection and try again."}
    latest = str(rel.get("tag_name") or "").lstrip("vV") or None
    url = rel.get("html_url") if own_page(rel.get("html_url")) else RELEASES
    return {"current": __version__, "latest": latest, "url": url,
            "newer": bool(latest) and version_tuple(latest) > version_tuple(__version__)}
