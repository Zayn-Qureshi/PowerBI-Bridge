"""Performance: per-visual query cost, model weight, page weight, and animation smoothness."""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Optional

from . import desktop
from . import report as rpt
from . import slow, tom
from .report import read_json
from .server import S, _conn, _conn_to, _open_inst, _open_instance, _project, mcp

LIGHT_TYPES = {"textbox", "shape", "basicShape", "image", "actionButton"}


# ================================================================ visual queries

def _time_visuals(p: rpt.ReportProject, page_ids: list[str]) -> list[dict]:
    """The query of every visual, with the filters that apply to it, timed cold and warm; slowest first. '_query' is
    for _why_slow."""
    from .datacheck import SLICERS, _fields, _filters_of, page_filters, visual_query
    c = _conn_to(p)
    out: list[dict] = []
    jobs = []
    for pid in page_ids:
        docs, shared, slicers, skipped, skipped_s, _page = page_filters(p, pid)
        for d in docs:
            vtype = d.get("visual", {}).get("visualType")
            if vtype in LIGHT_TYPES:
                continue
            fields, own, missed = _fields(d), [], []
            _filters_of(d, "visual", own, missed)
            used = shared + own + (slicers if vtype not in SLICERS else [])
            missed = skipped + missed + (skipped_s if vtype not in SLICERS else [])
            dax = visual_query(fields, [x for _w, x in used])
            if dax:
                jobs.append(({"page": p._page_display(pid), "visual": rpt._visual_title(d) or vtype or d.get("name"),
                              "name": d.get("name"), "type": vtype, **({"filtersNotApplied": missed} if missed else {})},
                             dax, (fields, used)))
    if not jobs:
        return out
    tom.clear_cache(c)
    for item, dax, query in jobs:   # cold: first run after the cache was cleared
        try:
            r1 = c.query(dax, max_rows=1)
            r2 = c.query(dax, max_rows=1)
            item.update({"coldMs": r1["ms"], "warmMs": r2["ms"], "rows": r1["rowCount"], "_query": query})
        except Exception as e:
            item["error"] = str(e)[:200]
        out.append(item)
    out.sort(key=lambda x: -(x.get("coldMs") or 0))
    return out


def _why_slow(timings: list[dict], seconds: float = 60) -> None:
    """Adds 'slow' (what costs the time, and the fix) to the slowest visuals: their queries are taken apart and timed,
    for at most about `seconds` in all."""
    slowest = [t for t in timings if (t.get("coldMs") or 0) >= slow.SLOW_MS][:3]
    if not slowest:
        return
    c = _conn()
    measures = {str(m["name"]).lower(): m for m in tom.measure_info(c)}
    counts: dict[str, int] = {}
    tables = {t["name"].lower(): t["name"] for t in tom.describe(c, include_expressions=False)["tables"]}

    def rows_of(table: str) -> int:
        if table not in counts:
            try:
                counts[table] = int(c.query(f'EVALUATE ROW("n", COUNTROWS({tom.q(tables[table])}))')["rows"][0][0] or 0)
            except Exception:   # noqa: BLE001  not a table (a function, a variable), or one that fails
                counts[table] = 0
        return counts[table]

    until = time.time() + seconds
    for t in slowest:
        fields, used = t["_query"]
        try:
            r = slow.explain(c, fields, [dax for _w, dax in used], measures, rows_of, until)
        except Exception as e:   # noqa: BLE001
            r = {"why": [f"could not be taken apart: {str(e)[:200]}"], "fix": []}
        if r:
            t["slow"] = {**r, "filters": [w for w, _dax in used]}
        else:
            t["note"] = "fast when it was timed again"


# ================================================================ model weight

def _model_weight(c: tom.Connection) -> dict:
    cols = c.query("SELECT DIMENSION_NAME, ATTRIBUTE_NAME, TABLE_ID, COLUMN_ID, DICTIONARY_SIZE FROM "
                   "$SYSTEM.DISCOVER_STORAGE_TABLE_COLUMNS WHERE COLUMN_TYPE = 'BASIC_DATA'", max_rows=20000)["rows"]
    segs = c.query("SELECT TABLE_ID, COLUMN_ID, USED_SIZE FROM $SYSTEM.DISCOVER_STORAGE_TABLE_COLUMN_SEGMENTS",
                   max_rows=200000)["rows"]
    seg_size: dict[tuple[str, str], int] = {}
    for tid, cid, used in segs:
        seg_size[(tid, cid)] = seg_size.get((tid, cid), 0) + int(used or 0)
    hier: dict[str, int] = {}
    for (tid, cid), size in seg_size.items():
        if tid.startswith("H$"):
            hier[tid] = hier.get(tid, 0) + size
    sizes = []
    for table, col, tid, cid, dic in cols:
        if col.startswith("RowNumber-"):
            continue
        total = int(dic or 0) + seg_size.get((tid, cid), 0) + hier.get(f"H${tid}${cid}", 0)
        sizes.append({"table": table, "column": col, "bytes": total})
    sizes.sort(key=lambda x: -x["bytes"])
    return {"totalBytes": sum(x["bytes"] for x in sizes), "columns": sizes}


def _model_findings(p: Optional[rpt.ReportProject]) -> list[dict]:
    c = _conn_to(p) if p else _conn()
    f = []
    w = _model_weight(c)
    info = tom.describe(c, include_expressions=True)
    tables = info["tables"]
    total = max(1, w["totalBytes"])
    for col in w["columns"][:8]:
        share = col["bytes"] / total
        if share > 0.15 and col["bytes"] > 1_000_000:
            f.append({"area": "model", "severity": "warn", "issue": f"{col['table']}[{col['column']}] is {share:.0%} of the model "
                      f"({col['bytes'] / 1e6:.1f} MB)", "fix": "Remove it if unused, round/split it (e.g. date and time apart), "
                      "or lower its precision to reduce distinct values."})
    for col in w["columns"][:15]:   # cardinality of the biggest columns
        try:
            n = c.query(f"EVALUATE ROW(\"d\", DISTINCTCOUNT({tom.q(col['table'])}{tom.b(col['column'])}), "
                        f"\"n\", COUNTROWS({tom.q(col['table'])}))", max_rows=1)["rows"][0]
            col["distinct"], col["rows"] = n
            if n[1] and n[1] > 100_000 and n[0] / n[1] > 0.5:
                f.append({"area": "model", "severity": "warn", "issue": f"{col['table']}[{col['column']}] has {n[0]:,} distinct values "
                          f"in {n[1]:,} rows (high cardinality)", "fix": "Keep keys/IDs only if relationships need them; hide or "
                          "remove free-text and timestamp columns not used by visuals."})
        except Exception:
            pass
    auto = [t["name"] for t in tables if t["name"].startswith(("LocalDateTable_", "DateTableTemplate_"))]
    if auto:
        f.append({"area": "model", "severity": "warn", "issue": f"{len(auto)} hidden auto date/time tables",
                  "fix": "File > Options > Current file > Data load: turn off Auto date/time, and use one date table "
                         "(create_date_table)."})
    for r in info.get("relationships", []):
        if "both" in str(r.get("crossFilter", "")).lower():
            f.append({"area": "model", "severity": "warn", "issue": f"two-way filter {r['fromTable']}[{r['fromColumn']}] <-> "
                      f"{r['toTable']}[{r['toColumn']}]", "fix": "Use single direction unless a visual needs it; two-way "
                      "filters slow every query and can give ambiguous results."})
    used = set()
    if p:
        for vf in p.pages_dir.glob("*/visuals/*/visual.json"):
            for ent, prop in re.findall(r'"Entity":\s*"([^"]+)"\s*}\s*}\s*,\s*"Property":\s*"([^"]+)"',
                                        vf.read_text(encoding="utf-8-sig")):
                used.add((ent.lower(), prop.lower()))
    dax_text = " ".join(str(m.get("expression", "")) for t in tables for m in t.get("measures", []))
    dax_text += " ".join(str(col.get("expression", "")) for t in tables for col in t.get("columns", []))
    rel_cols = {(r["fromTable"].lower(), (r["fromColumn"] or "").lower()) for r in info.get("relationships", [])} | \
               {(r["toTable"].lower(), (r["toColumn"] or "").lower()) for r in info.get("relationships", [])}
    size_of = {(x["table"].lower(), x["column"].lower()): x["bytes"] for x in w["columns"]}
    unused = []
    for t in tables:
        if t["name"].startswith(("LocalDateTable_", "DateTableTemplate_")):
            continue
        sort_targets = {str(col.get("sortBy", "")).lower() for col in t.get("columns", [])}
        for col in t.get("columns", []):
            key = (t["name"].lower(), col["name"].lower())
            if key in used or key in rel_cols or col["name"].lower() in sort_targets:
                continue
            if f"[{col['name']}]".lower() in dax_text.lower():
                continue
            unused.append({"column": f"{t['name']}[{col['name']}]", "bytes": size_of.get(key, 0)})
        for col in t.get("columns", []):
            key = (t["name"].lower(), col["name"].lower())
            # a column that sorts another, joins tables or is used in DAX row by row must stay a column
            if col["name"].lower() in sort_targets or key in rel_cols:
                continue
            if col.get("type") == "Calculated" and str(col.get("dataType", "")).lower() in ("double", "decimal", "int64") \
                    and key not in used and f"[{col['name']}]".lower() not in dax_text.lower():
                f.append({"area": "model", "severity": "info", "issue": f"calculated column {t['name']}[{col['name']}] is numeric "
                          "and not on any visual axis", "fix": "If it is only summed in visuals, a measure is lighter (no storage)."})
    if p and unused:
        unused.sort(key=lambda x: -x["bytes"])
        f.append({"area": "model", "severity": "info", "issue": f"{len(unused)} columns not used by visuals, measures or "
                  f"relationships ({sum(u['bytes'] for u in unused) / 1e6:.2f} MB)",
                  "fix": "Remove them in Power Query (or hide them) to shrink the model.", "columns": unused[:25]})
    for t in tables:
        for m in t.get("measures", []):
            ex = str(m.get("expression", ""))
            if ("<svg" in ex or "data:image" in ex) and len(ex) > 4000:
                f.append({"area": "model", "severity": "warn", "issue": f"image measure {t['name']}[{m['name']}] builds "
                          f"{len(ex):,} characters of SVG per cell", "fix": "Simplify the SVG (fewer points/decimals) or use a "
                          "custom visual; large SVG measures slow tables and cards."})
    return f


# ================================================================ page weight

def _page_findings(p: rpt.ReportProject, page_ids: list[str]) -> list[dict]:
    f = []
    res = p.report_dir / "StaticResources" / "RegisteredResources"
    if res.is_dir():
        for img in res.iterdir():
            if img.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".svg") and img.stat().st_size > 400_000:
                f.append({"area": "page", "severity": "warn", "issue": f"image {img.name} is {img.stat().st_size / 1e6:.1f} MB",
                          "fix": "Resize it to the page size (e.g. 1280x720) and compress it; under 300 KB loads instantly."})
    cv = p.report_dir / "CustomVisuals"
    if cv.is_dir():
        for g in cv.iterdir():
            size = sum(x.stat().st_size for x in g.rglob("*") if x.is_file())
            if size > 1_500_000:
                f.append({"area": "page", "severity": "info", "issue": f"custom visual {g.name[:30]} is {size / 1e6:.1f} MB",
                          "fix": "Large bundles load slower: import only what you use (e.g. 'three/src/...' parts, d3 modules)."})
    for pid in page_ids:
        disp = p._page_display(pid)
        files = list((p.pages_dir / pid / "visuals").glob("*/visual.json"))
        heavy = []
        custom = 0
        for vf in files:
            d = read_json(vf)
            vt = d.get("visual", {}).get("visualType", "")
            if vt not in LIGHT_TYPES:
                heavy.append(vt)
            if vt and vt not in rpt.VISUAL_ROLES:
                custom += 1
        if len(heavy) > 12:
            f.append({"area": "page", "severity": "warn", "issue": f"{disp}: {len(heavy)} data visuals load at once",
                      "fix": "Aim for 8-12 per page; move details to a drill-through or tooltip page."})
        if custom > 4:
            f.append({"area": "page", "severity": "info", "issue": f"{disp}: {custom} custom visuals",
                      "fix": "Each custom visual runs in its own sandbox; fewer = faster first paint."})
    return f


# ================================================================ animation smoothness

STILL_TYPES = {"tableEx", "pivotTable", "slicer", "listSlicer", "advancedSlicerVisual", "textSlicer", "textbox",
               "card", "multiRowCard", "cardVisual", "shape", "image", "actionButton", "kpi", "gauge"}


def _watch(rect, hwnd: int, seconds: float, quiet: float = 3.5, limit: float = 20.0) -> dict:
    """Capture a region as fast as possible: at least `seconds`, then until it has been still for `quiet` seconds
    (at most `limit`; Desktop can show nothing new for 2-3 s while a visual loads). Keeps every frame (small)."""
    frames, smalls, grab_ms = [], [], []
    start = time.time()
    last = None
    last_change = 0.0
    while True:
        t = time.time() - start
        if t >= limit or (t >= seconds and t - last_change >= quiet):
            break
        t0 = time.time()
        full = desktop._grab(rect, hwnd)
        img = full.convert("L").resize((160, 90))
        grab_ms.append((time.time() - t0) * 1000)
        t = time.time() - start
        if smalls:
            n = desktop._changed_px(smalls[-1], img, 10)
            frames.append((t, n))
            if n > 6:
                last_change = t
        smalls.append(img)
        last = full
    return {"frames": frames, "smalls": smalls, "changes": [(t, n) for t, n in frames if n > 6], "last": last,
            "small": smalls[-1] if smalls else None, "seconds": round(time.time() - start, 1), "limit": limit,
            "intervalMs": round(sum(grab_ms) / max(1, len(grab_ms)))}


def _bursts(w: dict, gap_frames: int = 5) -> list[dict]:
    """Group the changes (a pause of more than gap_frames unchanged frames starts a new one) and label each:
    load (the whole picture changes: cleared / first draw), flicker (the picture comes back exactly as it was),
    animation (3+ steps) or jump (1-2 steps to a new picture)."""
    raw, cur, still = [], [], 0
    for k, (t, n) in enumerate(w["frames"]):
        if n > 6:
            if cur and still > gap_frames:
                raw.append(cur)
                cur = []
            cur.append((k, t, n))
            still = 0
        else:
            still += 1
    if cur:
        raw.append(cur)
    full = 160 * 90
    out, animated = [], False
    for bl in raw:
        k1, k2 = bl[0][0], bl[-1][0]
        before, after = w["smalls"][k1], w["smalls"][k2 + 1]
        steps = len(bl)
        big = max(n for _k, _t, n in bl) >= 0.85 * full
        if big and steps <= 3 and not animated:
            kind = "load"
        elif steps <= 3 and not _frames_differ(before, after):
            kind = "flicker"
        elif steps >= 3:
            kind = "animation"
            animated = True
        else:
            kind = "jump"
        stalls, run = 0, 0
        for t, n in w["frames"][k1:k2 + 1]:
            if n <= 6:
                run += 1
            else:
                if run >= 3:
                    stalls += 1
                run = 0
        out.append({"kind": kind, "start": round(bl[0][1], 2), "seconds": round(bl[-1][1] - bl[0][1], 2),
                    "steps": steps, "stalls": stalls})
    return out


def _motion(w: dict, seconds: float) -> dict:
    out: dict[str, Any] = {"framesSampled": len(w["smalls"]), "framesChanged": len(w["changes"]),
                           "captureIntervalMs": w["intervalMs"], "watchedS": w["seconds"]}
    bursts = _bursts(w)
    anims = [b for b in bursts if b["kind"] == "animation"]
    out["phases"] = [f"{b['kind']} at {b['start']}s ({b['steps']} steps, {b['seconds']}s)" for b in bursts]
    out["animations"] = len(anims)
    out["flickers"] = sum(1 for b in bursts if b["kind"] == "flicker")
    out["jumps"] = sum(1 for b in bursts if b["kind"] == "jump")
    out["animates"] = bool(anims)
    last = w["changes"][-1][0] if w["changes"] else 0.0
    out["stillMovingAtEnd"] = w["seconds"] >= w["limit"] - 0.2 and w["seconds"] - last < 1.0
    out["endsAfterS"] = round(w["changes"][-1][0], 2) if w["changes"] else 0.0
    if anims:
        main = max(anims, key=lambda b: b["seconds"])
        out["animationS"] = main["seconds"]
        out["changesPerSecond"] = round(main["steps"] / max(main["seconds"], w["intervalMs"] / 1000), 1)
        out["stalls"] = sum(b["stalls"] for b in anims)
    return out


def _frames_differ(a, b) -> bool:
    if a is None or b is None or a.size != b.size:
        return True
    return desktop._changed_px(a, b, 14) > max(6, a.width * a.height // 300)


def _visual_rect(p: rpt.ReportProject, pid: str, cv: dict, visual: Optional[str]):
    if not visual:
        return cv["host"], None
    d = read_json(p._visual_path(pid, visual))
    pos = d.get("position", {})
    pw, ph = p._page_size(pid)
    rect = desktop.page_rect_to_screen(cv, pw, ph, pos.get("x", 0), pos.get("y", 0), pos.get("width", 0),
                                       pos.get("height", 0))
    hit = desktop.match_container(cv, rect)
    return (hit["rect"] if hit else rect), hit


def _replay(inst: dict, p: rpt.ReportProject, pid: str) -> str:
    """Make Desktop draw the page from scratch, so entrance animations play again: switch to another page and back,
    or (one-page report) reload the report files through the Desktop Bridge; Desktop's unsaved work is saved first
    (confirmed), so the reload loses nothing."""
    others = [x for x in p._pages_meta().get("pageOrder", []) if x != pid]
    if others:
        desktop.show_page(p, others[0], desktop.ref(inst))
        time.sleep(0.8)
        desktop.show_page(p, pid, desktop.ref(inst))
        return "page switch"
    if not desktop.bridge_available(inst["pid"]):
        raise RuntimeError("one-page report and this Desktop cannot reload files: entrance animations cannot be "
                           "replayed (add a second page, or open the report again and watch)")
    st = desktop.app_state(inst["pid"])
    if st is None or st.get("hasUnsavedChanges"):
        desktop.save(desktop.ref(inst), project_dir=str(p.pbip.parent))
    try:
        desktop.reload_files(desktop.ref(inst), model=False, wait_canvas=0)
    except desktop.DesktopError as e:
        raise RuntimeError("Could not replay the page: Desktop refused to reload the report (this happens after model "
                           "objects were added or removed and saved since it opened). Reopen the report "
                           f"(desktop(action='close') then 'open'), then run the animation check again. ({str(e)[:150]})")
    return "report reload"


def _idle_cpu(pid: int) -> float:
    import psutil
    procs = []
    try:
        procs = [c for c in psutil.Process(pid).children(recursive=True) if "webview" in (c.name() or "").lower()]
    except Exception:
        pass
    for pr in procs:
        try:
            pr.cpu_percent(None)
        except Exception:
            pass
    time.sleep(2.0)
    cpu = 0.0
    for pr in procs:
        try:
            cpu += pr.cpu_percent(None)
        except Exception:
            pass
    return round(cpu / max(1, psutil.cpu_count() or 1), 1)


def _slicer_items(el) -> list:
    try:
        return [e for e in desktop.slicer_items(el) if desktop.plain(e.element_info.name) not in ("", "select all")]
    except Exception:
        return []


def measure_animation(page: str, visual: Optional[str], seconds: float = 4.0, slicer_test: bool = True) -> dict:
    """Full animation check of a visual (or the whole page). Replays the page twice and watches it:
    - smooth: how often the picture changes while animating (up to what the capture rate can see), stalls (it
      freezes mid-way and continues), and a single jump instead of an animation;
    - ends: when it stops moving, or that it never stops; whether Desktop goes idle afterwards (CPU);
    - final state: stays put after the animation, and is the same on both replays;
    - slicer_test: clicks a value in a slicer on the page (this takes the mouse for a moment), checks the visual
      animates to the new data and settles, then clicks again to restore the slicer and checks the restore."""
    p = _project()
    inst = _open_inst(p)
    pid = p.resolve_page(page)
    hwnd = inst["hwnd"]
    out: dict[str, Any] = {"visual": visual or "(whole page)", "watchedSeconds": seconds}
    verdict = []

    desktop.show_page(p, pid, desktop.ref(inst))
    time.sleep(1.0)
    cv = desktop.canvas(desktop.ref(inst))
    rect, _hit = _visual_rect(p, pid, cv, visual)   # positions do not change on replay
    out["replay"] = _replay(inst, p, pid)
    w1 = _watch(rect, hwnd, seconds)
    m = _motion(w1, seconds)
    out.update(m)
    time.sleep(1.5)
    later = desktop._grab(rect, hwnd).convert("L").resize((160, 90))
    out["finalStateStable"] = not _frames_differ(w1["small"], later)
    out["idleCpuPercent"] = _idle_cpu(inst["pid"])

    _replay(inst, p, pid)
    w2 = _watch(rect, hwnd, seconds)
    out["sameEndOnReplay"] = not _frames_differ(w1["small"], w2["small"])

    vtype = None
    if visual:
        try:
            vtype = read_json(p._visual_path(pid, visual)).get("visual", {}).get("visualType")
        except Exception:
            pass
    out["type"] = vtype
    judge = vtype not in STILL_TYPES   # tables, slicers, cards... do not animate: only settling is checked
    if m["stillMovingAtEnd"]:
        verdict.append(f"never settles (still moving after {m['watchedS']}s): stop the animation loop when the "
                       "animation ends (redraw only on data change, resize or user drag)")
    else:
        if judge:
            if not m["animates"] and m["jumps"] and vtype and len(vtype) > 30:
                verdict.append("no entrance animation: it jumps to its final state")
            if m["animations"] > 1:
                verdict.append(f"plays its animation {m['animations']} times in a row on load (update() runs again, "
                               "e.g. after the first render or a resize, and restarts it): only animate when the data "
                               "actually changed")
            if m.get("stalls"):
                verdict.append(f"stutters: freezes {m['stalls']} time(s) mid-animation (heavy work inside the frame "
                               "loop, or layout properties animated instead of transform/opacity)")
            if m.get("animationS", 0) > 1.5:
                verdict.append(f"animates for {m['animationS']:.1f}s: 0.3-0.8s feels snappier")
            if m["animates"] and m.get("changesPerSecond") and m["changesPerSecond"] < min(
                    8, 1000 / max(1, m["captureIntervalMs"]) * 0.5):
                verdict.append(f"choppy: only about {m['changesPerSecond']} visible steps per second")
        if m["flickers"]:
            verdict.append(f"flickers {m['flickers']} time(s) after drawing (something shows for a frame and "
                           "disappears: a second render, a tooltip/selection layer, or a redraw from scratch)")
        if not out["finalStateStable"]:
            verdict.append("keeps changing after it looked finished (a late redraw or a second animation)")
        if not out["sameEndOnReplay"]:
            verdict.append("ends in a different picture on each replay: the final state is not deterministic "
                           "(random values, or the animation stops at a different point)")
    if out["idleCpuPercent"] > 15:
        verdict.append(f"report keeps using {out['idleCpuPercent']:.0f}% CPU while idle (a blank page uses about 8%): "
                       "something is still redrawing")

    if slicer_test and visual:
        out["slicerTest"] = _slicer_test(p, pid, inst, visual, seconds, verdict, entrance=bool(m["animates"]))
    if verdict:
        out["verdict"] = verdict
    elif m["animates"]:
        out["verdict"] = ["smooth: animates once, ends, settles in the same final state every time"]
    else:
        out["verdict"] = ["no animation" + (" (none expected for this visual type)" if not judge else "")
                          + "; draws once and settles in the same final state every time"]
    return out


def _slicer_test(p, pid, inst, visual, seconds, verdict, entrance: bool = True) -> dict:
    """Click a slicer value: the visual should animate to the new data and settle; then restore the slicer."""
    from .extra import _visual_files
    cv = desktop.canvas(desktop.ref(inst), focus=True)
    pw, ph = p._page_size(pid)
    slicer = None
    for vf in _visual_files(p, pid):
        d = read_json(vf)
        if d.get("visual", {}).get("visualType") in ("slicer", "listSlicer", "advancedSlicerVisual"):
            pos = d.get("position", {})
            hit = desktop.match_container(cv, desktop.page_rect_to_screen(
                cv, pw, ph, pos.get("x", 0), pos.get("y", 0), pos.get("width", 0), pos.get("height", 0)))
            if hit and _slicer_items(hit["element"]):
                flds = [pr.get("field", {}).get("Column", {}).get("Property") for st in
                        d["visual"].get("query", {}).get("queryState", {}).values() for pr in st.get("projections", [])]
                slicer = (rpt._visual_title(d) or next((x for x in flds if x), d.get("name")), hit)
                break
    if not slicer:
        return {"skipped": "no list slicer with visible values on this page"}
    title, hit = slicer
    items = _slicer_items(hit["element"])
    target = next((e for e in items if desktop.item_on(e) is False), items[0])
    name = (target.element_info.name or "").strip()
    rect, _h = _visual_rect(p, pid, cv, visual)
    before = desktop._grab(rect, inst["hwnd"]).convert("L").resize((160, 90))
    res: dict[str, Any] = {"slicer": title, "clicked": name}
    was = desktop.cursor_pos()
    try:
        desktop.click_text_in(hit["element"], name)
        desktop.park_cursor(inst["hwnd"])
        w = _watch(rect, inst["hwnd"], seconds, quiet=2.5)
        m = _motion(w, seconds)
        if m["flickers"]:
            verdict.append(f"after the slicer change it flickers {m['flickers']} time(s)")
        res.update({"changed": _frames_differ(before, w["small"]), "animates": m["animates"],
                    "framesChanged": m["framesChanged"], "phases": m["phases"],
                    "endsAfterS": m.get("endsAfterS"), "stillMovingAtEnd": m["stillMovingAtEnd"]})
        if not res["changed"]:
            verdict.append(f"did not change when slicer '{title}' was set to {name!r} (not filtered by it, or not "
                           "redrawing on data change)")
        elif m["animations"] > 1:
            verdict.append(f"after the slicer change it plays its animation {m['animations']} times")
        elif not m["animates"] and entrance:
            verdict.append("animates on load, but after the slicer change it jumps to the new values without "
                           "animating (animate on data change too, from the old values to the new ones)")
        elif m["stillMovingAtEnd"]:
            verdict.append("after the slicer change it never settles")
    finally:
        # restore: click the same value again (toggles it off), then check the selection is gone
        cv2 = desktop.canvas(desktop.ref(inst), focus=True)
        hit2 = desktop.match_container(cv2, hit["rect"]) or hit
        desktop.click_text_in(hit2["element"], name)
        time.sleep(1.0)
        again = next((e for e in _slicer_items(hit2["element"]) if (e.element_info.name or "").strip() == name), None)
        sel = desktop.item_on(again) if again is not None else None
        after = desktop.wait_settled(rect, inst["hwnd"], [], timeout=seconds)[0].convert("L").resize((160, 90))
        res["restored"] = (sel is False) if sel is not None else not _frames_differ(before, after)
        if not res["restored"]:
            verdict.append(f"slicer '{title}' could NOT be restored: Desktop still shows {name!r} selected. "
                           "Clear it in Desktop before saving.")
        desktop.put_cursor(was)
    return res


# ================================================================ static lint of a custom visual's source

def lint_animation(folder: str | Path) -> list[dict]:
    root = Path(folder)
    findings = []
    srcs = [x for x in (root / "src").rglob("*") if x.suffix in (".ts", ".tsx", ".js")] if (root / "src").is_dir() else []
    styles = [x for x in (root / "style").rglob("*") if x.suffix in (".less", ".css")] if (root / "style").is_dir() else []
    code = {x: x.read_text(encoding="utf-8", errors="replace") for x in srcs}
    allcode = "\n".join(code.values())

    def add(sev, where, issue, fix):
        findings.append({"severity": sev, "file": where, "issue": issue, "fix": fix})

    for f, txt in code.items():
        rel = str(f.relative_to(root))
        if re.search(r"\bsetInterval\s*\(", txt):
            add("warn", rel, "setInterval drives updates", "Use requestAnimationFrame for animation and stop it when done.")
        if "requestAnimationFrame" in txt:
            lines = txt.splitlines()
            for i, ln in enumerate(lines):
                if "requestAnimationFrame" not in ln or "cancelAnimationFrame" in ln:
                    continue
                before = " ".join(lines[max(0, i - 2):i]) + " " + ln.split("requestAnimationFrame")[0]
                # the frame callback schedules its next frame with no condition around it: it runs forever
                if not re.search(r"\bif\b|\?|&&|\|\||\breturn\b|\bwhile\b", before):
                    add("warn", f"{rel}:{i + 1}", "requestAnimationFrame is re-scheduled unconditionally (the loop never "
                        "stops, so the visual redraws every frame and Desktop never goes idle)",
                        "Only schedule the next frame while something is moving (tween running, user dragging, sway time "
                        "left); restart the loop on data change, resize or interaction.")
                    break
        if re.search(r"repeatCount\W+indefinite", txt):
            add("warn", rel, "SVG animation repeats forever (repeatCount indefinite)",
                "Play it once or a few times (repeatCount=\"1\"), or only on hover; endless effects keep the report busy.")
        for m in re.finditer(r"\bd3\.(timer|interval)\(", txt):
            body = txt[m.end():m.end() + 900]   # the callback that follows
            if not re.search(r"\.stop\(\)", body):
                add("warn", f"{rel}:{txt[:m.start()].count(chr(10)) + 1}", f"d3.{m.group(1)} runs every frame and never stops",
                    "Stop it inside the callback once elapsed > duration (timer.stop()); restart only on data change.")
                break
        for m in re.finditer(r"\.duration\(\s*(\d+)", txt):
            if int(m.group(1)) > 1000:
                add("info", rel, f"transition of {m.group(1)} ms", "300-800 ms with ease-out feels smooth and snappy.")
        if re.search(r"\.style\.(width|height|top|left|margin\w*)\s*=", txt) and "requestAnimationFrame" in txt:
            add("info", rel, "animates layout properties (width/height/top/left) in a frame loop",
                "Animate transform (translate/scale) and opacity instead; they run on the GPU without re-layout.")
        if "setPixelRatio(window.devicePixelRatio)" in txt.replace(" ", ""):
            add("info", rel, "WebGL renders at full device pixel ratio", "Cap it: setPixelRatio(Math.min(2, devicePixelRatio)).")
    for f in styles:
        txt = f.read_text(encoding="utf-8", errors="replace")
        if re.search(r"animation[^;:]*:[^;]*\binfinite\b", txt):
            add("warn", str(f.relative_to(root)), "CSS animation runs forever (infinite)",
                "Use a fixed iteration count (1-3) or run it only on hover/focus.")
        if re.search(r"transition\s*:[^;]*(width|height|top|left|margin)", txt):
            add("info", str(f.relative_to(root)), "CSS transition on a layout property",
                "Transition transform/opacity instead (e.g. transform: scaleX()).")
        for decl in re.findall(r"transition\s*:([^;]*)", txt):
            m = re.search(r"(?<![\w.(,-])(\d*\.?\d+)(ms|s)\b", decl)   # first time value: the duration
            if not m:
                continue
            ms = float(m.group(1)) * (1 if m.group(2) == "ms" else 1000)
            if ms > 1000:
                add("info", str(f.relative_to(root)), f"CSS transition of {ms:.0f} ms", "Use 300-800 ms.")
    if (srcs or styles) and "prefers-reduced-motion" not in allcode + "".join(x.read_text(errors="replace") for x in styles):
        add("info", "src", "ignores the Windows 'reduce animations' setting",
            "Check matchMedia('(prefers-reduced-motion: reduce)') and skip or shorten animations.")
    return findings


# ================================================================ tool

@mcp.tool()
def performance_audit(page: Optional[str] = None, visual_queries: bool = True, model: bool = True,
                      animation_visuals: Optional[list[str]] = None, animation_slicer_test: bool = True) -> dict:
    """Why a report is slow or heavy, ranked, each with a fix: every visual's query time (cold and warm;
    report open), and for the slowest three which value, measure and DAX pattern costs the time; model weight (big/high-cardinality and unused columns, auto date tables, two-way filters,
    calculated columns that could be measures, large SVG measures), page weight (visual count, custom visuals,
    large images).
    animation_visuals=['Region Map 3D', ...] (needs page; report open): replays the page twice and reports loading,
    each animation (length, smoothness, freezes, repeats, flicker), whether it settles, and idle CPU.
    animation_slicer_test: also clicks a slicer value (takes the mouse briefly), checks the visual animates and
    settles, then restores the slicer."""
    p = S.project or (_project() if S.conn else None)
    findings: list[dict] = []
    out: dict[str, Any] = {}
    page_ids = ([p.resolve_page(page)] if page else
                [x for x in p._pages_meta().get("pageOrder", []) if (p.pages_dir / x / "page.json").is_file()]) if p else []
    if p:
        findings += _page_findings(p, page_ids)
    if visual_queries and p and (S.conn is not None or _open_instance(p)):
        try:
            timings = _time_visuals(p, page_ids)
            out["visualQueries"] = timings
            try:
                _why_slow(timings)
            except Exception as e:   # noqa: BLE001  the timings stay useful without the reasons
                out["whySlow"] = f"skipped: {str(e)[:200]}"
            for t in timings:
                t.pop("_query", None)
            for t in timings:
                s = t.get("slow")
                if s and s.get("why"):
                    findings.append({"area": "visual", "severity": "warn" if s.get("fullMs", 0) > 1000 else "info",
                                     "issue": f"{t['page']} / {t['visual']}: its query takes {s.get('fullMs', t['coldMs']):.0f} ms",
                                     "why": s["why"], "fix": " ".join(dict.fromkeys(s["fix"]))})
                elif (t.get("coldMs") or 0) > 1000 and "note" not in t:
                    findings.append({"area": "visual", "severity": "warn", "issue": f"{t['page']} / {t['visual']}: query "
                                     f"{t['coldMs']:.0f} ms cold", "fix": "Simplify its measures (profile_measures), reduce "
                                     "fields, or pre-aggregate in the model."})
            if timings and not any(t.get("slow") or t.get("error") for t in timings):
                out["note"] = ("Every query is fast. If the page still feels slow, the time goes into drawing: fewer visuals on "
                               "the page, fewer rows, or a custom visual (animation_visuals checks one).")
                if (t.get("rows") or 0) > 2000:
                    findings.append({"area": "visual", "severity": "warn", "issue": f"{t['page']} / {t['visual']}: returns "
                                     f"{t['rows']:,} rows", "fix": "Add a filter or Top N; big tables/charts render slowly."})
        except Exception as e:
            out["visualQueries"] = f"skipped: {e}"
    if model:
        try:
            findings += _model_findings(p)
            out["modelSize"] = _model_weight(_conn())["totalBytes"]
        except Exception as e:
            out["model"] = f"skipped: {e}"
    if animation_visuals:
        if not page:
            raise ValueError("Give page together with animation_visuals.")
        out["animations"] = []
        for v in animation_visuals:
            try:
                m = measure_animation(page, v, slicer_test=animation_slicer_test)
            except Exception as e:
                m = {"visual": v, "error": str(e)}
            out["animations"].append(m)
            for vtxt in m.get("verdict", []):
                if not vtxt.startswith(("smooth", "no animation")):
                    findings.append({"area": "animation", "severity": "warn", "issue": f"{v}: {vtxt}",
                                     "fix": "See build_custom_visual's animation checks for the source lines to change."})
    order = {"warn": 0, "info": 1}
    findings.sort(key=lambda x: order.get(x["severity"], 2))
    out["findings"] = findings
    return out
