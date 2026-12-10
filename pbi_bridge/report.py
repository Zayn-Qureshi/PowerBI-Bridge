"""PBIR report engine: reads and writes the report folder of a Power BI Project (.pbip).

Layout handled (PBIR, "enhanced report format"):
    <Name>.pbip
    <Name>.Report/definition/report.json
    <Name>.Report/definition/pages/pages.json
    <Name>.Report/definition/pages/<page>/page.json
    <Name>.Report/definition/pages/<page>/visuals/<visual>/visual.json
    <Name>.SemanticModel/definition/tables/*.tmdl   (read only, used to resolve fields)
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Optional

# Used when the project has no existing file to copy a $schema from.
DEFAULT_SCHEMAS = {
    "pages": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/pagesMetadata/1.0.0/schema.json",
    "page": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/2.0.0/schema.json",
    "visual": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.0.0/schema.json",
}

# Field wells (query roles) per visual type.
VISUAL_ROLES: dict[str, list[str]] = {
    "clusteredColumnChart": ["Category", "Y", "Series", "Tooltips"],
    "clusteredBarChart": ["Category", "Y", "Series", "Tooltips"],
    "columnChart": ["Category", "Y", "Series", "Tooltips"],
    "barChart": ["Category", "Y", "Series", "Tooltips"],
    "hundredPercentStackedColumnChart": ["Category", "Y", "Series", "Tooltips"],
    "hundredPercentStackedBarChart": ["Category", "Y", "Series", "Tooltips"],
    "ribbonChart": ["Category", "Y", "Series", "Tooltips"],
    "lineChart": ["Category", "Y", "Series", "Tooltips"],
    "areaChart": ["Category", "Y", "Series", "Tooltips"],
    "stackedAreaChart": ["Category", "Y", "Series", "Tooltips"],
    "lineClusteredColumnComboChart": ["Category", "Y", "Y2", "Series", "Tooltips"],
    "lineStackedColumnComboChart": ["Category", "Y", "Y2", "Series", "Tooltips"],
    "pieChart": ["Category", "Y", "Tooltips"],
    "donutChart": ["Category", "Y", "Tooltips"],
    "funnel": ["Category", "Y", "Tooltips"],
    "waterfallChart": ["Category", "Y", "Breakdown", "Tooltips"],
    "scatterChart": ["Category", "X", "Y", "Size", "Series", "Tooltips"],
    "treemap": ["Group", "Details", "Values", "Tooltips"],
    "map": ["Category", "Series", "Size", "Tooltips"],
    "filledMap": ["Category", "Series", "Tooltips"],
    "card": ["Values"],
    "cardVisual": ["Data"],
    "multiRowCard": ["Values"],
    "kpi": ["Indicator", "TrendLine", "Goal"],
    "gauge": ["Y", "MinValue", "MaxValue", "TargetValue", "Tooltips"],
    "tableEx": ["Values"],
    "pivotTable": ["Rows", "Columns", "Values"],
    "slicer": ["Values"],
    "decompositionTreeVisual": ["Analyze", "ExplainBy"],
    "keyDriversVisual": ["Target", "ExplainBy"],
    "textbox": [],
    "shape": [],
    "actionButton": [],
}

# Roles where a plain numeric column should be aggregated.
VALUE_ROLES = {"Y", "Y2", "X", "Size", "Indicator", "Goal", "MinValue", "MaxValue", "TargetValue", "Data", "Target"}

AGG_FUNCS = {
    "sum": (0, "Sum"), "avg": (1, "Avg"), "average": (1, "Avg"), "count": (2, "Count"),
    "min": (3, "Min"), "max": (4, "Max"), "countnonnull": (5, "CountNonNull"),
    "median": (6, "Median"), "stdev": (7, "StandardDeviation"), "var": (8, "Variance"),
}
NUMERIC_TYPES = {"int64", "integer", "int", "double", "decimal", "number", "currency"}

FIELD_RE = re.compile(r"^\s*(?:(?P<agg>[A-Za-z]+)\s*\(\s*)?'?(?P<table>[^'\[]+?)'?\s*\[(?P<name>[^\]]+)\]\s*\)?\s*$")

# resolver(table, name) -> {"kind": "column"|"measure", "dataType": str|None, "table": str, "name": str} or None
Resolver = Callable[[str, str], Optional[dict]]


class ReportError(Exception):
    pass


def new_id() -> str:
    """20-char hex id, the same shape Desktop uses for page/visual names."""
    return secrets.token_hex(10)


def lit(value: Any) -> dict:
    """Power BI literal expression."""
    if isinstance(value, bool):
        v = "true" if value else "false"
    elif isinstance(value, int):
        v = f"{value}L"
    elif isinstance(value, float):
        v = f"{value}D"
    else:
        v = "'" + str(value).replace("'", "''") + "'"
    return {"expr": {"Literal": {"Value": v}}}


def solid(color: str) -> dict:
    return {"solid": {"color": lit(color)}}


def long_path(p: Path) -> Path:
    r"""Windows paths over 240 characters need the \\?\ prefix (deep OneDrive / SharePoint folders)."""
    s = str(p)
    if os.name == "nt" and len(s) > 240 and not s.startswith("\\\\?\\"):
        s = os.path.abspath(s)
        return Path("\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s)
    return p


def _retry_io(fn: Callable[[], Any], what: str) -> Any:
    """OneDrive, antivirus and Explorer previews lock files for a moment: retry with backoff (about 6 s in all)."""
    delays = (0.2, 0.4, 0.8, 1.5, 3.0)
    for i in range(len(delays) + 1):
        try:
            return fn()
        except PermissionError as e:
            if i == len(delays):
                raise PermissionError(f"FILE_LOCKED: {what} is locked by another program (OneDrive sync, antivirus "
                                      f"or an editor): {e}") from e
            time.sleep(delays[i])


def read_json(p: Path) -> Any:
    def go():
        with open(long_path(p), encoding="utf-8-sig") as f:
            return json.load(f)
    return _retry_io(go, str(p))


def write_json(p: Path, data: Any) -> None:
    lp = long_path(p)
    lp.parent.mkdir(parents=True, exist_ok=True)
    tmp = lp.with_suffix(lp.suffix + ".tmp")
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    def go():
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        tmp.replace(lp)
    _retry_io(go, str(p))


# ---------------------------------------------------------------- semantic model (files)


def _tmdl_name(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("'"):
        end = raw.find("'", 1)
        while end != -1 and end + 1 < len(raw) and raw[end + 1] == "'":
            end = raw.find("'", end + 2)
        return raw[1:end].replace("''", "'") if end != -1 else raw.strip("'")
    return re.split(r"[\s=]", raw, maxsplit=1)[0]


def read_model_fields(semantic_model_dir: Path) -> dict[str, dict[str, dict]]:
    """{table: {name: {"kind":..., "dataType":...}}} from TMDL or model.bim. Best effort."""
    out: dict[str, dict[str, dict]] = {}
    tables_dir = semantic_model_dir / "definition" / "tables"
    if tables_dir.is_dir():
        for f in sorted(tables_dir.glob("*.tmdl")):
            table = None
            current = None
            for line in f.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                indent = len(line) - len(line.lstrip("\t "))
                if indent == 0 and stripped.startswith("table "):
                    table = _tmdl_name(stripped[6:])
                    out.setdefault(table, {})
                    current = None
                elif table and indent > 0 and stripped.startswith("measure "):
                    current = {"kind": "measure", "dataType": None}
                    out[table][_tmdl_name(stripped[8:])] = current
                elif table and indent > 0 and stripped.startswith("column "):
                    current = {"kind": "column", "dataType": None}
                    out[table][_tmdl_name(stripped[7:])] = current
                elif current is not None and stripped.startswith("dataType:"):
                    current["dataType"] = stripped.split(":", 1)[1].strip().lower()
    bim = semantic_model_dir / "model.bim"
    if not out and bim.is_file():
        model = read_json(bim).get("model", {})
        for t in model.get("tables", []):
            d = out.setdefault(t["name"], {})
            for c in t.get("columns", []):
                d[c["name"]] = {"kind": "column", "dataType": str(c.get("dataType", "")).lower() or None}
            for m in t.get("measures", []):
                d[m["name"]] = {"kind": "measure", "dataType": None}
    return out


# ---------------------------------------------------------------- project


class ReportProject:
    def __init__(self, pbip_path: str | Path):
        p = Path(pbip_path).expanduser().resolve()
        if p.is_dir():
            found = sorted(p.glob("*.pbip"))
            if not found:
                raise ReportError(f"No .pbip file in {p}")
            p = found[0]
        if p.suffix.lower() != ".pbip" or not p.is_file():
            raise ReportError(f"Not a .pbip file: {p}")
        self.pbip = p
        self.name = p.stem
        self.root = p.parent
        report_dir = None
        try:
            for art in read_json(p).get("artifacts", []):
                if "report" in art and art["report"].get("path"):
                    report_dir = (self.root / art["report"]["path"]).resolve()
        except (json.JSONDecodeError, OSError):
            pass
        self.report_dir = report_dir or self.root / f"{self.name}.Report"
        if not self.report_dir.is_dir():
            raise ReportError(f"Report folder not found: {self.report_dir}")
        self.definition = self.report_dir / "definition"
        if not (self.definition / "report.json").is_file():
            if (self.report_dir / "report.json").is_file():
                raise ReportError(
                    "This project uses the old PBIR-Legacy format (a single report.json). In Power BI Desktop turn on File > Options > Preview features > 'Store reports using enhanced metadata format (PBIR)', then save the project again so it is converted to PBIR."
                )
            raise ReportError(f"No definition/report.json under {self.report_dir}")
        self.pages_dir = self.definition / "pages"
        self.backup_root = self.root / ".bridge_backups"
        self.model_dir = self._find_model_dir()
        self._schemas = None

    def _find_model_dir(self) -> Optional[Path]:
        pbir = self.report_dir / "definition.pbir"
        if pbir.is_file():
            try:
                ref = read_json(pbir).get("datasetReference", {})
                path = ref.get("byPath", {}).get("path")
                if path:
                    d = (self.report_dir / path).resolve()
                    if d.is_dir():
                        return d
            except (json.JSONDecodeError, OSError):
                pass
        d = self.root / f"{self.name}.SemanticModel"
        return d if d.is_dir() else None

    def schemas(self) -> dict[str, str]:
        if self._schemas is None:
            s = dict(DEFAULT_SCHEMAS)
            pj = self.pages_dir / "pages.json"
            if pj.is_file():
                s["pages"] = read_json(pj).get("$schema", s["pages"])
            for page_json in sorted(self.pages_dir.glob("*/page.json")):
                s["page"] = read_json(page_json).get("$schema", s["page"])
                break
            for vis_json in sorted(self.pages_dir.glob("*/visuals/*/visual.json")):
                s["visual"] = read_json(vis_json).get("$schema", s["visual"])
                break
            self._schemas = s
        return self._schemas

    # ------------------------------------------------------------ pages metadata

    def _pages_meta(self) -> dict:
        pj = self.pages_dir / "pages.json"
        if pj.is_file():
            return read_json(pj)
        return {"$schema": self.schemas()["pages"], "pageOrder": [], "activePageName": None}

    def _save_pages_meta(self, meta: dict) -> None:
        if not meta.get("activePageName") and meta.get("pageOrder"):
            meta["activePageName"] = meta["pageOrder"][0]
        write_json(self.pages_dir / "pages.json", meta)

    def resolve_page(self, page: str) -> str:
        """Accepts a page name (id) or display name (case-insensitive) or 1-based position."""
        meta = self._pages_meta()
        order = meta.get("pageOrder") or [d.name for d in self.pages_dir.iterdir() if (d / "page.json").is_file()]
        if page in order:
            return page
        if page.isdigit() and 1 <= int(page) <= len(order):
            return order[int(page) - 1]
        for pid in order:
            pjson = self.pages_dir / pid / "page.json"
            if pjson.is_file() and read_json(pjson).get("displayName", "").lower() == page.lower():
                return pid
        raise ReportError(f"Page not found: {page!r}. Pages: {[self._page_display(p) for p in order]}")

    def _page_display(self, pid: str) -> str:
        pjson = self.pages_dir / pid / "page.json"
        return read_json(pjson).get("displayName", pid) if pjson.is_file() else pid

    def _visual_path(self, page_id: str, visual: str) -> Path:
        vdir = self.pages_dir / page_id / "visuals"
        p = vdir / visual / "visual.json"
        if p.is_file():
            return p
        # fall back to matching the title
        matches = []
        for vj in vdir.glob("*/visual.json"):
            data = read_json(vj)
            if _visual_title(data).lower() == visual.lower():
                matches.append(vj)
        if len(matches) == 1:
            return matches[0]
        raise ReportError(f"Visual not found on page: {visual!r}. Use list_visuals to get visual names.")

    # ------------------------------------------------------------ backups

    # One timeline for report backups and model snapshots, so one undo can bring both back to the same moment.
    # Every point is "the state just before this edit".

    def timeline_add(self, kind: str, point_id: str, label: str) -> None:
        """kind: 'report' (report files), 'model' (a .bim snapshot path) or 'both' (report + model files)."""
        try:
            self.backup_root.mkdir(exist_ok=True)
            with (self.backup_root / "timeline.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": time.time(), "kind": kind, "id": point_id, "label": label}) + "\n")
        except OSError:
            pass

    def timeline(self) -> list[dict]:
        """Oldest first. Points whose backup or snapshot was cleaned up are left out."""
        out = []
        try:
            lines = (self.backup_root / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            ok = Path(e["id"]).is_file() if e["kind"] == "model" else (self.backup_root / e["id"] / "definition").is_dir()
            if ok:
                out.append(e)
        out.sort(key=lambda e: e["t"])
        if len(lines) > 400:   # keep the file small
            try:
                (self.backup_root / "timeline.jsonl").write_text(
                    "".join(json.dumps(e) + "\n" for e in out[-200:]), encoding="utf-8")
            except OSError:
                pass
        return out

    def restore_model_definition(self, src: Path) -> None:
        """Replace the semantic model's definition folder with src. Desktop's own database.tmdl (its identity) is
        kept. Desktop must be closed: it only reads these files when it opens the report."""
        if not self.model_dir:
            raise ReportError("This project has no semantic model folder (live connection to a published model?).")
        dest = self.model_dir / "definition"
        keep = (dest / "database.tmdl").read_bytes() if (dest / "database.tmdl").is_file() else None
        tmp = self.model_dir / ".definition.restore"
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(src, tmp)
        if keep is not None:
            (tmp / "database.tmdl").write_bytes(keep)
        shutil.rmtree(dest)
        tmp.rename(dest)

    def restore_report_definition(self, backup_id: str) -> None:
        src = self.backup_root / backup_id / "definition"
        if not src.is_dir():
            raise ReportError(f"Backup not found: {backup_id}")
        shutil.rmtree(self.definition)
        shutil.copytree(src, self.definition)
        self._schemas = None

    def backup(self, label: str, model: bool = False) -> str:
        """Copy the report definition (and with model=True the model definition too) and add it to the timeline."""
        self.backup_root.mkdir(exist_ok=True)
        bid = time.strftime("%Y%m%d-%H%M%S") + "_" + re.sub(r"[^A-Za-z0-9_-]+", "-", label)[:40]
        dest = self.backup_root / bid
        n = 1
        while dest.exists():
            dest = self.backup_root / f"{bid}-{n}"
            n += 1
        shutil.copytree(self.definition, dest / "definition")
        both = bool(model and self.model_dir and (self.model_dir / "definition").is_dir())
        if both:
            shutil.copytree(self.model_dir / "definition", dest / "model")
        self.timeline_add("both" if both else "report", dest.name, label)
        backups = sorted(d for d in self.backup_root.iterdir() if d.is_dir() and (d / "definition").is_dir())
        for old in backups[:-40]:
            shutil.rmtree(old, ignore_errors=True)
        return dest.name

    def list_backups(self) -> list[str]:
        if not self.backup_root.is_dir():
            return []
        return sorted((d.name for d in self.backup_root.iterdir() if (d / "definition").is_dir()), reverse=True)

    def rollback(self, backup_id: str) -> str:
        src = self.backup_root / backup_id / "definition"
        if not src.is_dir():
            raise ReportError(f"Backup not found: {backup_id}")
        safety = self.backup("before-rollback")
        shutil.rmtree(self.definition)
        shutil.copytree(src, self.definition)
        self._schemas = None
        return safety

    # ------------------------------------------------------------ fields

    def make_resolver(self, live: Optional[Resolver] = None) -> Resolver:
        file_fields = read_model_fields(self.model_dir) if self.model_dir else {}
        lower = {t.lower(): (t, {n.lower(): (n, info) for n, info in cols.items()}) for t, cols in file_fields.items()}

        def resolve(table: str, name: str) -> Optional[dict]:
            if live:
                try:
                    r = live(table, name)
                    if r:
                        return r
                except Exception:
                    pass
            t = lower.get(table.lower())
            if t:
                hit = t[1].get(name.lower())
                if hit:
                    return {"kind": hit[1]["kind"], "dataType": hit[1]["dataType"], "table": t[0], "name": hit[0]}
            return None

        return resolve

    def field_expr(self, spec: str, resolver: Resolver, role: Optional[str] = None) -> tuple[dict, str, str]:
        """Returns (field expression, queryRef, nativeQueryRef) for 'Table[Field]' or 'Sum(Table[Col])'."""
        m = FIELD_RE.match(spec)
        if not m:
            raise ReportError(f"Bad field {spec!r}. Use 'Table[Column]', 'Table[Measure]' or 'Sum(Table[Column])'.")
        agg, table, name = m.group("agg"), m.group("table").strip(), m.group("name").strip()
        info = resolver(table, name) or {}
        table = info.get("table", table)
        name = info.get("name", name)
        kind = info.get("kind", "column")
        ref = {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}
        if kind == "measure":
            if agg:
                raise ReportError(f"{spec}: measures can't be wrapped in an aggregation.")
            return {"Measure": ref}, f"{table}.{name}", name
        col = {"Column": ref}
        if not agg and role in VALUE_ROLES:
            dt = (info.get("dataType") or "").lower()
            agg = "sum" if dt in NUMERIC_TYPES else ("count" if dt else None)
        if agg:
            if agg.lower() not in AGG_FUNCS:
                raise ReportError(f"Unknown aggregation {agg!r}. Use one of {sorted(AGG_FUNCS)}.")
            fn, fname = AGG_FUNCS[agg.lower()]
            label = {"Sum": "Sum of", "Avg": "Average of", "Count": "Count of", "Min": "Min of", "Max": "Max of"}.get(fname, fname + " of")
            return {"Aggregation": {"Expression": col, "Function": fn}}, f"{fname}({table}.{name})", f"{label} {name}"
        return col, f"{table}.{name}", name

    def build_query_state(self, visual_type: str, fields: dict[str, list[str] | str], resolver: Resolver) -> tuple[dict, list[str]]:
        warnings = []
        known = VISUAL_ROLES.get(visual_type)
        qs = {}
        for role, specs in fields.items():
            if isinstance(specs, str):
                specs = [specs]
            if known is not None and role not in known:
                warnings.append(f"Role {role!r} is unusual for {visual_type}; expected one of {known}.")
            projections = []
            for i, spec in enumerate(specs):
                expr, qref, native = self.field_expr(spec, resolver, role)
                proj = {"field": expr, "queryRef": qref, "nativeQueryRef": native}
                if role in ("Category", "Rows", "Group", "Analyze") and i == 0:
                    proj["active"] = True
                projections.append(proj)
            qs[role] = {"projections": projections}
        return qs, warnings

    # ------------------------------------------------------------ read

    def summary(self) -> dict:
        meta = self._pages_meta()
        pages = []
        for i, pid in enumerate(meta.get("pageOrder", []), 1):
            pj = self.pages_dir / pid / "page.json"
            if not pj.is_file():
                continue
            p = read_json(pj)
            pages.append({
                "position": i, "name": pid, "displayName": p.get("displayName"),
                "size": f"{p.get('width')}x{p.get('height')}", "hidden": p.get("visibility") == "HiddenInViewMode",
                "visuals": len(list((self.pages_dir / pid / "visuals").glob("*/visual.json"))),
            })
        return {
            "project": str(self.pbip), "reportFolder": str(self.report_dir),
            "semanticModelFolder": str(self.model_dir) if self.model_dir else None,
            "activePage": meta.get("activePageName"), "pages": pages,
        }

    def list_visuals(self, page: str) -> list[dict]:
        pid = self.resolve_page(page)
        out = []
        for vj in sorted((self.pages_dir / pid / "visuals").glob("*/visual.json")):
            d = read_json(vj)
            v = d.get("visual", {})
            fields = {
                role: [pr.get("queryRef") for pr in st.get("projections", [])]
                for role, st in v.get("query", {}).get("queryState", {}).items()
            }
            out.append({
                "name": d.get("name", vj.parent.name),
                "type": v.get("visualType") or ("group" if "visualGroup" in d else None),
                "title": _visual_title(d) or None,
                "position": d.get("position"),
                "fields": fields,
                "filters": len(d.get("filterConfig", {}).get("filters", [])),
            })
        out.sort(key=lambda x: ((x["position"] or {}).get("y", 0), (x["position"] or {}).get("x", 0)))
        return out

    def get_visual_json(self, page: str, visual: str) -> dict:
        return read_json(self._visual_path(self.resolve_page(page), visual))

    # ------------------------------------------------------------ pages

    def add_page(self, display_name: str, width: int = 1280, height: int = 720, position: Optional[int] = None) -> str:
        pid = new_id()
        write_json(self.pages_dir / pid / "page.json", {
            "$schema": self.schemas()["page"], "name": pid, "displayName": display_name,
            "displayOption": "FitToPage", "height": height, "width": width,
        })
        meta = self._pages_meta()
        order = meta.setdefault("pageOrder", [])
        if position is None or position > len(order):
            order.append(pid)
        else:
            order.insert(max(position - 1, 0), pid)
        self._save_pages_meta(meta)
        return pid

    def update_page(self, page: str, display_name: Optional[str] = None, width: Optional[int] = None,
                    height: Optional[int] = None, hidden: Optional[bool] = None, background: Optional[str] = None) -> dict:
        pid = self.resolve_page(page)
        pj = self.pages_dir / pid / "page.json"
        p = read_json(pj)
        if display_name:
            p["displayName"] = display_name
        if width:
            p["width"] = width
        if height:
            p["height"] = height
        if hidden is not None:
            if hidden:
                p["visibility"] = "HiddenInViewMode"
            else:
                p.pop("visibility", None)
        if background:
            p.setdefault("objects", {})["background"] = [{"properties": {"color": solid(background), "transparency": lit(0.0)}}]
        write_json(pj, p)
        return p

    def delete_page(self, page: str) -> None:
        pid = self.resolve_page(page)
        meta = self._pages_meta()
        if len(meta.get("pageOrder", [])) <= 1:
            raise ReportError("A report must keep at least one page.")
        shutil.rmtree(self.pages_dir / pid)
        meta["pageOrder"] = [x for x in meta["pageOrder"] if x != pid]
        if meta.get("activePageName") == pid:
            meta["activePageName"] = meta["pageOrder"][0]
        self._save_pages_meta(meta)

    def set_page_order(self, pages: list[str]) -> list[str]:
        meta = self._pages_meta()
        ids = [self.resolve_page(p) for p in pages]
        rest = [p for p in meta.get("pageOrder", []) if p not in ids]
        meta["pageOrder"] = ids + rest
        self._save_pages_meta(meta)
        return meta["pageOrder"]

    def set_active_page(self, page: str) -> None:
        meta = self._pages_meta()
        meta["activePageName"] = self.resolve_page(page)
        self._save_pages_meta(meta)

    def duplicate_page(self, page: str, new_display_name: str) -> str:
        pid = self.resolve_page(page)
        nid = new_id()
        shutil.copytree(self.pages_dir / pid, self.pages_dir / nid)
        pj = self.pages_dir / nid / "page.json"
        p = read_json(pj)
        p["name"], p["displayName"] = nid, new_display_name
        write_json(pj, p)
        for vdir in list((self.pages_dir / nid / "visuals").glob("*")):
            vj = vdir / "visual.json"
            if not vj.is_file():
                continue
            vid = new_id()
            d = read_json(vj)
            d["name"] = vid
            write_json(vj, d)
            vdir.rename(vdir.parent / vid)
        meta = self._pages_meta()
        meta["pageOrder"].insert(meta["pageOrder"].index(pid) + 1, nid)
        self._save_pages_meta(meta)
        return nid

    # ------------------------------------------------------------ visuals

    def _next_z(self, pid: str) -> int:
        zs = [read_json(v).get("position", {}).get("z", 0) for v in (self.pages_dir / pid / "visuals").glob("*/visual.json")]
        return max(zs) + 1000 if zs else 0

    def _page_size(self, pid: str) -> tuple[int, int]:
        p = read_json(self.pages_dir / pid / "page.json")
        return int(p.get("width", 1280)), int(p.get("height", 720))

    def add_visual(self, page: str, visual_type: str, fields: dict, resolver: Resolver,
                   x: Optional[float] = None, y: Optional[float] = None, width: float = 400, height: float = 300,
                   title: Optional[str] = None, sort_by: Optional[str] = None, sort_descending: bool = True,
                   slicer_mode: Optional[str] = None) -> tuple[str, list[str]]:
        pid = self.resolve_page(page)
        vid = new_id()
        qs, warnings = self.build_query_state(visual_type, fields or {}, resolver)
        if x is None or y is None:
            x, y = self._free_spot(pid, width, height)
        z = self._next_z(pid)
        visual: dict[str, Any] = {"visualType": visual_type}
        if qs:
            visual["query"] = {"queryState": qs}
            if sort_by:
                expr, _, _ = self.field_expr(sort_by, resolver)
                visual["query"]["sortDefinition"] = {
                    "sort": [{"field": expr, "direction": "Descending" if sort_descending else "Ascending"}],
                    "isDefaultSort": True,
                }
        if visual_type == "slicer" and slicer_mode:
            visual.setdefault("objects", {})["data"] = [{"properties": {"mode": lit(slicer_mode)}}]
        visual["drillFilterOtherVisuals"] = True
        doc = {
            "$schema": self.schemas()["visual"], "name": vid,
            "position": {"x": x, "y": y, "z": z, "height": height, "width": width, "tabOrder": z},
            "visual": visual,
        }
        if title:
            doc["visual"]["visualContainerObjects"] = {"title": [{"properties": {"show": lit(True), "text": lit(title)}}]}
        write_json(self.pages_dir / pid / "visuals" / vid / "visual.json", doc)
        return vid, warnings

    def add_textbox(self, page: str, text: str, x: float = 20, y: float = 10, width: float = 600,
                    height: float = 50, font_size: int = 20, bold: bool = True) -> str:
        pid = self.resolve_page(page)
        vid = new_id()
        z = self._next_z(pid)
        style: dict[str, Any] = {"fontSize": f"{font_size}pt"}
        if bold:
            style["fontWeight"] = "bold"
        doc = {
            "$schema": self.schemas()["visual"], "name": vid,
            "position": {"x": x, "y": y, "z": z, "height": height, "width": width, "tabOrder": z},
            "visual": {
                "visualType": "textbox",
                "objects": {"general": [{"properties": {"paragraphs": [{"textRuns": [{"value": text, "textStyle": style}]}]}}]},
                "drillFilterOtherVisuals": True,
            },
        }
        write_json(self.pages_dir / pid / "visuals" / vid / "visual.json", doc)
        return vid

    def set_visual_fields(self, page: str, visual: str, fields: dict, resolver: Resolver, replace: bool = True) -> list[str]:
        vp = self._visual_path(self.resolve_page(page), visual)
        d = read_json(vp)
        vt = d["visual"]["visualType"]
        qs, warnings = self.build_query_state(vt, fields, resolver)
        query = d["visual"].setdefault("query", {})
        state = query.setdefault("queryState", {})
        for role, st in qs.items():
            if replace or role not in state:
                state[role] = st
            else:
                state[role]["projections"].extend(st["projections"])
        for role in [r for r, st in state.items() if not st.get("projections")]:
            del state[role]
        write_json(vp, d)
        return warnings

    def remove_visual_field(self, page: str, visual: str, field_query_ref: str) -> int:
        vp = self._visual_path(self.resolve_page(page), visual)
        d = read_json(vp)
        removed = 0
        state = d.get("visual", {}).get("query", {}).get("queryState", {})
        for role in list(state):
            before = len(state[role]["projections"])
            state[role]["projections"] = [p for p in state[role]["projections"]
                                          if p.get("queryRef") != field_query_ref and p.get("nativeQueryRef") != field_query_ref]
            removed += before - len(state[role]["projections"])
            if not state[role]["projections"]:
                del state[role]
        write_json(vp, d)
        return removed

    def move_visual(self, page: str, visual: str, x=None, y=None, width=None, height=None, z=None) -> dict:
        vp = self._visual_path(self.resolve_page(page), visual)
        d = read_json(vp)
        pos = d.setdefault("position", {})
        for k, v in (("x", x), ("y", y), ("width", width), ("height", height), ("z", z)):
            if v is None:
                continue
            pos[k] = v
        write_json(vp, d)
        return pos

    def delete_visual(self, page: str, visual: str) -> None:
        vp = self._visual_path(self.resolve_page(page), visual)
        shutil.rmtree(vp.parent)

    def change_visual_type(self, page: str, visual: str, visual_type: str) -> list[str]:
        vp = self._visual_path(self.resolve_page(page), visual)
        d = read_json(vp)
        d["visual"]["visualType"] = visual_type
        warnings = []
        known = VISUAL_ROLES.get(visual_type)
        if known is not None:
            for role in d["visual"].get("query", {}).get("queryState", {}):
                if role not in known:
                    warnings.append(f"Role {role!r} does not exist on {visual_type}; rebind with set_visual_fields.")
        d["visual"].pop("objects", None)
        write_json(vp, d)
        return warnings

    def format_visual(self, page: str, visual: str, title: Optional[str] = None, show_title: Optional[bool] = None,
                      title_font_size: Optional[int] = None, background: Optional[str] = None,
                      border: Optional[str] = None, data_color: Optional[str] = None,
                      data_labels: Optional[bool] = None, legend: Optional[str] = None,
                      font_color: Optional[str] = None) -> dict:
        vp = self._visual_path(self.resolve_page(page), visual)
        d = read_json(vp)
        v = d.setdefault("visual", {})
        vco = v.setdefault("visualContainerObjects", {})
        obj = v.setdefault("objects", {})

        def props(container: dict, key: str) -> dict:
            entries = container.setdefault(key, [])
            for e in entries:
                if "selector" not in e:
                    return e.setdefault("properties", {})
            e = {"properties": {}}
            entries.insert(0, e)
            return e["properties"]

        if title is not None or show_title is not None or title_font_size or font_color:
            t = props(vco, "title")
            if title is not None:
                t["text"] = lit(title)
                t["show"] = lit(True)
            if show_title is not None:
                t["show"] = lit(show_title)
            if title_font_size:
                t["fontSize"] = lit(float(title_font_size))
            if font_color:
                t["fontColor"] = solid(font_color)
        if background:
            b = props(vco, "background")
            b.update({"show": lit(True), "color": solid(background), "transparency": lit(0.0)})
        if border:
            b = props(vco, "border")
            b.update({"show": lit(True), "color": solid(border)})
        if data_color:
            props(obj, "dataPoint")["fill"] = solid(data_color)
        if data_labels is not None:
            props(obj, "labels")["show"] = lit(data_labels)
        if legend:
            lg = props(obj, "legend")
            if legend.lower() == "off":
                lg["show"] = lit(False)
            else:
                lg["show"] = lit(True)
                lg["position"] = lit(legend)
        if not obj:
            v.pop("objects", None)
        if not vco:
            v.pop("visualContainerObjects", None)
        write_json(vp, d)
        return {"objects": v.get("objects"), "visualContainerObjects": v.get("visualContainerObjects")}

    def set_visual_json(self, page: str, visual: str, doc: dict) -> None:
        vp = self._visual_path(self.resolve_page(page), visual)
        if not isinstance(doc, dict) or ("visual" not in doc and "visualGroup" not in doc):
            raise ReportError("visual.json must be an object with a 'visual' (or 'visualGroup') key.")
        doc.setdefault("$schema", self.schemas()["visual"])
        doc["name"] = vp.parent.name
        write_json(vp, doc)

    def _free_spot(self, pid: str, w: float, h: float) -> tuple[float, float]:
        pw, ph = self._page_size(pid)
        rects = []
        for vj in (self.pages_dir / pid / "visuals").glob("*/visual.json"):
            p = read_json(vj).get("position", {})
            rects.append((p.get("x", 0), p.get("y", 0), p.get("width", 0), p.get("height", 0)))
        step = 10
        for yy in range(10, int(max(ph - h, 10)) + 1, step):
            for xx in range(10, int(max(pw - w, 10)) + 1, step):
                if all(xx + w + 10 <= rx or rx + rw + 10 <= xx or yy + h + 10 <= ry or ry + rh + 10 <= yy
                       for rx, ry, rw, rh in rects):
                    return float(xx), float(yy)
        bottom = max((ry + rh for _, ry, _, rh in rects), default=0)
        return 10.0, float(bottom + 10)

    def auto_layout(self, page: str, columns: int = 2, margin: int = 16, header_height: int = 0) -> list[dict]:
        """Grid layout of all non-textbox visuals; slicers form a row at the top."""
        pid = self.resolve_page(page)
        pw, ph = self._page_size(pid)
        items = []
        for vj in (self.pages_dir / pid / "visuals").glob("*/visual.json"):
            d = read_json(vj)
            items.append((vj, d))
        top = [i for i in items if i[1].get("visual", {}).get("visualType") == "textbox"]
        slicers = [i for i in items if i[1].get("visual", {}).get("visualType") == "slicer"]
        cards = [i for i in items if i[1].get("visual", {}).get("visualType") in ("card", "cardVisual", "multiRowCard", "kpi")]
        rest = [i for i in items if i not in top and i not in slicers and i not in cards]
        y = margin + header_height
        result = []

        def place(row, height):
            nonlocal y
            if not row:
                return
            w = (pw - margin * (len(row) + 1)) / len(row)
            for idx, (vj, d) in enumerate(row):
                pos = d.setdefault("position", {})
                pos.update({"x": margin + idx * (w + margin), "y": y, "width": w, "height": height})
                write_json(vj, d)
                result.append({"name": d.get("name"), **{k: round(pos[k]) for k in ("x", "y", "width", "height")}})
            y += height + margin

        for vj, d in top:
            pos = d.setdefault("position", {})
            pos.update({"x": margin, "y": y, "width": pw - 2 * margin, "height": pos.get("height", 50)})
            write_json(vj, d)
            result.append({"name": d.get("name"), "x": margin, "y": y})
            y += pos["height"] + margin
        place(slicers, 60)
        place(cards, 110)
        rows = [rest[i:i + columns] for i in range(0, len(rest), columns)]
        if rows:
            avail = ph - y - margin
            row_h = max(180, (avail - margin * (len(rows) - 1)) / len(rows))
            for row in rows:
                place(row, row_h)
        return result

    # ------------------------------------------------------------ filters

    def add_filter(self, scope: str, field: str, resolver: Resolver, values: Optional[list] = None,
                   exclude: bool = False, operator: Optional[str] = None, value: Any = None,
                   page: Optional[str] = None, visual: Optional[str] = None) -> str:
        m = FIELD_RE.match(field)
        if not m or m.group("agg"):
            raise ReportError("Filter field must be 'Table[Column]'.")
        info = resolver(m.group("table").strip(), m.group("name").strip()) or {}
        table = info.get("table", m.group("table").strip())
        name = info.get("name", m.group("name").strip())
        if info.get("kind") == "measure":
            raise ReportError("Filter on a column; measure filters are visual-level 'Advanced' filters, not supported here yet.")
        col_src = {"Column": {"Expression": {"SourceRef": {"Source": "t"}}, "Property": name}}
        field_ref = {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}}
        if values:
            cond = {"In": {"Expressions": [col_src], "Values": [[lit(v)["expr"]] for v in values]}}
            if exclude:
                cond = {"Not": {"Expression": cond}}
            ftype = "Categorical"
        elif operator:
            kinds = {"=": 0, ">": 1, ">=": 2, "<": 3, "<=": 4}
            if operator not in kinds:
                raise ReportError(f"operator must be one of {list(kinds)}")
            cond = {"Comparison": {"ComparisonKind": kinds[operator], "Left": col_src, "Right": lit(value)["expr"]}}
            ftype = "Advanced"
        else:
            raise ReportError("Give either values=[...] or operator + value.")
        fid = new_id()
        flt = {
            "name": fid, "field": field_ref, "type": ftype, "howCreated": "User",
            "filter": {"Version": 2, "From": [{"Name": "t", "Entity": table, "Type": 0}], "Where": [{"Condition": cond}]},
        }
        if scope == "report":
            target = self.definition / "report.json"
        elif scope == "page":
            target = self.pages_dir / self.resolve_page(page or "") / "page.json"
        elif scope == "visual":
            target = self._visual_path(self.resolve_page(page or ""), visual or "")
        else:
            raise ReportError("scope must be report, page or visual")
        d = read_json(target)
        d.setdefault("filterConfig", {}).setdefault("filters", []).append(flt)
        write_json(target, d)
        return fid

    def list_filters(self, scope: str, page: Optional[str] = None, visual: Optional[str] = None) -> list[dict]:
        target = self._filter_target(scope, page, visual)
        out = []
        for f in read_json(target).get("filterConfig", {}).get("filters", []):
            col = f.get("field", {}).get("Column", {})
            ent = col.get("Expression", {}).get("SourceRef", {}).get("Entity")
            out.append({"name": f.get("name"), "type": f.get("type"),
                        "field": f"{ent}[{col.get('Property')}]" if ent else None, "active": "filter" in f})
        return out

    def remove_filter(self, scope: str, filter_name: str, page: Optional[str] = None, visual: Optional[str] = None) -> bool:
        target = self._filter_target(scope, page, visual)
        d = read_json(target)
        fl = d.get("filterConfig", {}).get("filters", [])
        new = [f for f in fl if f.get("name") != filter_name]
        if len(new) == len(fl):
            return False
        d["filterConfig"]["filters"] = new
        write_json(target, d)
        return True

    def _filter_target(self, scope, page, visual) -> Path:
        if scope == "report":
            return self.definition / "report.json"
        if scope == "page":
            return self.pages_dir / self.resolve_page(page or "") / "page.json"
        if scope == "visual":
            return self._visual_path(self.resolve_page(page or ""), visual or "")
        raise ReportError("scope must be report, page or visual")

    # ------------------------------------------------------------ validation

    def validate(self, fetch_schemas: bool = True) -> dict:
        """Checks every JSON file parses, ids match folders, pageOrder is consistent; optionally JSON-schema validates."""
        problems = []
        files = 0
        for f in self.definition.rglob("*.json"):
            files += 1
            try:
                read_json(f)
            except Exception as e:
                problems.append(f"{f.relative_to(self.report_dir)}: invalid JSON ({e})")
        meta = self._pages_meta()
        for pid in meta.get("pageOrder", []):
            if not (self.pages_dir / pid / "page.json").is_file():
                problems.append(f"pages.json lists missing page {pid}")
        for pdir in (self.pages_dir.iterdir() if self.pages_dir.is_dir() else []):
            if not (pdir / "page.json").is_file():
                continue
            if pdir.name not in meta.get("pageOrder", []):
                problems.append(f"page {pdir.name} is not in pages.json pageOrder")
            if read_json(pdir / "page.json").get("name") != pdir.name:
                problems.append(f"page {pdir.name}: 'name' does not match folder")
            for vj in (pdir / "visuals").glob("*/visual.json"):
                try:
                    if read_json(vj).get("name") != vj.parent.name:
                        problems.append(f"visual {vj.parent.name}: 'name' does not match folder")
                except Exception:
                    pass
        schema_checked = 0
        if fetch_schemas and not problems:
            try:
                schema_checked, schema_problems = _schema_validate(self.definition)
                problems.extend(schema_problems)
            except Exception as e:
                problems.append(f"(schema check skipped: {e})")
        return {"ok": not [p for p in problems if not p.startswith("(")], "files": files,
                "schemaValidated": schema_checked, "problems": problems[:50]}


def _visual_title(d: dict) -> str:
    try:
        expr = d["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"]
        return expr.strip("'").replace("''", "'")
    except (KeyError, IndexError, TypeError):
        return ""


_SCHEMA_CACHE: dict[str, dict] = {}


def _schema_validate(definition: Path) -> tuple[int, list[str]]:
    import urllib.request

    import jsonschema

    from .paths import DATA

    cache_dir = DATA / "schema_cache"
    cache_dir.mkdir(exist_ok=True)

    def load(url: str) -> dict:
        if url in _SCHEMA_CACHE:
            return _SCHEMA_CACHE[url]
        fn = cache_dir / re.sub(r"[^A-Za-z0-9.]+", "_", url.split("json-schemas/")[-1])
        if fn.is_file():
            data = json.loads(fn.read_text(encoding="utf-8"))
        else:
            with urllib.request.urlopen(url, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8-sig"))
            fn.write_text(json.dumps(data), encoding="utf-8")
        _SCHEMA_CACHE[url] = data
        return data

    problems = []
    checked = 0
    for f in definition.rglob("*.json"):
        d = read_json(f)
        url = d.get("$schema") if isinstance(d, dict) else None
        if not url or "developer.microsoft.com/json-schemas" not in url:
            continue
        schema = load(url)
        try:
            from referencing import Registry, Resource

            def retrieve(uri: str):
                return Resource.from_contents(load(uri))

            validator_cls = jsonschema.validators.validator_for(schema)
            validator = validator_cls(schema, registry=Registry(retrieve=retrieve))
        except ImportError:
            validator = jsonschema.validators.validator_for(schema)(schema)
        errs = sorted(validator.iter_errors(d), key=lambda e: list(e.path))
        checked += 1
        for e in errs[:3]:
            loc = "/".join(str(p) for p in e.path)
            problems.append(f"{f.relative_to(definition.parent)} at {loc or '(root)'}: {e.message[:200]}")
    return checked, problems


def find_projects(folder: str | Path, max_depth: int = 4) -> list[str]:
    root = Path(folder).expanduser()
    out = []

    def walk(d: Path, depth: int):
        if depth > max_depth:
            return
        try:
            for c in d.iterdir():
                if c.is_file() and c.suffix.lower() == ".pbip":
                    out.append(str(c))
                elif c.is_dir() and not c.name.startswith(".") and not c.name.endswith((".Report", ".SemanticModel")):
                    walk(c, depth + 1)
        except (PermissionError, OSError):
            return

    walk(root, 0)
    return out
