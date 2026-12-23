"""Power BI Desktop process control: find open reports, open/close/save, refresh, screenshots."""
from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

TITLE_SUFFIX = " - Power BI Desktop"
IS_WIN = sys.platform == "win32"


class DesktopError(Exception):
    pass


if IS_WIN:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # real pixel coordinates for screenshots on scaled displays
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        pass

    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _windows(pids: set[int]) -> list[tuple[int, int, str]]:
        found = []

        def cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids:
                n = user32.GetWindowTextLengthW(hwnd)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    found.append((int(hwnd), pid.value, buf.value))
            return True

        user32.EnumWindows(_EnumProc(cb), 0)
        return found


# Desktop's buttons are found by label. Non-English Desktop uses translated labels, so each English label
# also matches its common translations (de, fr, es, it, pt, nl).
LABELS: dict[str, tuple[str, ...]] = {
    "home": ("start", "accueil", "inicio", "página inicial", "pagina iniziale", "home"),
    "refresh": ("aktualisieren", "actualiser", "actualizar", "aggiorna", "atualizar", "vernieuwen"),
    "save": ("speichern", "enregistrer", "guardar", "salva", "salvar", "opslaan"),
    "don't save": ("nicht speichern", "ne pas enregistrer", "no guardar", "non salvare", "não salvar", "niet opslaan",
                   "don’t save"),
    "publish": ("veröffentlichen", "publier", "publicar", "pubblica", "publiceren"),
    "ok": ("ok",),
    "close": ("schließen", "fermer", "cerrar", "chiudi", "fechar", "sluiten"),
    "not now": ("nicht jetzt", "pas maintenant", "ahora no", "non ora", "agora não", "niet nu"),
}


def plain(text: Optional[str]) -> str:
    """Text as compared here: no case, no invisible characters, single spaces (Desktop puts zero-width and
    no-break spaces into some labels)."""
    return " ".join("".join(c for c in str(text or "") if c not in "\u200b\u200c\u200d\u2060\ufeff").split()).casefold()


def labels(name: str) -> set[str]:
    n = plain(name)
    return {n, n.replace("'", "’"), *LABELS.get(n, ())}


def label_match(element, name: str) -> bool:
    """True when the element's text or AutomationId is this label (in English or a known translation)."""
    want = labels(name)
    try:
        if plain(element.window_text()) in want:
            return True
        aid = (element.element_info.automation_id or "").strip().lower()
        return bool(aid) and aid.replace("button", "").replace("_", " ").strip() in want
    except Exception:
        return False


def _require_win():
    if not IS_WIN:
        raise DesktopError("Power BI Desktop control needs Windows.")


def list_instances() -> list[dict]:
    """Every running Power BI Desktop with its report name, window and Analysis Services port."""
    _require_win()
    import psutil

    out = []
    for proc in psutil.process_iter(["name", "pid"]):
        if (proc.info["name"] or "").lower() != "pbidesktop.exe":
            continue
        port = None
        engine_pid = None
        try:
            for child in proc.children(recursive=True):
                if (child.name() or "").lower() == "msmdsrv.exe":
                    engine_pid = child.pid
                    try:
                        conns = (child.net_connections(kind="tcp") if hasattr(child, "net_connections")
                                 else child.connections(kind="tcp"))
                    except (psutil.AccessDenied, psutil.NoSuchProcess):
                        conns = []
                    for c in conns:
                        if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.ip in ("127.0.0.1", "::1", "0.0.0.0", "::"):
                            port = c.laddr.port
                            break
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            pass
        if port is None and engine_pid is not None:
            port = _port_from_files(engine_pid)
        wins = _windows({proc.pid})
        main = _pick_main(wins)
        title = main[2] if main else ""
        out.append({
            "report": title[:-len(TITLE_SUFFIX)] if title.endswith(TITLE_SUFFIX) else (title or "(starting)"),
            "port": port, "pid": proc.pid, "hwnd": main[0] if main else None, "title": title,
        })
    return out


def _port_from_files(engine_pid: int) -> Optional[int]:
    """Fallback: msmdsrv.port.txt in the AS workspace folder of that engine."""
    import psutil

    try:
        cmd = " ".join(psutil.Process(engine_pid).cmdline())
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        cmd = ""
    roots = [Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Power BI Desktop" / "AnalysisServicesWorkspaces",
             Path.home() / "Microsoft" / "Power BI Desktop Store App" / "AnalysisServicesWorkspaces"]
    for root in roots:
        if not root.is_dir():
            continue
        for ws in root.iterdir():
            pf = ws / "Data" / "msmdsrv.port.txt"
            if pf.is_file() and (not cmd or ws.name in cmd):
                try:
                    return int(pf.read_bytes().decode("utf-16-le", errors="ignore").strip("\x00﻿ \r\n"))
                except ValueError:
                    pass
    return None


class UnsureReport(DesktopError):
    """It cannot be told which Desktop window has the file: nothing may be saved, closed or edited on a guess."""


class StillOpening(DesktopError):
    """Desktop is opening the file right now."""


LOADING = ("", "untitled", "(starting)")   # what Desktop's title says until a report has loaded
ASK_SECONDS = 30.0   # Desktop does not answer for some seconds while it loads or saves, longer on a busy PC


def ref(inst: dict) -> str:
    """Names one Desktop window for the functions here. A report name does not: two open reports can share it."""
    return f"pid:{inst['pid']}" if inst.get("pid") else str(inst["port"]) if inst.get("port") else inst["report"]


def same_file(a, b) -> bool:
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):   # one is gone, or on a drive that is not there
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def started_with(pid: int) -> Optional[str]:
    """The file this Desktop was started with (double click, or open_report), from its command line: known from the
    first moment, long before Desktop answers. It can be out of date (Save as), so it never proves another file."""
    import psutil
    try:
        return next((a for a in psutil.Process(pid).cmdline()[1:] if a.lower().endswith((".pbip", ".pbix"))), None)
    except (psutil.Error, OSError):
        return None


def open_file(inst: dict, timeout: float = 5.0) -> Optional[str]:
    """The file this window has open, as Desktop itself says; None when it does not answer or is still loading."""
    if not bridge_available(inst["pid"]):
        return None
    return (app_state(inst["pid"], timeout=timeout) or {}).get("currentFilePath") or None


def file_of(inst: dict, timeout: float = 5.0) -> Optional[str]:
    """open_file, else the file it was started with when the window's title still fits."""
    path = open_file(inst, timeout)
    if path:
        return path
    start = started_with(inst["pid"])
    return start if start and Path(start).stem.lower() == inst["report"].lower() else None


def instance_for(pbip, wait: float = ASK_SECONDS) -> Optional[dict]:
    """The Desktop window that has this file open, or None when none has it. Goes by the file, not by the name in the
    title. Raises StillOpening, or UnsureReport when it cannot be told within `wait` seconds."""
    if not IS_WIN:
        return None
    name, end = Path(pbip).stem.lower(), time.time() + wait
    while True:
        silent, could_be = [], []
        for i in list_instances():
            fits = i["report"].lower() == name
            start = started_with(i["pid"])
            mine = bool(start) and same_file(start, pbip)
            if fits or mine:
                could_be.append((i, fits, mine))
        named = sum(fits for _i, fits, _m in could_be)
        could_be.sort(key=lambda c: not c[2])   # the likely one first: its answer settles it
        for n, (i, fits, mine) in enumerate(could_be):
            # one long question, not several short ones: an answer that comes too late is lost
            path = open_file(i, max(1.0, (end - time.time()) / (len(could_be) - n)))
            if path and same_file(path, pbip):
                return i
            if not path:
                silent.append((i, fits, mine, bridge_available(i["pid"])))
        # a Desktop without the bridge never tells: waiting does not help
        if not silent or time.time() >= end or all(fits and not pipe for _i, fits, _m, pipe in silent):
            break
        time.sleep(1)
    if not silent:
        return None
    sure = [i for i, fits, mine, _p in silent if fits and mine]
    if len(sure) == 1:
        return sure[0]
    if not sure and any(mine and i["report"].lower() in LOADING for i, _f, mine, _p in silent):
        raise StillOpening(f"STILL_OPENING: Power BI Desktop is still opening {Path(pbip).name}.")
    if len(silent) == 1 and named == 1 and silent[0][1] and not silent[0][3]:
        return silent[0][0]   # older Desktop, one report with this name: nothing else to go by
    raise UnsureReport(f"WHICH_REPORT: cannot tell which Power BI Desktop window has {pbip} open. "
                       f"Windows that could be it: {_listed([i for i, *_ in silent])}. Nothing was changed.")


def need_instance(pbip) -> dict:
    inst = instance_for(pbip)
    if inst is None:
        others = list_instances() or [find_instance()]   # find_instance says that Desktop is not running
        raise DesktopError(f"No open report matches {str(pbip)!r}. Open: {_listed(others)}")
    return inst


def _listed(inst: list[dict]) -> str:
    """The open reports for a message; with port and file when names alone do not tell them apart."""
    names = [i["report"].lower() for i in inst]
    if len(set(names)) == len(names):
        return str([i["report"] for i in inst])
    return "; ".join(f"{i['report']} (port {i['port']}, {file_of(i, 2.0) or 'file unknown'})" for i in inst)


def find_instance(report: Optional[str] = None) -> dict:
    """The window by its ref(), port or report name. A name that fits several windows is refused, never guessed."""
    inst = list_instances()
    if report and report.startswith("pid:"):
        for i in inst:
            if i["pid"] == int(report[4:]):
                return i
        raise DesktopError("NOT_CONNECTED: this Power BI Desktop window was closed.")
    if not inst:
        raise DesktopError("Power BI Desktop is not running. Use open_report to open a .pbip file.")
    if report is None:
        if len(inst) == 1:
            return inst[0]
        raise DesktopError(f"Several reports are open: {_listed(inst)}. Say which one.")
    want = report.lower()
    for fits in (lambda i: i["report"].lower() == want, lambda i: want.isdigit() and i["port"] == int(want),
                 lambda i: want in i["report"].lower()):
        hits = [i for i in inst if fits(i)]
        if len(hits) > 1:
            raise DesktopError(f"Several reports are open that match {report!r}: {_listed(hits)}. Say which one.")
        if hits:
            return hits[0]
    raise DesktopError(f"No open report matches {report!r}. Open: {[i['report'] for i in inst]}")


def is_open(report_name: str) -> bool:
    """Is a report with this name open? For a project use instance_for: another report can have the same name."""
    return IS_WIN and any(i["report"].lower() == report_name.lower() for i in list_instances())


def _work_area(hwnd: int) -> tuple[int, int, int, int]:
    """Work area (no taskbar) of the monitor nearest to the window."""
    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    mon = user32.MonitorFromWindow(hwnd, 2)   # MONITOR_DEFAULTTONEAREST
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    user32.GetMonitorInfoW(mon, ctypes.byref(mi))
    w = mi.rcWork
    return w.left, w.top, w.right, w.bottom


# ---------------------------------------------------------------- Desktop Bridge (Microsoft's local API)
# Power BI Desktop (mid-2026 and later) listens on a named pipe per window: JSON-RPC 2.0 framed like LSP
# (Content-Length header). It can reload the open project's files from disk without closing Desktop.
# Options > Security > "Desktop Bridge" (on by default); an admin policy can turn it off.

class BridgeUnavailable(DesktopError):
    pass


def bridge_pipe(pid: int) -> str:
    return rf"\\.\pipe\pbi-desktop-bridge-{pid}"


def bridge_available(pid: int) -> bool:
    if not IS_WIN or not pid:
        return False
    try:
        return f"pbi-desktop-bridge-{pid}" in os.listdir("\\\\.\\pipe\\")
    except OSError:
        return False


def bridge_call(pid: int, method: str, params: Optional[dict] = None, timeout: float = 120.0) -> dict:
    """One JSON-RPC call to Desktop's bridge pipe. Retries while the pipe is busy or Desktop is still loading."""
    import json
    import re
    import threading

    if not bridge_available(pid):
        raise BridgeUnavailable("This Power BI Desktop has no bridge pipe (older version, or turned off in "
                                "Options > Security > Desktop Bridge).")
    deadline = time.time() + timeout
    body = json.dumps({"jsonrpc": "2.0", "id": int(time.time() * 1000) % 10**9, "method": method,
                       "params": params or {}}).encode()
    while True:
        f = None
        while f is None:
            try:
                f = open(bridge_pipe(pid), "r+b", buffering=0)
            except OSError as e:
                if getattr(e, "winerror", 0) not in (231, 2) or time.time() > deadline:   # 231 busy, 2 gone/restarting
                    raise DesktopError(f"Desktop bridge pipe: {e}") from e
                time.sleep(0.2)
        box: dict = {}

        def talk():
            try:
                with f:
                    f.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
                    buf = b""
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        buf += chunk
                        if b"\r\n\r\n" in buf:
                            hdr, rest = buf.split(b"\r\n\r\n", 1)
                            n = int(re.search(rb"Content-Length:\s*(\d+)", hdr, re.I).group(1))
                            if len(rest) >= n:
                                box["r"] = json.loads(rest[:n])
                                return
            except Exception as e:   # noqa: BLE001
                box["e"] = e

        th = threading.Thread(target=talk, daemon=True)
        th.start()
        th.join(max(1.0, deadline - time.time()))
        if th.is_alive():
            raise DesktopError(f"Desktop bridge did not answer {method} within {timeout:.0f}s.")
        if "e" in box:
            raise DesktopError(f"Desktop bridge {method}: {box['e']}")
        r = box.get("r") or {}
        err = r.get("error")
        busy = err and (err.get("code") == -32502 or (err.get("data") or {}).get("reason") == "HostNotReady")
        if busy and time.time() < deadline:   # only 'still loading' is worth waiting for; real errors return at once
            time.sleep(min(5.0, ((err.get("data") or {}).get("retryAfterMs") or 1000) / 1000))
            continue
        if err:
            raise DesktopError(f"Desktop bridge {method} failed: {err.get('message')} "
                               f"{((err.get('data') or {}).get('message') or '')[:200]}")
        return r.get("result") or {}


def snapshot(pid: int, page_id: str, region: Optional[tuple[float, float, float, float]] = None, scale: float = 1.0,
             timeout: float = 8.0):
    """A page (or a region of it, in page units) rendered by Desktop itself through the bridge: no window capture,
    so it works with Desktop behind other windows and never includes the filter pane or page tabs. Raises
    DesktopError without a bridge, when minimized (Desktop then stops rendering) or on any bridge error."""
    import base64

    from PIL import Image as PILImage
    hwnd = main_window(pid)
    if hwnd and user32.IsIconic(hwnd):
        raise DesktopError("Desktop is minimized, so it does not render the page.")
    args: dict = {"pageId": page_id, "scale": max(1.0, min(3.0, float(scale)))}
    if region:
        args["region"] = dict(zip(("x", "y", "width", "height"), (float(v) for v in region)))
    try:
        r = bridge_call(pid, "report.snapshot.capture/v2", {"args": args}, timeout=timeout)
    except BridgeUnavailable as e:
        raise DesktopError(str(e)) from e
    data = r.get("payload")
    if not data:
        raise DesktopError("Desktop returned no snapshot image.")
    return PILImage.open(io.BytesIO(base64.b64decode(data.split(",")[-1]))).convert("RGB")


def snapshot_source(pid: int, page_id: str, region: tuple[float, float, float, float], width: int):
    """A frame source (no-argument function) for snapshots of region, about `width` pixels wide: Desktop's own
    snapshot size depends on its zoom, so the first frame is measured and the scale set from it (1 to 3)."""
    first = snapshot(pid, page_id, region, 1.0)
    scale = max(1.0, min(3.0, width / max(1, first.width)))
    state = {"first": first if scale == 1.0 else None}

    def grab():
        if state["first"] is not None:
            img, state["first"] = state["first"], None
            return img
        return snapshot(pid, page_id, region, scale)
    return grab


def shown_page(report: Optional[str] = None) -> Optional[str]:
    """Display name of the page Desktop shows, when a page tab seen earlier tells it cheaply (no tree walk); else
    None."""
    inst = find_instance(report)
    for (hwnd, name), tab in list(_TAB_CACHE.items()):
        if hwnd != inst["hwnd"]:
            continue
        try:
            if _is_selected_tab(tab):
                return tab.element_info.name
        except Exception:
            _TAB_CACHE.pop((hwnd, name), None)
    return None


def app_state(pid: int, timeout: float = 20) -> Optional[dict]:
    """{currentFilePath, hasUnsavedChanges} from the bridge, or None without one. hasUnsavedChanges misses
    changes made through the model engine (new measures etc.), so never treat False as 'nothing to lose'."""
    try:
        return bridge_call(pid, "application.state.get/v1", timeout=timeout)
    except DesktopError:
        return None


# ---------------------------------------------------------------- keeping the user's window in front

FOCUS_LOG: list = []   # (time, event) of the last focus-guard actions, for tests and doctor
_USER_WIN: dict = {}   # Desktop pid -> (the user's window, input tick when the last guard ended)


def _focus_log(event: str) -> None:
    FOCUS_LOG.append((round(time.time(), 2), event))
    del FOCUS_LOG[:-200]


class keep_user_focus:
    """While active, if Power BI Desktop (pid) takes the foreground from the window the user was in, hand it back.
    Never fights the user: if they click or type into Power BI themselves, it stops. If Windows refuses to hand the
    focus back, Power BI is minimized for a moment (that activates the user's window) and restored behind it."""

    def __init__(self, pid: int, hwnd: Optional[int] = None, user_win: Optional[int] = None):
        self.pid, self.hwnd, self.user_win = pid, hwnd, user_win
        self._stop = False
        self._thread = None
        self.returned = 0

    def _pid_of(self, h) -> int:
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(p))
        return p.value

    def _mine(self, h) -> bool:
        """h belongs to Power BI Desktop: its process, or a window inside/owned by Desktop's window (the report
        canvas is a web view, 'Chrome Legacy Window', that can run in another process)."""
        if not h:
            return False
        if self._pid_of(h) == self.pid:
            return True
        for flag in (2, 3):   # GA_ROOT, GA_ROOTOWNER
            root = user32.GetAncestor(h, flag)
            if root and (root == self.hwnd or self._pid_of(root) == self.pid):
                return True
        return False

    @staticmethod
    def _user_chose() -> bool:
        """A mouse button or Alt/Win held right now: Power BI came to the front because the user clicked it (window
        or taskbar) or switched to it. Anything else is Power BI taking the focus by itself."""
        ks = user32.GetAsyncKeyState
        return any(ks(vk) & 0x8000 for vk in (0x01, 0x02, 0x12, 0x5B, 0x5C))

    @staticmethod
    def _last_input_tick() -> int:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        li = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        user32.GetLastInputInfo(ctypes.byref(li))
        return li.dwTime

    def _give_back(self, user_win: int) -> bool:
        """Never waits on Power BI (it can be busy for many seconds while loading): no thread attaching, async moves."""
        ok = bool(user32.SetForegroundWindow(user_win))
        if not ok or self._mine(user32.GetForegroundWindow()):
            user32.SwitchToThisWindow(user_win, True)
            time.sleep(0.08)
            ok = not self._mine(user32.GetForegroundWindow())
        if ok and self.hwnd:
            user32.SetWindowPos(self.hwnd, 1, 0, 0, 0, 0, 0x0013 | 0x4000)   # bottom, no activation, async
        return ok

    def _step_aside(self, fg: int) -> bool:
        """Minimize the Power BI window in front (Windows then activates the window below it, normally the user's),
        then show it again without activating it, at the bottom of the stack."""
        target = self.hwnd if (self.hwnd and user32.IsWindow(self.hwnd)) else fg
        user32.ShowWindowAsync(target, 6)   # SW_MINIMIZE
        time.sleep(0.3)
        user32.ShowWindowAsync(target, 4)   # SW_SHOWNOACTIVATE (a minimized window does not render)
        user32.SetWindowPos(target, 1, 0, 0, 0, 0, 0x0013 | 0x4000)
        time.sleep(0.1)
        return not self._mine(user32.GetForegroundWindow())

    def _run(self):
        try:
            _focus_log(f"guard on (pid {self.pid})")
            self._watch()
        except Exception as e:   # noqa: BLE001
            _focus_log(f"guard error: {type(e).__name__}: {e}")
        finally:
            _focus_log(f"guard off (pid {self.pid})")

    def _watch(self):
        user_win = self.user_win or user32.GetForegroundWindow()
        if user_win and self._mine(user_win):
            # Power BI is already in front. If the bridge put it there (no keyboard/mouse input since the last step
            # ended), the user's window is still the one to protect; otherwise the user chose Power BI.
            rec = _USER_WIN.get(self.pid)
            if rec and user32.IsWindow(rec[0]) and self._last_input_tick() == rec[1]:
                user_win = rec[0]
                _focus_log("Power BI was left in front by the bridge: giving focus back")
            else:
                _focus_log("user is in Power BI itself: nothing to protect")
                return
        if not user_win:
            return
        failures = 0
        prev = user32.GetForegroundWindow()
        while not self._stop:
            h = user32.GetForegroundWindow()
            if h and self._mine(h):
                if h != prev and failures == 0 and self._user_chose():
                    _focus_log("user switched to Power BI: guard off")
                    self.user_win = user_win
                    return
                if user32.IsWindow(user_win) and self._give_back(user_win):
                    failures = 0
                    self.returned += 1
                    _focus_log("gave focus back")
                else:
                    failures += 1
                    if failures in (5, 20, 60) and self._step_aside(h):
                        failures = 0
                        self.returned += 1
                        _focus_log("stepped aside (minimize/restore)")
                    time.sleep(0.1 if failures < 20 else 1.0)
            elif h and not self._mine(h):
                user_win = h   # follow the user's own switching
            prev = h
            time.sleep(0.03)
        self.user_win = user_win

    def __enter__(self):
        if IS_WIN and self.pid and not os.environ.get("PBI_BRIDGE_NO_FOCUS_GUARD"):
            import threading
            if not self.user_win:
                self.user_win = user32.GetForegroundWindow()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc):
        time.sleep(0.3)   # a late activation right at the end of the step
        self._stop = True
        if self._thread:
            self._thread.join(2.0)
            if self.user_win and not self._mine(self.user_win):
                _USER_WIN[self.pid] = (self.user_win, self._last_input_tick())
            # one last check: Power BI must not be left in front of the user's window
            h = user32.GetForegroundWindow()
            uw = self.user_win
            if (h and self._mine(h) and uw and user32.IsWindow(uw) and not self._mine(uw)
                    and not self._user_chose()):
                if not self._give_back(uw):
                    self._step_aside(h)
                _focus_log("gave focus back at the end")
        return False


def _show_without_focus(hwnd: int) -> None:
    """Make sure the window renders (not minimized) at a sensible size, without bringing it to the front."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 4)   # SW_SHOWNOACTIVATE
        time.sleep(0.5)
    left, top, right, bottom = _work_area(hwnd)
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    small = (r.right - r.left) < (right - left) * 0.7 or (r.bottom - r.top) < (bottom - top) * 0.7
    off = r.left < left - 20 or r.top < top - 20 or r.right > right + 20 or r.bottom > bottom + 20
    if not user32.IsZoomed(hwnd) and (small or off):
        user32.SetWindowPos(hwnd, 0, left, top, right - left, bottom - top, 0x0004 | 0x0010)   # NOZORDER|NOACTIVATE
        time.sleep(0.4)


def _focus(hwnd: int) -> None:
    _step("bringing Desktop to the front")
    user32.ShowWindow(hwnd, 9)   # SW_RESTORE
    # A restored window can sit half off-screen (e.g. after a monitor change); pull it back first.
    left, top, right, bottom = _work_area(hwnd)
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    if r.left < left - 20 or r.top < top - 20 or r.right > right + 20 or r.bottom > bottom + 20:
        user32.SetWindowPos(hwnd, 0, left, top, right - left, bottom - top, 0x0004 | 0x0040)  # NOZORDER|SHOWWINDOW
    user32.ShowWindow(hwnd, 3)   # SW_MAXIMIZE
    # Windows only lets the foreground app hand over focus; an Alt tap gets around that.
    user32.keybd_event(0x12, 0, 0, 0)
    user32.SetForegroundWindow(hwnd)
    user32.keybd_event(0x12, 0, 2, 0)
    time.sleep(0.6)
    if not user32.IsZoomed(hwnd):   # maximize refused: size it to the work area instead
        user32.SetWindowPos(hwnd, 0, left, top, right - left, bottom - top, 0x0004 | 0x0040)
        time.sleep(0.3)


def _pbidesktop_exe() -> Optional[str]:
    """PBIDesktop.exe of the MSI install (the Store version is started through the file association instead)."""
    cands = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft Power BI Desktop" / "bin" / "PBIDesktop.exe"]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\PBIDesktop.exe") as k:
            cands.insert(0, Path(winreg.QueryValue(k, None)))
    except OSError:
        pass
    return next((str(c) for c in cands if c.is_file()), None)


def _launch(p: Path) -> None:
    """Start Desktop for this file without taking the foreground, outside this program's job (so it stays open
    when the AI app restarts the bridge)."""
    import subprocess
    exe = _pbidesktop_exe()
    if not exe:
        os.startfile(str(p))
        return
    si = subprocess.STARTUPINFO()
    si.dwFlags = subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 4   # SW_SHOWNOACTIVATE
    kw = dict(startupinfo=si, cwd=str(Path.home()), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    for flags in (0x01000000 | 0x00000200, 0x00000200):   # CREATE_BREAKAWAY_FROM_JOB | CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen([exe, str(p)], creationflags=flags, **kw)
            return
        except OSError:
            continue
    os.startfile(str(p))


def _opened_it(inst: dict, p: Path, already: set[int]) -> bool:
    """Is this the window that just opened file p, and not another report with the same name?"""
    path = open_file(inst, 2.0)
    if path:
        return same_file(path, p)
    start = started_with(inst["pid"])
    return same_file(start, p) if start else inst["pid"] not in already


def open_report(pbip: str, timeout: int = 300) -> dict:
    """Open a report in Desktop behind the user's windows and wait until its canvas shows visuals."""
    _step("opening the report")
    _require_win()
    p = Path(pbip)
    if not p.is_file():
        raise DesktopError(f"File not found: {p}")
    if p.suffix.lower() == ".pbix":
        raise DesktopError(PBIX_GUIDE)
    try:
        inst = instance_for(p)
        if inst and inst["port"] and inst["hwnd"]:   # never a second window of the same file
            return {**inst, "bridge": bridge_available(inst["pid"])}
        launch = inst is None
    except StillOpening:
        launch = False
    name = p.stem
    already = {i["pid"] for i in list_instances()}
    user_win = user32.GetForegroundWindow()   # the window to keep in front while Desktop starts
    if launch:
        _launch(p)
    deadline = time.time() + timeout
    guard = None
    try:
        while time.time() < deadline:
            time.sleep(0.5 if guard is None else 1)
            for i in list_instances():
                if guard is None and i["pid"] not in already:
                    # guard from the first moment: the splash screen is what grabs the foreground
                    guard = keep_user_focus(i["pid"], i["hwnd"], user_win=user_win).__enter__()
                if i["report"].lower() == name.lower() and i["port"] and i["hwnd"] and _opened_it(i, p, already):
                    if guard is not None:
                        guard.hwnd = i["hwnd"]
                    _show_without_focus(i["hwnd"])
                    # ready when the report canvas has visual containers (instead of a fixed pause)
                    ready_by = min(deadline, time.time() + 45)
                    while time.time() < ready_by:
                        try:
                            if canvas(ref(i)).get("visuals"):
                                break
                        except Exception:
                            pass
                        time.sleep(1)
                    i["bridge"] = bridge_available(i["pid"])
                    return i
    finally:
        if guard:
            guard.__exit__(None, None, None)
    raise DesktopError(f"Timed out waiting for {name} to open in Power BI Desktop ({timeout}s).")


PBIX_GUIDE = ("This is a .pbix file. Report tools edit Power BI Project files. In Power BI Desktop: "
              "1) File > Options > Preview features: tick 'Power BI Project (.pbip) save option' and 'Store reports "
              "using enhanced metadata format (PBIR)' if they are listed; 2) File > Save as > Save as type 'Power BI "
              "project files (*.pbip)'. Then use the .pbip file. Model and DAX tools work on a .pbix as it is.")


def _project_mtime(folder: Path) -> float:
    """Newest modified time of the project's definition files (what a Desktop save writes)."""
    newest = 0.0
    for sub in list(folder.glob("*.Report")) + list(folder.glob("*.SemanticModel")):
        for f in sub.rglob("*"):
            if any(part.startswith(".bridge") for part in f.parts):
                continue
            try:
                if f.is_file():
                    newest = max(newest, f.stat().st_mtime)
            except OSError:
                continue
    return newest


def _title_save_button(hwnd: int):
    """The window's own (title-bar) Save button: the visible one. Desktop also has hidden Save buttons that do
    nothing when invoked."""
    from pywinauto import Desktop
    w = Desktop(backend="uia").window(handle=hwnd)
    top = w.rectangle().top
    for b in w.descendants(control_type="Button"):
        try:
            r = b.rectangle()
            if label_match(b, "save") and r.width() > 0 and r.top < top + 70 and b.is_visible():
                return b
        except Exception:
            continue
    return None


# Set by server.py. NOT_IN_FILES(instance, .pbip path) -> measures that differ between the open model and its saved
# files (None: cannot tell). TOUCH_MODEL(instance): make Desktop see unsaved changes.
NOT_IN_FILES = None
TOUCH_MODEL = None


def save(report: Optional[str] = None, project_dir: Optional[str] = None, timeout: float = 30.0) -> dict:
    """Save in Desktop, and check that the model's latest measures reached the files. Desktop takes in model changes
    with a delay, so a save right after several of them can miss the last ones: then it is saved once more. What is
    still missing comes back as notSaved (verified is False)."""
    r = _save_once(report, project_dir, timeout)
    missing = _not_in_files(r)
    if not missing:
        return r
    if TOUCH_MODEL is not None:
        TOUCH_MODEL(r)
    r = {**_save_once(ref(r), project_dir, timeout), "savedTwice": True}
    missing = _not_in_files(r)
    if missing:
        r.update(verified=False, notSaved=missing[:20], note="Desktop saved, but its files do not have the latest "
                 f"version of {len(missing)} measure(s) yet (see notSaved). Save again before closing the report.")
    return r


def _not_in_files(inst: dict, wait: float = 4.0) -> list[str]:
    """Measures the files lack, after giving Desktop a moment to finish writing them."""
    if NOT_IN_FILES is None or not inst.get("port"):
        return []
    path = (app_state(inst["pid"]) or {}).get("currentFilePath")
    if not path or not str(path).lower().endswith(".pbip"):
        return []
    end = time.time() + wait
    while True:
        missing = NOT_IN_FILES(inst, str(path))
        if not missing or time.time() > end:
            return missing or []
        time.sleep(1)


def _save_once(report: Optional[str], project_dir: Optional[str], timeout: float) -> dict:
    """Save in Desktop and confirm it: the project files must get newer on disk. Presses the title-bar Save button
    (no keyboard, no focus); falls back to Ctrl+S with focus. Raises SAVE_FAILED when nothing was written and
    Desktop still reports unsaved changes."""
    _step("saving in Desktop")
    _require_win()
    inst = find_instance(report)
    if not inst["hwnd"]:
        raise DesktopError("Window not found.")
    pid, hwnd = inst["pid"], inst["hwnd"]
    path = file_of(inst, 20)   # the folder to watch: this window's own, never one of a report with the same name
    folder = Path(path).parent if path else (Path(project_dir) if project_dir else None)
    if path and path.lower().endswith(".pbix"):
        folder = None
    before = _project_mtime(folder) if folder else 0.0

    def written(wait: float) -> bool:
        end = time.time() + wait
        while time.time() < end:
            time.sleep(0.5)
            _dismiss_dialogs(pid, prefer=("Save", "OK"), wait=0.1)
            if folder and _project_mtime(folder) > before:
                time.sleep(1.0)   # let Desktop finish writing every file
                return True
        return False

    method = None
    with keep_user_focus(pid, hwnd):
        btn = _title_save_button(hwnd)
        if btn is not None:
            try:
                btn.invoke()
                method = "save button"
            except Exception:
                method = None
        ok = written(timeout) if (method and folder) else False
    if not ok:
        if not folder and method:
            time.sleep(4)
            return {**inst, "saved": True, "verified": False, "method": method,
                    "note": "Saved with the Save button; could not confirm on disk (no project folder known)."}
        from pywinauto import keyboard
        _focus(hwnd)
        keyboard.send_keys("^s")
        method = "Ctrl+S"
        ok = written(timeout) if folder else (time.sleep(4) or False)
    if ok:
        return {**inst, "saved": True, "verified": True, "method": method}
    st2 = app_state(pid)
    if st2 is not None and st2.get("hasUnsavedChanges") is False:
        # Desktop writes nothing when nothing changed
        return {**inst, "saved": True, "verified": False, "method": method, "note": "Desktop had nothing to save."}
    if not folder:
        return {**inst, "saved": True, "verified": False, "method": method}
    raise DesktopError(f"SAVE_FAILED: Power BI Desktop did not write {inst['report']} to disk. A dialog may be "
                       f"waiting: {[w['title'] or w.get('buttons') for w in list_windows(ref(inst)) if not w['main']]}. "
                       "Answer it in Desktop, then save again.")


# Desktop windows (pid) whose files were reloaded in place since they opened. Desktop 2.161 loses its data-loading
# session with such a reload ("Could not find a PackageSession"): Refresh does nothing until the report is reopened.
# A small temp file remembers it too, for a bridge that was restarted (or a second one) while Desktop stayed open.
RELOADED: set[int] = set()


def _reload_mark(pid: int) -> Path:
    """Named after the process and its start time: a new Desktop that gets the same pid has no mark."""
    import tempfile
    import psutil
    return Path(tempfile.gettempdir()) / f"pbi-bridge-reloaded-{pid}-{int(psutil.Process(pid).create_time())}"


def mark_reloaded(pid: int) -> None:
    RELOADED.add(pid)
    try:
        for old in _reload_mark(pid).parent.glob("pbi-bridge-reloaded-*"):   # marks of closed Desktops
            if not _alive(int(old.name.split("-")[3])):
                old.unlink(missing_ok=True)
        _reload_mark(pid).touch()
    except Exception:
        pass


def was_reloaded(pid: int) -> bool:
    if pid in RELOADED:
        return True
    try:
        return _reload_mark(pid).exists()
    except Exception:
        return False


def _alive(pid: int) -> bool:
    import psutil
    return psutil.pid_exists(pid)


def reload_files(report: Optional[str] = None, model: bool = False, wait_canvas: float = 45.0) -> dict:
    """Load the project's files again in the open Desktop, without closing it (Desktop Bridge).
    model=False reloads the report only and keeps unsaved model changes; model=True also re-applies the model
    definition from disk and DROPS unsaved model changes."""
    _step("reloading the report files in Desktop")
    inst = find_instance(report)
    t = time.time()
    with keep_user_focus(inst["pid"], inst["hwnd"]):
        bridge_call(inst["pid"], "file.reload/v1", {"args": {"reloadModelDefinition": bool(model)}}, timeout=180)
        mark_reloaded(inst["pid"])
        app_state(inst["pid"])   # returns once Desktop accepts operations again
        end = time.time() + wait_canvas
        ready = False
        while time.time() < end:
            try:
                if canvas(ref(inst)).get("visuals"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.7)
    return {"reloaded": inst["report"], "model": bool(model), "seconds": round(time.time() - t, 1), "canvasReady": ready}


def _is_chrome_button(window, button) -> bool:
    """True for the main window's own title-bar buttons (quick-access Save, Close X, ...), which a dialog
    handler must never click: they look like dialog buttons by name."""
    # by position only: a real save prompt's Save button may share the AutomationId 'save', but sits lower down
    try:
        return button.rectangle().top < window.rectangle().top + 70
    except Exception:
        return False


def _invoke_title_close(hwnd: int) -> bool:
    """Press the window's own Close (X) button. Desktop sometimes ignores WM_CLOSE but always honours this."""
    from pywinauto import Desktop
    try:
        w = Desktop(backend="uia").window(handle=hwnd)
        top = w.rectangle().top
        for b in w.descendants(control_type="Button"):
            r = b.rectangle()
            if label_match(b, "close") and r.top < top + 70 and r.width() > 0:
                b.invoke()
                return True
    except Exception:
        pass
    return False


def _pick_main(wins: list) -> Optional[tuple]:
    """The report window among a Desktop process's windows: title ending ' - Power BI Desktop' (older versions),
    else the largest one (dialogs are smaller than the main window)."""
    if not wins:
        return None
    w = next((w for w in wins if w[2].endswith(TITLE_SUFFIX)), None)
    if w:
        return w

    def area(w):
        r = wintypes.RECT()
        user32.GetWindowRect(w[0], ctypes.byref(r))
        return (r.right - r.left) * (r.bottom - r.top)
    return max(wins, key=area)


def _uia_windows(pid: int) -> list:
    """UI Automation wrappers of the visible top-level windows of one process. The windows are listed with plain
    Windows calls and only those are asked through UI Automation: Desktop(backend='uia').windows(process=pid)
    asks about every window on the PC, and one unresponsive window anywhere (a closing Desktop, another app)
    blocks it. Windows that are not answering ('hung') are skipped."""
    from pywinauto import Desktop
    hwnds: list[int] = []
    if IS_WIN:
        def cb(hwnd, _lp):
            if user32.IsWindowVisible(hwnd):
                p = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                if p.value == pid and not user32.IsHungAppWindow(hwnd):
                    hwnds.append(int(hwnd))
            return True
        user32.EnumWindows(_EnumProc(cb), 0)
    out = []
    for h in hwnds:
        try:
            out.append(Desktop(backend="uia").window(handle=h).wrapper_object())
        except Exception:
            continue
    return out


def main_window(pid: int) -> Optional[int]:
    w = _pick_main(_windows({pid}))
    return w[0] if w else None


def _press(button) -> None:
    """Press a button through UI Automation (no mouse); real click only if that is refused."""
    try:
        button.invoke()
    except Exception:
        button.click_input()


def _dismiss_dialogs(pid: int, prefer: tuple[str, ...], wait: float = 3.0) -> Optional[str]:
    """Press the first matching button in any Power BI dialog (e.g. 'Save', "Don't save")."""

    deadline = time.time() + wait
    main = main_window(pid)
    while True:
        try:
            for w in _uia_windows(pid):
                # in the main window only buttons inside a dialog (a nested Window) count: never the ribbon, title
                # bar or report canvas
                areas = [w] if w.handle != main else w.descendants(control_type="Window")
                for name in prefer:
                    try:
                        btns = [b for a in areas for b in a.descendants(control_type="Button")
                                if label_match(b, name) and not _is_chrome_button(w, b)]
                    except Exception:
                        btns = []
                    if not btns:
                        continue
                    _press(btns[0])
                    return name
        except Exception:
            pass
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def _end(pid: int) -> None:
    """End a Desktop process and wait until it is gone: until then it is still listed as an open report, and opening
    the file again would find the window that is going away."""
    import psutil
    try:
        proc = psutil.Process(pid)
        proc.kill()
        proc.wait(timeout=20)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        raise DesktopError("Power BI Desktop is not ending. Wait a little and try again.") from None


def close_report(report: Optional[str] = None, save_first: bool = True, timeout: int = 90, force: bool = False) -> dict:
    """Close Desktop. save_first saves and CONFIRMS the save before closing (a failed save stops the close, so
    nothing is lost). save_first=False refuses when Desktop reports unsaved changes, unless force=True."""
    _step("closing Desktop")
    _require_win()
    import psutil

    inst = find_instance(report)
    if not inst["hwnd"]:
        raise DesktopError(f"{inst['report']} has no window yet (still starting?).")
    saved = None
    if save_first:
        saved = save(ref(inst))
        if saved.get("notSaved") and not force:
            raise DesktopError(f"SAVE_FAILED: {inst['report']} was not closed: {saved['note']} {saved['notSaved']}")
    elif not force:
        st = app_state(inst["pid"])
        if st and st.get("hasUnsavedChanges"):
            raise DesktopError(f"UNSAVED_CHANGES: {inst['report']} has unsaved changes. Close with save=True (keeps them), "
                               "or force=True to throw them away.")
    prefer = ("Save",) if save_first else ("Don't save", "Don't Save")
    if force and not save_first and user32.IsHungAppWindow(inst["hwnd"]):
        # a hung Desktop answers no window message or UI call (they would hang too): end it now
        _end(inst["pid"])
        return {"closed": inst["report"], "saved": False, "dialog": None, "forced": True,
                "note": "Desktop was not responding, so it was ended (its unsaved changes are lost)."}
    with keep_user_focus(inst["pid"], inst["hwnd"]):
        user32.PostMessageW(inst["hwnd"], 0x0010, 0, 0)   # WM_CLOSE
        clicked = _dismiss_dialogs(inst["pid"], prefer=prefer, wait=6)
        if psutil.pid_exists(inst["pid"]) and not clicked and not user32.IsHungAppWindow(inst["hwnd"]):
            # WM_CLOSE is sometimes ignored (e.g. after a save from the Quick Access bar): press the X button instead
            if _invoke_title_close(inst["hwnd"]):
                clicked = _dismiss_dialogs(inst["pid"], prefer=prefer, wait=6)
        deadline = time.time() + timeout
        next_check = time.time() + 5
        while time.time() < deadline:
            if not psutil.pid_exists(inst["pid"]):
                return {"closed": inst["report"], "saved": bool(saved), "saveVerified": bool(saved and saved.get("verified")),
                        "dialog": clicked}
            if time.time() > next_check:   # a late "save changes?" prompt
                clicked = _dismiss_dialogs(inst["pid"], prefer=prefer, wait=1) or clicked
                next_check = time.time() + 5
            time.sleep(1)
    if force:
        _end(inst["pid"])
        return {"closed": inst["report"], "saved": bool(saved), "dialog": clicked, "forced": True}
    try:
        waiting = [f"{w['title'] or 'dialog'} {w.get('buttons', [])}" for w in list_windows(ref(inst)) if not w["main"]]
    except Exception:
        waiting = []
    raise DesktopError(f"{inst['report']} did not close within {timeout}s. Dialogs open: {waiting or 'none found'}. "
                       "Answer it in Desktop, or call close_report(force=True).")


POPUP_BUTTONS = ("Close", "Not now", "Maybe later", "Skip", "Got it", "Dismiss", "No thanks", "Remind me later")


def dismiss_popups(report: Optional[str] = None) -> list[str]:
    """Close sign-in / what's-new / Copilot prompts: any extra window of the process with a harmless button.
    Never touches a window that offers Save / Don't save."""
    _require_win()

    inst = find_instance(report)
    clicked = []
    for w in _uia_windows(inst["pid"]):
        try:
            if w.handle == inst["hwnd"]:
                continue
            btns = w.descendants(control_type="Button")
            names = [b.window_text().strip() for b in btns]
            if any(n.lower() in labels("save") | labels("don't save") for n in names):
                continue
            for want in POPUP_BUTTONS:
                hit = [b for b in btns if label_match(b, want)]
                if hit:
                    _press(hit[0])
                    clicked.append(f"{w.window_text() or 'popup'}: {want}")
                    time.sleep(0.5)
                    break
        except Exception:
            continue
    return clicked


def list_windows(report: Optional[str] = None) -> list[dict]:
    """Every window of the Power BI Desktop process with its title, buttons and the first lines of text.
    Shows dialogs hidden behind the main window (sign-in, privacy levels, file recovery, errors)."""
    _require_win()

    inst = find_instance(report)
    out = []
    for w in _uia_windows(inst["pid"]):
        try:
            main = w.handle == inst["hwnd"]
            item = {"title": w.window_text(), "main": main, "visible": bool(user32.IsWindowVisible(w.handle))}
            if not main:
                item["buttons"] = [b.window_text().strip() for b in w.descendants(control_type="Button") if b.window_text().strip()][:15]
                item["text"] = [t.window_text().strip() for t in w.descendants(control_type="Text") if t.window_text().strip()][:8]
            else:
                # dialogs Desktop draws inside its own window (e.g. "apply changes" bar, error banners)
                bars = []
                for t in w.descendants(control_type="Text"):
                    tx = (t.window_text() or "").strip()
                    if any(k in tx.lower() for k in ("pending changes", "apply changes", "error", "couldn't", "credentials",
                                                     "privacy", "sign in", "unable")):
                        bars.append(tx[:200])
                if bars:
                    item["notices"] = bars[:8]
            out.append(item)
        except Exception:
            continue
    return out


def _user_settings_zips() -> list[Path]:
    """Desktop's user settings (its Recent list lives in there): MSI and Microsoft Store installs."""
    out = [Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Power BI Desktop" / "User.zip",
           Path.home() / "Microsoft" / "Power BI Desktop Store App" / "User.zip"]
    return [p for p in out if p.is_file()]


def forget_recent(paths: Optional[list] = None, missing: bool = False, gone_like: Optional[list] = None) -> list[str]:
    """Take files off Power BI Desktop's Recent list: the given paths; (missing=True) every listed file that no
    longer exists; (gone_like) listed files that no longer exist and whose path contains one of these texts (the
    bridge's own temp copies, e.g. 'pbi-bridge-compat-'; clicking one shows 'Required artifact is missing').
    Pinned entries are kept. Only while no Desktop is running: Desktop rewrites the list when it exits.
    Returns the removed paths."""
    import html
    import json
    import re
    import zipfile
    if _desktop_procs():
        return []
    drop = {os.path.normcase(os.path.abspath(str(p))) for p in (paths or [])}
    removed: list[str] = []
    for zpath in _user_settings_zips():
        with zipfile.ZipFile(zpath) as z:
            members = [(i, z.read(i.filename)) for i in z.infolist()]
        changed = False
        out_members = []
        for info, data in members:
            if info.filename.replace("\\", "/").lower() == "userinterface/settings.xml":
                text = data.decode("utf-8-sig")
                m = re.search(r'(<Entry Type="FileHistory" Value="s)(.*?)(" />)', text)
                if m:
                    items = json.loads(html.unescape(m.group(2)))
                    keep = []
                    for it in items:
                        p = str(it.get("filePath") or "")
                        absent = bool(p) and not it.get("pinned") and not os.path.exists(p)
                        gone = os.path.normcase(os.path.abspath(p)) in drop or (absent and (
                            missing or any(g.lower() in p.lower() for g in (gone_like or []))))
                        (removed.append(p) if gone else keep.append(it))
                    if len(keep) != len(items):
                        value = _history_value(keep)
                        text = text[:m.start(2)] + value + text[m.end(2):]
                        bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
                        data = bom + text.encode("utf-8")
                        changed = True
            out_members.append((info, data))
        if changed:
            tmp = zpath.with_name(zpath.name + ".bridge-tmp")
            with zipfile.ZipFile(tmp, "w") as z:
                for info, data in out_members:
                    z.writestr(info, data, compress_type=info.compress_type)
            os.replace(tmp, zpath)
    return removed


def _history_value(items: list) -> str:
    """The FileHistory list as Desktop writes it: .NET JSON (dates as \\/Date(ms)\\/), XML-escaped."""
    import html
    import json
    import re
    text = json.dumps(items, separators=(",", ":"), ensure_ascii=False)
    text = re.sub(r'"/Date\((-?\d+)\)/"', r'"\\/Date(\1)\\/"', text)
    return html.escape(text, quote=False).replace('"', "&quot;")


def _desktop_procs() -> list:
    import psutil
    out = []
    for p in psutil.process_iter(["name"]):
        if (p.info.get("name") or "").lower() == "pbidesktop.exe":
            out.append(p)
    return out


def _blank(inst: dict) -> bool:
    if started_with(inst["pid"]):
        return False
    if not bridge_available(inst["pid"]):
        return True
    st = app_state(inst["pid"], timeout=5)
    return st is not None and not st.get("currentFilePath") and not st.get("hasUnsavedChanges")


def cleanup_instances(close_untitled: bool = True) -> dict:
    """Close blank 'Untitled' Desktop windows and report duplicate windows of one report. A window that is opening a
    file is called 'Untitled' too, and a new report can have work in it: both stay open."""
    _require_win()
    inst = list_instances()
    closed = []
    if close_untitled:
        for i in inst:
            if i["report"].lower() == "untitled" and i["hwnd"] and _blank(i):
                try:
                    close_report(ref(i), save_first=False, timeout=30, force=True)
                    closed.append(i["pid"])
                except DesktopError:
                    pass
    names = [i["report"].lower() for i in inst if i["pid"] not in closed]
    twice = [i for i in inst if i["pid"] not in closed and i["report"].lower() not in LOADING and names.count(i["report"].lower()) > 1]
    files = [(i["report"].lower(), os.path.normcase(os.path.realpath(f)) if (f := file_of(i, 2.0)) else None) for i in twice]
    dupes = sorted({n for n, f in files if files.count((n, f)) > 1})   # two reports that share a name are no duplicates
    return {"closedUntitled": closed, "duplicates": dupes,
            "open": [{"report": i["report"], "port": i["port"], "pid": i["pid"]} for i in list_instances()]}


# ---------------------------------------------------------------- report canvas (screen coordinates)

def _step(name: str) -> None:
    from . import lane
    lane.step(name)


def _drop_ui_caches() -> None:
    """UI elements found by a call that was given up belong to that call's thread: never reuse them."""
    _RV_CACHE.clear()
    _TAB_CACHE.clear()


_RV_CACHE: dict = {}   # Desktop window handle -> its report view pane (found once: the full search is slow)


def _cls(e) -> str:
    try:
        return e.element_info.class_name or ""
    except Exception:
        return ""


def _is_visual(e) -> bool:
    c = _cls(e)
    return c.startswith("visualContainer ") or c == "visualContainer"


def _walk(root, match, max_depth: int = 16, into_visuals: bool = False) -> list:
    """Elements under root for which match(e) is true, breadth first. Never looks inside the page canvas's
    visuals (unless into_visuals): animated visuals change their accessibility tree on every frame, and walking
    it can then take minutes."""
    out, level, depth = [], [root], 0
    while level and depth < max_depth:
        nxt = []
        for e in level:
            try:
                kids = e.children()
            except Exception:
                continue
            for c in kids:
                if match(c):
                    out.append(c)
                if into_visuals or not _is_visual(c):
                    nxt.append(c)
        level, depth = nxt, depth + 1
    return out


def _canvas_host(rv):
    hits = _walk(rv, lambda e: "visualContainerHost" in _cls(e), max_depth=20)
    return hits[0] if hits else None


def _has_canvas(p) -> bool:
    try:
        return _canvas_host(p) is not None
    except Exception:
        return False


def _report_panes(win, max_depth: int = 12) -> list:
    """Panes named reportView.html, searched through the window's frame only: the search never goes into page
    content (documents, visuals), whose accessibility tree can take minutes to walk while visuals animate."""
    out, level, depth = [], [win], 0
    while level and depth < max_depth:
        nxt = []
        for e in level:
            try:
                kids = e.children()
            except Exception:
                continue
            for c in kids:
                ct = c.element_info.control_type
                if ct == "Pane" and "reportView.html" in (c.element_info.name or ""):
                    out.append(c)
                elif ct in ("Pane", "Window", "Custom", "Tab", "TabItem", "Group") and ct != "Document":
                    nxt.append(c)
        level, depth = nxt, depth + 1
    return out


def _report_view(win, tries: int = 6):
    """The WebView2 pane hosting the report canvas. UIA can return a partial tree right after the window
    is focused or a page changes, so retry briefly."""
    _step("finding the report canvas (accessibility tree)")
    hwnd = win.handle
    cached = _RV_CACHE.get(hwnd)
    if cached is not None and _has_canvas(cached):
        return cached
    seen = []
    for _ in range(tries):
        try:
            panes = _report_panes(win)
        except Exception:
            panes = []
        best = [p for p in panes if (p.element_info.class_name or "") == "Chrome_WidgetWin_1"] or panes
        for p in best:
            if _has_canvas(p):
                _RV_CACHE[hwnd] = p
                return p
        seen = [(p.element_info.class_name, (p.element_info.name or "")[:60]) for p in panes]
        time.sleep(1.0)
    raise DesktopError(f"Report view not found (is Desktop on Report view with a page showing?). Panes: {seen[:4]}")


_HOST_RECTS: dict = {}   # (window, window rect, page) -> canvas rectangle seen there last time


def canvas(report: Optional[str] = None, focus: bool = False, rect_only_key: Optional[str] = None) -> dict:
    """Screen rectangle of the page canvas and of every visual container (physical pixels).
    focus=True brings Desktop to the front (only for real mouse clicks/hovers); otherwise it stays where it is.
    rect_only_key (the page id): the caller needs only the canvas rectangle; when it was seen before for this
    window, size and page, no accessibility call is made (those can take minutes while visuals animate after a
    cross-filter); 'visuals' then holds rectangles and labels but no elements."""
    _step("reading the page canvas")
    _require_win()
    from pywinauto import Desktop

    inst = find_instance(report)
    if focus:
        _focus(inst["hwnd"])
    else:
        _show_without_focus(inst["hwnd"])
    key = (inst["hwnd"], tuple(window_rect(inst["hwnd"])), rect_only_key) if rect_only_key else None
    if key in _HOST_RECTS:
        host_rect, boxes = _HOST_RECTS[key]
        return {"inst": inst, "rv": None, "host": host_rect, "visuals": [dict(v) for v in boxes], "cached": True}
    win = Desktop(backend="uia").window(handle=inst["hwnd"])
    rv = _report_view(win)
    host, visuals = _canvas_host(rv), []
    for e in (_walk(host, _is_visual, max_depth=4) if host is not None else []):
        r = e.rectangle()
        visuals.append({"label": (e.element_info.name or "").strip(), "rect": (r.left, r.top, r.right, r.bottom), "element": e})
    if host is None:
        raise DesktopError("Page canvas not found (is a report page showing?).")
    r = host.rectangle()
    if key:   # rectangles and labels only: the elements themselves go stale
        _HOST_RECTS[key] = ((r.left, r.top, r.right, r.bottom),
                            [{"label": v["label"], "rect": v["rect"]} for v in visuals])
    return {"inst": inst, "rv": rv, "host": (r.left, r.top, r.right, r.bottom), "visuals": visuals}


def page_rect_to_screen(cv: dict, page_w: float, page_h: float, x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
    l, t, r, b = cv["host"]
    sx, sy = (r - l) / page_w, (b - t) / page_h
    return int(l + x * sx), int(t + y * sy), int(l + (x + w) * sx), int(t + (y + h) * sy)


def match_container(cv: dict, rect: tuple[int, int, int, int]) -> Optional[dict]:
    """Visual container whose screen rectangle best overlaps rect."""
    def iou(a, b):
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        inter = ix * iy
        ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
        return inter / ua if ua else 0
    best = max(cv["visuals"], key=lambda v: iou(v["rect"], rect), default=None)
    return best if best and iou(best["rect"], rect) > 0.3 else None


def _unfocus_tab(rv) -> None:
    """Move keyboard focus from the page tab to the report canvas: a focused tab shows its name as a tooltip over
    the page as soon as Desktop comes to the front (it would end up in screenshots)."""
    try:
        host = _canvas_host(rv) or rv
        host.set_focus()
    except Exception:
        pass


def _is_selected_tab(e) -> bool:
    try:
        if e.is_selected():
            return True
    except Exception:
        pass
    return "selected" in (e.element_info.class_name or "").split()


_TAB_CACHE: dict = {}   # (Desktop window, page name) -> its page tab element


def show_page(p, page_id: str, report: Optional[str] = None, unfocus: bool = False) -> bool:
    """goto_page for a page of project p: also knows which tab it is by position, for when its name does not help."""
    ids = [x for x in p._pages_meta().get("pageOrder", []) if (p.pages_dir / x / "page.json").is_file()]
    place = (ids.index(page_id), len(ids)) if page_id in ids else None
    return goto_page(report or ref(need_instance(p.pbip)), p._page_display(page_id), unfocus=unfocus, place=place)


def _page_tabs(rv, kinds: tuple[str, ...] = ("TabItem",)) -> list:
    """The page tabs, left to right. The ribbon, the view switcher and the panes have tabs too ('Home', 'Table view',
    'Theme'), so page tabs are told apart by their class, else by the strip they sit in, else by their place under
    the page canvas."""
    found = _walk(rv, lambda e: e.element_info.control_type in kinds, max_depth=20)
    tabs = [e for e in found if "thumbnail-container" in _cls(e)]
    if not tabs:
        def in_strip(e) -> bool:
            try:
                return "carousel" in _cls(e.parent())
            except Exception:
                return False
        tabs = [e for e in found if in_strip(e)]
    if not tabs:
        host = _canvas_host(rv)
        if host is not None:
            box = host.rectangle()

            def below(e) -> bool:
                r = e.rectangle()
                return r.top >= box.bottom and r.width() > 0 and not (e.element_info.automation_id or "")
            tabs = [e for e in found if below(e)]
    return sorted(tabs, key=lambda e: e.rectangle().left)


def goto_page(report: Optional[str], display_name: str, unfocus: bool = False,
              place: Optional[tuple[int, int]] = None) -> bool:
    """Show the page with this name in Report view and confirm that Desktop shows it; raises DesktopError when it
    does not, so nothing is ever read from or clicked on another page. place: (position, number of pages) of the
    page, used when its name matches no tab or several.
    unfocus: then move keyboard focus to the canvas (only when Desktop is about to come to the front anyway, for a
    real click or hover: focusing can activate it)."""
    _step("switching page")
    _require_win()
    from pywinauto import Desktop

    inst = find_instance(report)
    want = plain(display_name)
    tab = _TAB_CACHE.get((inst["hwnd"], want))
    if tab is not None:
        try:
            if _is_selected_tab(tab):
                return True   # this page is showing: no tree walk (slow while visuals animate)
        except Exception:
            _TAB_CACHE.pop((inst["hwnd"], want), None)
    _show_without_focus(inst["hwnd"])
    with keep_user_focus(inst["pid"], inst["hwnd"]):
        rv = _report_view(Desktop(backend="uia").window(handle=inst["hwnd"]))
        tab, tabs = _find_page_tab(rv, want, place)
        if tab is None:
            raise DesktopError(f"PAGE_NOT_SHOWN: no tab for page {display_name!r} in Power BI Desktop. Tabs seen: "
                               f"{[t.element_info.name for t in tabs][:20]}")
        if _is_selected_tab(tab):
            return True   # already showing: selecting it again only gives the tab focus (and its tooltip)

        def real_click():
            _focus(inst["hwnd"])   # last resort: a real click needs the window in front
            tab.click_input()
        for how in (lambda: tab.select(), lambda: tab.invoke(), real_click):
            try:
                how()
            except Exception:
                continue
            time.sleep(1.5)
            if _shows(tab, tabs):
                if unfocus:
                    _unfocus_tab(rv)
                return True
    raise DesktopError(f"PAGE_NOT_SHOWN: Power BI Desktop did not switch to page {display_name!r}.")


def _find_page_tab(rv, want: str, place: Optional[tuple[int, int]]) -> tuple[Any, list]:
    """(the tab of the page, all page tabs). By name; by position when no tab or several have that name."""
    tabs = _page_tabs(rv) or _page_tabs(rv, ("ListItem", "Button"))
    named = [t for t in tabs if plain(t.element_info.name) == want]
    if not named:   # a hidden page (tooltip, drillthrough) has a word before its name: "Hidden Region details"
        named = [t for t in tabs if plain(t.element_info.name).endswith(" " + want)]
        named = named if len(named) == 1 else []
    if len(named) == 1:
        _TAB_CACHE[(rv_window(rv), want)] = named[0]
        return named[0], tabs
    if place and place[1] == len(tabs):
        return tabs[place[0]], tabs
    return (named[0] if named else None), tabs


def rv_window(rv) -> Optional[int]:
    """The Desktop window a report view pane belongs to."""
    return next((hwnd for hwnd, pane in _RV_CACHE.items() if pane is rv), None)


def _shows(tab, tabs: list) -> bool:
    """The tab is the selected one. When no tab at all says it is selected, Desktop no longer tells: assume it is."""
    for _ in range(4):
        if _is_selected_tab(tab):
            return True
        if not any(_is_selected_tab(t) for t in tabs):
            return True
        time.sleep(0.5)
    return False


def capture_window(hwnd: int):
    """Render the window itself (PrintWindow, PW_RENDERFULLCONTENT), so whatever is in front of it
    on screen can never end up in the picture. Returns (PIL image, window rect)."""
    from PIL import Image as PILImage
    l, t, r, b = window_rect(hwnd)
    w, h = r - l, b - t
    gdi32 = ctypes.WinDLL("gdi32")
    hdc_win = user32.GetWindowDC(hwnd)
    hdc = gdi32.CreateCompatibleDC(hdc_win)
    bmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old = gdi32.SelectObject(hdc, bmp)
    try:
        if not user32.PrintWindow(hwnd, hdc, 2):
            raise DesktopError("PrintWindow failed")

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]
        bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
        img = PILImage.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    finally:
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(hdc)
        user32.ReleaseDC(hwnd, hdc_win)
    return img, (l, t, r, b)


def _grab(bbox, hwnd: int):
    """Screen-coordinate bbox, taken from the window's own rendering (never from the screen)."""
    img, (l, t, r, b) = capture_window(hwnd)
    x0, y0 = max(bbox[0], l) - l, max(bbox[1], t) - t
    x1, y1 = min(bbox[2], r) - l, min(bbox[3], b) - t
    return img.crop((x0, y0, x1, y1))


def _png(img, max_width: int) -> bytes:
    if img.width > max_width:
        img = img.resize((max_width, int(img.height * max_width / img.width)))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def wait_stable(bbox, hwnd: int, timeout: float = 8.0, interval: float = 0.4):
    """Grab until two frames in a row are (nearly) identical, so animations and loading spinners have settled."""
    return stable_frames(lambda: _grab(bbox, hwnd), timeout, interval)


def stable_frames(grab, timeout: float = 8.0, interval: float = 0.4, first=None):
    """Frames from grab() until two in a row are (nearly) identical. Returns (last frame, settled)."""
    from PIL import ImageChops

    prev = first if first is not None else grab()
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(interval)
        cur = grab()
        if cur.size == prev.size:
            diff = ImageChops.difference(prev.convert("L").resize((240, 135)), cur.convert("L").resize((240, 135)))
            if sum(1 for px in diff.getdata() if px > 12) < 8:
                return cur, True
        prev = cur
    return prev, False


def _changed_px(a, b, threshold: int = 12) -> int:
    from PIL import ImageChops
    return sum(1 for px in ImageChops.difference(a, b).getdata() if px > threshold)


# Visuals seen never to stop moving (an endless animation), per Desktop window: the next screenshot doesn't wait
# for them again (it still says they move). A visual drops off the list once it is seen standing still.
_RESTLESS: dict[int, set[str]] = {}


def wait_settled(bbox, hwnd: int, containers: list[dict], timeout: float = 10.0, interval: float = 0.25,
                 grace: float = 2.5, grab=None):
    """Wait per visual: each container is watched on its own and counts as settled after two quiet frames in a row.
    Returns as soon as all have settled. A visual that keeps moving while everything else has settled is not waited
    for longer than `grace`: it is reported in stillMoving (an endless animation is a finding, not a reason to stall).
    Returns (image of bbox, {'settled', 'seconds', 'stillMoving': [labels]}).
    grab: frames of bbox from another source (Desktop's snapshots), at any scale; default a window capture."""
    t0 = time.time()
    own_grab = grab is None
    grab = grab or (lambda: _grab(bbox, hwnd))
    prev = grab()
    k = prev.width / max(1, bbox[2] - bbox[0])   # image pixels per screen pixel
    regions = []
    for c in containers:
        l, t, r, b = c["rect"]
        x0, y0, x1, y1 = max(l, bbox[0]), max(t, bbox[1]), min(r, bbox[2]), min(b, bbox[3])
        if x1 - x0 > 8 and y1 - y0 > 8:
            regions.append({"label": (c.get("label") or "").split(" . ")[0][:60] or "(untitled visual)",
                            "box": tuple(int(v * k) for v in (x0 - bbox[0], y0 - bbox[1], x1 - bbox[0],
                                                               y1 - bbox[1]))})
    if not regions:
        img, ok = stable_frames(grab, timeout, first=prev)
        return img, {"settled": ok, "seconds": round(time.time() - t0, 1), "stillMoving": []}

    def small(img, box):
        w, h = box[2] - box[0], box[3] - box[1]
        return img.crop(box).convert("L").resize((max(8, min(120, w // 4)), max(8, min(80, h // 4))))

    # each frame source keeps its own list: a window behind others repaints idle animations less often than
    # Desktop's own snapshots, so what one source saw moving must not clear what the other saw
    restless = _RESTLESS.setdefault(hwnd if own_grab else -hwnd, set())
    known = {i for i, rg in enumerate(regions) if rg["label"] in restless}

    def finish(img, moving_idx: list[int], settled: bool):
        for i, rg in enumerate(regions):
            if i in moving_idx:
                restless.add(rg["label"])
            else:
                restless.discard(rg["label"])
        labels = [regions[i]["label"] for i in moving_idx]
        return img, {"settled": settled, "seconds": round(time.time() - t0, 1), "stillMoving": labels}

    quiet = {i: 0 for i in range(len(regions))}
    settled_at: dict[int, float] = {}
    deadline = t0 + timeout
    while time.time() < deadline:
        time.sleep(interval)
        cur = grab()
        if cur.size != prev.size:
            prev = cur
            continue
        for i, rg in enumerate(regions):
            a, b = small(prev, rg["box"]), small(cur, rg["box"])
            if _changed_px(a, b) <= max(2, a.width * a.height // 400):
                quiet[i] += 1
                if quiet[i] >= 2 and i not in settled_at:
                    settled_at[i] = time.time()
            else:
                quiet[i] = 0
                settled_at.pop(i, None)
        prev = cur
        moving = [i for i in range(len(regions)) if i not in settled_at]
        if not moving:
            return finish(cur, [], True)
        if set(moving) <= known and time.time() - t0 > 1.0:
            # only visuals already known to animate forever are moving: don't wait for them again
            return finish(cur, moving, False)
        last_settle = max(settled_at.values(), default=t0)
        if len(moving) < len(regions) and time.time() - max(last_settle, t0 + 1.0) > grace:
            return finish(cur, moving, False)
    return finish(prev, [i for i in range(len(regions)) if i not in settled_at], False)


def screenshot_canvas(cv: dict, max_width: int = 1600, timeout: float = 10.0) -> tuple[bytes, dict]:
    """The page canvas, once every visual on it has settled (or the ones that never settle are known)."""
    img, info = wait_settled(cv["host"], cv["inst"]["hwnd"], cv.get("visuals", []), timeout)
    return _png(img, max_width), info


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def changed_boxes(area, before_pair, after, threshold: int = 28, cell: int = 4,
                  thin: bool = False, since=None) -> list[tuple[int, int, int, int]]:
    """Screen boxes of what appeared between before_pair (two frames taken a moment apart, BEFORE an action) and
    after, one box per separate region; pixels that were already changing on their own (animations) are left out.
    thin: keep lines one pixel wide, such as the outline of a tooltip. since: a later frame to compare after with."""
    from PIL import Image, ImageChops, ImageFilter
    b1, b2 = (x.convert("L") for x in before_pair)
    a = after.convert("L")
    if not (b1.size == b2.size == a.size):
        return []
    cut = (lambda v: 255 if v > threshold else 0)
    # everything within 7 pixels of a moving one (the same as MaxFilter(15), which takes seconds on a whole window)
    moving = ImageChops.difference(b1, b2).point(cut).filter(ImageFilter.BoxBlur(7)).point(lambda v: 255 if v else 0)
    start = b2 if since is None else since.convert("L")
    new = ImageChops.subtract(ImageChops.difference(start, a).point(cut), moving)
    if not thin:
        new = new.filter(ImageFilter.MinFilter(3))
    if not new.getbbox():
        return []
    w, h = max(1, new.width // cell), max(1, new.height // cell)
    small = new.resize((w, h), Image.Resampling.BOX).point(lambda v: 255 if v > 0 else 0)
    px, seen, boxes = small.load(), set(), []
    for y0 in range(h):
        for x0 in range(w):
            if px[x0, y0] == 0 or (x0, y0) in seen:
                continue
            stack, box = [(x0, y0)], [x0, y0, x0, y0]
            seen.add((x0, y0))
            while stack:
                cx, cy = stack.pop()
                box = [min(box[0], cx), min(box[1], cy), max(box[2], cx), max(box[3], cy)]
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < w and 0 <= ny < h and px[nx, ny] and (nx, ny) not in seen:
                        seen.add((nx, ny))
                        stack.append((nx, ny))
            boxes.append((area[0] + box[0] * cell, area[1] + box[1] * cell,
                          area[0] + (box[2] + 1) * cell, area[1] + (box[3] + 1) * cell))
    return boxes


def tooltip_box(area, visual, before_pair, after) -> list[int]:
    """The visual's box, grown by what a hover made appear on it. A tooltip page is mostly empty and can be larger
    than the visual: its outline touches the visual and leads to the rest."""
    box, left = list(visual), changed_boxes(area, before_pair, after, thin=True)
    while True:
        near = [c for c in left if c[0] <= box[2] + 8 and c[2] >= box[0] - 8 and c[1] <= box[3] + 8 and c[3] >= box[1] - 8]
        if not near:
            return box
        left = [c for c in left if c not in near]
        for c in near:
            box = [min(box[0], c[0]), min(box[1], c[1]), max(box[2], c[2]), max(box[3], c[3])]


def tooltip_loading(area, before_pair, frame) -> bool:
    """True while a tooltip page is still loading: Power BI shows it blurred, without values, so nothing in it has a
    sharp edge (any finished text has thousands)."""
    from PIL import ImageChops
    new = [c for c in changed_boxes(area, before_pair, frame, thin=True) if c[2] - c[0] >= 120 and c[3] - c[1] >= 80]
    if not new:
        return False
    l, t, r, b = max(new, key=lambda c: (c[2] - c[0]) * (c[3] - c[1]))
    inside = crop_to(frame, area, (l + 24, t + 24, r - 24, b - 24)).convert("L")   # without its outline
    w, h = inside.size
    return ImageChops.difference(inside.crop((1, 0, w, h)), inside.crop((0, 0, w - 1, h))).getextrema()[1] < 60


def settled_tooltip(grab, area, visual, before_pair, timeout: float = 5.0, interval: float = 0.35, loading: float = 20.0):
    """(frame, box, complete) once a hover's tooltip is there: a tooltip page fades in, first blurred and without its
    values. The box is measured on the very frame that is returned. Visuals that never stop moving end the wait at
    timeout, a tooltip that keeps loading at `loading` seconds (complete is False then)."""
    start, last, box, quiet = time.time(), None, None, 0
    while True:
        frame = grab()
        now = tooltip_box(area, visual, before_pair, frame)
        if last is not None:
            # what still changes, apart from what moved before the hover
            busy = [c for c in changed_boxes(area, before_pair, frame, since=last)
                    if c[0] < now[2] and c[2] > now[0] and c[1] < now[3] and c[3] > now[1]]
            same = all(abs(x - y) <= 8 for x, y in zip(now, box))
            quiet = quiet + 1 if same and not busy else 0
        last, box = frame, now
        waited = time.time() - start
        if quiet >= 3 or waited > timeout:
            unfinished = tooltip_loading(area, before_pair, frame)
            if not unfinished or waited > loading:
                return frame, box, not unfinished
        time.sleep(interval)


def crop_to(frame, area, box):
    """The part of frame (a picture of area) that shows box; both in screen coordinates."""
    return frame.crop((max(0, box[0] - area[0]), max(0, box[1] - area[1]),
                       min(frame.width, box[2] - area[0]), min(frame.height, box[3] - area[1])))


def with_margin(box, page, m: int = 16) -> tuple[int, int, int, int]:
    """The box with some page around it. The margin ends at the edge of the page; the box itself may go past it."""
    return (max(min(page[0], box[0]), box[0] - m), max(min(page[1], box[1]), box[1] - m),
            min(max(page[2], box[2]), box[2] + m), min(max(page[3], box[3]), box[3] + m))


def screenshot_region(bbox, hwnd: int, max_width: int = 1600, stable: bool = True, timeout: float = 8.0) -> tuple[bytes, bool]:
    if stable:
        img, ok = wait_stable(bbox, hwnd, timeout)
    else:
        img, ok = _grab(bbox, hwnd), True
    return _png(img, max_width), ok


def record_gif(bbox, hwnd: int, path: Path, seconds: float = 4.0, fps: int = 8, max_width: int = 900) -> dict:
    frames = []
    step = 1.0 / max(1, fps)
    end = time.time() + seconds
    while time.time() < end:
        t0 = time.time()
        img = _grab(bbox, hwnd)
        if img.width > max_width:
            img = img.resize((max_width, int(img.height * max_width / img.width)))
        frames.append(img.convert("P", palette=1, colors=128))   # 1 = ADAPTIVE
        time.sleep(max(0.0, step - (time.time() - t0)))
    path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=int(1000 / max(1, fps)), loop=0, optimize=True)
    return {"gif": str(path), "frames": len(frames), "bytes": path.stat().st_size}


def click_at(x: int, y: int, double: bool = False, right: bool = False) -> None:
    _step("clicking in the report")
    from pywinauto import mouse
    if right:
        mouse.right_click(coords=(x, y))
    elif double:
        mouse.double_click(coords=(x, y))
    else:
        mouse.click(coords=(x, y))
    time.sleep(0.8)


def cursor_pos() -> Optional[tuple[int, int]]:
    """Where the user's mouse pointer is now (None when it can't be read)."""
    if not IS_WIN:
        return None
    pt = wintypes.POINT()
    return (pt.x, pt.y) if user32.GetCursorPos(ctypes.byref(pt)) else None


def put_cursor(pos: Optional[tuple[int, int]]) -> None:
    """Put the mouse pointer back where it was before a click or hover of ours."""
    if pos:
        user32.SetCursorPos(int(pos[0]), int(pos[1]))


def park_cursor(hwnd: int) -> None:
    """Move the pointer off the report canvas (to the middle of Desktop's title bar) so no hover effect or
    tooltip of ours ends up in the next screenshot."""
    l, t, r, _b = window_rect(hwnd)
    user32.SetCursorPos(int((l + r) // 2), int(t + 8))
    time.sleep(0.4)


def hover_at(x: int, y: int, seconds: float = 1.2) -> None:
    _step("hovering in the report")
    from pywinauto import mouse
    mouse.move(coords=(x - 3, y - 3))
    mouse.move(coords=(x, y))
    time.sleep(seconds)


def click_text_in(element, text: str, ctrl: bool = False, exclude: Optional[set] = None) -> bool:
    """Click the descendant of a visual container whose accessible name is text (slicer items, buttons).
    exclude: names that are not items (a slicer's header), never clicked."""
    _step("clicking a slicer item")
    from pywinauto import keyboard
    want = plain(text)
    if want in {plain(x) for x in (exclude or ())}:
        return False
    cands = [e for e in element.descendants() if plain(e.element_info.name) == want]
    if not cands:
        cands = [e for e in element.descendants() if plain(e.element_info.name).startswith(want)]
    if not cands:
        return False
    target = min(cands, key=lambda e: e.rectangle().width() * e.rectangle().height())
    r = target.rectangle()
    if ctrl:
        keyboard.send_keys("{VK_CONTROL down}")
    try:
        click_at((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    finally:
        if ctrl:
            keyboard.send_keys("{VK_CONTROL up}")
    return True


DROPDOWN_CHEVRON = "\ue118"   # the icon-font arrow of a dropdown slicer's box


def _dropdown_box(slicer_element):
    """The slicer's dropdown box as a UI Automation ComboBox (Desktop from December 2026 exposes one), or None."""
    try:
        return next((e for e in slicer_element.descendants() if e.element_info.control_type == "ComboBox"), None)
    except Exception:
        return None


def _click_dropdown_arrow(slicer_element) -> None:
    arrow = [e for e in slicer_element.descendants() if (e.element_info.name or "") == DROPDOWN_CHEVRON]
    if arrow:
        r = arrow[0].rectangle()
        click_at((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    else:   # the box fills the lower part of the slicer, under its header
        r = slicer_element.rectangle()
        click_at((r.left + r.right) // 2, r.bottom - max(12, r.height() // 4))


def dropdown_items(rv) -> list:
    """The items of the dropdown list that is open now ([] when none is). Desktop draws the open list in a popup
    at the top of the report page, outside the slicer's own box."""
    return _walk(rv, lambda e: _cls(e) == "slicerItemContainer", max_depth=24)


def open_dropdown_items(rv, slicer_element, timeout: float = 4.0) -> list:
    """Open a dropdown slicer and return its items. First the box's own expand action (no mouse), then a click
    on its arrow, twice if needed: a click right after another click on the page is sometimes not taken."""
    _step("opening a dropdown slicer")
    box = _dropdown_box(slicer_element)
    tries = ([lambda: box.expand()] if box is not None else []) + [lambda: _click_dropdown_arrow(slicer_element)] * 2
    for attempt in tries:
        try:
            attempt()
        except Exception:
            continue
        deadline = time.time() + timeout
        while True:
            items = dropdown_items(rv)
            if items:
                return items
            if time.time() >= deadline:
                break
            time.sleep(0.3)
    return []


def close_dropdown(slicer_element) -> None:
    """Close an open dropdown list again (its box's collapse action, else a click on its arrow)."""
    box = _dropdown_box(slicer_element)
    if box is not None:
        try:
            box.collapse()
            return
        except Exception:
            pass
    _click_dropdown_arrow(slicer_element)


def slicer_items(element) -> list:
    """The items of a slicer that shows them on the page: check boxes today, list items in older versions."""
    items = _walk(element, lambda e: "slicerItemContainer" in _cls(e), into_visuals=True)
    return items or _walk(element, lambda e: e.element_info.control_type in ("CheckBox", "RadioButton", "ListItem"),
                          into_visuals=True)


def _item_named(items: list, text: str):
    want = plain(text)
    return next((e for e in items if plain(e.element_info.name) == want), None) or \
        next((e for e in items if plain(e.element_info.name).startswith(want)), None)


def item_on(e) -> Optional[bool]:
    """Is this slicer item selected? None: it does not say."""
    try:
        return e.iface_toggle.CurrentToggleState == 1
    except Exception:
        pass
    try:
        return bool(e.iface_selection_item.CurrentIsSelected)
    except Exception:
        return None


def items_on(items: list) -> Optional[dict]:
    """{item name: selected}, or None when the items cannot be read (then a click cannot be checked)."""
    try:
        states = {plain(e.element_info.name): item_on(e) for e in items}
    except Exception:
        return None
    return states if states and None not in states.values() else None


def press_item(e) -> bool:
    """Click a slicer item through accessibility, without the mouse."""
    for how in (lambda: e.iface_toggle.Toggle(), lambda: e.iface_selection_item.Select(), lambda: e.iface_invoke.Invoke()):
        try:
            how()
            return True
        except Exception:
            continue
    return False


def confirm_item(read_items, before: Optional[dict], text: str, ctrl: bool = False, wait: float = 2.0) -> Optional[dict]:
    """After a click on slicer item text: wait until the selection changed; if it did not, the click was not taken, so
    press the item without the mouse. Returns the selection now (None: it cannot be read). Raises when the item is
    still not selected."""
    def changed() -> Optional[dict]:
        end = time.time() + wait
        while True:
            now = items_on(read_items())
            if now is None or now != before or time.time() >= end:
                return now
            time.sleep(0.25)
    if before is None:
        return items_on(read_items())
    now = changed()
    if now is None or now != before:
        return now
    item = _item_named(read_items(), text)
    if item is None or item_on(item) and sum(now.values()) == 1:
        return now   # it was the only selected item already
    if not ctrl and press_item(item):   # without the mouse there is no Ctrl: it would drop the other selections
        now = changed()
        if now is None or now != before:
            return now
    raise DesktopError(f"SLICER_NOT_SET: Power BI Desktop did not take the click on {text!r}; the slicer is unchanged.")


def click_item(items: list, text: str, ctrl: bool = False) -> bool:
    """Click the item whose name is text (exact, else starts with)."""
    from pywinauto import keyboard
    hit = _item_named(items, text)
    if hit is None:
        return False
    r = hit.rectangle()
    if ctrl:
        keyboard.send_keys("{VK_CONTROL down}")
    try:
        click_at((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    finally:
        if ctrl:
            keyboard.send_keys("{VK_CONTROL up}")
    return True


def click_ribbon(report: Optional[str], names: tuple[str, ...], tab: Optional[str] = "Home") -> str:
    _require_win()

    inst = find_instance(report)
    _show_without_focus(inst["hwnd"])
    with keep_user_focus(inst["pid"], inst["hwnd"]):
        return _click_ribbon(inst, names, tab)


def _find_buttons(win, name: str, kinds: tuple[str, ...] = ("Button",)) -> list:
    """Buttons with this label, the one to press first. A split button (Refresh) is a wrapper that cannot be pressed
    around the real button, both with the same label; and every view of Desktop keeps its own hidden ribbon."""
    out = []
    for kind in kinds:
        for b in win.descendants(control_type=kind):
            if label_match(b, name):
                try:
                    rank = ("container" in _cls(b).lower(), not b.is_visible(), not b.is_enabled(), b.rectangle().width() <= 0)
                except Exception:
                    continue   # gone meanwhile
                out.append((rank, len(out), b))
    return [b for _rank, _n, b in sorted(out, key=lambda x: x[:2])]


def _refresh_by_place(win) -> list:
    """The Refresh button in a language we have no label for: on the Home ribbon it is the second of the two split
    buttons (Get data, Refresh) left of the New visual button. Looks only inside that button's own ribbon: the other
    views keep hidden ribbons at the same place."""
    try:
        new_visual = next(b for b in win.descendants(control_type="Button")
                          if (b.element_info.automation_id or "") == "insertVisual")
        edge, area = new_visual.rectangle(), new_visual
        for _ in range(8):
            area = area.parent()
            if area is None:
                return []
            split = [b for b in area.descendants(control_type="Button") if "splitPrimaryButton" in _cls(b)
                     and 0 < b.rectangle().right <= edge.left]
            if split:
                split.sort(key=lambda b: b.rectangle().left)
                if len(split) == 2:
                    return [split[1]]
                if len(split) > 2:
                    return []
    except Exception:
        pass
    return []


def _overflow(win) -> Optional[Any]:
    """The ribbon's '...' button: a narrow window moves the buttons that do not fit into its menu."""
    try:
        return next((b for b in win.descendants(control_type="Button") if b.is_visible()
                     and "overflowmenu" in (b.element_info.automation_id or "").lower()), None)
    except Exception:
        return None


def _click_ribbon(inst: dict, names: tuple[str, ...], tab: Optional[str]) -> str:
    from pywinauto import Application
    app = Application(backend="uia").connect(handle=inst["hwnd"])
    win = app.window(handle=inst["hwnd"])
    if tab:
        try:
            tabs = _find_buttons(win, tab, ("TabItem",))
            if tabs:
                tabs[0].select() if hasattr(tabs[0], "select") else tabs[0].click_input()
                time.sleep(0.8)
        except Exception:
            pass

    def press(btns: list, name: str) -> str:
        for _ in range(10):   # greyed out for a moment while Desktop works (e.g. a refresh that just ended)
            if btns[0].is_enabled():
                break
            time.sleep(0.5)
        else:
            raise DesktopError(f"The {name!r} button in Power BI Desktop is greyed out right now.")
        if not any(_press_ribbon(b) for b in btns):
            _focus(inst["hwnd"])
            btns[0].click_input()
        return name

    def find_and_press() -> Optional[str]:
        for name in names:
            btns = _find_buttons(win, name) or (_refresh_by_place(win) if plain(name) == "refresh" else [])
            if btns:
                return press(btns, name)
        more = _overflow(win)
        if more is None or not _press_ribbon(more):
            return None
        time.sleep(1.0)
        for name in names:
            btns = _find_buttons(win, name, ("MenuItem", "Button"))
            if btns:
                return press(btns, name)
        try:
            more.collapse()
        except Exception:
            pass
        return None

    for attempt in range(3):
        try:
            done = find_and_press()
        except DesktopError:
            raise
        except Exception as e:   # noqa: BLE001  the ribbon was being redrawn while we read it: look again
            if attempt == 2:
                raise DesktopError(f"Could not press {names[0]!r} in Power BI Desktop: {type(e).__name__} {e}") from e
            time.sleep(1.0)
            continue
        if done:
            return done
        break
    raise DesktopError(f"Could not find a {names[0]!r} button in Power BI Desktop.")


def _press_ribbon(b) -> bool:
    """Press a ribbon button without the mouse (one that opens a menu is expanded). False: this element cannot be
    pressed, e.g. the wrapper of a split button."""
    from pywinauto.uia_defines import NoPatternInterfaceError
    try:
        b.invoke()
        return True
    except NoPatternInterfaceError:
        pass
    if "hasmenu" not in _cls(b).lower():
        return False
    try:
        b.expand()
        return True
    except NoPatternInterfaceError:
        return False


def screenshot(report: Optional[str] = None, max_width: int = 1600) -> bytes:
    _require_win()
    inst = find_instance(report)
    if not inst["hwnd"]:
        raise DesktopError("Window not found.")
    _show_without_focus(inst["hwnd"])
    time.sleep(0.3)
    img, _ = capture_window(inst["hwnd"])
    if img.width > max_width:
        img = img.resize((max_width, int(img.height * max_width / img.width)))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _register_abandon_hook() -> None:
    from . import lane
    lane.on_abandon(_drop_ui_caches)


_register_abandon_hook()
