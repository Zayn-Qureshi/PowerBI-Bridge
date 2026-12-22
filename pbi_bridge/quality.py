"""Checks for review_report that are about upkeep, not looks: alt text, visuals that Microsoft retires, and measures
without a description or a number format. Each gives at most one finding per page (or one for the model)."""
from __future__ import annotations

import datetime
import re
from pathlib import Path
from typing import Any, Iterator, Optional

from . import report as rpt
from .report import read_json

ALT_TEXT_MAX = 250   # Desktop's own limit for the Alt text box
# Usually decoration, or already read out by their own text: not asked for alt text
NO_ALT_NEEDED = {"shape", "basicShape", "actionButton", "bookmarkNavigator", "pageNavigator"}
SCRIPT_VISUALS = {"scriptVisual": "R visual", "pythonVisual": "Python visual"}
SCRIPT_RETIRE = datetime.date(2027, 5, 1)   # Microsoft names the month only
SCRIPT_NOTE = ("Microsoft retires R and Python visuals in May 2027: they then stop working in published reports, also "
               "in those published before, and new versions of Desktop cannot add them.")


def alt_text(d: dict) -> Optional[str]:
    """The alt text of a visual: None when it has none, '' never. A measure (fx) counts and is returned as '(fx)'."""
    for e in (d.get("visual") or {}).get("visualContainerObjects", {}).get("general", []) or []:
        value = (e.get("properties") or {}).get("altText")
        if not value:
            continue
        text = value.get("expr", {}).get("Literal", {}).get("Value") if isinstance(value, dict) else str(value)
        if text is None:
            return "(fx)"
        text = str(text)
        if len(text) >= 2 and text[0] == text[-1] == "'":
            text = text[1:-1].replace("''", "'")
        if text.strip():
            return text
    return None


def _label(d: dict) -> str:
    v = d.get("visual") or {}
    vt = re.sub(r"[0-9A-F]{32}$", "", v.get("visualType") or "visual")
    fields = [pr.get("nativeQueryRef") or pr.get("queryRef") for st in v.get("query", {}).get("queryState", {}).values()
              for pr in st.get("projections", [])]
    of = f" of {fields[0]}" if fields and fields[0] else ""
    return rpt._visual_title(d) or f"{vt}{of} ({d.get('name')})"


def r_custom_visuals(p: rpt.ReportProject) -> set[str]:
    """Custom visual packages in the report that draw with R (they retire together with R visuals)."""
    out = set()
    for f in (p.report_dir / "CustomVisuals").glob("*/resources/*.pbiviz.json"):
        try:
            caps = read_json(f).get("capabilities") or {}
        except (OSError, ValueError, AttributeError):
            continue
        if any(isinstance(m, dict) and "scriptResult" in m for m in caps.get("dataViewMappings") or []):
            out.add(f.parent.parent.name)
    return out


def visual_findings(p: rpt.ReportProject, pid: str, r_packages: Optional[set[str]] = None,
                    today: Optional[datetime.date] = None) -> list[dict]:
    """Missing or too long alt text, and R/Python visuals, on one page."""
    page = p._page_display(pid)
    r_packages = r_custom_visuals(p) if r_packages is None else r_packages
    missing, long, scripts = [], [], []
    for vf in sorted((p.pages_dir / pid / "visuals").glob("*/visual.json")):
        d = read_json(vf)
        vt = (d.get("visual") or {}).get("visualType")
        if not vt:   # a group: its visuals have their own files
            continue
        if vt in SCRIPT_VISUALS or vt in r_packages:
            scripts.append(f"{_label(d)}: {SCRIPT_VISUALS.get(vt, 'custom visual that uses R')}")
        if d.get("isHidden"):
            continue
        alt = alt_text(d)
        if alt is None:
            # a picture without a title is most often a logo or background
            if vt not in NO_ALT_NEEDED and not (vt == "image" and not rpt._visual_title(d)):
                missing.append(_label(d))
        elif len(alt) > ALT_TEXT_MAX:
            long.append(f"{_label(d)}: {len(alt)} characters")
    out = []
    if scripts:
        out.append({"page": page, "severity": "error" if (today or datetime.date.today()) >= SCRIPT_RETIRE else "warn",
                    "category": "retired", "issue": f"{len(scripts)} R or Python visual(s)", "detail": scripts,
                    "fix": SCRIPT_NOTE + " Replace them with a built-in or custom visual, or move the analysis to a "
                           "Fabric notebook."})
    if missing:
        out.append({"page": page, "severity": "info", "category": "accessibility",
                    "issue": f"{len(missing)} visual(s) without alt text (screen readers cannot describe them)",
                    "detail": missing[:40],
                    "fix": "Say in one or two sentences what each shows: format_visual(action='format', page, visual, "
                           "alt_text='...'), all of them in one edit_report. Pictures and shapes that carry meaning "
                           "need it too."})
    if long:
        out.append({"page": page, "severity": "info", "category": "accessibility",
                    "issue": f"alt text longer than {ALT_TEXT_MAX} characters (Power BI's limit)", "detail": long,
                    "fix": "Shorten it."})
    return out


# ---------------------------------------------------------------- fields

def field_refs(node: Any) -> Iterator[tuple[str, Optional[str]]]:
    """Every (table, field) that a part of a report file names; field is None where only the table is named.
    Measures that live in the report itself (Schema 'extension') are left out: the model does not have them."""
    if isinstance(node, dict):
        ex = node.get("Expression")
        src = ex.get("SourceRef") if isinstance(ex, dict) else None
        if isinstance(src, dict) and isinstance(src.get("Entity"), str) and not src.get("Schema"):
            prop = node.get("Property")
            yield src["Entity"], prop if isinstance(prop, str) else None
        for v in node.values():
            yield from field_refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from field_refs(v)


def field_findings(p: rpt.ReportProject, pid: Optional[str], model_fields: dict[str, dict]) -> list[dict]:
    """Fields a page (None: the report's own filters) uses that the model does not have. Error for what a visual shows
    or a filter uses; a warning for formatting, where Power BI may keep a rule nobody sees any more."""
    if not model_fields:
        return []
    known = {t.casefold(): {n.casefold() for n in cols} for t, cols in model_fields.items()}
    out = []

    def look(file: Path, parts: list[tuple[str, Any, str]], **where: Any) -> None:
        told = set()
        for severity, node, what in parts:
            for table, field in field_refs(node):
                key = (table, field)
                if key in told:
                    continue
                if table.casefold() not in known:
                    issue = f"table {table} not in model"
                elif field is not None and field.casefold() not in known[table.casefold()]:
                    issue = f"field {table}[{field}] not in model"
                else:
                    continue
                told.add(key)
                out.append({**where, "severity": severity, "issue": issue + what, "file": str(file)})

    if pid is None:
        f = p.definition / "report.json"
        look(f, [("error", read_json(f).get("filterConfig"), " (used by a filter on all pages)")])
        return out
    page = p._page_display(pid)
    f = p.pages_dir / pid / "page.json"
    look(f, [("error", read_json(f).get("filterConfig"), " (used by a page filter)")], page=page)
    for f in sorted((p.pages_dir / pid / "visuals").glob("*/visual.json")):
        d = read_json(f)
        v = d.get("visual") or {}
        rest = {k: x for k, x in v.items() if k != "query"}
        look(f, [("error", v.get("query"), ""), ("error", d.get("filterConfig"), " (used by a filter)"),
                 ("warn", rest, " (used by formatting)")], page=page, visual=_label(d))
    return out


# ---------------------------------------------------------------- tooltip and drillthrough pages

def page_findings(p: rpt.ReportProject) -> list[dict]:
    """Links to pages that are gone, and tooltip or drillthrough pages that nobody can reach or leave."""
    order = p._pages_meta().get("pageOrder", [])
    links = p.links()
    out = []

    def add(severity: str, pid: str, issue: str, fix: str, **more: Any) -> None:
        out.append({"page": p._page_display(pid), "severity": severity, "category": "navigation", "issue": issue,
                    "fix": fix, **more})

    for k in links:
        if k["target"] not in order:
            what = {"tooltip": "its tooltip page", "drillthrough": "the page it drills through to"}.get(k["how"], "the page it opens")
            fix = ("Choose another one, or '' for Power BI's own: format_visual(tooltip_page='')." if k["how"] == "tooltip"
                   else "Choose another page for the button, or delete it.")
            add("warn", k["page"], f"{what} no longer exists", fix, visual=_label(read_json(k["file"])), file=str(k["file"]))
    # columns shown by visuals, per page: only those can be drilled from, or bring up a tooltip page by themselves
    def visual_of(vf: Path) -> dict:
        try:
            return read_json(vf).get("visual") or {}
        except (OSError, ValueError, AttributeError):
            return {}   # validate names a damaged file

    shown = {pid: {(t.casefold(), (f or "").casefold()) for vf in (p.pages_dir / pid / "visuals").glob("*/visual.json")
                   for v in [visual_of(vf)] if "slicer" not in (v.get("visualType") or "").lower()
                   for t, f in field_refs(v.get("query"))} for pid in order}
    for pid in order:
        kind = p.page_kind(pid)
        if not kind:
            continue
        d = p.page_json(pid)
        params = (d.get("pageBinding") or {}).get("parameters", [])
        fields = {(t.casefold(), (f or "").casefold()) for x in params for t, f in field_refs(x.get("fieldExpr"))}
        elsewhere = any(fields & cols for other, cols in shown.items() if other != pid)
        filters = {f.get("name") for f in (d.get("filterConfig") or {}).get("filters", [])}
        lost = [x for x in params if x.get("boundFilter") and x["boundFilter"] not in filters]
        remake = f"Set its fields again: page(action='{kind.lower()}', page=..., fields=[...])."
        if lost:
            add("warn", pid, f"{len(lost)} field(s) of this {kind.lower()} page have lost their filter", remake)
        linked = any(k["target"] == pid for k in links)
        if kind == "Drillthrough":
            if not params:
                add("warn", pid, "drillthrough page without a field: nothing can drill through to it", remake)
            elif not elsewhere and not linked and d["pageBinding"].get("referenceScope") != "CrossReport":
                add("warn", pid, "no visual on another page shows the fields of this drillthrough page, so nobody can reach it",
                    "Show one of its fields in a chart or table, or choose another field.")
            if p.back_button(pid) is None:
                add("info", pid, "drillthrough page without a back button", "page(action='drillthrough') adds one.")
        elif not linked and not elsewhere:
            add("info", pid, "tooltip page that no visual uses", "Choose it for a chart: format_visual(tooltip_page='...').")
        if d.get("visibility") != "HiddenInViewMode":
            add("info", pid, f"{kind.lower()} page is visible in the page list", "Hide it: page(action='update', hidden=True).")
    return out


# ---------------------------------------------------------------- measures

_NUMERIC = {"int64", "double", "decimal"}
_MEASURE_HEAD = re.compile(r"measure\s+(?:'((?:[^']|'')*)'|([^\s=]+))\s*(?:=\s*(.*))?$")


def file_measures(model_dir: Path) -> list[dict]:
    """Every measure in the model files (TMDL or model.bim): table, name, description, format, hidden, expression.
    The files do not hold a measure's data type: 'dataType' is None."""
    out: list[dict] = []
    for f in sorted((model_dir / "definition" / "tables").glob("*.tmdl")):
        out += _tmdl_measures(f.read_text(encoding="utf-8-sig"))
    bim = model_dir / "model.bim"
    if not out and bim.is_file():
        def text(v: Any) -> str:
            return "\n".join(map(str, v)) if isinstance(v, list) else str(v or "")
        for t in read_json(bim).get("model", {}).get("tables", []):
            for m in t.get("measures", []):
                out.append({"table": t["name"], "name": m["name"], "description": text(m.get("description")),
                            "format": bool(m.get("formatString") or m.get("formatStringDefinition")),
                            "hidden": bool(m.get("isHidden")), "expression": text(m.get("expression")), "dataType": None})
    return out


def _tmdl_measures(text: str) -> list[dict]:
    out: list[dict] = []
    table, notes, cur, depth, fenced = "", [], None, 0, False
    for line in text.splitlines():
        s = line.strip()
        if fenced:   # an expression between ``` lines may contain anything
            if s == "```":
                fenced = False
            elif cur is not None:
                cur["expression"] += "\n" + s
            continue
        if not s:
            continue
        indent = len(line) - len(line.lstrip("\t "))
        if cur is not None and indent > depth + 1:   # deeper than the measure's properties: its DAX, or a
            cur["expression"] += "\n" + s             # property's own value (the dynamic format)
            continue
        if cur is not None and indent == depth + 1:
            if s.startswith(("formatString:", "formatStringDefinition")):
                cur["format"] = True
            elif re.match(r"isHidden(\s*:\s*true)?$", s):
                cur["hidden"] = True
            fenced = s.endswith("```") and s.count("```") == 1
            continue
        cur = None
        if s.startswith("///"):
            notes.append(s[3:].strip())
            continue
        if indent == 0 and s.startswith("table "):
            table = rpt._tmdl_name(s[6:])
        head = _MEASURE_HEAD.match(s) if indent > 0 else None
        if head:
            body = (head[3] or "").strip()
            fenced = body == "```"
            depth = indent
            cur = {"table": table, "name": (head[1] or "").replace("''", "'") if head[1] is not None else head[2],
                   "description": "\n".join(notes), "format": False, "hidden": False,
                   "expression": "" if fenced else body, "dataType": None}
            out.append(cur)
        else:
            fenced = s.endswith("```") and s.count("```") == 1
        notes = []
    return out


def _may_be_text(expression: str) -> bool:
    """Without the open model the type is unknown: DAX with a string or FORMAT in it may return text."""
    dax = re.sub(r'"(?:[^"]|"")*"|/\*.*?\*/|(?://|--)[^\n]*',
                 lambda m: '""' if m[0][0] == '"' else " ", expression, flags=re.S)
    return '"' in dax or "&" in dax.replace("&&", "") or bool(re.search(r"\bFORMAT\s*\(", dax, re.I))


def measure_findings(measures: list[dict], source: str) -> list[dict]:
    """Visible measures without a description, and numeric ones without a number format. source: where the measures
    were read, 'open model' or 'model files'."""
    shown = [m for m in measures if not m["hidden"]]
    name = lambda m: f"{m['table']}[{m['name']}]"   # noqa: E731
    out = []
    bare = [name(m) for m in shown if not m["description"].strip()]
    if bare:
        out.append({"severity": "info", "category": "model", "issue": f"{len(bare)} of {len(shown)} measures have no "
                    "description (people and AI see only the name)", "detail": bare[:40], "source": source,
                    "fix": "Say what each one means and its unit: model(action='set_property', kind='measure', table, "
                           "name, property='Description', value='...')."})
    plain, unsure = [], []
    for m in shown:
        if m["format"]:
            continue
        kind = (m["dataType"] or "").lower()
        if kind in _NUMERIC:
            plain.append(name(m))
        elif not kind or kind in ("unknown", "variant"):
            (unsure if _may_be_text(m["expression"]) or kind == "variant" else plain).append(name(m))
    if plain:
        out.append({"severity": "info", "category": "model", "issue": f"{len(plain)} number measure(s) without a number "
                    "format (shown with raw decimals)", "detail": plain[:40], "source": source,
                    "fix": "measure(action='number_format', field='Table[Measure]', format_string='#,0' or '0.0%').",
                    **({"notChecked": f"{len(unsure)} measure(s) that may return text: open the report to check them"}
                       if unsure else {})})
    return out
