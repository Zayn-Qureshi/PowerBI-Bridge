"""Tool calls run on a worker thread (the "lane") with a deadline, so Power BI Desktop can never freeze the MCP
server.

Why: the MCP library calls a plain tool function directly on its event loop. A Desktop that stops answering (a busy
web view, a hidden dialog, an accessibility call that never returns) used to block that loop, and with it every
other request, for as long as Desktop took: minutes, or forever.

How:
- Tools are async (errors.wrap_tools): the event loop awaits the lane and keeps serving other requests.
- Calls run one at a time, in order. A call's deadline starts when it starts running, not while it waits its turn.
- Past the deadline the caller gets [DESKTOP_UNRESPONSIVE] at once. The stuck thread cannot be killed (nothing can
  interrupt a blocked Windows call), so it is left to finish on its own (its own clean-up then runs) and a fresh lane
  serves later calls.
- While that abandoned call still runs it may be editing report files, so calls that could race it are refused
  with [DESKTOP_BUSY]. Calls that only use the model engine, status, doctor and closing Desktop still work, each on
  its own thread: a stuck screen does not take the model down with it.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import os
import queue
import threading
import time
from typing import Any, Callable, Optional

# seconds per tool, or per tool and action ("*" = the tool's other actions). None = no deadline (data refresh,
# builds: their length depends on the data/project, and they do not wait on Desktop's screen).
DEADLINES: dict[str, Any] = {
    "desktop": {"open": 300, "close": 240, "save": 180, "reload": 300, "publish": 900, "refresh": None, "*": 120},
    "screenshot": {"gif": 180, "*": 120},
    "interact": 120,
    "check_report": {"data": 300, "*": 180},
    "edit_report": 900,
    "performance_audit": 900,
    "custom_visual": {"scaffold": 300, "*": None},
    "table": {"import": 900, "profile": 600, "*": 300},
    "dax": {"profile": 900, "profile_measures": 900, "*": 300},
    "run_dax_query": 600,
    "backup": {"undo": 600, "rollback": 600, "*": 300},
    "status": 60,
    "doctor": 120,
    "*": 420,   # report edits may reopen Desktop once (up to a few minutes on a slow PC)
}
# never wait behind another call: they run on their own thread
OWN_THREAD = {"status", "doctor"}
# still allowed while an abandoned call runs: the model engine (no report files, no Desktop screen), and closing
# Desktop (ending a hung Desktop is what frees the stuck call). None = every action of the tool.
WHILE_STUCK: dict[str, Optional[set]] = {
    "status": None, "doctor": None, "run_dax_query": None, "describe_model": None, "dax": None, "measure": None,
    "relationship": None,
    "table": {"calculated", "date", "add_column", "calculated_column", "hierarchy", "calculation_group", "profile"},
    "desktop": {"close"},
}


class LaneTimeout(Exception):
    pass


class LaneBusy(Exception):
    pass


def deadline_for(tool: str, args: dict) -> Optional[float]:
    d = DEADLINES.get(tool, DEADLINES["*"])
    if isinstance(d, dict):
        d = d.get(str(args.get("action") or ""), d.get("*", DEADLINES["*"]))
    if d is None:
        return None
    if tool == "screenshot" and args.get("action") == "gif":
        d += float(args.get("seconds") or 0)
    try:
        d *= float(os.environ.get("PBI_BRIDGE_DEADLINE_SCALE", "1") or 1)
    except ValueError:
        pass
    return max(5.0, float(d))


def allowed_while_stuck(tool: str, args: dict) -> bool:
    if tool not in WHILE_STUCK:
        return False
    actions = WHILE_STUCK[tool]
    return actions is None or str(args.get("action") or "") in actions


def prepare() -> None:
    """Call once on the main thread before any call runs: pywinauto picks the COM threading mode for the whole
    process when it is first imported. Imported on the main thread it keeps the multi-threaded mode the lanes need;
    first imported on a lane thread it would switch the process to single-threaded mode, where UI objects must
    not be shared between threads."""
    if os.name == "nt":
        try:
            import pywinauto  # noqa: F401
        except Exception:
            pass


def _com_init() -> None:
    """Worker threads join the multi-threaded COM apartment, like the main thread."""
    try:
        import comtypes
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except Exception:
        pass


class _Lane:
    """One daemon worker thread running calls in order. Not a ThreadPoolExecutor: Python joins those threads when it
    exits, so a call stuck in Desktop would also keep the program from ever exiting."""

    def __init__(self) -> None:
        self.q: "queue.Queue" = queue.Queue()
        self.retired = False
        self.waiting: set = set()
        self.current: Optional[cf.Future] = None   # the call running now
        threading.Thread(target=self._loop, name="pbi-lane", daemon=True).start()

    def _loop(self) -> None:
        _com_init()
        while True:
            fn, fut = self.q.get()
            if fn is None:
                return
            self.waiting.discard(fut)
            if not fut.set_running_or_notify_cancel():
                continue
            fut.started = time.time()
            self.current = fut
            try:
                fut.set_result(fn())
            except BaseException as e:   # noqa: BLE001
                fut.set_exception(e)
            finally:
                self.current = None

    def submit(self, fn, label: str = "", limit: Optional[float] = None) -> cf.Future:
        fut: cf.Future = cf.Future()
        fut.started, fut.label, fut.limit = None, label, limit
        self.waiting.add(fut)
        self.q.put((fn, fut))
        return fut

    def retire(self) -> None:
        """The thread ends after its current call (which cannot be interrupted); calls still waiting are dropped."""
        self.retired = True
        for f in list(self.waiting):
            f.cancel()
        self.q.put((None, None))


_lock = threading.Lock()
_lane: Optional[_Lane] = None
_stuck: Optional[dict] = None          # {"label", "since", "future", "step"}
_on_abandon: list[Callable[[], None]] = []
STEP = {"name": ""}                    # last step reported by the code running on the lane (see step())


def step(name: str) -> None:
    """Note what the lane is doing now, so a timeout can say where Desktop stopped answering."""
    if threading.current_thread().name == "pbi-lane":
        STEP["name"] = name


def on_abandon(fn: Callable[[], None]) -> None:
    """fn runs when a call is abandoned (e.g. drop cached UI elements: they belong to the stuck call)."""
    _on_abandon.append(fn)


def stuck() -> Optional[dict]:
    """The abandoned call still running, if any (forgotten once it has ended)."""
    global _stuck
    with _lock:
        s = _stuck
        if s and s["future"].done():
            _stuck = s = None
        return {"label": s["label"], "seconds": round(time.time() - s["since"]), "step": s.get("step")} if s else None


def _busy_error(s: dict) -> LaneBusy:
    return LaneBusy(f"DESKTOP_BUSY: the earlier call {s['label']} is still waiting on Power BI Desktop "
                    f"({s['seconds']} s, at: {s['step'] or 'unknown step'}). Calls that could race it wait until it "
                    "ends; model queries and changes (run_dax_query, dax, measure, describe_model) still work. "
                    "status() shows when it is done. If Desktop is hung, desktop(action='close', save=False, "
                    "force=True) ends it (unsaved changes in Desktop are lost), which frees the call.")


def _label(tool: str, args: dict) -> str:
    return f"{tool}({args.get('action')})" if args.get("action") else tool


def _abandon_overdue(ln: Optional[_Lane]) -> Optional[cf.Future]:
    """If the call running on ln is past its deadline, give it up (whoever notices: its own caller may be gone,
    e.g. the client cancelled the request). Returns that call's future, or None."""
    global _stuck
    cur = ln.current if ln else None
    if cur is None or cur.done() or not cur.limit or not cur.started or time.time() - cur.started <= cur.limit:
        return None
    with _lock:
        if ln.retired:
            return cur
        _stuck = {"label": cur.label, "since": cur.started, "future": cur, "step": STEP["name"] or "unknown step"}
    ln.retire()
    for f in _on_abandon:
        try:
            f()
        except Exception:
            pass
    return cur


def _start(fn: Callable[[], Any], tool: str, args: dict) -> tuple[_Lane, cf.Future]:
    global _lane
    _abandon_overdue(_lane)
    s = stuck()
    if s:
        raise _busy_error(s)
    with _lock:
        if _lane is None or _lane.retired:
            _lane = _Lane()
        ln = _lane
        if ln.current is None and not ln.waiting:
            STEP["name"] = ""
    return ln, ln.submit(fn, _label(tool, args), deadline_for(tool, args))


def _check(ln: _Lane, fut: cf.Future) -> None:
    """Raise when the call was dropped (an earlier call got stuck) or has run past its deadline."""
    gone = _abandon_overdue(ln)
    if fut.cancelled():
        s = stuck()
        raise _busy_error(s) if s else LaneBusy("DESKTOP_BUSY: an earlier call got stuck; try again.")
    if gone is fut:
        where = (_stuck or {}).get("step") or "unknown step"
        raise LaneTimeout(f"DESKTOP_UNRESPONSIVE: {fut.label} got no answer within {int(fut.limit)} s; Power BI "
                          f"Desktop stopped responding at: {where}. The call was given up (it may still finish in "
                          "the background; calls that could race it wait for it, model queries still work).")


def own_thread(tool: str, args: dict) -> bool:
    """True when this call runs beside the lane (status, doctor, or model work while a call is stuck). Such calls
    must not touch per-call state of the lane's call (its edit in progress, its project lock)."""
    return tool in OWN_THREAD or (stuck() is not None and allowed_while_stuck(tool, args))


async def run_async(fn: Callable[[], Any], tool: str, args: dict, beside_fn: Optional[Callable[[], Any]] = None) -> Any:
    """Await fn on the lane without blocking the event loop; at most the tool's deadline once it runs.
    beside_fn: the form of the call that may run beside the lane (no per-call hooks); used instead of fn when
    own_thread() says so, now or after the call it waited behind was given up."""
    if os.environ.get("PBI_BRIDGE_NO_LANE"):
        return fn()
    beside_fn = beside_fn or fn
    if own_thread(tool, args):
        return await _own_thread_async(beside_fn, tool, args)
    ln, fut = _start(fn, tool, args)
    aw = asyncio.wrap_future(fut)
    while True:
        try:
            done, _ = await asyncio.wait({aw}, timeout=0.25)
        except asyncio.CancelledError:
            fut.cancel()   # the client gave up: a call still waiting its turn never runs (a running one can't stop)
            raise
        if done and not fut.cancelled():
            return aw.result()
        try:
            _check(ln, fut)
        except LaneBusy:
            # it was waiting its turn behind a call that has just been given up: model work runs beside it
            if fut.cancelled() and allowed_while_stuck(tool, args):
                return await _own_thread_async(beside_fn, tool, args)
            raise


def run(fn: Callable[[], Any], tool: str, args: dict) -> Any:
    """Blocking form of run_async, for code outside the MCP server (the --compat-check command)."""
    if os.environ.get("PBI_BRIDGE_NO_LANE"):
        return fn()
    ln, fut = _start(fn, tool, args)
    while True:
        try:
            return fut.result(timeout=0.25)
        except cf.TimeoutError:
            _check(ln, fut)


def _own_thread(fn: Callable[[], Any], name: str) -> cf.Future:
    fut: cf.Future = cf.Future()

    def go():
        _com_init()
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn())
        except BaseException as e:   # noqa: BLE001
            fut.set_exception(e)
    threading.Thread(target=go, name=f"pbi-{name}", daemon=True).start()
    return fut


async def _own_thread_async(fn: Callable[[], Any], tool: str, args: dict) -> Any:
    limit = deadline_for(tool, args)
    aw = asyncio.wrap_future(_own_thread(fn, tool))
    done, _ = await asyncio.wait({aw}, timeout=limit)
    if done:
        return aw.result()
    raise LaneTimeout(f"DESKTOP_UNRESPONSIVE: {_label(tool, args)} got no answer within {int(limit or 0)} s.")
