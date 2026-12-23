"""PowerBI-Bridge: MCP server giving Claude control of Power BI Desktop.

Three routes:
  1. Model (live): tables, columns, measures, relationships, Power Query, roles, DAX queries
     through Power BI Desktop's local Analysis Services engine.
  2. Report (files): pages, visuals, filters, formatting in the PBIR files of a .pbip project.
     The report must be closed in Desktop while its files are edited, then reopened.
  3. Desktop (UI): open, save, close, refresh data, screenshot.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP, Image

from . import desktop
from . import report as rpt
from . import settings
from . import tom

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pbi-bridge")

INSTRUCTIONS = """PowerBI-Bridge controls Power BI Desktop on this PC. Most tools take an `action`.

Workflow:
- Start with status(). It lists open reports and connects to one automatically if only one is open.
- MODEL work is LIVE on the open report (changes appear in Desktop at once): measure, table, power_query,
  relationship, role, model; check DAX with dax(action='validate') or run_dax_query before calling it done.
  New import tables and Power Query changes need desktop(action='refresh'). They are not in the file until the report
  is saved: desktop(action='save'), or tell the user to press Ctrl+S (edit_report saves too).
- REPORT work (page, visual, format_visual, filter, theme) edits the .pbip project files:
  1) project(action='set', pbip_path=...) once (project(action='find') searches for it),
  2) plan the whole change, then apply it in ONE edit_report(steps=[{'tool': 'visual', 'action': 'add',
     'args': {...}}, ...]) call: it runs every step, validates and can screenshot a page. If the report is open,
     Desktop stays open: the bridge saves Desktop's own work, writes the edits, reloads the files in a few seconds
     (unsaved model changes are kept) and saves again. Do not close and reopen Desktop to apply edits.
  Single report tools also work while the report is open (each reloads Desktop once), so prefer one batch.
  A Desktop that cannot reload files (older version, Desktop Bridge setting off) is closed and reopened instead.
- Power BI stays behind the user's windows while it works. Only interact (click, hover) brings it to the front.
- Fields are written 'Table[Column]', 'Table[Measure]' or 'Sum(Table[Column])'.
- Undo: every report edit is backed up and every model edit snapshotted first. backup(action='timeline') lists
  undo points for both; backup(action='undo', point=...) brings the report AND the model back in one step.
- The report must be saved as a Power BI Project (.pbip) with the PBIR format for report tools to work.
- Checking the result: screenshot (a page, by default, waits until visuals stop animating), interact (click slicers,
  hover tooltips), check_report (review; action='data' checks every visual shows the right numbers and compares
  the screen with the model), performance_audit (slow visuals, model weight; animation_visuals for a full animation
  check). Before calling report work done, run check_report(action='data'): it needs the report open. If it cannot be
  opened, use check_report(action='review') and tell the user that the numbers are unchecked.
- Wrong numbers or an empty visual? check_report(action='data') says why; filter(action='saved_state') shows slicer
  selections saved in the files.
- Errors start with a code such as [NOT_CONNECTED] or [REPORT_OPEN] and say the next step. doctor() checks the setup.
- Custom visuals: custom_visual (scaffold, build, install, dev_loop).
"""

mcp = FastMCP("PowerBI-Bridge", instructions=INSTRUCTIONS)
from . import __version__ as _version  # noqa: E402
mcp._mcp_server.version = _version   # report our version, not the MCP library's


class State:
    conn: Optional[tom.Connection] = None
    project: Optional[rpt.ReportProject] = None
    batch: bool = False              # edit_report is running steps: reload once at the end, not per step
    live: Optional[dict] = None      # {'inst', 'mode', 'why'} of the open Desktop a report edit is made under
    synced: dict = {}                # Desktop pid -> time of our last verified save/reload there
    baseline: dict = {}              # Desktop pid -> model objects when Desktop last loaded the files
    model_edited: dict = {}          # Desktop pid -> True once this bridge changed its model
    unsaved_model: dict = {}         # Desktop pid -> True: model changes made here, not saved yet
    port_pid: dict = {}              # engine port -> Desktop pid
    edit: Optional[rpt.ReportProject] = None   # project of the report edit in progress (undone if the tool fails)


S = State()
from .paths import DATA  # noqa: E402
SNAP_DIR = DATA / "model_snapshots"


# ---------------------------------------------------------------- helpers

def _conn() -> tom.Connection:
    if S.conn is not None:
        if tom.port_alive(S.conn.port):
            return S.conn
        gone = S.conn
        S.conn = None   # the user reconnects himself (status / connect)
        raise gone._gone()
    inst = desktop.list_instances()
    live = [i for i in inst if i["port"]]
    if len(live) == 1:
        S.conn = tom.Connection(live[0]["port"], live[0]["report"])
        return S.conn
    if not live:
        raise RuntimeError("No Power BI Desktop report is open. Open one (open_report) and call connect().")
    raise RuntimeError(f"Several reports are open: {desktop._listed(live)}. Call connect(report=...).")


def _pid_of_port(port: Optional[int]) -> Optional[int]:
    if not port:
        return None
    if port not in S.port_pid and desktop.IS_WIN:
        for i in desktop.list_instances():
            if i["port"]:
                S.port_pid[i["port"]] = i["pid"]
    return S.port_pid.get(port)


def _snapshot(label: str) -> Optional[str]:
    """Called before every model edit: lock, remember that the model changed, save a snapshot."""
    if S.conn is None:   # not when a connection exists: a lost one must still be reported by the edit itself
        try:
            _conn()   # auto-connects to the only open report, as the edit would, so the lock and timeline see it
        except Exception:
            pass      # the edit itself reports the connection problem
    proj = S.project
    if proj is None and S.conn is not None:
        try:
            proj = _project()   # finds the project of the connected report when there is exactly one
        except Exception:
            proj = None
    try:
        mine = proj is not None and _conn_is(proj)
    except desktop.DesktopError as e:   # the edit itself is on the connected model either way
        log.warning("model edit not added to the undo timeline: %s", e)
        mine = False
    if mine:
        _take_lock(proj)   # model edits count too: two AI apps must not change the same report at once
    pid = _pid_of_port(S.conn.port) if S.conn is not None else None
    if pid:
        S.model_edited[pid] = True
        S.unsaved_model[pid] = True
    try:
        path = tom.snapshot(_conn(), SNAP_DIR / _safe(S.conn.label if S.conn else "model"), label)
    except Exception as e:
        log.warning("snapshot failed: %s", e)
        return None
    try:
        if mine:
            proj.timeline_add("model", path, label)
    except Exception:
        pass
    return path


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in s)[:60] or "model"


def _project() -> rpt.ReportProject:
    if S.project is None:
        if S.conn is not None:
            hit = _project_file(_conn_inst(), S.conn.label)
            if hit:
                S.project = rpt.ReportProject(hit)
                return S.project
        raise RuntimeError("No project set. Call set_project(path to the .pbip file) or find_projects().")
    return S.project


def _project_file(inst: Optional[dict], name: str) -> Optional[str]:
    """The .pbip of an open report: the file Desktop has open, else the only project with this name."""
    path = desktop.file_of(inst) if inst else None
    if path:
        return path if path.lower().endswith(".pbip") and Path(path).is_file() else None
    hits = _search_projects(name)
    return hits[0] if len(hits) == 1 else None


def _search_projects(name: Optional[str] = None) -> list[str]:
    roots = [Path.home() / d for d in ("Documents", "Desktop", "OneDrive", "Downloads")]
    roots += sorted(Path.home().glob("OneDrive - *"))   # business OneDrive: "OneDrive - Company"
    hits = []
    for r in roots:
        if r.is_dir():
            hits += rpt.find_projects(r, max_depth=4)
    if name:
        hits = [h for h in hits if Path(h).stem.lower() == name.lower()]
    return sorted(set(hits))


LOCK_NAME = ".pbi-bridge.lock"
LOCK_TTL = 600   # seconds: a lock older than this is stale even if its process still runs (no edit takes this long)


def _lock_path(p: rpt.ReportProject) -> Path:
    """The project's lock: in the project folder, the one place every AI app's bridge sees (an app may keep its
    own private copy of AppData). It is held for one tool call only and removed when the call ends."""
    return p.pbip.parent / LOCK_NAME


def _take_lock(p: rpt.ReportProject) -> None:
    """Stop two bridge processes (e.g. Claude and Codex at once) from editing the same project at once."""
    import psutil
    lock = _lock_path(p)
    me = os.getpid()
    try:
        other = json.loads(lock.read_text(encoding="utf-8"))
        if (other.get("pid") != me and psutil.pid_exists(other.get("pid", -1))
                and time.time() - other.get("at", 0) < LOCK_TTL):
            raise RuntimeError(f"PROJECT_LOCKED: another PowerBI-Bridge (process {other['pid']}, probably another "
                               f"AI app or window) edited '{p.name}' {int(time.time() - other['at'])} s ago. "
                               f"Finish there, or wait {LOCK_TTL} s.")
    except (OSError, ValueError):
        pass
    try:
        _set_hidden(lock, False)   # Windows refuses to overwrite a hidden file
        lock.write_text(json.dumps({"pid": me, "at": time.time()}), encoding="utf-8")
        _set_hidden(lock, True)
    except OSError:
        pass


def _set_hidden(f: Path, hidden: bool) -> None:
    if os.name == "nt" and f.exists():
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(f), 0x2 if hidden else 0x80)


def _release_lock() -> None:
    try:
        if S.project:
            lock = _lock_path(S.project)
            if lock.is_file() and json.loads(lock.read_text(encoding="utf-8")).get("pid") == os.getpid():
                _set_hidden(lock, False)
                lock.unlink()
    except Exception:
        pass


atexit.register(_release_lock)


def tools_safe_note() -> str:
    from .tools import SAFE_NOTE
    return SAFE_NOTE


def _open_instance(p: rpt.ReportProject) -> Optional[dict]:
    """The Desktop window that has this project open, or None. Goes by file, so another report with the same name
    does not count; raises when it cannot be told, so nothing is saved or edited on a guess."""
    return desktop.instance_for(p.pbip)


def _open_inst(p: rpt.ReportProject) -> dict:
    """_open_instance for work that needs the report open."""
    return desktop.need_instance(p.pbip)


def _conn_inst() -> Optional[dict]:
    """The Desktop window of the current connection."""
    if S.conn is None or not desktop.IS_WIN:
        return None
    return next((i for i in desktop.list_instances() if i["port"] == S.conn.port), None)


def _conn_to(p: rpt.ReportProject) -> tom.Connection:
    """The connection for work on this project's numbers: refused when it is to another open report."""
    inst = _open_instance(p)
    if S.conn is None and inst and inst["port"]:
        S.conn = tom.Connection(inst["port"], inst["report"])
    c = _conn()
    if inst and inst["port"] and inst["port"] != c.port:
        raise RuntimeError(f"WRONG_REPORT: connected to '{c.label}' (port {c.port}), but the project {p.pbip} is open on port {inst['port']}.")
    return c


def _which(report: Optional[str]) -> Optional[str]:
    """The window a tool call means: the report it names, else the connected one."""
    inst = None if report else _conn_inst()
    return _ref(inst) if inst else report


_ref = desktop.ref


def _conn_for(inst: dict) -> tom.Connection:
    if S.conn is not None and S.conn.port == inst.get("port"):
        return S.conn
    return tom.Connection(inst["port"], inst["report"])


def _remember_load(inst: dict) -> None:
    """Desktop has just loaded the project's files (opened): remember its model objects, so a later report edit
    knows whether Desktop can still reload files (it cannot once objects were added or removed outside it)."""
    pid = inst["pid"]
    S.port_pid[inst["port"]] = pid
    S.model_edited.pop(pid, None)
    S.unsaved_model.pop(pid, None)
    try:
        S.baseline[pid] = tom.structure(_conn_for(inst))
    except Exception as e:
        log.warning("model structure not read: %s", e)
        S.baseline.pop(pid, None)
    S.synced[pid] = time.time()
    desktop.RELOADED.discard(pid)


def _live_prepare(p: rpt.ReportProject, inst: dict) -> dict:
    """Before editing the files of a report that is open. Decides how Desktop will pick up the edit:
    - 'reload' (a few seconds, Desktop stays open): Desktop's unsaved work is saved first, so nothing is lost;
    - 'reopen': when Desktop cannot reload (no bridge, or model objects other than measures were added/removed since
      it loaded the files): it is saved (confirmed on disk) and closed now, and opened again after the edit."""
    pid = inst["pid"]
    why = None
    if not desktop.bridge_available(pid):
        why = "this Desktop cannot reload files (older version, or the Desktop Bridge setting is off)"
    else:
        base = S.baseline.get(pid)
        try:
            now = tom.structure(_conn_for(inst))
        except Exception:
            now = None
        if base is not None and now is not None:
            if any(x[0] != "measure" for x in now ^ base):   # measures alone survive a reload
                added = sorted(" ".join(x[1:]) for x in now - base)[:5]
                gone = sorted(" ".join(x[1:]) for x in base - now)[:5]
                why = ("model objects were added or removed since Desktop loaded the files "
                       f"(added {added or 'none'}, removed {gone or 'none'}); Desktop only picks those up by reopening")
        elif S.model_edited.get(pid):
            why = "the model was changed here since Desktop opened, and Desktop cannot reload after added/removed objects"
    if why:
        desktop.close_report(_ref(inst), save_first=True)   # confirmed save; a failed save stops here, nothing edited
        if S.conn is not None and S.conn.port == inst.get("port"):
            S.conn = None
        return {"inst": inst, "mode": "reopen", "why": why}
    st = desktop.app_state(pid)
    if not (pid in S.synced and st is not None and st.get("hasUnsavedChanges") is False and not S.unsaved_model.get(pid)):
        desktop.save(_ref(inst), project_dir=str(p.pbip.parent))
        S.unsaved_model.pop(pid, None)
    return {"inst": inst, "mode": "reload", "why": None}


def _live_finish(p: rpt.ReportProject, live: dict, files_ok: bool, reopen: bool = True) -> dict:
    """After the files changed under an open (or just closed) Desktop: reload them, or open the report again."""
    inst = live["inst"]
    if live["mode"] == "reopen":
        if not reopen:
            return {"reopened": False, "why": live["why"], "note": "Desktop was closed for the edit; open it with desktop(action='open')."}
        r = open_report(str(p.pbip))
        return {"reopened": True, "why": live["why"], "opened": r.get("opened")}
    if not files_ok:
        return {"reloaded": False, "note": "The report files have problems (see problems), so Desktop was NOT reloaded "
                "and still shows the previous version. Fix them, or undo with backup(action='undo')."}
    ref = _ref(inst)
    try:
        r = desktop.reload_files(ref, model=False)
    except desktop.DesktopError as e:
        # Desktop kept its previous state. Its own work was saved just before the edit, so close it WITHOUT saving
        # (saving now would write the old report over the new files) and open the files again.
        desktop.close_report(ref, save_first=False, force=True)
        if S.conn is not None and S.conn.port == inst.get("port"):
            S.conn = None
        o = open_report(str(p.pbip))
        return {"reopened": True, "why": f"reload failed: {str(e)[:200]}", "opened": o.get("opened")}
    sv = desktop.save(ref, project_dir=str(p.pbip.parent))
    S.synced[inst["pid"]] = time.time()
    S.unsaved_model.pop(inst["pid"], None)
    out = {"reloaded": True, "reloadSeconds": r["seconds"], "saved": bool(sv.get("verified", sv.get("saved")))}
    if sv.get("note"):
        out["note"] = sv["note"]
    return out


def _editable() -> rpt.ReportProject:
    """The project, ready for a report-file edit. If the report is open in Desktop and Desktop can reload files,
    the edit goes ahead: Desktop's work is saved first, then the edit is reloaded (or the report reopened)."""
    p = _project()
    _take_lock(p)
    if S.batch:
        return p
    S.live = None
    S.edit = p
    p.last_backup = None
    inst = _open_instance(p)
    if inst:
        if not desktop.bridge_available(inst["pid"]):
            raise RuntimeError(f"'{p.name}' is open in Power BI Desktop, and this Desktop cannot reload files "
                               "(older version, or Options > Security > Desktop Bridge is off). Use edit_report "
                               "(closes, edits, reopens once for all steps), or desktop(action='close') first.")
        S.live = _live_prepare(p, inst)
    return p


def _conn_is(p: rpt.ReportProject) -> bool:
    """The current connection is to this project's report (not another open report)."""
    if S.conn is None:
        return False
    window = _conn_inst()
    if window is None:   # nothing to look at: the name is all there is
        return (S.conn.label or "").strip().lower() == p.name.strip().lower()
    inst = _open_instance(p)
    return inst is not None and inst["pid"] == window["pid"]


def _resolver(p: rpt.ReportProject):
    """Field lookup for report edits: the project's model files, plus the live model when the connected report is
    this project (another open report's model says nothing about this one's fields)."""
    live = None
    if _conn_is(p):
        try:
            live = tom.field_resolver(S.conn)
        except Exception:
            live = None
    return p.make_resolver(live)


def _after_edit(p: rpt.ReportProject, backup_id: str, fields: dict) -> dict:
    bad, skipped = p.new_schema_problems(backup_id)
    if bad:   # the caller's clean-up (undo_failed_edit, or edit_report for its step) puts the files back
        raise rpt.ReportError("SCHEMA_INVALID: the edit was undone, because the result breaks Microsoft's report "
                              "format and Power BI Desktop may refuse to open it: " + "; ".join(bad))
    if skipped:
        fields = {**fields, "schemaCheck": f"skipped ({skipped})"}
    if not S.batch:
        S.edit = None   # the edit went through: from here on it is undone with backup(action='undo'), not here
    check = p.validate(fetch_schemas=False)
    out = {"ok": check["ok"], "backup": backup_id, **fields}
    if not check["ok"]:
        out["problems"] = check["problems"]
    if S.live and not S.batch:
        live, S.live = S.live, None
        out.update(_live_finish(p, live, check["ok"]))
    return out


# ---------------------------------------------------------------- connection

@mcp.tool()
def status() -> dict:
    """Open Power BI Desktop reports, current connection and current project. Auto-connects if exactly one report is open."""
    from . import lane
    busy = lane.stuck()
    inst = desktop.list_instances() if desktop.IS_WIN else []
    if not busy and S.conn is None and len([i for i in inst if i["port"]]) == 1:
        try:
            _conn()
        except Exception:
            pass
    reports = []
    for i in inst:
        item = {"report": i["report"], "port": i["port"]}
        st = desktop.app_state(i["pid"]) if desktop.bridge_available(i["pid"]) else None
        if st and st.get("currentFilePath"):
            item["file"] = st["currentFilePath"]
            if st["currentFilePath"].lower().endswith(".pbix"):
                item["note"] = desktop.PBIX_GUIDE
        reports.append(item)
    out = {
        "openReports": reports,
        "connectedTo": S.conn.label if S.conn else None,
        "project": str(S.project.pbip) if S.project else None,
    }
    if settings.safe_mode():
        out["safeMode"] = tools_safe_note()
    try:
        from . import compat
        c = compat.assess()
        if c["status"] == "warn":
            out["compatibility"] = c["message"]
    except Exception:
        pass
    if busy:
        out["busy"] = (f"The earlier call {busy['label']} is still waiting on Power BI Desktop ({busy['seconds']} s, "
                       f"at: {busy['step'] or 'unknown step'}). Other calls wait until it ends; if a dialog is open "
                       "in Desktop, answer it.")
    return out


@mcp.tool()
def connect(report: Optional[str] = None) -> dict:
    """Connect to an open report's model. report = name shown in the Desktop title bar (or its port). Omit if only one is open."""
    inst = desktop.find_instance(report)
    if not inst["port"]:
        raise RuntimeError(f"{inst['report']} is still loading. Try again in a few seconds.")
    S.conn = tom.Connection(inst["port"], inst["report"])
    with S.conn.model() as (db, model):
        n_tables = model.Tables.Count
    path = desktop.file_of(inst)
    if S.project is None or S.project.name.lower() != inst["report"].lower() or (path and not desktop.same_file(path, S.project.pbip)):
        hit = _project_file(inst, inst["report"])
        if hit:
            S.project = rpt.ReportProject(hit)
    return {"connected": inst["report"], "port": inst["port"], "tables": n_tables,
            "project": str(S.project.pbip) if S.project else None}


@mcp.tool()
def find_projects(folder: Optional[str] = None) -> list[str]:
    """Search for .pbip project files. Default: Documents, Desktop, OneDrive and Downloads."""
    return rpt.find_projects(folder) if folder else _search_projects()


@mcp.tool()
def set_project(pbip_path: str) -> dict:
    """Choose the .pbip project that report tools edit."""
    S.project = rpt.ReportProject(pbip_path)
    return S.project.summary()


# ---------------------------------------------------------------- model: read

@mcp.tool()
def describe_model(table: Optional[str] = None, include_expressions: bool = True) -> dict:
    """Tables, columns, measures (with DAX), relationships, Power Query, roles and parameters of the live model.
    Pass table to describe one table only; include_expressions=False for a short overview of big models.
    With no report open, the project's saved files are read instead: tables, columns, measures, relationships."""
    p = S.project
    if S.conn is None and p is not None and p.model_dir and not any(i["port"] for i in desktop.list_instances()):
        return _describe_files(p, include_expressions, table)
    return tom.describe(_conn(), include_expressions, table)


def _describe_files(p: rpt.ReportProject, include_expressions: bool, table: Optional[str]) -> dict:
    """tom.describe for a report that is not open, as far as the files are read. What is left out is said."""
    from .quality import file_measures
    measures = {(m["table"], m["name"]): m for m in file_measures(p.model_dir)}
    tables = []
    for t, fields in rpt.read_model_fields(p.model_dir).items():
        if table and t.lower() != table.lower():
            continue
        cols, ms = [], []
        for n, f in fields.items():
            hidden = {"hidden": True} if f.get("hidden") else {}
            if f["kind"] == "column":
                cols.append({"name": n, "dataType": f["dataType"], "type": "Calculated" if f.get("calculated") else "Data", **hidden})
            else:
                m = measures.get((t, n), {})
                ms.append({"name": n, **({"expression": m["expression"]} if include_expressions and m else {}),
                           **({"hidden": True} if m.get("hidden") else {})})
        tables.append({"name": t, "columns": cols, "measures": ms})
    rels = [r for r in rpt.read_model_relationships(p.model_dir)
            if not table or table.lower() in (str(r.get("fromTable")).lower(), str(r.get("toTable")).lower())]
    return {"source": "files", "note": "The report is not open: this is the model as last saved. Not read from the "
            "files: roles, hierarchies, Power Query, parameters, number formats, calculated column DAX. Open the "
            "report for those.", "tables": tables, "relationships": rels}


@mcp.tool()
def run_dax_query(query: str, max_rows: int = 200) -> dict:
    """Run a DAX query (EVALUATE ...) or DMV query against the live model and return the rows."""
    import re as _re
    body = _re.sub(r"/\*.*?\*/|(?://|--)[^\n]*", "", query, flags=_re.S).strip()
    if (_re.match(r"(?i)select\b", body) and not _re.search(r"(?i)\$system\.|\bfrom\s*\[", body)) \
            or _re.match(r"(?i)(with|insert|update|delete)\b", body):
        raise RuntimeError("BAD_QUERY: this looks like SQL. The model answers DAX: e.g. EVALUATE 'Sales', "
                           "EVALUATE SUMMARIZECOLUMNS('Date'[Year], \"Total\", [Total Sales]), or "
                           "EVALUATE TOPN(10, 'Sales'). (SELECT works only for DMVs: SELECT * FROM $SYSTEM.TMSCHEMA_TABLES.)")
    return _conn().query(query, max_rows=max_rows)


@mcp.tool()
def validate_dax(expression: str, kind: str = "measure", table: Optional[str] = None) -> dict:
    """Check a DAX expression before saving it.
    kind='measure': evaluates a scalar expression at grand-total level and returns the value.
    kind='table': evaluates a table expression and returns its first 10 rows."""
    dax = f'EVALUATE ROW("Result", {expression})' if kind == "measure" else f"EVALUATE TOPN(10, {expression})"
    try:
        r = _conn().query(dax, max_rows=10)
        return {"valid": True, "sample": r["rows"], **({"sampleIs": "the value over all data, without any filter"} if kind == "measure" else {}),
                "columns": r["columns"], "ms": r["ms"]}
    except tom.ModelError as e:
        return {"valid": False, "error": str(e)}


@mcp.tool()
def measure_dependencies(measure: Optional[str] = None) -> dict:
    """What each measure references (tables, columns, other measures). Filter to one measure by name."""
    dmv = ("SELECT [OBJECT_TYPE],[TABLE],[OBJECT],[REFERENCED_OBJECT_TYPE],[REFERENCED_TABLE],[REFERENCED_OBJECT] "
           "FROM $SYSTEM.DISCOVER_CALC_DEPENDENCY WHERE [OBJECT_TYPE] = 'MEASURE'")
    r = _conn().query(dmv, max_rows=5000)
    out = {}
    for row in r["rows"]:
        name = row[2]
        if measure and str(name).lower() != measure.lower():
            continue
        out.setdefault(name, []).append(f"{row[3]}: {row[4]}[{row[5]}]" if row[4] else f"{row[3]}: {row[5]}")
    return out


@mcp.tool()
def profile_measures(table: Optional[str] = None, top: int = 15, group_by: Optional[str] = None) -> list[dict]:
    """Time every measure (slowest first). group_by='Table[Column]' times each measure split by that column,
    which is closer to how visuals use them."""
    c = _conn()
    results = []
    for t, m in tom.measure_names(c, table):
        if group_by:
            tbl, col = group_by.split("[", 1)
            dax = f'EVALUATE SUMMARIZECOLUMNS({tom.q(tbl.strip().strip("\'"))}{tom.b(col.rstrip("]"))}, "v", {tom.b(m)})'
        else:
            dax = f'EVALUATE ROW("v", {tom.b(m)})'
        try:
            r = c.query(dax, max_rows=1)
            results.append({"measure": f"{t}[{m}]", "ms": r["ms"], "rows": r["rowCount"]})
        except tom.ModelError as e:
            results.append({"measure": f"{t}[{m}]", "error": str(e)[:300]})
    results.sort(key=lambda x: x.get("ms", 1e9), reverse=True)
    return results[:top]


@mcp.tool()
def profile_table(table: str, sample_rows: int = 5) -> dict:
    """Row count, and per column: distinct values, blanks, min/max; plus sample rows."""
    c = _conn()
    tname, cols = tom.column_list(c, table)
    tq = tom.q(tname)
    out = {"table": tname, "rows": c.query(f'EVALUATE ROW("n", COUNTROWS({tq}))')["rows"][0][0]}
    prof = []
    for col, dtype in cols:
        ref = f"{tq}{tom.b(col)}"
        parts = [f'"distinct", DISTINCTCOUNT({ref})', f'"blank", COUNTBLANK({ref})']
        if dtype not in ("String", "Boolean", "Binary"):
            parts += [f'"min", MIN({ref})', f'"max", MAX({ref})']
        try:
            r = c.query(f"EVALUATE ROW({', '.join(parts)})")
            prof.append({"column": col, "type": dtype, **dict(zip([x.strip("[]") for x in r["columns"]], r["rows"][0]))})
        except tom.ModelError as e:
            prof.append({"column": col, "type": dtype, "error": str(e)[:200]})
    out["columns"] = prof
    out["sample"] = c.query(f"EVALUATE TOPN({int(sample_rows)}, {tq})", max_rows=sample_rows)
    return out


# ---------------------------------------------------------------- model: write

@mcp.tool()
def create_measure(table: str, name: str, expression: str, format_string: Optional[str] = None,
                   display_folder: Optional[str] = None, description: Optional[str] = None,
                   hidden: Optional[bool] = None, allow_errors: bool = False) -> dict:
    """Create or update a measure (live). format_string e.g. '#,0', '0.0%', '\\$#,0.00'. Invalid DAX
    (syntax, unknown names) is refused unless allow_errors=True; one failing only at the grand total is saved with
    a note in check."""
    pre = _measure_precheck(table, name, expression)
    if pre and not allow_errors:
        raise tom.ModelError(f"DAX_ERROR: {table}[{name}] was not saved: {pre}")
    snap = _snapshot(f"measure-{name}")
    action = tom.upsert_measure(_conn(), table, name, expression, format_string, display_folder, description, hidden)
    check = validate_dax(f"[{name}]")
    out = {"measure": f"{table}[{name}]", "action": action, "check": check, "snapshot": snap}
    if pre:
        out["warning"] = f"Saved with an error (allow_errors=True): {pre}"
    elif not check.get("valid"):
        out["note"] = ("The DAX is valid, but at the grand total it returns an error (see check). That is normal for "
                       "a measure meant only for rows of a visual; otherwise fix it.")
    return out


# Engine messages that mean the DAX itself is wrong (not that it fails in one filter context)
_DAX_DEFINITION_ERRORS = (r"syntax|cannot be found|Failed to resolve|cannot be determined|only accepts|was not found|"
                          r"is not valid|doesn't exist|does not exist|too (?:many|few) arguments|wrong number of "
                          r"arguments|circular dependency|unexpected|expects|not a valid|could not be resolved")


def _measure_precheck(table: str, name: str, expression: str) -> Optional[str]:
    """None if the measure's DAX is sound, else the engine's message (the part that says what is wrong).
    Checked in a query (DEFINE MEASURE), so nothing in the model changes."""
    import re as _re
    col = f"{tom.q(table)}[{name.replace(']', ']]')}]"
    dax = f"DEFINE MEASURE {col} = \n{expression}\n\nEVALUATE ROW(\"r\", {col})"
    try:
        _conn().query(dax, max_rows=1)
        return None
    except tom.NotConnected:
        raise
    except Exception as e:   # noqa: BLE001
        msg = str(e).strip()
        if not _re.search(_DAX_DEFINITION_ERRORS, msg, _re.I):
            return None
        # say it in terms of the expression, not of the check query around it
        msg = _re.sub(r"\s*\(DEFINE MEASURE.*$", "", msg, flags=_re.S)
        if _re.search(r"syntax for 'EVALUATE'|syntax for '\)'", msg):
            msg = "the brackets, parentheses or quotes don't match: one is missing or extra."
        msg = _re.sub(r"Query \((\d+), (\d+)\)",
                      lambda m: f"(line {max(1, int(m.group(1)) - 1)}, column {m.group(2)})", msg)
        return _re.sub(r"\s+", " ", msg)[:400]


@mcp.tool()
def create_calculated_column(table: str, name: str, expression: str, format_string: Optional[str] = None,
                             data_type: Optional[str] = None) -> dict:
    """Create or update a DAX calculated column (live)."""
    snap = _snapshot(f"calccol-{name}")
    return {"column": f"{table}[{name}]", "action": tom.upsert_calculated_column(_conn(), table, name, expression, format_string, data_type),
            "snapshot": snap}


@mcp.tool()
def create_calculated_table(name: str, expression: str) -> dict:
    """Create or update a DAX calculated table, e.g. a date table with CALENDAR(...). It is calculated at once."""
    snap = _snapshot(f"calctable-{name}")
    out = {"table": name, "action": tom.create_calculated_table(_conn(), name, expression), "snapshot": snap}
    err = tom.calculate_table(_conn(), name)
    if err:
        out["warning"] = (f"Saved, but calculating it failed: {err}. Fix the expression, or run "
                          "desktop(action='refresh') once the tables it uses are loaded.")
    else:
        out["calculated"] = True
    return out


@mcp.tool()
def create_import_table(name: str, m_expression: str, columns: Optional[list[dict]] = None) -> dict:
    """Add a Power Query (M) import table. columns: [{"name": "OrderID", "type": "int64"}, ...]
    (types: string, int64, double, decimal, datetime, boolean). Then call refresh_data() to load it."""
    snap = _snapshot(f"table-{name}")
    return {"table": name, "action": tom.create_import_table(_conn(), name, m_expression, columns), "snapshot": snap,
            "next": "Call refresh_data() to load the data."}


@mcp.tool()
def add_column(table: str, name: str, data_type: str = "string", source_column: Optional[str] = None) -> dict:
    """Add a data (source) column to an import table, mapped to a Power Query output column."""
    snap = _snapshot(f"col-{name}")
    return {"column": f"{table}[{name}]", "action": tom.add_data_column(_conn(), table, name, data_type, source_column), "snapshot": snap}


@mcp.tool()
def get_power_query(table: str) -> dict:
    """The Power Query (M) script behind a table."""
    d = tom.describe(_conn(), True, table)
    if not d["tables"]:
        raise RuntimeError(f"Table not found: {table}")
    return {"table": d["tables"][0]["name"], "partitions": d["tables"][0].get("partitions", [])}


@mcp.tool()
def set_power_query(table: str, m_expression: str) -> dict:
    """Replace a table's Power Query (M) script (live). Call refresh_data() afterwards."""
    snap = _snapshot(f"pq-{table}")
    old = tom.set_power_query(_conn(), table, m_expression)
    return {"table": table, "previous": old, "snapshot": snap, "next": "Call refresh_data() to reload."}


@mcp.tool()
def set_shared_query(name: str, m_expression: str, description: Optional[str] = None) -> dict:
    """Create or update a shared query or parameter (Model.Expressions),
    e.g. a parameter: '"C:\\Data" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]'."""
    snap = _snapshot(f"expr-{name}")
    return {"expression": name, "action": tom.upsert_expression(_conn(), name, m_expression, description), "snapshot": snap}


@mcp.tool()
def create_relationship(from_table: str, from_column: str, to_table: str, to_column: str,
                        cardinality: str = "many-to-one", cross_filter: str = "single", active: bool = True) -> dict:
    """Create a relationship. Usual case: from = fact table (many side), to = dimension (one side).
    cardinality: many-to-one | one-to-one | many-to-many | one-to-many. cross_filter: single | both."""
    snap = _snapshot("relationship")
    out = {"relationship": tom.create_relationship(_conn(), from_table, from_column, to_table, to_column, cardinality, cross_filter, active),
           "snapshot": snap}
    # a new relationship cannot be used in queries until the engine has calculated it
    err = tom.calculate_table(_conn(), from_table)
    if err:
        out["warning"] = f"Created, but not usable until calculated: {err}. Run desktop(action='refresh')."
    return out


@mcp.tool()
def update_relationship(relationship: str, active: Optional[bool] = None, cross_filter: Optional[str] = None,
                        delete: bool = False) -> Any:
    """Change or delete a relationship. relationship = its name or 'Sales[CustomerID] -> Customer[CustomerID]'."""
    _snapshot("relationship-update")
    return tom.update_relationship(_conn(), relationship, active, cross_filter, delete)


@mcp.tool()
def create_hierarchy(table: str, name: str, levels: list[str]) -> dict:
    """Create (or replace) a hierarchy, levels top-down, e.g. ['Year', 'Quarter', 'Month']."""
    _snapshot(f"hier-{name}")
    return {"hierarchy": f"{table}/{name}", "action": tom.create_hierarchy(_conn(), table, name, levels)}


@mcp.tool()
def create_calculation_group(name: str, items: list[dict], column_name: str = "Name", precedence: int = 0) -> dict:
    """Create a calculation group. items: [{"name": "YTD", "expression": "CALCULATE(SELECTEDMEASURE(), DATESYTD('Date'[Date]))",
    "format": optional dynamic format DAX}]. Turns on 'discourage implicit measures' (required)."""
    _snapshot(f"calcgroup-{name}")
    return {"calculationGroup": name, "action": tom.create_calculation_group(_conn(), name, items, column_name, precedence)}


@mcp.tool()
def create_role(name: str, table_filters: dict[str, str], permission: str = "Read") -> dict:
    """Create or update a row-level security role. table_filters: {"Sales": "[Region] = \\"West\\""}.
    Test it with test_role."""
    _snapshot(f"role-{name}")
    return {"role": name, "action": tom.upsert_role(_conn(), name, table_filters, permission)}


@mcp.tool()
def test_role(role: str, query: str, effective_user: Optional[str] = None) -> dict:
    """Run a DAX query as a security role (and optionally as a user, for USERPRINCIPALNAME() rules) to prove RLS works."""
    return _conn().query(query, max_rows=100, roles=role, effective_user=effective_user)


@mcp.tool()
def set_property(kind: str, name: str, property: str, value: Any, table: Optional[str] = None) -> dict:
    """Set any property. kind: table | column | measure | hierarchy | role | expression | model.
    Common: Name (rename), Description, FormatString, DisplayFolder, IsHidden, DataType, SummarizeBy, SortByColumn,
    DataCategory (City, Country, ImageUrl...), Expression. A rename also updates the DAX that uses it and, for the
    current project, its visuals, filters and bookmarks."""
    _snapshot(f"prop-{name}-{property}")
    r = tom.set_property(_conn(), kind, name, property, value, table)
    if property.lower() == "name" and kind in ("measure", "column", "table") and r.get("old") != r.get("new"):
        old_table = r["old"] if kind == "table" else r["table"]
        p = S.project
        if p is not None and _conn_is(p):
            uses = p.rename_references(kind, old_table, r["old"], r["new"], write=False)
            if uses:
                try:
                    pe = _editable()
                    b = pe.backup(f"rename-{r['old']}")
                    pe.rename_references(kind, old_table, r["old"], r["new"])
                    r["report"] = _after_edit(pe, b, {"filesUpdated": uses})
                except Exception as e:
                    raise RuntimeError(
                        f"The {kind} IS renamed in the model ({r['old']!r} -> {r['new']!r}), but updating the report "
                        f"files that use it failed: {str(e)[:300]}. Retry by renaming it back and again, or undo the "
                        "rename with backup(action='undo').") from e
            else:
                r["report"] = "no visual, filter or bookmark uses it"
        else:
            r["warning"] = ("The report files were not updated (no project set for this report): visuals that use "
                            f"the old name {r['old']!r} show an error until rebound: rebind them with visual(action='set_fields'), or "
                            "undo the rename (backup(action='undo')), set the project (project(action='set')) and "
                            "rename again so the report files are updated too.")
    return r


@mcp.tool()
def delete_model_object(kind: str, name: str, table: Optional[str] = None) -> dict:
    """Delete a table, column, measure, hierarchy, role, expression or relationship. A snapshot is saved first."""
    snap = _snapshot(f"delete-{kind}-{name}")
    return {"deleted": f"{kind} {name}", "result": tom.delete_object(_conn(), kind, name, table), "snapshot": snap}


@mcp.tool()
def execute_tmsl(tmsl: str) -> dict:
    """Advanced: run a raw TMSL JSON command (createOrReplace, alter, delete...) against the live model."""
    _snapshot("tmsl")
    return tom.execute_tmsl(_conn(), tmsl)


@mcp.tool()
def list_model_snapshots() -> list[str]:
    """Model snapshots (.bim) taken automatically before each model change. Read one to see or restore an old definition."""
    if not SNAP_DIR.is_dir():
        return []
    return sorted((str(p) for p in SNAP_DIR.rglob("*.bim")), reverse=True)[:40]


# ---------------------------------------------------------------- desktop

@mcp.tool()
def open_report(pbip_path: Optional[str] = None) -> dict:
    """Open a .pbip in Power BI Desktop (default: the current project), wait until loaded, and connect to it."""
    path = pbip_path or (str(S.project.pbip) if S.project else None)
    if not path:
        raise RuntimeError("Give pbip_path or call set_project first.")
    if pbip_path:
        S.project = rpt.ReportProject(pbip_path)
    try:
        inst = desktop.instance_for(path)
    except desktop.StillOpening:
        inst = None   # open_report waits for that window
    if inst and inst["port"]:   # never start a second copy of the same report
        note = "already open"
    else:
        inst = desktop.open_report(path)
        note = "opened"
    S.conn = tom.Connection(inst["port"], inst["report"])
    S.port_pid[inst["port"]] = inst["pid"]
    if note == "opened":
        _remember_load(inst)
    out = {"opened": inst["report"], "port": inst["port"], "status": note}
    try:
        popups = desktop.dismiss_popups(_ref(inst))
        extra = desktop.cleanup_instances(close_untitled=True)
        if popups:
            out["dismissed"] = popups
        if extra["closedUntitled"]:
            out["closedBlankWindows"] = len(extra["closedUntitled"])
    except Exception as e:
        log.warning("post-open cleanup failed: %s", e)
    return out


@mcp.tool()
def close_report(report: Optional[str] = None, save: bool = True, force: bool = False) -> dict:
    """Close a report in Desktop. Saves first by default (a failed save stops the close). save=False refuses
    when there are unsaved changes unless force=True; force=True also ends the process if it doesn't close
    (unsaved changes are lost)."""
    inst = desktop.find_instance(report)
    r = desktop.close_report(_ref(inst), save_first=save, force=force)
    if S.conn and S.conn.port == inst["port"]:
        S.conn = None
    return r


@mcp.tool()
def save_report(report: Optional[str] = None) -> dict:
    """Save the open report in Power BI Desktop and confirm the files were written."""
    inst = desktop.find_instance(report)
    mine = S.project is not None and S.project.name.lower() == inst["report"].lower()   # only used if Desktop does not tell its file
    r = desktop.save(_ref(inst), project_dir=str(S.project.pbip.parent) if mine else None)
    return {"saved": r["report"], "verified": r.get("verified"), "method": r.get("method"),
            **{k: r[k] for k in ("note", "notSaved") if r.get(k)}}


# refresh errors that Desktop's own window can solve (sign-in, privacy levels); anything else is reported as it is
_NEEDS_DESKTOP = re.compile(r"credential|authenticat|unauthori[sz]ed|access (is|was) (denied|forbidden)|log ?in failed|sign.?in|"
                            r"privacy|Formula\.Firewall|0x80040E4D", re.I)
REFRESH_START_S = 30   # Desktop shows its refresh dialog within seconds; none by now means the click did nothing


@mcp.tool()
def refresh_data(report: Optional[str] = None, timeout_seconds: int = 900) -> dict:
    """Reload the data and wait until it is done. If a source needs a sign-in, Desktop's own Refresh button is
    pressed so it can ask the user. If the report's files were reloaded in place since it opened (Desktop cannot
    refresh after that), it is saved and reopened first."""
    if report:
        inst = desktop.find_instance(report)
        c = _conn_for(inst)
    else:
        c = _conn()
        inst = next((i for i in desktop.list_instances() if i["port"] == c.port), None)
    window = _ref(inst) if inst else report or c.label
    started = time.time()
    done: dict = {}
    if inst and desktop.was_reloaded(inst["pid"]):
        path = (desktop.app_state(inst["pid"]) or {}).get("currentFilePath")
        if not path:
            return {"refreshed": False, "note": "Desktop cannot refresh after its files were reloaded, and its file path "
                    "could not be read: save, close and open the report, then refresh."}
        project = S.project
        desktop.close_report(_ref(inst), save_first=True)   # a failed save stops here, nothing lost
        S.conn = None
        try:
            open_report(path)
        finally:
            S.project = project or S.project
        c = _conn()
        window = _which(None) or c.label
        done["reopened"] = "Desktop cannot refresh after an in-place reload, so the report was saved and reopened first"

    def through_engine() -> dict:
        r = tom.refresh_model(c)
        if r["ok"]:   # Desktop does not count data loaded this way as unsaved: without this a save leaves it out
            with c.model() as (_db, model):
                tom.mark_unsaved(model, c.port)
            pid = S.port_pid.get(c.port)
            if pid:
                S.unsaved_model[pid] = True
        return {"refreshed": r["ok"], **done, "via": "engine (TMSL)", "seconds": round(time.time() - started),
                "messages": r["messages"], "lastRefresh": tom.max_refreshed(c)}

    new = tom.unloaded_tables(c)
    if new:
        done["loadedNewTables"] = new
    first = through_engine()   # Desktop's button often ignores the click, so the data is loaded directly
    if first["refreshed"] or not _NEEDS_DESKTOP.search(" ".join(first["messages"])):
        if not first["refreshed"] and new:
            first["notLoaded"] = first.pop("loadedNewTables")
        return first
    done.pop("loadedNewTables", None)
    failed = {**done, "refreshed": False, "messages": first["messages"], "note": "A data source needs a sign-in or a "
              "privacy setting that only the user can give: ask them to press Refresh in Power BI Desktop (or Transform "
              "data > Data source settings), then refresh again."}
    before = tom.max_refreshed(c)
    clicked = time.time()
    seen_dialog = False
    try:
        desktop.click_ribbon(window, ("Refresh",), tab="Home")
    except Exception as e:
        log.warning("Refresh button failed: %s", e)
        return failed
    while time.time() - started < timeout_seconds:
        time.sleep(1)
        try:
            after = tom.max_refreshed(c)
        except Exception:
            after = None
        if after and after != before:
            time.sleep(2)
            return {"refreshed": True, **done, "seconds": round(time.time() - started), "lastRefresh": after}
        if not seen_dialog:
            try:
                seen_dialog = any(not w["main"] for w in desktop.list_windows(window))
            except Exception:
                seen_dialog = True   # cannot tell: wait as long as asked
            if not seen_dialog and time.time() - clicked > REFRESH_START_S:
                return failed
    popups = desktop.dismiss_popups(window)
    try:
        dialogs = [w for w in desktop.list_windows(window) if not w["main"] or w.get("notices")]
    except Exception:
        dialogs = []
    return {"refreshed": False, **done, "dismissed": popups, "waiting": dialogs, "note": "No refresh detected yet. A dialog (credentials or an error) may be waiting in Desktop: take a screenshot."}


@mcp.tool()
def screenshot(report: Optional[str] = None) -> Image:
    """Screenshot of the Power BI Desktop window, to check what a report or visual looks like."""
    return Image(data=desktop.screenshot(report), format="png")


@mcp.tool()
def click_desktop_button(name: str, tab: Optional[str] = None, report: Optional[str] = None) -> dict:
    """Click a ribbon button in Power BI Desktop by its label (e.g. name='Publish', tab='Home')."""
    return {"clicked": desktop.click_ribbon(report, (name,), tab=tab)}


# ---------------------------------------------------------------- report: read

@mcp.tool()
def list_pages() -> dict:
    """Pages of the current project's report (works whether or not it is open)."""
    return _project().summary()


@mcp.tool()
def list_visuals(page: str) -> list[dict]:
    """Visuals on a page: name, type, title, position, bound fields. page = display name, id, or position (1, 2, ...)."""
    return _project().list_visuals(page)


@mcp.tool()
def get_visual_json(page: str, visual: str) -> dict:
    """The raw visual.json of one visual (visual = name from list_visuals, or its title)."""
    return _project().get_visual_json(page, visual)


@mcp.tool()
def visual_types() -> dict:
    """Supported visual types and their field wells (roles)."""
    return rpt.VISUAL_ROLES


# ---------------------------------------------------------------- report: pages

@mcp.tool()
def add_page(display_name: str, width: int = 1280, height: int = 720, position: Optional[int] = None) -> dict:
    """Add a report page."""
    _project().check_page_name(display_name)   # checks run before Desktop is touched: a mistake changes nothing
    if not str(display_name or "").strip():
        raise rpt.ReportError("INVALID_ARGUMENT: display_name must not be empty.")
    p = _editable()
    b = p.backup(f"add-page-{display_name}")
    pid = p.add_page(display_name, width, height, position)
    return _after_edit(p, b, {"page": pid, "displayName": display_name})


@mcp.tool()
def update_page(page: str, display_name: Optional[str] = None, width: Optional[int] = None, height: Optional[int] = None,
                hidden: Optional[bool] = None, background_color: Optional[str] = None) -> dict:
    """Rename, resize, hide/show a page or set its background colour (hex like '#F5F5F5'). A background image the
    page has stays."""
    pp = _project()
    pid = pp.resolve_page(page)
    if background_color:
        rpt.hex_color(background_color, "background_color")
    if display_name:
        pp.check_page_name(display_name, except_page=pid)
    p = _editable()
    b = p.backup("update-page")
    p.update_page(page, display_name, width, height, hidden, background_color)
    return _after_edit(p, b, {"page": page})


@mcp.tool()
def delete_page(page: str) -> dict:
    """Delete a page and all its visuals."""
    _project().resolve_page(page)
    p = _editable()
    b = p.backup(f"delete-page-{page}")
    links = p.delete_page(page)
    return _after_edit(p, b, {"deleted": page, **links})


def _page_for(p: rpt.ReportProject, page: str, width: Optional[int], height: Optional[int], size: tuple[int, int]) -> str:
    """The page with this name, or a new one."""
    pid = p.page_or_none(page)
    if pid is None:
        return p.add_page(page, width or size[0], height or size[1])
    if width or height:
        p.update_page(pid, width=width, height=height)
    return pid


def _shows_field(p: rpt.ReportProject, exprs: list[dict], skip: str) -> list[str]:
    """Visuals on other pages that show one of these columns."""
    from .quality import field_refs
    want = {(e["Column"]["Expression"]["SourceRef"]["Entity"].casefold(), e["Column"]["Property"].casefold()) for e in exprs}
    out = []
    for pid in p._pages_meta().get("pageOrder", []):
        if pid == skip or p.page_kind(pid) == "Tooltip":
            continue
        for vf in sorted((p.pages_dir / pid / "visuals").glob("*/visual.json")):
            d = rpt.read_json(vf)
            v = d.get("visual") or {}
            if "slicer" in (v.get("visualType") or "").lower():
                continue
            if any((t.casefold(), (f or "").casefold()) in want for t, f in field_refs(v.get("query"))):
                out.append(f"{p._page_display(pid)}: {rpt._visual_title(d) or v.get('visualType')}")
    return out


@mcp.tool()
def make_tooltip_page(page: str, fields: Optional[list[str]] = None, width: Optional[int] = None,
                      height: Optional[int] = None) -> dict:
    """Page that pops up when a chart is hovered: a new one (320x240), or an existing page turned into one. Then add
    small visuals to it, and choose it for a chart with format_visual(tooltip_page=...). fields=['Table[Column]']:
    also shown by itself on every visual that uses the column."""
    pp = _project()
    exprs = pp.binding_fields(fields, _resolver(pp))
    known = pp.page_or_none(page)
    if known:
        pp.check_can_hide(known)
    p = _editable()
    b = p.backup(f"tooltip-page-{page}")
    pid = _page_for(p, page, width, height, (320, 240))
    p.bind_page(pid, "Tooltip", exprs)
    w, h = p._page_size(pid)
    out: dict = {"page": pid, "displayName": p._page_display(pid), "type": "Tooltip", "size": f"{w}x{h}"}
    if w > 640 or h > 480:
        out["note"] = f"{w}x{h} is large for a tooltip: it can cover the chart. Give width and height, e.g. 320 and 240."
    return _after_edit(p, b, out)


@mcp.tool()
def make_drillthrough_page(page: str, fields: list[str], keep_filters: Optional[bool] = None, back_button: bool = True,
                           width: Optional[int] = None, height: Optional[int] = None) -> dict:
    """Detail page opened by right-clicking a data point > Drill through, filtered to that value: a new page, or an
    existing one turned into one. fields=['Table[Column]']. keep_filters: the other filters of the source page
    come along (default: yes, or as the page has it). Adds a back button unless the page has one (40x40; at 16,16
    on a new page: put a heading beside it, from x=64)."""
    pp = _project()
    exprs = pp.binding_fields(fields, _resolver(pp))
    if not exprs:
        raise rpt.ReportError("INVALID_ARGUMENT: fields: give at least one column, e.g. ['Sales[Region]'].")
    known = pp.page_or_none(page)
    if known:
        pp.check_can_hide(known)
    p = _editable()
    b = p.backup(f"drillthrough-page-{page}")
    pid = _page_for(p, page, width, height, (1280, 720))
    p.bind_page(pid, "Drillthrough", exprs, keep_filters)
    out: dict = {"page": pid, "displayName": p._page_display(pid), "type": "Drillthrough"}
    if back_button and p.back_button(pid) is None:
        out["backButton"] = p.add_back_button(pid)
        pos = rpt.read_json(p.back_button(pid))["position"]
        out["backButtonPosition"] = {k: pos[k] for k in ("x", "y", "width", "height")}
    out["reachedFrom"] = _shows_field(p, exprs, pid)[:20]
    if not out["reachedFrom"]:
        out["warning"] = "No visual on another page shows these columns yet, so nobody can drill through to this page."
    return _after_edit(p, b, out)


@mcp.tool()
def make_normal_page(page: str) -> dict:
    """Turn a tooltip or drillthrough page back into a normal, visible page. Its visuals stay."""
    pid = _project().resolve_page(page)
    if _project().page_kind(pid) is None:
        raise rpt.ReportError(f"INVALID_ARGUMENT: {page!r} is already a normal page.")
    p = _editable()
    b = p.backup(f"normal-page-{page}")
    p.bind_page(pid, None)
    out = {"page": pid, "type": "normal"}
    used = [f"{p._page_display(k['page'])}: {k['visual']}" for k in p.links() if k["target"] == pid and k["how"] == "tooltip"]
    if used:
        out["note"] = f"Still chosen as tooltip by {used}: clear it with format_visual(tooltip_page='')."
    return _after_edit(p, b, out)


@mcp.tool()
def duplicate_page(page: str, new_display_name: str) -> dict:
    """Copy a page with all its visuals."""
    _project().resolve_page(page)
    _project().check_page_name(new_display_name)
    p = _editable()
    b = p.backup("duplicate-page")
    return _after_edit(p, b, {"page": p.duplicate_page(page, new_display_name)})


@mcp.tool()
def reorder_pages(pages: list[str], active_page: Optional[str] = None) -> dict:
    """Set page order (pages not listed keep their order after these) and optionally the page the report opens on."""
    p = _editable()
    b = p.backup("reorder-pages")
    order = p.set_page_order(pages)
    if active_page:
        p.set_active_page(active_page)
    return _after_edit(p, b, {"order": order})


# ---------------------------------------------------------------- report: visuals

@mcp.tool()
def add_visual(page: str, visual_type: str, fields: dict[str, Any], title: Optional[str] = None,
               x: Optional[float] = None, y: Optional[float] = None, width: float = 400, height: float = 300,
               sort_by: Optional[str] = None, sort_descending: bool = True, slicer_mode: Optional[str] = None,
               alt_text: Optional[str] = None) -> dict:
    """Add a visual. fields maps field wells to fields, e.g. clusteredColumnChart {"Category": ["Product[Category]"],
    "Y": ["Sales[Total Sales]"]}; lineChart also "Series"; card/tableEx {"Values": [...]}; pivotTable (matrix) "Rows",
    "Columns", "Values"; slicer {"Values": ["Date[Year]"]} with slicer_mode Dropdown | Basic | Between.
    Numeric columns in value wells are summed; write 'Avg(Table[Col])' etc. for another aggregation.
    A bar chart is clusteredBarChart. alt_text: what it shows, for screen readers.
    No x/y: placed in free space (page 1280x720 by default); on a full page it is made smaller, or put on top with a
    warning: then tidy with page(action='auto_layout'). All types and wells: visual(action='types')."""
    _check_alt_text(alt_text)
    pp = _project()
    pp.resolve_page(page)
    pp.build_query_state(pp.check_visual_type(visual_type), fields or {}, _resolver(pp))
    if sort_by:
        pp.field_expr(sort_by, _resolver(pp))
    p = _editable()
    b = p.backup(f"add-{visual_type}")
    vid, warnings = p.add_visual(page, visual_type, fields, _resolver(p), x, y, width, height, title, sort_by,
                                 sort_descending, slicer_mode)
    if alt_text:
        p.format_visual(page, vid, alt_text=alt_text)
    pos = p.get_visual_json(page, vid)["position"]
    return _after_edit(p, b, {"visual": vid, "position": {k: round(pos[k]) for k in ("x", "y", "width", "height")}, "warnings": warnings})


@mcp.tool()
def add_textbox(page: str, text: str, x: float = 20, y: float = 10, width: float = 600, height: float = 50,
                font_size: int = 20, bold: bool = True) -> dict:
    """Add a text box (e.g. a page heading). Warns when the text won't fit the box at this font size."""
    p = _editable()
    b = p.backup("add-textbox")
    out = {"visual": p.add_textbox(page, text, x, y, width, height, font_size, bold)}
    warn = p.textbox_fit_warning([{"textRuns": [{"value": text, "textStyle": {
        "fontSize": f"{font_size}pt", **({"fontWeight": "bold"} if bold else {})}}]}], width, height)
    if warn:
        out["warnings"] = [warn]
    return _after_edit(p, b, out)


@mcp.tool()
def set_visual_fields(page: str, visual: str, fields: dict[str, Any], replace: bool = True) -> dict:
    """Change the fields of a visual. replace=False appends to the wells instead of replacing them."""
    pp = _project()
    vt = rpt.read_json(pp._visual_path(pp.resolve_page(page), visual)).get("visual", {}).get("visualType", "")
    pp.build_query_state(vt, fields, _resolver(pp))
    p = _editable()
    b = p.backup("set-fields")
    return _after_edit(p, b, {"warnings": p.set_visual_fields(page, visual, fields, _resolver(p), replace)})


@mcp.tool()
def remove_visual_field(page: str, visual: str, field: str) -> dict:
    """Remove a field from a visual. field = as shown by list_visuals (e.g. 'Sales[Total Sales]')."""
    _project()._visual_path(_project().resolve_page(page), visual)
    p = _editable()
    b = p.backup("remove-field")
    return _after_edit(p, b, {"removed": p.remove_visual_field(page, visual, field)})


@mcp.tool()
def change_visual_type(page: str, visual: str, visual_type: str) -> dict:
    """Switch a visual to another type (e.g. clusteredBarChart -> lineChart). Clears type-specific formatting."""
    _project().check_visual_type(visual_type)
    _project()._visual_path(_project().resolve_page(page), visual)
    p = _editable()
    b = p.backup("change-type")
    return _after_edit(p, b, {"warnings": p.change_visual_type(page, visual, visual_type)})


@mcp.tool()
def move_visual(page: str, visual: str, x: Optional[float] = None, y: Optional[float] = None,
                width: Optional[float] = None, height: Optional[float] = None, z: Optional[int] = None) -> dict:
    """Move or resize a visual (page units, default page 1280x720). z = stacking order."""
    _project()._visual_path(_project().resolve_page(page), visual)
    p = _editable()
    b = p.backup("move-visual")
    return _after_edit(p, b, {"position": p.move_visual(page, visual, x, y, width, height, z)})


@mcp.tool()
def format_visual(page: str, visual: str, title: Optional[str] = None, show_title: Optional[bool] = None,
                  title_font_size: Optional[int] = None, title_color: Optional[str] = None,
                  background_color: Optional[str] = None, border_color: Optional[str] = None,
                  data_color: Optional[str] = None, data_labels: Optional[bool] = None,
                  legend: Optional[str] = None, alt_text: Optional[str] = None,
                  tooltip_page: Optional[str] = None) -> dict:
    """Format a visual (visual = its name or title). Colours are hex ('#1F77B4'). legend: 'Top' | 'Bottom' | 'Left' | 'Right' | 'TopCenter' | 'off'.
    alt_text: what the visual shows, for screen readers (at most 250 characters, '' removes it).
    tooltip_page: tooltip page to show on hover (made with page(action='tooltip')); '' = Power BI's own tooltip."""
    _check_alt_text(alt_text)
    given = [k for k, v in list(locals().items()) if v is not None and k not in ("page", "visual", "tooltip_page")]
    for what, c in (("title_color", title_color), ("background_color", background_color),
                    ("border_color", border_color), ("data_color", data_color)):
        if c:
            rpt.hex_color(c, what)
    _project()._visual_path(_project().resolve_page(page), visual)
    p = _editable()
    b = p.backup("format-visual")
    p.format_visual(page, visual, title, show_title, title_font_size, background_color, border_color,
                    data_color, data_labels, legend, title_color, alt_text)
    note = p.set_tooltip_page(page, visual, tooltip_page) if tooltip_page is not None else None
    return _after_edit(p, b, {"formatted": given, **({"tooltipPage": tooltip_page or "none"} if tooltip_page is not None else {}),
                              **({"warning": note} if note else {})})


def _check_alt_text(text: Optional[str]) -> None:
    if text is not None and len(text.strip()) > 250:
        raise ValueError(f"INVALID_ARGUMENT: alt_text has {len(text.strip())} characters; Power BI allows 250.")


@mcp.tool()
def set_visual_json(page: str, visual: str, visual_json: dict) -> dict:
    """Advanced: replace a visual's whole visual.json (read it with get_visual_json first). For formatting options the
    other tools don't cover (conditional formatting, axis settings, drill, etc.)."""
    _project()._visual_path(_project().resolve_page(page), visual)
    p = _editable()
    b = p.backup("set-visual-json")
    p.set_visual_json(page, visual, visual_json)
    return _after_edit(p, b, {"visual": visual})


@mcp.tool()
def delete_visual(page: str, visual: str) -> dict:
    """Delete a visual."""
    _project()._visual_path(_project().resolve_page(page), visual)
    p = _editable()
    b = p.backup("delete-visual")
    p.delete_visual(page, visual)
    return _after_edit(p, b, {"deleted": visual})


@mcp.tool()
def auto_layout(page: str, columns: int = 2, header_height: int = 0, template: Optional[str] = None) -> dict:
    """Tidy a page on an 8 px grid: headings, slicers, cards/KPIs (a few of both share a row), then the other visuals,
    `columns` per row. template: 'dashboard'
    (slicer bar, KPI row, charts 2 per row, tables at the bottom) or 'focus' (KPIs/slicers in a left column, one
    large main chart)."""
    _project().resolve_page(page)
    if template and template not in ("dashboard", "focus"):
        raise rpt.ReportError("INVALID_ARGUMENT: template: dashboard | focus")
    p = _editable()
    b = p.backup("auto-layout")
    if template:
        from .design import layout_page
        lay = layout_page(p, page, template)
        return _after_edit(p, b, {"layout": lay["placed"] + p.fit_back_button(p.resolve_page(page)), **({"warnings": lay["warnings"]} if lay["warnings"] else {})})
    placed = p.auto_layout(page, columns, header_height=header_height)
    return _after_edit(p, b, {"layout": placed + p.fit_back_button(p.resolve_page(page))})


# ---------------------------------------------------------------- report: filters

@mcp.tool()
def add_filter(scope: str, field: str, values: Optional[list] = None, exclude: bool = False,
               operator: Optional[str] = None, value: Any = None, page: Optional[str] = None,
               visual: Optional[str] = None) -> dict:
    """Add a filter on a column. scope: report | page | visual (give page, and visual for visual scope).
    Basic: values=['West','East'] (exclude=True for NOT IN). Advanced: operator '>' '>=' '<' '<=' '=' with value.
    It comes on top of filters that are already there: remove an old one on the same column to replace it."""
    # checked first: a wrong field, scope or value changes nothing and doesn't touch Desktop
    flt, target, info = _project().make_filter(scope, field, _resolver(_project()), values, exclude, operator,
                                               value, page, visual)
    warnings = _filter_value_warnings(info)
    p = _editable()
    b = p.backup("add-filter")
    fid = p.write_filter(flt, target)
    from .datacheck import filter_dax
    out: dict = {"filter": fid}
    try:
        out["applied"] = " and ".join(text for text, _dax in filter_dax(flt["filter"]))
    except Exception:   # noqa: BLE001  a condition that cannot be put in words
        pass
    if desktop.IS_WIN and S.conn is None:
        out["note"] = "The values were not checked against the data (no report is open)."
    return _after_edit(p, b, {**out, **({"warnings": warnings} if warnings else {})})


def _dax_literal(v: Any) -> Optional[str]:
    if isinstance(v, bool):
        return "TRUE()" if v else "FALSE()"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace('"', '""') + '"'
    return None   # dates: not checked


def _filter_value_warnings(info: dict) -> list[str]:
    """Values of a basic filter that the column doesn't hold (a typo filters everything out). Checked only when
    the connected report is this project; otherwise nothing is said."""
    if not info.get("categorical") or S.conn is None:
        return []
    try:
        if not _conn_is(_project()):
            return []
        lits = [_dax_literal(v) for v in info["values"]]
        if any(x is None for x in lits):
            return []
        col = f"{tom.q(info['table'])}[{info['name'].replace(']', ']]')}]"
        r = S.conn.query(f"EVALUATE FILTER(VALUES({col}), {col} IN {{{', '.join(lits)}}})", max_rows=len(lits) + 5)
        found = {str(row[0]).lower() if isinstance(row[0], str) else row[0] for row in r["rows"]}
        missing = [v for v in info["values"] if (v.lower() if isinstance(v, str) else v) not in found]
        if missing:
            return [f"{info['table']}[{info['name']}] has no {missing}: the filter keeps only the other values"
                    + ("" if len(missing) < len(info["values"]) else " (none, so the visuals it filters show no data)")
                    + ". Check the spelling: run_dax_query(\"EVALUATE VALUES(...)\") lists the values."]
    except Exception:
        return []
    return []


@mcp.tool()
def list_filters(scope: str, page: Optional[str] = None, visual: Optional[str] = None) -> list[dict]:
    """Filters at report, page or visual scope, with their condition ('applied')."""
    from .datacheck import filter_dax
    p = _project()
    out = p.list_filters(scope, page, visual)
    full = {f.get("name"): f for f in rpt.read_json(p._filter_target(scope, page, visual)).get("filterConfig", {}).get("filters", [])}
    for f in out:
        if f["active"]:
            try:
                f["applied"] = " and ".join(text for text, _dax in filter_dax(full[f["name"]]["filter"]))
            except Exception:   # noqa: BLE001
                f["applied"] = "a condition that only Power BI shows"
    return out


@mcp.tool()
def remove_filter(scope: str, filter_name: str, page: Optional[str] = None, visual: Optional[str] = None) -> dict:
    """Remove a filter by name (from list_filters)."""
    p = _editable()
    b = p.backup("remove-filter")
    return _after_edit(p, b, {"removed": p.remove_filter(scope, filter_name, page, visual)})


# ---------------------------------------------------------------- report: safety

@mcp.tool()
def validate_report(check_schemas: bool = True) -> dict:
    """Check every report file: valid JSON, consistent ids, and (if online) Microsoft's published JSON schemas."""
    p = _project()
    out = p.validate(fetch_schemas=check_schemas)
    try:
        from .extra import _saved_state
        saved = [f"{pg['page']}: slicer '{s['title']}' has a saved selection {s['selection']}"
                 for pg in _saved_state(p, None)["pages"] for s in pg["slicers"] if s["selection"]]
        if saved:
            out["warnings"] = saved + ["Use list_saved_state / reset_report_state to clear them."]
    except Exception as e:
        log.warning("saved-state check failed: %s", e)
    return out


@mcp.tool()
def list_backups() -> list[str]:
    """Report backups, newest first (one is made before every report edit)."""
    return _project().list_backups()


@mcp.tool()
def rollback_report(backup_id: str) -> dict:
    """Restore the report files from a backup (the current state is backed up first)."""
    p = _editable()
    safety = p.rollback(backup_id)
    S.edit = None
    out = {"restored": backup_id, "previousStateSavedAs": safety}
    if S.live and not S.batch:
        live, S.live = S.live, None
        out.update(_live_finish(p, live, p.validate(fetch_schemas=False)["ok"]))
    return out


def _point_name(e: dict) -> str:
    return {"report": "report", "model": "model", "both": "report + model"}[e["kind"]]


@mcp.tool()
def list_timeline(limit: int = 30) -> list[dict]:
    """Undo points for report AND model edits together, newest first. Each point is the state just before that edit;
    undo_to(point) brings the report and the model back to it in one step."""
    p = _project()
    out = []
    for e in reversed(p.timeline()[-limit:]):
        out.append({"point": e["id"] if e["kind"] != "model" else Path(e["id"]).name, "before": e["label"],
                    "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["t"])), "saved": _point_name(e)})
    return out


@mcp.tool()
def undo_to(point: str) -> dict:
    """Bring the report and the model back to how they were just before the edit at `point` (from list_timeline),
    in one step. The current state is saved first as a new point, so the undo itself can be undone."""
    p = _project()
    tl = p.timeline()
    e = next((x for x in tl if x["id"] == point or Path(x["id"]).name == point), None)
    if e is None:
        raise RuntimeError(f"Undo point not found: {point!r}. Call list_timeline() for the points.")
    later = [x for x in tl if x["t"] >= e["t"]]
    rep = next((x for x in later if x["kind"] in ("report", "both")), None)
    mod = next((x for x in later if x["kind"] in ("model", "both")), None)
    _take_lock(p)
    inst = _open_instance(p)
    live = None
    safety = None
    if inst and not mod:
        live = _live_prepare(p, inst)   # report only: saved first, then reloaded (or reopened) after
    elif inst:
        desktop.save(_ref(inst), project_dir=str(p.pbip.parent))   # confirmed: Desktop's work is in the files
        if mod["kind"] == "model":
            # the usual model undo (measures added/changed/deleted) is applied in the open Desktop: no reopen
            safety = p.backup("before-undo", model=True)
            try:
                done = tom.restore_measures_live(_conn_for(inst), Path(mod["id"]))
            except Exception as e:   # noqa: BLE001
                log.warning("live measure undo not possible: %s", e)
                done = None
            if done is not None:
                S.model_edited[inst["pid"]] = True
                S.unsaved_model[inst["pid"]] = True
                out: dict = {"undone_to": point, "currentStateSavedAs": safety,
                             "model": "restored in the open Desktop (only measures differed, no reopen)", **done}
                if rep:
                    lv = _live_prepare(p, inst)
                    p.restore_report_definition(rep["id"])
                    out["report"] = "restored"
                    out.update(_live_finish(p, lv, p.validate(fetch_schemas=False)["ok"]))
                return out
    pre = None
    if inst and mod:
        try:
            pre = tom.structure(_conn_for(inst))
        except Exception:
            pre = None
    safety = safety or p.backup("before-undo", model=True)
    out = {"undone_to": point, "currentStateSavedAs": safety}
    expected = None
    if mod:
        import tempfile
        if inst:
            desktop.close_report(_ref(inst), save_first=False, force=True)   # just saved above
            if S.conn is not None and S.conn.port == inst.get("port"):
                S.conn = None
        if mod["kind"] == "both":
            p.restore_model_definition(p.backup_root / mod["id"] / "model")
        else:
            with tempfile.TemporaryDirectory() as td:
                expected = tom.bim_to_tmdl(Path(mod["id"]), Path(td) / "definition")
                p.restore_model_definition(Path(td) / "definition")
        out["model"] = "restored"
    if rep:
        p.restore_report_definition(rep["id"])
        out["report"] = "restored"
    ok = p.validate(fetch_schemas=False)["ok"]
    if live:
        out.update(_live_finish(p, live, ok))
    elif inst:
        r = open_report(str(p.pbip))
        out.update({"reopened": True, "opened": r.get("opened")})
        if pre is not None and S.conn is not None:
            # tables and columns the undo brought back have no data in Desktop's data cache: refresh those tables
            now_all = tom.structure(S.conn)
            back = sorted({x[1] for x in now_all - pre if x[0] in ("table", "column", "partition", "calcitem")})
            if back:
                try:
                    rr = tom.refresh_model(S.conn, tables=back)
                    if rr.get("ok"):
                        sv = desktop.save(_ref(_open_inst(p)), project_dir=str(p.pbip.parent))
                        out["refreshed"] = {"tables": back, "saved": bool(sv.get("verified", sv.get("saved")))}
                    else:
                        out["refreshed"] = {"tables": back, "ok": False, "messages": rr.get("messages")}
                        out["note"] = ("Objects the undo brought back have no data until refreshed, and the refresh "
                                       "failed (see messages): run desktop(action='refresh').")
                except Exception as e:   # noqa: BLE001
                    out["refreshed"] = {"tables": back, "ok": False, "error": str(e)[:200]}
                    out["note"] = ("Objects the undo brought back have no data until refreshed: run "
                                   "desktop(action='refresh').")
        if expected is not None and S.conn is not None:
            now = {x for x in tom.structure(S.conn) if x[0] in ("table", "column", "measure")}
            missing = sorted(" ".join(x[1:]) for x in expected - now)[:10]
            extra_ = sorted(" ".join(x[1:]) for x in now - expected if x[0] != "column")[:10]
            out["check"] = "model matches the undo point" if not (missing or extra_) else {"missing": missing,
                                                                                            "unexpected": extra_}
    else:
        out["note"] = "The files were restored; the report was not open, so open it to see the result."
    return out


from . import extra  # noqa: E402,F401  (registers the additional tools)
from . import perf  # noqa: E402,F401
from . import design  # noqa: E402,F401
from . import datacheck  # noqa: E402,F401


def _on_start() -> None:
    """Every tool call starts clean: nothing left over from a call that ended early."""
    if not S.batch:
        S.edit = None
        S.live = None


def _on_end() -> None:
    """Every tool call ends by giving the project lock back, so no lock file stays in the project."""
    if not S.batch:
        _release_lock()


def undo_failed_edit() -> Optional[str]:
    """A report edit failed part-way: put the files back as they were just before it, forget its undo point
    (nothing was changed, so there is nothing to undo) and, if Desktop was closed for the edit, open it again.
    Returns a sentence for the error message, or None if no edit was in progress."""
    p, S.edit = S.edit, None
    live, S.live = S.live, None
    if p is None:
        return None
    said = []
    bid = getattr(p, "last_backup", None)
    if bid:
        if p.differs_from_backup(bid):   # only touch the files when the failed edit had changed them
            p.restore_report_definition(bid)
        p.drop_backup(bid)
        said.append("The report files are as they were before this call")
    if live and live.get("mode") == "reopen":
        r = _live_finish(p, live, True)
        said.append("Desktop was closed for the edit and has been opened again" if r.get("reopened")
                    else "Desktop was closed for the edit: open it with desktop(action='open')")
    return (". ".join(said) + ".") if said else None


def _on_error(e: BaseException) -> Optional[str]:
    if isinstance(e, tom.NotConnected):
        S.conn = None
    if S.batch:
        return None   # edit_report undoes its own failed step
    return undo_failed_edit()


# the AI apps see a few broad tools with an `action` (pbi_bridge/tools.py); the functions above stay as they are
from . import tools as _tools  # noqa: E402
_PID_BY_PORT: dict[int, int] = {}


def _desktop_dirty(port: int) -> Optional[bool]:
    """Power BI Desktop's own "unsaved changes" flag for the report on this port (None: cannot be read)."""
    import psutil
    pid = _PID_BY_PORT.get(port)
    if pid is None or not psutil.pid_exists(pid):
        pid = next((i["pid"] for i in desktop.list_instances() if i["port"] == port), None)
        if pid is None:
            return None
        _PID_BY_PORT[port] = pid
    st = desktop.app_state(pid, timeout=2) if desktop.bridge_available(pid) else None
    return None if st is None else st.get("hasUnsavedChanges")


tom.DESKTOP_DIRTY = _desktop_dirty if desktop.IS_WIN else None

_SAME_ENOUGH: set = set()   # (port, measure, DAX) whose file text differs even after a second save: only written differently


def _measures_not_in_files(inst: dict, pbip: str) -> Optional[list[str]]:
    """Measures of the open model that its saved files lack, still have after a delete, or hold with older DAX."""
    from . import quality
    try:
        folder = rpt.ReportProject(pbip).model_dir
        if not folder or not folder.is_dir():
            return None
        dax = lambda m: re.sub(r"\s+", "", m["expression"])   # noqa: E731
        live = {f"{m['table']}[{m['name']}]": dax(m) for m in tom.measure_info(_conn_for(inst))}
        saved = {f"{m['table']}[{m['name']}]": dax(m) for m in quality.file_measures(folder)}
    except Exception as e:
        log.warning("could not compare the saved files with the model: %s", e)
        return None
    # a property that follows the DAX in the file may have been read along with it: only the start has to match
    old = [k for k, v in live.items() if k in saved and not saved[k].startswith(v) and (inst["port"], k, v) not in _SAME_ENOUGH]
    if inst.get("savedTwice"):   # reported this once, then taken as only written differently
        _SAME_ENOUGH.update((inst["port"], k, live[k]) for k in old)
    return sorted(set(live) ^ set(saved)) + old


def _touch_model(inst: dict) -> None:
    try:
        with _conn_for(inst).model() as (_db, model):
            tom.mark_unsaved(model, inst["port"])
    except Exception as e:
        log.warning("could not mark the model as changed: %s", e)


if desktop.IS_WIN:
    desktop.NOT_IN_FILES, desktop.TOUCH_MODEL = _measures_not_in_files, _touch_model

from . import lane as _lane
_lane.prepare()   # before any tool call: COM threading mode for the worker threads
_tools.build(mcp, _on_error, _on_start, _on_end)
HIDDEN_TOOLS = _tools.ORIGINALS   # older name, kept for callers


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
