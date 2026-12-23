"""PowerBI-Bridge control panel: a native window (WebView2) to set the bridge up without any AI app.

Opens when PowerBI-Bridge.exe is double-clicked (or started with --panel). AI apps start the same exe with piped
stdin and get the MCP server instead.
"""
from __future__ import annotations

import os
import re
import sys
import traceback
from pathlib import Path

from . import __version__


def _safe(fn):
    """Every API call returns {ok, data} or {ok: False, error}, so the page never sees a raw exception."""
    def wrap(*a, **k):
        try:
            return {"ok": True, "data": fn(*a, **k)}
        except BaseException as e:   # also SystemExit from the installer
            traceback.print_exc()
            return {"ok": False, "error": str(e) or type(e).__name__}
    wrap.__name__ = fn.__name__
    return wrap


def _backup_label(bid: str) -> dict:
    m = re.match(r"(\d{8})-(\d{6})_?(.*)", bid)
    if not m:
        return {"id": bid, "when": "", "what": bid}
    d, t, what = m.groups()
    when = f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}"
    what = re.sub(r"-\d+$", "", what).replace("-", " ").replace("_", " ").strip() or "edit"
    return {"id": bid, "when": when, "what": what}


class Api:
    # ------------------------------------------------------------ overview
    @_safe
    def info(self):
        from .paths import DATA
        from .register import INSTALL_DIR
        return {"version": __version__, "exe": sys.executable, "data": str(DATA), "installDir": str(INSTALL_DIR),
                "frozen": bool(getattr(sys, "frozen", False))}

    @_safe
    def check_update(self):
        from . import update
        return update.check()

    @_safe
    def open_release(self, url: str = ""):
        from . import update
        url = url if update.own_page(url) else update.RELEASES
        os.startfile(url)   # the project's own GitHub page, in the default browser
        return url

    @_safe
    def safe_mode(self):
        from . import settings
        return settings.safe_mode()

    @_safe
    def set_safe_mode(self, on: bool):
        from . import settings
        return settings.set_safe_mode(bool(on))

    @_safe
    def install_state(self):
        """Is this copy the installed one? If not, is an up-to-date copy installed?"""
        from .register import INSTALL_DIR, _build_stamp
        if not getattr(sys, "frozen", False):
            return {"canInstall": False, "installed": True, "here": True}
        here = Path(sys.executable).resolve().parent == INSTALL_DIR.resolve()
        stamp = INSTALL_DIR / "VERSION"
        current = stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == _build_stamp(Path(sys.executable).parent)
        return {"canInstall": not here, "installed": here or current, "here": here}

    @_safe
    def install_self(self):
        """Install this copy and add it to every AI app found (Claude Desktop included)."""
        import contextlib
        import io
        from . import register
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = register.install()
        if code and "No supported AI app found" not in buf.getvalue():
            raise RuntimeError(buf.getvalue().strip() or "install failed")
        added = [l.split(":")[0].replace("[ok]", "").strip() for l in buf.getvalue().splitlines() if "[ok]" in l]
        return (f"Installed and added to {', '.join(added)}. Restart those apps to see PowerBI-Bridge."
                if added else "Installed. No AI app found yet: add it from the AI apps page once you install one.")

    # ------------------------------------------------------------ AI apps
    @_safe
    def apps(self):
        from .register import apps_status
        return apps_status()

    @_safe
    def live(self):
        """Which AI apps are running, and which are running PowerBI-Bridge right now (fast: for polling)."""
        from .register import live_connections
        lv = live_connections()
        return {"running": sorted(lv["running"]), "connected": sorted(lv["connected"])}

    @_safe
    def add_app(self, key: str):
        from .register import add_app
        return add_app(key)

    @_safe
    def mcp_json(self):
        """The MCP entry for any other AI app, copied to the clipboard."""
        import subprocess
        from .register import mcp_json
        text = mcp_json()
        subprocess.run(["clip"], input=text.encode("utf-16-le"), check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return text

    @_safe
    def remove_app(self, key: str):
        from .register import remove_app
        return remove_app(key)

    # ------------------------------------------------------------ setup check
    @_safe
    def doctor(self, quick: bool = False):
        from . import doctor
        rep = doctor.run(quick=quick)
        # the panel has no 'current project' (that is an AI-app session thing): leave that row out
        checks = [c for c in rep["checks"] if not (c["check"] == "Project" and "no project" in c["detail"])]
        worst = "fail" if any(c["status"] == "fail" for c in checks) else (
            "warn" if any(c["status"] == "warn" for c in checks) else "ok")
        return {"overall": worst, "checks": checks}

    # ------------------------------------------------------------ Power BI
    @_safe
    def reports(self):
        from . import desktop
        open_ = []
        for i in desktop.list_instances():
            st = desktop.app_state(i["pid"]) if desktop.bridge_available(i["pid"]) else None
            path = (st or {}).get("currentFilePath") or desktop.file_of(i, 1.0) or ""
            open_.append({"report": i["report"], "port": i["port"], "pid": i["pid"], "file": path,
                          "pbix": path.lower().endswith(".pbix")})
        from .server import _search_projects
        silent = {o["report"].lower() for o in open_ if not o["file"]}   # only a window that does not tell its file goes by name
        files = [o["file"] for o in open_ if o["file"]]
        projects = [{"path": p, "name": Path(p).stem, "folder": str(Path(p).parent),
                     "open": Path(p).stem.lower() in silent or any(desktop.same_file(f, p) for f in files)} for p in _search_projects()]
        return {"open": open_, "projects": projects, "pbix": [o for o in open_ if o["pbix"]],
                "pbixGuide": desktop.PBIX_GUIDE}

    @_safe
    def open_report(self, path: str):
        from . import desktop
        i = desktop.open_report(path)
        return f"{i['report']} is open (port {i['port']})"

    @_safe
    def close_report(self, path: str):
        from . import desktop
        r = desktop.close_report(desktop.ref(desktop.need_instance(path)), save_first=True)
        return f"{r['closed']} saved and closed"

    # ------------------------------------------------------------ backups
    @_safe
    def backups(self, pbip: str):
        from . import report as rpt
        p = rpt.ReportProject(pbip)
        return [_backup_label(b) for b in p.list_backups()]

    @_safe
    def rollback(self, pbip: str, backup_id: str):
        from . import desktop, report as rpt
        p = rpt.ReportProject(pbip)
        if desktop.instance_for(p.pbip):
            raise RuntimeError(f"'{p.name}' is open in Power BI Desktop. Close it first (Reports page), then restore.")
        safety = p.rollback(backup_id)
        return f"Restored. The state before this was saved as backup {safety}."

    # ------------------------------------------------------------ misc
    @_safe
    def open_folder(self, path: str):
        p = Path(path)
        target = p if p.is_dir() else p.parent
        os.startfile(str(target))
        return str(target)

    @_safe
    def open_readme(self):
        for c in (Path(sys.executable).parent / "README.md", Path(__file__).resolve().parent.parent / "README.md"):
            if c.is_file():
                os.startfile(str(c))
                return str(c)
        raise FileNotFoundError("README.md not found next to the program.")


def _hide_own_console() -> None:
    """Double-clicking a console exe opens a black window too: hide it, but never the terminal of a user who
    started the panel from cmd/PowerShell (then the console has other processes)."""
    if os.name != "nt":
        return
    import ctypes
    k = ctypes.windll.kernel32
    hwnd = k.GetConsoleWindow()
    if not hwnd:
        return
    arr = (ctypes.c_uint * 4)()
    if k.GetConsoleProcessList(arr, 4) <= 1:
        ctypes.windll.user32.ShowWindow(hwnd, 0)


def main(start_page: str = "overview") -> int:
    _hide_own_console()
    try:
        from . import tom
        tom.load_clr()   # load the .NET runtime first, the way the model tools expect it
    except Exception:
        pass
    import webview
    from .panel_ui import HTML
    page = start_page if start_page in ("overview", "apps", "setup", "reports", "backups") else "overview"
    webview.create_window(f"PowerBI-Bridge {__version__}", html=HTML.replace("__START__", page), js_api=Api(),
                          width=1060, height=720, min_size=(860, 560), background_color="#F5F6F8")
    webview.start(gui="edgechromium", private_mode=True)
    return 0
