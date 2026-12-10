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
import sys
import time
from pathlib import Path
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP, Image

from . import desktop
from . import report as rpt
from . import tom

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pbi-bridge")

INSTRUCTIONS = """PowerBI-Bridge controls Power BI Desktop on this PC. Most tools take an `action`.

Workflow:
- Start with status(). It lists open reports and connects to one automatically if only one is open.
- MODEL work is LIVE on the open report (changes appear in Desktop at once): measure, table, power_query,
  relationship, role, model; check DAX with dax(action='validate') or run_dax_query before calling it done.
  New import tables and Power Query changes need desktop(action='refresh').
- REPORT work (page, visual, format_visual, filter, theme) edits the .pbip project files:
  1) project(action='set', pbip_path=...) once (project(action='find') searches for it),
  2) plan the whole change, then apply it in ONE edit_report(steps=[{'tool': 'visual', 'action': 'add',
     'args': {...}}, ...]) call: it runs every step, validates and can screenshot a page. If the report is open,
     Desktop stays open: the bridge saves Desktop's own work, writes the edits, reloads the files in about a second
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
  check). Before calling report work done, run check_report(action='data').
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
    raise RuntimeError(f"Several reports are open: {[i['report'] for i in live]}. Call connect(report=...).")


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
    if S.project is not None and S.conn is not None and S.project.name.lower() == S.conn.label.lower():
        _take_lock(S.project)   # model edits count too: two AI apps must not change the same report at once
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
        p = _project()
        if p.name.lower() == S.conn.label.lower():
            p.timeline_add("model", path, label)
    except Exception:
        pass
    return path


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in s)[:60] or "model"


def _project() -> rpt.ReportProject:
    if S.project is None:
        if S.conn is not None:
            hits = _search_projects(S.conn.label)
            if len(hits) == 1:
                S.project = rpt.ReportProject(hits[0])
                return S.project
        raise RuntimeError("No project set. Call set_project(path to the .pbip file) or find_projects().")
    return S.project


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
LOCK_TTL = 120   # seconds a lock stays valid after the last edit


def _take_lock(p: rpt.ReportProject) -> None:
    """Stop two bridge processes (e.g. Claude and Codex at once) from editing the same project at once."""
    import psutil
    lock = p.pbip.parent / LOCK_NAME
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
        lock.write_text(json.dumps({"pid": me, "at": time.time()}), encoding="utf-8")
    except OSError:
        pass


def _release_lock() -> None:
    try:
        if S.project:
            lock = S.project.pbip.parent / LOCK_NAME
            if lock.is_file() and json.loads(lock.read_text(encoding="utf-8")).get("pid") == os.getpid():
                lock.unlink()
    except Exception:
        pass


atexit.register(_release_lock)


def _open_instance(p: rpt.ReportProject) -> Optional[dict]:
    """The Desktop window that has this project open, or None. With the Desktop bridge the match is by file path,
    so a different report that happens to have the same name does not count."""
    if not desktop.IS_WIN:
        return None
    hits = [i for i in desktop.list_instances() if i["report"].lower() == p.name.lower()]
    if not hits:
        return None
    unknown = []
    for i in hits:
        st = desktop.app_state(i["pid"]) if desktop.bridge_available(i["pid"]) else None
        if st is None:
            unknown.append(i)
            continue
        cur = st.get("currentFilePath") or ""
        try:
            if cur and Path(cur).resolve() == p.pbip.resolve():
                return i
        except OSError:
            pass
    return unknown[0] if unknown else None


def _ref(inst: dict) -> str:
    return str(inst["port"]) if inst.get("port") else inst["report"]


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


def _live_prepare(p: rpt.ReportProject, inst: dict) -> dict:
    """Before editing the files of a report that is open. Decides how Desktop will pick up the edit:
    - 'reload' (about a second, Desktop stays open): Desktop's unsaved work is saved first, so nothing is lost;
    - 'reopen': when Desktop cannot reload (no bridge, or model objects were added/removed since it loaded the
      files): it is saved (confirmed on disk) and closed now, and opened again after the edit."""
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
            if now != base:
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
                "and still shows the previous version. Fix them, or undo with backup(action='rollback')."}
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
    inst = _open_instance(p)
    if inst:
        if not desktop.bridge_available(inst["pid"]):
            raise RuntimeError(f"'{p.name}' is open in Power BI Desktop, and this Desktop cannot reload files "
                               "(older version, or Options > Security > Desktop Bridge is off). Use edit_report "
                               "(closes, edits, reopens once for all steps), or desktop(action='close') first.")
        S.live = _live_prepare(p, inst)
    return p


def _resolver(p: rpt.ReportProject):
    live = None
    if S.conn is not None:
        try:
            live = tom.field_resolver(S.conn)
        except Exception:
            live = None
    return p.make_resolver(live)


def _after_edit(p: rpt.ReportProject, backup_id: str, fields: dict) -> dict:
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
    inst = desktop.list_instances() if desktop.IS_WIN else []
    if S.conn is None and len([i for i in inst if i["port"]]) == 1:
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
    from . import update
    update.refresh_in_background()   # never waits for the network: the notice comes from the last check
    if update.notice():
        out["update"] = update.notice()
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
    if S.project is None or S.project.name.lower() != inst["report"].lower():
        hits = _search_projects(inst["report"])
        if len(hits) == 1:
            S.project = rpt.ReportProject(hits[0])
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
    Pass table to describe one table only; include_expressions=False for a short overview of big models."""
    return tom.describe(_conn(), include_expressions, table)


@mcp.tool()
def run_dax_query(query: str, max_rows: int = 200) -> dict:
    """Run a DAX query (EVALUATE ...) or DMV query against the live model and return the rows."""
    return _conn().query(query, max_rows=max_rows)


@mcp.tool()
def validate_dax(expression: str, kind: str = "measure", table: Optional[str] = None) -> dict:
    """Check a DAX expression before saving it.
    kind='measure': evaluates a scalar expression at grand-total level and returns the value.
    kind='table': evaluates a table expression and returns its first 10 rows."""
    dax = f'EVALUATE ROW("Result", {expression})' if kind == "measure" else f"EVALUATE TOPN(10, {expression})"
    try:
        r = _conn().query(dax, max_rows=10)
        return {"valid": True, "sample": r["rows"], "columns": r["columns"], "ms": r["ms"]}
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
                   hidden: Optional[bool] = None) -> dict:
    """Create or update a measure (live). format_string e.g. '#,0', '0.0%', '\\$#,0.00'."""
    snap = _snapshot(f"measure-{name}")
    action = tom.upsert_measure(_conn(), table, name, expression, format_string, display_folder, description, hidden)
    check = validate_dax(f"[{name}]")
    return {"measure": f"{table}[{name}]", "action": action, "check": check, "snapshot": snap}


@mcp.tool()
def create_calculated_column(table: str, name: str, expression: str, format_string: Optional[str] = None,
                             data_type: Optional[str] = None) -> dict:
    """Create or update a DAX calculated column (live)."""
    snap = _snapshot(f"calccol-{name}")
    return {"column": f"{table}[{name}]", "action": tom.upsert_calculated_column(_conn(), table, name, expression, format_string, data_type),
            "snapshot": snap}


@mcp.tool()
def create_calculated_table(name: str, expression: str) -> dict:
    """Create or update a DAX calculated table, e.g. a date table with CALENDAR(...). May need refresh_data() to fill."""
    snap = _snapshot(f"calctable-{name}")
    return {"table": name, "action": tom.create_calculated_table(_conn(), name, expression), "snapshot": snap}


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
    return {"relationship": tom.create_relationship(_conn(), from_table, from_column, to_table, to_column, cardinality, cross_filter, active),
            "snapshot": snap}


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
    Common properties: Name (rename), Description, FormatString, DisplayFolder, IsHidden, DataType,
    SummarizeBy (None/Sum/Count/...), SortByColumn (column name), DataCategory (e.g. City, Country, ImageUrl), Expression.
    Renaming fields used in visuals breaks those visuals unless they are rebound."""
    _snapshot(f"prop-{name}-{property}")
    return tom.set_property(_conn(), kind, name, property, value, table)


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
    name = Path(path).stem
    already = [i for i in desktop.list_instances() if i["report"].lower() == name.lower() and i["port"]]
    if already:   # never start a second copy of the same report
        inst = already[0]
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
        popups = desktop.dismiss_popups(inst["report"])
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
    """Close a report in Power BI Desktop. Saves first by default and confirms the save on disk before closing
    (a failed save stops the close). save=False refuses when Desktop has unsaved changes unless force=True.
    force=True also ends the process if it has not closed after the timeout (unsaved changes are lost)."""
    r = desktop.close_report(report, save_first=save, force=force)
    if S.conn and (report is None or S.conn.label.lower() == r["closed"].lower()):
        S.conn = None
    return r


@mcp.tool()
def save_report(report: Optional[str] = None) -> dict:
    """Save the open report in Power BI Desktop and confirm the files were written."""
    r = desktop.save(report, project_dir=str(S.project.pbip.parent) if S.project else None)
    return {"saved": r["report"], "verified": r.get("verified"), "method": r.get("method"),
            **({"note": r["note"]} if r.get("note") else {})}


@mcp.tool()
def refresh_data(report: Optional[str] = None, timeout_seconds: int = 900) -> dict:
    """Press Refresh in Power BI Desktop and wait until the data has reloaded."""
    c = _conn()
    before = tom.max_refreshed(c)
    started = time.time()
    try:
        desktop.click_ribbon(report or c.label, ("Refresh",), tab="Home")
    except Exception as e:   # ribbon not reachable: refresh through the engine instead
        log.warning("Refresh button failed (%s); using TMSL refresh", e)
        r = tom.refresh_model(c)
        return {"refreshed": r["ok"], "via": "engine (TMSL)", "seconds": round(time.time() - started),
                "messages": r["messages"], "lastRefresh": tom.max_refreshed(c)}
    while time.time() - started < timeout_seconds:
        time.sleep(3)
        try:
            after = tom.max_refreshed(c)
        except Exception:
            continue
        if after and after != before:
            time.sleep(2)
            return {"refreshed": True, "seconds": round(time.time() - started), "lastRefresh": after}
    popups = desktop.dismiss_popups(report or c.label)
    try:
        dialogs = [w for w in desktop.list_windows(report or c.label) if not w["main"] or w.get("notices")]
    except Exception:
        dialogs = []
    return {"refreshed": False, "dismissed": popups, "waiting": dialogs, "note": "No refresh detected yet. A dialog (credentials or an error) may be waiting in Desktop: take a screenshot."}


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
    """Add a report page (closed report only)."""
    p = _editable()
    b = p.backup(f"add-page-{display_name}")
    pid = p.add_page(display_name, width, height, position)
    return _after_edit(p, b, {"page": pid, "displayName": display_name})


@mcp.tool()
def update_page(page: str, display_name: Optional[str] = None, width: Optional[int] = None, height: Optional[int] = None,
                hidden: Optional[bool] = None, background_color: Optional[str] = None) -> dict:
    """Rename, resize, hide/show a page or set its background colour (hex like '#F5F5F5')."""
    p = _editable()
    b = p.backup("update-page")
    p.update_page(page, display_name, width, height, hidden, background_color)
    return _after_edit(p, b, {"page": page})


@mcp.tool()
def delete_page(page: str) -> dict:
    """Delete a page and all its visuals."""
    p = _editable()
    b = p.backup(f"delete-page-{page}")
    p.delete_page(page)
    return _after_edit(p, b, {"deleted": page})


@mcp.tool()
def duplicate_page(page: str, new_display_name: str) -> dict:
    """Copy a page with all its visuals."""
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
               sort_by: Optional[str] = None, sort_descending: bool = True, slicer_mode: Optional[str] = None) -> dict:
    """Add a visual. fields maps field wells to fields, e.g.
    clusteredColumnChart: {"Category": ["Product[Category]"], "Y": ["Sales[Total Sales]"]}
    lineChart: {"Category": ["Date[Month]"], "Y": ["Sales[Revenue]"], "Series": ["Product[Brand]"]}
    card: {"Values": ["Sales[Total Sales]"]}  tableEx: {"Values": [...]}  pivotTable (matrix): {"Rows": [...], "Columns": [...], "Values": [...]}
    slicer: {"Values": ["Date[Year]"]} with slicer_mode 'Dropdown' | 'Basic' | 'Between'
    Numeric columns in value wells are summed automatically; write 'Avg(Table[Col])' etc. for another aggregation.
    Leave x/y empty to place it in free space; page is 1280x720 by default. See visual_types() for all types."""
    p = _editable()
    b = p.backup(f"add-{visual_type}")
    vid, warnings = p.add_visual(page, visual_type, fields, _resolver(p), x, y, width, height, title, sort_by,
                                 sort_descending, slicer_mode)
    return _after_edit(p, b, {"visual": vid, "warnings": warnings})


@mcp.tool()
def add_textbox(page: str, text: str, x: float = 20, y: float = 10, width: float = 600, height: float = 50,
                font_size: int = 20, bold: bool = True) -> dict:
    """Add a text box (e.g. a page heading)."""
    p = _editable()
    b = p.backup("add-textbox")
    return _after_edit(p, b, {"visual": p.add_textbox(page, text, x, y, width, height, font_size, bold)})


@mcp.tool()
def set_visual_fields(page: str, visual: str, fields: dict[str, Any], replace: bool = True) -> dict:
    """Change the fields of a visual. replace=False appends to the wells instead of replacing them."""
    p = _editable()
    b = p.backup("set-fields")
    return _after_edit(p, b, {"warnings": p.set_visual_fields(page, visual, fields, _resolver(p), replace)})


@mcp.tool()
def remove_visual_field(page: str, visual: str, field: str) -> dict:
    """Remove a field from a visual. field = its queryRef as shown by list_visuals (e.g. 'Sales.Total Sales')."""
    p = _editable()
    b = p.backup("remove-field")
    return _after_edit(p, b, {"removed": p.remove_visual_field(page, visual, field)})


@mcp.tool()
def change_visual_type(page: str, visual: str, visual_type: str) -> dict:
    """Switch a visual to another type (e.g. clusteredBarChart -> lineChart). Clears type-specific formatting."""
    p = _editable()
    b = p.backup("change-type")
    return _after_edit(p, b, {"warnings": p.change_visual_type(page, visual, visual_type)})


@mcp.tool()
def move_visual(page: str, visual: str, x: Optional[float] = None, y: Optional[float] = None,
                width: Optional[float] = None, height: Optional[float] = None, z: Optional[int] = None) -> dict:
    """Move or resize a visual (page units, default page 1280x720). z = stacking order."""
    p = _editable()
    b = p.backup("move-visual")
    return _after_edit(p, b, {"position": p.move_visual(page, visual, x, y, width, height, z)})


@mcp.tool()
def format_visual(page: str, visual: str, title: Optional[str] = None, show_title: Optional[bool] = None,
                  title_font_size: Optional[int] = None, title_color: Optional[str] = None,
                  background_color: Optional[str] = None, border_color: Optional[str] = None,
                  data_color: Optional[str] = None, data_labels: Optional[bool] = None,
                  legend: Optional[str] = None) -> dict:
    """Format a visual. Colours are hex ('#1F77B4'). legend: 'Top' | 'Bottom' | 'Left' | 'Right' | 'TopCenter' | 'off'."""
    p = _editable()
    b = p.backup("format-visual")
    res = p.format_visual(page, visual, title, show_title, title_font_size, background_color, border_color,
                          data_color, data_labels, legend, title_color)
    return _after_edit(p, b, {"formatting": res})


@mcp.tool()
def set_visual_json(page: str, visual: str, visual_json: dict) -> dict:
    """Advanced: replace a visual's whole visual.json (read it with get_visual_json first). For formatting options the
    other tools don't cover (conditional formatting, axis settings, drill, etc.)."""
    p = _editable()
    b = p.backup("set-visual-json")
    p.set_visual_json(page, visual, visual_json)
    return _after_edit(p, b, {"visual": visual})


@mcp.tool()
def delete_visual(page: str, visual: str) -> dict:
    """Delete a visual."""
    p = _editable()
    b = p.backup("delete-visual")
    p.delete_visual(page, visual)
    return _after_edit(p, b, {"deleted": visual})


@mcp.tool()
def auto_layout(page: str, columns: int = 2, header_height: int = 0, template: Optional[str] = None) -> dict:
    """Tidy a page: headings on top, then a row of slicers, a row of cards/KPIs, then the other visuals in a grid.
    template on an 8 px grid: 'dashboard' (heading + slicers in one bar, KPI row, charts 2 per row, tables at the
    bottom) or 'focus' (KPIs/slicers in a left column, one large main chart, the rest beside it)."""
    p = _editable()
    b = p.backup("auto-layout")
    if template:
        from .design import layout_page
        return _after_edit(p, b, {"layout": layout_page(p, page, template)})
    return _after_edit(p, b, {"layout": p.auto_layout(page, columns, header_height=header_height)})


# ---------------------------------------------------------------- report: filters

@mcp.tool()
def add_filter(scope: str, field: str, values: Optional[list] = None, exclude: bool = False,
               operator: Optional[str] = None, value: Any = None, page: Optional[str] = None,
               visual: Optional[str] = None) -> dict:
    """Add a filter on a column. scope: report | page | visual (give page, and visual for visual scope).
    Basic: values=['West','East'] (exclude=True for NOT IN). Advanced: operator '>' '>=' '<' '<=' '=' with value."""
    p = _editable()
    b = p.backup("add-filter")
    fid = p.add_filter(scope, field, _resolver(p), values, exclude, operator, value, page, visual)
    return _after_edit(p, b, {"filter": fid})


@mcp.tool()
def list_filters(scope: str, page: Optional[str] = None, visual: Optional[str] = None) -> list[dict]:
    """Filters at report, page or visual scope."""
    return _project().list_filters(scope, page, visual)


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
    if inst and not mod:
        live = _live_prepare(p, inst)   # report only: saved first, then reloaded (or reopened) after
    elif inst:
        desktop.save(_ref(inst), project_dir=str(p.pbip.parent))   # confirmed: Desktop's work is in the files
    pre = None
    if inst and mod:
        try:
            pre = tom.structure(_conn_for(inst))
        except Exception:
            pre = None
    safety = p.backup("before-undo", model=True)
    out: dict = {"undone_to": point, "currentStateSavedAs": safety}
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
                        sv = desktop.save(p.name, project_dir=str(p.pbip.parent))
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


def _on_error(e: BaseException) -> None:
    if isinstance(e, tom.NotConnected):
        S.conn = None


# the AI apps see a few broad tools with an `action` (pbi_bridge/tools.py); the functions above stay as they are
from . import tools as _tools  # noqa: E402
_tools.build(mcp, _on_error)
HIDDEN_TOOLS = _tools.ORIGINALS   # older name, kept for callers


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
