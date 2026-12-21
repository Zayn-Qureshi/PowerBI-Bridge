"""The user's own settings (settings.json in the data folder), read again at every call so a change works at once."""
from __future__ import annotations

import json
import os
from typing import Optional

from .paths import DATA

FILE = DATA / "settings.json"
# set by --compat-check, which only ever edits its own sample report
OVERRIDE: Optional[bool] = None


def _read() -> dict:
    if not FILE.is_file():
        return {}
    d = json.loads(FILE.read_text(encoding="utf-8"))
    if not isinstance(d, dict):
        raise ValueError("settings.json is not an object")
    return d


def safe_mode() -> bool:
    """Read-only: tools that change a report, a model or their files are refused. On when the user turned it on
    (control panel, or --safe-mode on) or PBI_BRIDGE_SAFE_MODE=1 is set for one AI app. A settings file that cannot
    be read counts as on: a damaged file must not switch the protection off."""
    if OVERRIDE is not None:
        return OVERRIDE
    if os.environ.get("PBI_BRIDGE_SAFE_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    try:
        return bool(_read().get("safe_mode", False))
    except Exception:
        return True


def set_safe_mode(on: bool) -> bool:
    try:
        d = _read()
    except Exception:
        d = {}
    d["safe_mode"] = bool(on)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    os.replace(tmp, FILE)
    return safe_mode()
