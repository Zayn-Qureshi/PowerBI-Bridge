"""Data check: does every visual show the right data?

Two layers:
1. Query: for each visual, the query it needs (its fields, with the report, page and visual filters and the page's
   saved slicer selections applied) is run on the open model. Errors, empty results and "the table has no rows"
   (refresh needed) are told apart. Filters that cannot be translated are listed, and that visual is "unverified".
2. Screen (report open in Desktop): what Desktop shows is read through UI Automation and compared with the query:
   visual errors, blank cards, empty tables, and table/matrix/card/slicer values.
   Charts and custom visuals do not expose their numbers there: they get the query check and the error check.
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

from . import desktop
from . import report as rpt
from . import tom
from .report import read_json
from .server import _conn_to, _open_instance, _project, mcp

AGG = {0: "SUM", 1: "AVERAGE", 2: "COUNTA", 3: "MIN", 4: "MAX", 5: "COUNT", 6: "MEDIAN", 7: "STDEV.P", 8: "VAR.P"}
NO_DATA_TYPES = {"textbox", "shape", "basicShape", "image", "actionButton", "pageNavigator", "bookmarkNavigator"}
SLICERS = {"slicer", "advancedSlicerVisual", "listSlicer", "textSlicer"}
CMP = {0: "=", 1: ">", 2: ">=", 3: "<", 4: "<="}


class Untranslatable(Exception):
    pass


# ================================================================ files -> DAX

def _col(expr: dict, alias: dict) -> tuple[str, str]:
    c = expr.get("Column")
    if not c:
        raise Untranslatable("not a plain column")
    src = c.get("Expression", {}).get("SourceRef", {})
    ent = src.get("Entity") or alias.get(src.get("Source"))
    if not ent:
        raise Untranslatable("unknown table alias")
    return ent, c["Property"]


def _lit(e: dict) -> str:
    v = e.get("Literal", {}).get("Value")
    if v is None:
        raise Untranslatable("not a literal value")
    if v == "null":
        return "BLANK()"
    if v in ("true", "false"):
        return v.upper() + "()"
    if v.startswith("'") and v.endswith("'"):
        return '"' + v[1:-1].replace("''", "'").replace('"', '""') + '"'
    m = re.fullmatch(r"datetime'([0-9T:\-\.]+)'", v)
    if m:
        d = m.group(1)[:19].replace("T", " ")
        return f'DATEVALUE("{d[:10]}") + TIMEVALUE("{d[11:] or "00:00:00"}")'
    m = re.fullmatch(r"(-?[0-9.]+(?:E[+-]?\d+)?)[LDM]?", v)
    if m:
        return m.group(1)
    raise Untranslatable(f"literal {v}")


def _pred(cond: dict, alias: dict) -> tuple[tuple[str, str], str]:
    """A condition on ONE column -> (column, DAX predicate using {c} for the column)."""
    if "In" in cond:
        exprs = cond["In"].get("Expressions", [])
        if len(exprs) != 1:
            raise Untranslatable("filter on several columns at once")
        col = _col(exprs[0], alias)
        vals = [_lit(row[0]) for row in cond["In"].get("Values", []) if row]
        return col, "{c} IN {" + ", ".join(vals) + "}"
    if "Not" in cond:
        col, p = _pred(cond["Not"]["Expression"], alias)
        return col, f"NOT ({p})"
    if "Comparison" in cond:
        cm = cond["Comparison"]
        col = _col(cm["Left"], alias)
        return col, "{c} " + CMP.get(cm.get("ComparisonKind", 0), "=") + " " + _lit(cm["Right"])
    for op, dax in (("And", "&&"), ("Or", "||")):
        if op in cond:
            c1, p1 = _pred(cond[op]["Left"], alias)
            c2, p2 = _pred(cond[op]["Right"], alias)
            if c1 != c2:
                raise Untranslatable(f"{op} over two columns")
            return c1, f"({p1}) {dax} ({p2})"
    raise Untranslatable(f"condition {next(iter(cond), '?')}")


def filter_dax(f: dict) -> list[tuple[str, str]]:
    """PBIR filter (the 'filter' object with From/Where) -> [(the condition to read, the same as a DAX table filter
    for SUMMARIZECOLUMNS/CALCULATETABLE)]."""
    alias = {x["Name"]: x.get("Entity") for x in f.get("From", [])}
    out = []
    for w in f.get("Where", []):
        (t, c), p = _pred(w["Condition"], alias)
        col = f"{tom.q(t)}{tom.b(c)}"
        out.append((p.replace("{c}", f"{t}[{c}]")[:200], f"KEEPFILTERS(FILTER(ALL({col}), {p.replace('{c}', col)}))"))
    return out


def _filters_of(doc: dict, where: str, out: list, skipped: list) -> None:
    for f in doc.get("filterConfig", {}).get("filters", []):
        if "filter" not in f:
            continue
        try:
            out.extend((f"{where} filter: {text}", d) for text, d in filter_dax(f["filter"]))
        except Untranslatable as e:
            skipped.append(f"{where} filter {f.get('name')}: {e}")


def _slicer_filter(d: dict) -> Optional[dict]:
    for e in d.get("visual", {}).get("objects", {}).get("general", []):
        pr = e.get("properties", {})
        f = pr.get("filter") or pr.get("selfFilter")
        if isinstance(f, dict) and "filter" in f:
            return f["filter"]
    return None


def _fields(d: dict) -> list[dict]:
    """The visual's fields in display order: {'role','kind': group|value, 'dax', 'name', 'tables'}."""
    out = []
    qs = d.get("visual", {}).get("query", {}).get("queryState", {})
    for role, st in qs.items():
        for pr in st.get("projections", []):
            f = pr.get("field", {})
            name = pr.get("displayName") or pr.get("nativeQueryRef") or pr.get("queryRef", "")
            try:
                if "Measure" in f:
                    src = f["Measure"].get("Expression", {}).get("SourceRef", {})
                    t = src.get("Entity")
                    out.append({"role": role, "kind": "value", "dax": f"{tom.q(t)}{tom.b(f['Measure']['Property'])}",
                                "name": name, "tables": [t]})
                elif "Aggregation" in f:
                    t, c = _col(f["Aggregation"]["Expression"], {})
                    fn = AGG.get(f["Aggregation"].get("Function", 0), "SUM")
                    out.append({"role": role, "kind": "value", "dax": f"{fn}({tom.q(t)}{tom.b(c)})", "name": name,
                                "tables": [t]})
                elif "Column" in f:
                    t, c = _col(f, {})
                    out.append({"role": role, "kind": "group", "dax": f"{tom.q(t)}{tom.b(c)}", "name": name,
                                "tables": [t]})
                else:
                    out.append({"role": role, "kind": "unknown", "dax": None, "name": name, "tables": []})
            except Untranslatable:
                out.append({"role": role, "kind": "unknown", "dax": None, "name": name, "tables": []})
    return out


def visual_query(fields: list[dict], filters: list[str]) -> Optional[str]:
    groups = list(dict.fromkeys(f["dax"] for f in fields if f["kind"] == "group"))
    values = [f["dax"] for f in fields if f["kind"] == "value"]
    if not groups and not values:
        return None
    named = [f'"v{i}", {v}' for i, v in enumerate(values)]
    if groups:
        return "EVALUATE SUMMARIZECOLUMNS(" + ", ".join(groups + filters + named) + ")"
    row = "ROW(" + ", ".join(named) + ")"
    return f"EVALUATE CALCULATETABLE({row}, {', '.join(filters)})" if filters else f"EVALUATE {row}"


def _blank_result(r: dict, n_groups: int) -> bool:
    if r["rowCount"] == 0:
        return True
    return all(all(v is None for v in row[n_groups:]) for row in r["rows"]) and n_groups == 0


# ================================================================ query layer

def _error_cause(c: tom.Connection, fields: list[dict], flist: list[tuple[str, str]]) -> dict:
    """Which part makes a visual's query fail: one of its filters (report, page, slicer or visual level) or its own
    fields. Tried by leaving each filter out in turn."""
    def runs(filters: list[str]) -> bool:
        try:
            c.query(visual_query(fields, filters), max_rows=1)
            return True
        except Exception:
            return False

    bad = [w for i, (w, _x) in enumerate(flist) if runs([x for j, (_w, x) in enumerate(flist) if j != i])]
    if bad:
        return {"cause": f"filter: {bad}",
                "fix": f"This one fails: {bad[0]} (its field was renamed or deleted, or its value has the wrong "
                       "type). List filters with filter(action='list') and remove or recreate it."}
    if flist and runs([]):
        return {"cause": "filters together",
                "fix": "The visual works without its filters: check them with filter(action='list')."}
    return {"cause": "fields",
            "fix": "A field or measure of the visual is missing or its DAX fails: check the names with "
                   "describe_model, or dax(action='validate') on the measure."}

def page_filters(p: rpt.ReportProject, pid: str) -> tuple[list, list, list, list, list, dict]:
    """What filters the visuals of a page, as (what it is, DAX filter), and what could not be translated:
    (visual.json documents, report and page filters, slicer selections, skipped, skipped slicers, page.json)."""
    report_f, skipped_r = [], []
    _filters_of(read_json(p.definition / "report.json"), "report", report_f, skipped_r)
    pj = read_json(p.pages_dir / pid / "page.json")
    page_f, skipped_p = [], []
    _filters_of(pj, "page", page_f, skipped_p)
    docs = [read_json(vf) for vf in sorted((p.pages_dir / pid / "visuals").glob("*/visual.json"))]
    slicer_f, skipped_s = [], []
    for d in docs:   # a slicer's saved selection filters the other visuals on its page
        if d.get("visual", {}).get("visualType") in SLICERS:
            sf = _slicer_filter(d)
            if sf:
                title = rpt._visual_title(d) or d.get("name")
                try:
                    slicer_f.extend((f"slicer {title}: {text}", x) for text, x in filter_dax(sf))
                except Untranslatable as e:
                    skipped_s.append(f"slicer {title}: {e}")
    return docs, report_f + page_f, slicer_f, skipped_r + skipped_p, skipped_s, pj


def _query_check(p: rpt.ReportProject, pid: str, c: tom.Connection) -> list[dict]:
    docs, shared_f, slicer_f, skipped, skipped_s, pj = page_filters(p, pid)
    interactions = bool(pj.get("visualInteractions"))
    out = []
    table_rows: dict[str, int] = {}
    for d in docs:
        v = d.get("visual", {})
        vtype = v.get("visualType") or ("group" if "visualGroup" in d else "?")
        if vtype in NO_DATA_TYPES or not v:
            continue
        own_f, skipped_v = [], []
        _filters_of(d, "visual", own_f, skipped_v)
        fields = _fields(d)
        item: dict[str, Any] = {"visual": rpt._visual_title(d) or vtype, "name": d.get("name"), "type": vtype,
                                "page": p._page_display(pid)}
        if not any(f["dax"] for f in fields):
            item.update({"status": "no fields", "detail": "the visual has no data fields"})
            out.append(item)
            continue
        others = slicer_f if vtype not in SLICERS else []
        flist = shared_f + others + own_f
        dax = visual_query(fields, [x[1] for x in flist])
        unverified = skipped + (skipped_s if vtype not in SLICERS else []) + skipped_v
        if interactions and vtype not in SLICERS and others:
            unverified.append("the page has edited visual interactions: slicers may not filter this visual")
        if any(f["kind"] == "unknown" for f in fields):
            unverified.append("some fields are not plain columns/measures")
        item["filtersApplied"] = [w for w, _ in flist]
        try:
            r = c.query(dax, max_rows=500)
        except Exception as e:
            msg = str(e).split("\n")[0][:300]
            item.update({"status": "error", "detail": msg, **_error_cause(c, fields, flist)})
            out.append(item)
            continue
        ng = len(list(dict.fromkeys(f["dax"] for f in fields if f["kind"] == "group")))
        item["rows"] = r["rowCount"]
        item["_result"] = r
        item["_fields"] = fields
        item["_conn"] = c
        if ng and any(f["kind"] == "value" for f in fields):
            item["_total_dax"] = visual_query([f for f in fields if f["kind"] == "value"], [x[1] for x in flist])
        if not _blank_result(r, ng):
            item["status"] = "ok" if not unverified else "unverified"
        else:
            # why empty? the model has no rows / the filters remove everything / the measure is blank
            tables = sorted({t for f in fields for t in f["tables"] if t})
            empty = []
            for t in tables:
                if t not in table_rows:
                    try:
                        table_rows[t] = int(c.query(f"EVALUATE ROW(\"n\", COUNTROWS({tom.q(t)}))")["rows"][0][0] or 0)
                    except Exception:
                        table_rows[t] = -1
                if table_rows[t] == 0:
                    empty.append(t)
            if empty:
                item.update({"status": "no data", "detail": f"table(s) {empty} have no rows in the model",
                             "fix": "Refresh the data: desktop(action='refresh'). If it is still empty, check the "
                                    "source in power_query(action='get')."})
            elif flist:
                culprits = []
                for i, (w, _x) in enumerate(flist):
                    rest = [x for j, (_w, x) in enumerate(flist) if j != i]
                    try:
                        if not _blank_result(c.query(visual_query(fields, rest), max_rows=5), ng):
                            culprits.append(w)
                    except Exception:
                        pass
                try:
                    nofilter = not _blank_result(c.query(visual_query(fields, []), max_rows=5), ng)
                except Exception:
                    nofilter = False
                if culprits or nofilter:
                    item.update({"status": "no data", "detail": "the filters remove every row"
                                 + (f" (removing {culprits} brings data back)" if culprits else ""),
                                 "fix": "Check saved slicer/filter selections: filter(action='saved_state'); "
                                        "filter(action='reset_state') clears them."})
                else:
                    item.update({"status": "no data", "detail": "the measure(s) return blank for every row",
                                 "fix": "Check the measure DAX with run_dax_query."})
            else:
                item.update({"status": "no data", "detail": "the measure(s) return blank",
                             "fix": "Check the measure DAX with run_dax_query."})
        if unverified:
            item["unverified"] = unverified
        out.append(item)
    return out


# ================================================================ screen layer

_NUM = re.compile(r"^\(?-?[\$€£¥₹]?\s?-?[\d,]*\.?\d+\s?(K|M|bn|B|T|%)?\)?$", re.I)


def parse_shown(text: str) -> Optional[tuple[float, float]]:
    """'387,933' / '$1.2M' / '96.9%' / '(1,234)' -> (value, tolerance from the shown precision)."""
    s = text.strip().replace("\u2212", "-")
    if not s or not _NUM.match(s.replace(" ", "")):
        return None
    neg = s.startswith("(") and s.endswith(")") or "-" in s
    core = re.sub(r"[^\d.,KMBTbn%]", "", s)
    unit = re.search(r"(K|M|bn|B|T|%)$", core, re.I)
    num = core[:unit.start()] if unit else core
    num = num.replace(",", "")
    try:
        val = float(num)
    except ValueError:
        return None
    dec = len(num.split(".")[1]) if "." in num else 0
    scale = {"k": 1e3, "m": 1e6, "bn": 1e9, "b": 1e9, "t": 1e12, "%": 0.01}.get(unit.group(1).lower(), 1) if unit else 1
    return (-val if neg else val) * scale, 0.5 * 10 ** -dec * scale * 1.0001


def _close(shown: str, value: Any) -> Optional[bool]:
    ps = parse_shown(shown)
    if ps is None or not isinstance(value, (int, float)):
        return None
    v, tol = ps
    return abs(v - float(value)) <= tol + 1e-9


def _texts(el) -> list[tuple[str, str]]:
    out = []
    try:
        for dd in el.descendants():
            n = (dd.element_info.name or "").strip()
            if n:
                out.append((dd.element_info.control_type, n))
    except Exception:
        pass
    return out


def _table_rows(el) -> tuple[Optional[list[str]], list[list[str]], Optional[list[str]]]:
    """(header cells, body rows, total row) of a table/matrix as Desktop shows it (only the rows it has drawn)."""
    header, body, total = None, [], None
    try:
        for row in el.descendants(control_type="DataItem"):
            if not (row.element_info.class_name or "").startswith("row"):
                continue
            kids = [x for x in row.children() if x.element_info.control_type == "DataItem"]
            if kids and "prefix-cell" in (kids[0].element_info.class_name or ""):
                prefix = (kids[0].element_info.name or "").strip()
                kids = kids[1:]
            else:
                prefix = ""
            cells = [re.sub(r"\s+Additional .*$", "", (x.element_info.name or "").strip()) for x in kids]
            if not cells:
                continue
            if prefix == "Row Selection" or (header is None and not body and prefix == "" and cells[0] != "Total"
                                             and all(parse_shown(c) is None for c in cells)):
                header = cells
            elif cells[0] == "Total":
                total = cells
            else:
                body.append(cells)
    except Exception:
        pass
    return header, body, total


def _screen_compare(item: dict, el, label: str) -> None:
    """Fill item['screen'] (+ status) from what Desktop shows in this visual's container."""
    if "visual error" in label.lower():
        item["screen"] = "Desktop shows an error: " + label.split(":", 1)[-1].strip()
        item["status"] = "error"
        item.setdefault("fix", "Open the visual's 'See details' in Desktop; usually a renamed or deleted field.")
        return
    texts = _texts(el)
    r, fields = item.get("_result"), item.get("_fields") or []
    vtype = item["type"]
    if vtype in ("card", "multiRowCard", "cardVisual", "kpi"):
        shown = [n for ct, n in texts if ct == "Text" and n != item["visual"]]
        if any(n == "(Blank)" for n in shown):
            item["screen"] = "shows (Blank)"
            if item.get("status") in ("ok", "unverified"):
                item["status"] = "mismatch"
                item["detail"] = "the query has a value but Desktop shows (Blank)"
            return
        if r and r["rows"] and shown:
            ok = [_close(n, r["rows"][0][0]) for n in shown]
            if True in ok:
                item["screen"] = f"shows {shown[ok.index(True)]}: matches {r['rows'][0][0]}"
            elif False in ok:
                item["screen"] = f"shows {shown}, query gives {r['rows'][0][0]}"
                item["status"] = "mismatch"
            else:
                item["screen"] = f"shows {shown[:3]}"
        return
    if vtype in ("tableEx", "pivotTable"):
        header, body, total = _table_rows(el)
        if not body:
            item["screen"] = "shows no rows"
            if r and r["rowCount"] and item.get("status") in ("ok", "unverified"):
                item["status"] = "mismatch"
                item["detail"] = f"the query returns {r['rowCount']} rows but Desktop shows none"
            return
        if not r or not r["rows"] or vtype == "pivotTable":
            item["screen"] = f"shows {len(body)} rows"
            return
        order = [f["kind"] for f in fields]
        gi = [i for i, k in enumerate(order) if k == "group"]
        vi = [i for i, k in enumerate(order) if k == "value"]
        ng = len(gi)
        by_key = {tuple("" if v is None else str(v) for v in row[:ng]): row[ng:] for row in r["rows"]}
        checked = bad = unmatched = 0
        examples = []

        def compare(cells, exp, key):
            nonlocal checked, bad
            for j, i in enumerate(vi):
                if i >= len(cells) or j >= len(exp):
                    continue
                res = _close(cells[i], exp[j])
                if res is None:
                    continue
                checked += 1
                if not res:
                    bad += 1
                    if len(examples) < 3:
                        examples.append(f"{key} {fields[i]['name']}: shows {cells[i]}, model {exp[j]}")
        for cells in body:
            if len(cells) != len(fields):
                unmatched += 1
                continue
            key = tuple(cells[i] for i in gi)
            exp = by_key.get(key)
            if exp is None:
                unmatched += 1
                continue
            compare(cells, exp, "/".join(key))
        tot = ""
        if total and item.get("_total_dax") and len(total) == len(fields):
            try:
                tr = item["_conn"].query(item["_total_dax"], max_rows=1)["rows"][0]
                before = bad
                compare(total, tr, "Total")
                tot = ", total row " + ("matches" if bad == before else "differs")
            except Exception:
                pass
        item["screen"] = (f"{len(body)} rows shown, {checked} numbers compared, {bad} different"
                          + (f", {unmatched} rows not matched to the model (dates/number keys)" if unmatched else "")
                          + tot)
        if bad:
            item["status"] = "mismatch"
            item["detail"] = "; ".join(examples)
        return
    if vtype in SLICERS:
        shown = {n for ct, n in texts if ct in ("ListItem", "CheckBox", "Text")}
        if r and r["rows"]:
            vals = {str(row[0]) for row in r["rows"] if row and row[0] is not None}
            seen = vals & shown
            item["screen"] = (f"{len(seen)} of {len(vals)} values visible" if seen else
                              "its values are not on the screen now (a closed dropdown, for example)")
        return
    item["screen"] = ("custom visual: numbers not readable on screen, query and error checks only"
                      if len(vtype) > 30 else "no visual error shown (numbers of this visual type are not readable)")


def _showing_page(p: rpt.ReportProject, cv: dict, page_ids: list[str]) -> Optional[str]:
    """Which page Desktop shows: the one whose visual positions match the containers on screen best."""
    best, score = None, 0.0
    for pid in page_ids:
        pw, ph = p._page_size(pid)
        hits = n = 0
        for vf in (p.pages_dir / pid / "visuals").glob("*/visual.json"):
            pos = read_json(vf).get("position")
            if not pos:
                continue
            n += 1
            rect = desktop.page_rect_to_screen(cv, pw, ph, pos.get("x", 0), pos.get("y", 0), pos.get("width", 0),
                                               pos.get("height", 0))
            if desktop.match_container(cv, rect):
                hits += 1
        if n and hits / max(n, len(cv["visuals"])) > score:
            best, score = pid, hits / max(n, len(cv["visuals"]))
    return best if score >= 0.6 else None


def _screen_check(p: rpt.ReportProject, pid: str, items: list[dict], inst: dict) -> str:
    cv = desktop.canvas(desktop.ref(inst))
    last = None
    for _ in range(10):   # visuals still loading: wait until what they expose stops changing
        sig = [(v["label"], len(_texts(v["element"]))) for v in cv["visuals"]]
        if sig == last:
            break
        last = sig
        time.sleep(1.0)
        cv = desktop.canvas(desktop.ref(inst))
    pw, ph = p._page_size(pid)
    for it in items:
        vf = p.pages_dir / pid / "visuals" / it["name"] / "visual.json"
        pos = read_json(vf).get("position", {}) if vf.is_file() else {}
        rect = desktop.page_rect_to_screen(cv, pw, ph, pos.get("x", 0), pos.get("y", 0), pos.get("width", 0),
                                           pos.get("height", 0))
        m = desktop.match_container(cv, rect)
        if not m:
            it["screen"] = "not found on screen (hidden, or behind another visual)"
            continue
        _screen_compare(it, m["element"], m["label"])
    return p._page_display(pid)


# ================================================================ tool

@mcp.tool()
def check_data(page: Optional[str] = None, screen: bool = True) -> dict:
    """Does every visual show the right data? (Needs the report open.) Runs each visual's query (with its filters and saved slicer
    selections) and reports errors and empty results with the reason. screen=True (report open) also compares what
    Desktop shows with the model. page: one page; default all pages (screen check on the page Desktop shows)."""
    p = _project()
    c = _conn_to(p)
    pids = [p.resolve_page(page)] if page else [x for x in p._pages_meta().get("pageOrder", [])
                                                  if (p.pages_dir / x / "page.json").is_file()]
    items: dict[str, list[dict]] = {pid: _query_check(p, pid, c) for pid in pids}
    screen_note = None
    if screen:
        inst = _open_instance(p)
        if not inst:
            screen_note = "report not open in Desktop: query check only"
        else:
            try:
                if page:
                    desktop.show_page(p, pids[0], desktop.ref(inst))
                    time.sleep(1.5)
                    shown = pids[0]
                else:
                    shown = _showing_page(p, desktop.canvas(desktop.ref(inst)), pids)
                if shown:
                    screen_note = "compared with the screen: page " + _screen_check(p, shown, items[shown], inst)
                else:
                    screen_note = "could not tell which page Desktop shows: give page= for the screen check"
            except Exception as e:   # noqa: BLE001
                screen_note = f"screen check failed: {str(e)[:200]}"
    flat = [{k: v for k, v in it.items() if not k.startswith("_")} for pid in pids for it in items[pid]]
    rank = {"error": 0, "mismatch": 1, "no data": 2, "unverified": 3, "no fields": 4, "ok": 5}
    flat.sort(key=lambda x: rank.get(x.get("status"), 9))
    counts: dict[str, int] = {}
    for it in flat:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    return {"summary": counts, "screen": screen_note, "visuals": flat}
