"""Update check: is a newer PowerBI-Bridge release on GitHub?

Asks GitHub's public API for the latest release at most once a day (the answer is cached), sends nothing about the
user or this PC, never downloads or installs anything, and never slows a tool down: status() only reads the cache.
Turn it off with the environment variable PBI_BRIDGE_NO_UPDATE_CHECK=1.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from typing import Optional

from . import __version__
from .paths import DATA

REPO = "Zayn-Qureshi/PowerBI-Bridge"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases"
CACHE = DATA / "update_check.json"
MAX_AGE = 24 * 3600      # a successful answer is reused for a day
RETRY_AFTER = 3600       # after a failure (offline, proxy), try again in an hour
_lock = threading.Lock()


def disabled() -> bool:
    return os.environ.get("PBI_BRIDGE_NO_UPDATE_CHECK", "").strip().lower() in ("1", "true", "yes")


def version_tuple(v: str) -> tuple[int, ...]:
    """'v1.2.3' / '1.2' / '1.2.3-beta' -> (1, 2, 3); unknown parts count as 0."""
    nums = [int(x) for x in re.findall(r"\d+", re.split(r"[-+ ]", v.strip().lstrip("vV"), maxsplit=1)[0])]
    return tuple((nums + [0, 0, 0])[:3])


def _read_cache() -> Optional[dict]:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _result(latest: Optional[str], url: str, assets: Optional[dict] = None, error: Optional[str] = None,
            checked: Optional[float] = None) -> dict:
    out = {"current": __version__, "latest": latest,
           "newer": bool(latest) and version_tuple(latest) > version_tuple(__version__),
           "url": url, "checkedAt": checked or time.time()}
    if assets:
        out["downloads"] = assets
    if error:
        out["error"] = error
    return out


def _fresh(c: Optional[dict]) -> bool:
    if not c or "checkedAt" not in c:
        return False
    age = time.time() - c["checkedAt"]
    return age < (RETRY_AFTER if c.get("error") else MAX_AGE)


def _fetch(timeout: float) -> dict:
    req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": f"PowerBI-Bridge/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        rel = json.loads(r.read().decode("utf-8"))
    tag = str(rel.get("tag_name") or "")
    url = rel.get("html_url") or RELEASES
    if not url.startswith(f"https://github.com/{REPO}/"):   # only ever point the user at this project's own page
        url = RELEASES
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])
              if str(a.get("browser_download_url", "")).startswith(f"https://github.com/{REPO}/")
              and a.get("name", "").endswith((".mcpb", ".zip", ".txt"))}
    return _result(tag.lstrip("vV") or None, url, assets)


def check(force: bool = False, timeout: float = 5.0) -> dict:
    """The latest release vs this version. Cached; `force` asks GitHub now. Never raises."""
    if disabled():
        return {"current": __version__, "disabled": True, "newer": False}
    with _lock:
        c = _read_cache()
        # a cache written by another version still holds the right latest release, but "newer" must be recomputed
        if not force and _fresh(c) and c.get("current") == __version__:
            return c
        try:
            out = _fetch(timeout)
        except Exception as e:   # offline, proxy, rate limit, no release yet
            prev = c if c and c.get("latest") else None
            out = _result(prev.get("latest") if prev else None, prev.get("url", RELEASES) if prev else RELEASES,
                          prev.get("downloads") if prev else None, f"could not reach GitHub ({type(e).__name__}: {e})"[:300])
        try:
            CACHE.write_text(json.dumps(out, indent=2), encoding="utf-8")
        except OSError:
            pass
        return out


def cached() -> Optional[dict]:
    """The last answer, without going online (None if there is none or the check is turned off)."""
    if disabled():
        return None
    c = _read_cache()
    if c and c.get("latest"):
        c = _result(c["latest"], c.get("url", RELEASES), c.get("downloads"), c.get("error"), c.get("checkedAt"))
    return c


def refresh_in_background() -> None:
    """Refresh a stale cache on a background thread, so the caller never waits for the network."""
    if disabled() or _fresh(_read_cache()):
        return
    threading.Thread(target=check, name="update-check", daemon=True).start()


def notice() -> Optional[str]:
    """One line for the user when a newer release is known, else None."""
    c = cached()
    if c and c.get("newer"):
        return (f"PowerBI-Bridge {c['latest']} is available (this is {__version__}): {c['url']} . "
                "Download the zip and run Install, or the .mcpb for Claude Desktop.")
    return None
