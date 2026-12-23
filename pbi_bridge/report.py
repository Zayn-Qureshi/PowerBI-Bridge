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

import contextvars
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

# Every built-in visual type Desktop knows (visualType in visual.json). Anything else must be a custom visual
# installed in the report (resourcePackages) or listed in publicCustomVisuals (AppSource).
BUILTIN_TYPES = set(VISUAL_ROLES) | {
    "hundredPercentStackedAreaChart", "lineStackedColumnComboChart", "shapeMap", "image", "basicShape",
    "advancedSlicerVisual", "listSlicer", "textSlicer", "qnaVisual", "scriptVisual", "pythonVisual", "azureMap",
    "aiNarratives", "bookmarkNavigator", "pageNavigator", "scorecard", "rdlVisual", "esriVisual",
    "PowerApps_PowerBI_Visual_Preview",
}


# Roles where a plain numeric column should be aggregated.
VALUE_ROLES = {"Y", "Y2", "X", "Size", "Indicator", "Goal", "MinValue", "MaxValue", "TargetValue", "Data", "Target"}

AGG_FUNCS = {
    "sum": (0, "Sum"), "avg": (1, "Avg"), "average": (1, "Avg"), "count": (2, "Count"),
    "min": (3, "Min"), "max": (4, "Max"), "countnonnull": (5, "CountNonNull"),
    "median": (6, "Median"), "stdev": (7, "StandardDeviation"), "var": (8, "Variance"),
    "standarddeviation": (7, "StandardDeviation"), "variance": (8, "Variance"),   # as field_text writes them
}
NUMERIC_TYPES = {"int64", "integer", "int", "double", "decimal", "number", "currency"}

FIELD_RE = re.compile(r"^\s*(?:(?P<agg>[A-Za-z]+)\s*\(\s*)?'?(?P<table>[^'\[]+?)'?\s*\[(?P<name>[^\]]+)\]\s*\)?\s*$")

# resolver(table, name) -> {"kind": "column"|"measure", "dataType": str|None, "table": str, "name": str} or None
Resolver = Callable[[str, str], Optional[dict]]


class ReportError(Exception):
    pass


STEP_DIR = "_steps"   # in the backup folder: temporary copies while a batch runs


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


class _DateLit:
    """A date filter value (written as datetime'...' in the report files)."""
    def __init__(self, d):
        self.d = d

    def __repr__(self):
        return self.d.strftime("%Y-%m-%d")


def _lit_expr(v: Any) -> dict:
    if isinstance(v, _DateLit):
        return {"Literal": {"Value": "datetime'" + v.d.strftime("%Y-%m-%dT%H:%M:%S") + "'"}}
    return lit(v)["expr"]


def hex_color(c: Any, what: str = "Colour") -> str:
    """'#RRGGBB' (also accepts 'RRGGBB' and '#RGB'); anything else is refused before it reaches the files, where
    Desktop would silently drop the whole property it belongs to."""
    s = str(c or "").strip()
    if re.fullmatch(r"#?[0-9A-Fa-f]{3}", s):
        s = "#" + "".join(ch * 2 for ch in s.lstrip("#"))
    if not re.fullmatch(r"#?[0-9A-Fa-f]{6}", s):
        raise ReportError(f"INVALID_ARGUMENT: {what} must be #RRGGBB (e.g. '#1F77B4'), got {c!r}.")
    return "#" + s.lstrip("#").upper()


def text_height(paragraphs: list, width: float, default_pt: float = 10.0) -> float:
    """Estimated height (px) a text box needs for these paragraphs at this width (Segoe UI, wrapped)."""
    import math
    total = 8.0   # the text box's own padding
    for para in paragraphs or []:
        runs = para.get("textRuns", []) if isinstance(para, dict) else []
        text = "".join(str(r.get("value", "")) for r in runs)
        sizes, bold = [], False
        for r in runs:
            st = r.get("textStyle", {}) or {}
            try:
                sizes.append(float(str(st.get("fontSize", default_pt)).lower().rstrip("pt").strip() or default_pt))
            except ValueError:
                sizes.append(default_pt)
            bold = bold or str(st.get("fontWeight", "")).lower() == "bold"
        px = max(sizes or [default_pt]) * 96 / 72
        per_line = max(1, int((width - 16) / (px * (0.6 if bold else 0.55))))
        lines = max(1, math.ceil(len(text) / per_line))
        total += lines * px * 1.25
    return total


# Report folders that hold files the definition points at (images, themes, custom visual packages). Backups keep
# them too: Desktop deletes a registered file it thinks is unused when it saves, and an undo must bring it back.
RESOURCE_DIRS = ("StaticResources", "CustomVisuals")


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
                    name = _tmdl_name(stripped[7:])
                    current = {"kind": "column", "dataType": None}
                    if re.match(r"('(?:[^']|'')*'|[^\s=]+)\s*=", stripped[7:].strip()):
                        current["calculated"] = True
                    out[table][name] = current
                elif current is not None and stripped.startswith("dataType:"):
                    current["dataType"] = stripped.split(":", 1)[1].strip().lower()
                elif current is not None and re.match(r"isHidden(\s*:\s*true)?$", stripped):
                    current["hidden"] = True
    bim = semantic_model_dir / "model.bim"
    if not out and bim.is_file():
        model = read_json(bim).get("model", {})
        for t in model.get("tables", []):
            d = out.setdefault(t["name"], {})
            for c in t.get("columns", []):
                d[c["name"]] = {"kind": "column", "dataType": str(c.get("dataType", "")).lower() or None,
                                **({"calculated": True} if c.get("type") == "calculated" else {}),
                                **({"hidden": True} if c.get("isHidden") else {})}
            for m in t.get("measures", []):
                d[m["name"]] = {"kind": "measure", "dataType": None}
    return out


def read_model_relationships(semantic_model_dir: Path) -> list[dict]:
    """The relationships in the model files, with the names tom.relationship_info uses."""
    out: list[dict] = []
    f = semantic_model_dir / "definition" / "relationships.tmdl"
    if f.is_file():
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if s.startswith("relationship "):
                out.append({"name": _tmdl_name(s[13:]), "active": True, "cardinality": "*:1"})
            elif out and (m := re.match(r"(from|to)Column:\s*('(?:[^']|'')*'|[^.]+)\.(.+)$", s)):
                out[-1][f"{m[1]}Table"], out[-1][f"{m[1]}Column"] = _tmdl_name(m[2]), _tmdl_name(m[3])
            elif out and s.replace(" ", "") == "isActive:false":
                out[-1]["active"] = False
            elif out and s.startswith("crossFilteringBehavior:"):
                out[-1]["crossFilter"] = s.split(":", 1)[1].strip()
            elif out and (m := re.match(r"(from|to)Cardinality:\s*(one|many)$", s)):
                ends = out[-1]["cardinality"].split(":")
                ends[m[1] == "to"] = "1" if m[2] == "one" else "*"
                out[-1]["cardinality"] = ":".join(ends)
    elif (semantic_model_dir / "model.bim").is_file():
        for r in read_json(semantic_model_dir / "model.bim").get("model", {}).get("relationships", []):
            out.append({k: r.get(k) for k in ("name", "fromTable", "fromColumn", "toTable", "toColumn")}
                       | {"active": r.get("isActive", True), "cardinality":
                          ("1" if r.get("fromCardinality") == "one" else "*") + ":" + ("*" if r.get("toCardinality") == "many" else "1")}
                       | ({"crossFilter": r["crossFilteringBehavior"]} if "crossFilteringBehavior" in r else {}))
    return out


# What the running tool call does, in words, for the undo points it makes: (tool, action, arguments) of every step.
ABOUT: contextvars.ContextVar[Optional[list[tuple[str, str, dict]]]] = contextvars.ContextVar("ABOUT", default=None)


# ---------------------------------------------------------------- project


def field_text(projection: dict) -> Optional[str]:
    """A field of a visual the way the tools take it: 'Table[Field]' or 'Sum(Table[Column])'. Anything else (a date
    hierarchy level, a sparkline) keeps the name Power BI gave it."""
    e = projection.get("field") or {}
    agg = None
    if "Aggregation" in e:
        agg = next((label for fn, label in AGG_FUNCS.values() if fn == e["Aggregation"].get("Function")), "")
        e = e["Aggregation"].get("Expression") or {}
    ref = e.get("Column") or e.get("Measure") or {}
    table = ref.get("Expression", {}).get("SourceRef", {}).get("Entity")
    if not table or not ref.get("Property") or agg == "":
        return projection.get("queryRef")
    text = f"{table}[{ref['Property']}]"
    return f"{agg}({text})" if agg else text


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
        self._use(report_dir or self.root / f"{self.name}.Report")

    @classmethod
    def from_report_folder(cls, folder: str | Path) -> "ReportProject":
        """A <Name>.Report folder without a .pbip, as Fabric's Git integration stores it. Only for reading: Desktop
        opens it through its definition.pbir."""
        p = cls.__new__(cls)
        folder = Path(folder).resolve()
        p.pbip, p.name, p.root = folder / "definition.pbir", folder.stem, folder.parent
        p._use(folder)
        return p

    def _use(self, report_dir: Path) -> None:
        self.report_dir = report_dir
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
        self.last_backup: Optional[str] = None   # the backup taken for the edit in progress
        self.step_copies: Optional[list[str]] = None   # inside a batch: the current step's temporary copies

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
        self._restore_resources(self.backup_root / backup_id)
        self._schemas = None

    # Resource files (images, themes, custom visual packages) are kept once each in a shared store, named by their
    # content hash; every backup lists which file had which content. 40 backups of a report with a 5 MB background
    # image then cost 5 MB, not 200 MB.

    @property
    def _blob_dir(self) -> Path:
        return self.backup_root / "_files"

    def _save_resources(self, dest: Path) -> None:
        import hashlib
        manifest: dict[str, str] = {}
        for top in RESOURCE_DIRS:
            root = self.report_dir / top
            if not root.is_dir():
                continue
            for f in root.rglob("*"):
                if not f.is_file():
                    continue
                data = f.read_bytes()
                h = hashlib.sha1(data).hexdigest()
                blob = self._blob_dir / h
                if not blob.is_file():
                    self._blob_dir.mkdir(parents=True, exist_ok=True)
                    blob.write_bytes(data)
                manifest[f.relative_to(self.report_dir).as_posix()] = h
        (dest / "resources.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")

    def _restore_resources(self, backup_dir: Path) -> list[str]:
        """Make the resource folders exactly what they were at the backup: files brought back, files added since
        removed. Backups made before resources were kept (no resources.json) leave the folders as they are."""
        mf = backup_dir / "resources.json"
        if not mf.is_file():
            return []
        manifest: dict[str, str] = json.loads(mf.read_text(encoding="utf-8"))
        changed = []
        for rel, h in manifest.items():
            target = self.report_dir / rel
            blob = self._blob_dir / h
            if not blob.is_file():
                continue
            data = blob.read_bytes()
            if not target.is_file() or target.read_bytes() != data:
                target.parent.mkdir(parents=True, exist_ok=True)
                _retry_io(lambda t=target, d=data: t.write_bytes(d), str(target))
                changed.append(rel)
        for top in RESOURCE_DIRS:
            root = self.report_dir / top
            if not root.is_dir():
                continue
            for f in root.rglob("*"):
                if f.is_file() and f.relative_to(self.report_dir).as_posix() not in manifest:
                    _retry_io(f.unlink, str(f))
                    changed.append(f.relative_to(self.report_dir).as_posix())
        return changed

    def _prune_blobs(self) -> None:
        if not self._blob_dir.is_dir():
            return
        keep: set[str] = set()
        for mf in self.backup_root.glob("*/resources.json"):
            try:
                keep.update(json.loads(mf.read_text(encoding="utf-8")).values())
            except (OSError, ValueError):
                return   # never delete a file a backup might still need
        for blob in self._blob_dir.iterdir():
            if blob.name not in keep:
                blob.unlink(missing_ok=True)

    def backup(self, label: str, model: bool = False) -> str:
        """Copy the report definition and its resource files (and with model=True the model definition too) and add
        it to the timeline. Inside a batch the copy only serves to undo a step that fails: the batch has one undo
        point of its own, and a long one must not push older points (or its own start) out of the history."""
        self.backup_root.mkdir(exist_ok=True)
        if self.step_copies is not None:
            bid = f"{STEP_DIR}/{len(self.step_copies)}"
            shutil.rmtree(self.backup_root / bid, ignore_errors=True)
            shutil.copytree(self.definition, self.backup_root / bid / "definition")
            self._save_resources(self.backup_root / bid)
            self.step_copies.append(bid)
            self.last_backup = bid
            return bid
        bid = time.strftime("%Y%m%d-%H%M%S") + "_" + re.sub(r"[^A-Za-z0-9_-]+", "-", label)[:40]
        dest = self.backup_root / bid
        n = 1
        while dest.exists():
            dest = self.backup_root / f"{bid}-{n}"
            n += 1
        shutil.copytree(self.definition, dest / "definition")
        self._save_resources(dest)
        both = bool(model and self.model_dir and (self.model_dir / "definition").is_dir())
        if both:
            shutil.copytree(self.model_dir / "definition", dest / "model")
        self.timeline_add("both" if both else "report", dest.name, self._about() or label)
        backups = sorted(d for d in self.backup_root.iterdir() if d.is_dir() and (d / "definition").is_dir())
        if len(backups) > 40:
            for old in backups[:-40]:
                shutil.rmtree(old, ignore_errors=True)
            self._prune_blobs()
        self.last_backup = dest.name
        return dest.name

    def _about(self) -> str:
        """The running edit in words, for the list of undo points: "visual delete: 'Sales by product' on Overview"."""
        steps = ABOUT.get() or []
        texts = []
        for tool, action, args in steps[:3]:
            page, visual = args.get("page"), args.get("visual")
            try:
                if page and visual:
                    d = read_json(self._visual_path(self.resolve_page(str(page)), str(visual)))
                    visual = _visual_title(d) or d.get("visual", {}).get("visualType") or visual
                if page:
                    page = self._page_display(self.resolve_page(str(page)))
            except (ReportError, OSError, ValueError):
                pass   # e.g. a page that an earlier step of the same edit adds
            what = visual or args.get("title") or args.get("visual_type") or args.get("field") or args.get("display_name")
            text = f"{tool} {action}".strip() + (f": '{str(what)[:60]}'" if what else "")
            texts.append(text + (f" on {str(page)[:60]}" if page else ""))
        return "; ".join(texts) + (f"; +{len(steps) - 3} more" if len(steps) > 3 else "")

    def differs_from_backup(self, backup_id: str) -> bool:
        """True if the report definition or its resource files are not what they were at this backup."""
        src = self.backup_root / backup_id / "definition"
        a = {f.relative_to(src).as_posix(): f for f in src.rglob("*") if f.is_file()}
        b = {f.relative_to(self.definition).as_posix(): f for f in self.definition.rglob("*") if f.is_file()}
        if a.keys() != b.keys() or any(a[k].read_bytes() != b[k].read_bytes() for k in a):
            return True
        mf = self.backup_root / backup_id / "resources.json"
        if mf.is_file():
            manifest = json.loads(mf.read_text(encoding="utf-8"))
            now = {}
            for top in RESOURCE_DIRS:
                root = self.report_dir / top
                if root.is_dir():
                    now.update({f.relative_to(self.report_dir).as_posix(): f for f in root.rglob("*") if f.is_file()})
            if now.keys() != manifest.keys():
                return True
            import hashlib
            return any(hashlib.sha1(now[k].read_bytes()).hexdigest() != h for k, h in manifest.items())
        return False

    def new_schema_problems(self, backup_id: str) -> tuple[list[str], Optional[str]]:
        """Problems against Microsoft's schemas that the edit since this backup brought in, and why the check was
        skipped (or None). Only changed files are checked, and a file that already had problems only counts when it
        got more of them: what was wrong before must never block an edit."""
        global _NO_FETCH_UNTIL
        src = self.backup_root / backup_id / "definition"
        timeout = 5.0 if time.time() >= _NO_FETCH_UNTIL else 0.001
        problems: list[str] = []
        known: Optional[set[str]] = None
        try:
            for f in sorted(self.definition.rglob("*.json")):
                rel = f.relative_to(self.definition)
                old = src / rel
                if old.is_file() and old.read_bytes() == f.read_bytes():
                    continue
                errs = _schema_errors(read_json(f), timeout)
                if not errs:
                    continue
                if old.is_file():
                    if len(errs) <= len(_schema_errors(read_json(old), timeout) or []):
                        continue
                else:   # a new file, e.g. a copy of a visual that had the same problem before
                    if known is None:
                        known = {e.message for o in src.rglob("*.json") for e in _schema_errors(read_json(o), timeout) or []}
                    errs = [e for e in errs if e.message not in known]
                problems += [_schema_text(rel.as_posix(), e) for e in errs[:3]]
        except Exception as e:   # noqa: BLE001  (offline, or a schema this version cannot read)
            _VALIDATORS.clear()   # one may hold a schema part that could not be downloaded
            if timeout > 1:
                _NO_FETCH_UNTIL = time.time() + 600
            return [], f"{type(e).__name__}: {str(e)[:120]}"
        return problems[:10], None

    def end_steps(self) -> None:
        """The batch is over: its temporary copies go."""
        self.step_copies = None
        shutil.rmtree(self.backup_root / STEP_DIR, ignore_errors=True)

    def drop_backup(self, backup_id: str) -> None:
        """Forget a backup taken for an edit that then failed (and was undone): it is not an undo point."""
        shutil.rmtree(self.backup_root / backup_id, ignore_errors=True)
        tl = self.backup_root / "timeline.jsonl"
        try:
            lines = tl.read_text(encoding="utf-8").splitlines()
            keep = [ln for ln in lines if f'"id": "{backup_id}"' not in ln]
            if len(keep) != len(lines):
                tl.write_text("".join(ln + "\n" for ln in keep), encoding="utf-8")
        except OSError:
            pass
        if getattr(self, "last_backup", None) == backup_id:
            self.last_backup = None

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
        self._restore_resources(self.backup_root / backup_id)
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

        def known() -> dict[str, tuple[str, dict[str, str]]]:
            """Every table and field the model files or the live model know (the union, so a file that is a step
            behind the live model never makes a real field look missing). Empty when neither can be read."""
            out: dict[str, tuple[str, dict[str, str]]] = {}
            for tl, (t, cols) in lower.items():
                out[tl] = (t, {nl: n for nl, (n, _info) in cols.items()})
            if live is not None and hasattr(live, "known"):
                try:
                    for tl, (t, cols) in live.known().items():
                        merged = out.setdefault(tl, (t, {}))
                        merged[1].update(cols)
                except Exception:
                    pass
            return out

        resolve.known = known
        return resolve

    @staticmethod
    def check_field(resolver: Resolver, table: str, name: str) -> None:
        """Refuse a field the model does not have (instead of writing a visual that shows an error in Desktop).
        Nothing is refused when the model can't be read at all (no model folder and no connection)."""
        known_fn = getattr(resolver, "known", None)
        known = known_fn() if known_fn else {}
        if not known:
            return
        import difflib
        t = known.get(table.lower())
        if t is None:
            near = difflib.get_close_matches(table, [x[0] for x in known.values()], n=3, cutoff=0.6)
            raise ReportError(f"Field not found: table {table!r} is not in the model."
                              + (f" Did you mean {near}?" if near else "")
                              + f" Tables: {sorted(x[0] for x in known.values())}")
        if name.lower() not in t[1]:
            names = sorted(t[1].values())
            near = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
            raise ReportError(f"Field not found: {t[0]}[{name}] is not a column or measure of {t[0]}."
                              + (f" Did you mean {near}?" if near else "")
                              + f" {t[0]} has: {names[:40]}")

    def field_expr(self, spec: str, resolver: Resolver, role: Optional[str] = None) -> tuple[dict, str, str]:
        """Returns (field expression, queryRef, nativeQueryRef) for 'Table[Field]' or 'Sum(Table[Col])'."""
        m = FIELD_RE.match(spec)
        if not m:
            raise ReportError(f"Bad field {spec!r}. Use 'Table[Column]', 'Table[Measure]' or 'Sum(Table[Column])'.")
        agg, table, name = m.group("agg"), m.group("table").strip(), m.group("name").strip()
        info = resolver(table, name) or {}
        if not info:
            self.check_field(resolver, table, name)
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
                **({"type": self.page_kind(pid)} if self.page_kind(pid) else {}),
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
                role: [field_text(pr) for pr in st.get("projections", [])]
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

    # ------------------------------------------------------------ checks

    def custom_visual_types(self) -> set[str]:
        """Custom visual types this report can show: installed packages and AppSource visuals it lists."""
        try:
            rj = read_json(self.definition / "report.json")
        except Exception:
            return set()
        out = {pkg.get("name") for pkg in rj.get("resourcePackages", []) if pkg.get("type") == "CustomVisual"}
        out |= set(rj.get("publicCustomVisuals", []) or [])
        return {x for x in out if x}

    def check_visual_type(self, visual_type: str) -> str:
        """The visual type as Desktop spells it; refuses one Desktop would show as 'can't display this visual'."""
        known = BUILTIN_TYPES | self.custom_visual_types()
        if visual_type in known:
            return visual_type
        same = [k for k in known if k.lower() == str(visual_type).lower()]
        if len(same) == 1:
            return same[0]
        import difflib
        near = difflib.get_close_matches(str(visual_type), sorted(known), n=3, cutoff=0.5)
        raise ReportError(f"INVALID_ARGUMENT: unknown visual type {visual_type!r}."
                          + (f" Did you mean {near}?" if near else "")
                          + " See visual(action='types') for built-in types; a custom visual must be installed first "
                            "(custom_visual(action='install')).")

    def check_page_name(self, display_name: str, except_page: Optional[str] = None) -> None:
        """Two pages with the same name can't be told apart (tabs, page= arguments, drill-through)."""
        meta = self._pages_meta()
        for pid in meta.get("pageOrder", []):
            if pid == except_page:
                continue
            if self._page_display(pid).strip().lower() == str(display_name).strip().lower():
                raise ReportError(f"NAME_CONFLICT: a page named {self._page_display(pid)!r} already exists. "
                                  "Pick another name, or change that page instead.")

    # ------------------------------------------------------------ pages

    def add_page(self, display_name: str, width: int = 1280, height: int = 720, position: Optional[int] = None) -> str:
        if not str(display_name or "").strip():
            raise ReportError("INVALID_ARGUMENT: display_name must not be empty.")
        self.check_page_name(display_name)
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
        if background:
            background = hex_color(background, "background_color")   # checked before anything is changed
        if display_name:
            self.check_page_name(display_name, except_page=pid)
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
            # change the colour only: the page's background image (and its scaling) stay as they are
            entries = p.setdefault("objects", {}).setdefault("background", [])
            props = next((e.setdefault("properties", {}) for e in entries if "selector" not in e), None)
            if props is None:
                entries.insert(0, {"properties": {}})
                props = entries[0]["properties"]
            props["color"] = solid(background)
            props.setdefault("transparency", lit(0.0))
        write_json(pj, p)
        return p

    # ---- tooltip and drillthrough pages

    def page_kind(self, pid: str) -> Optional[str]:
        """'Tooltip', 'Drillthrough' or None for a normal page."""
        d = self.page_json(pid)
        kind = d.get("type") or (d.get("pageBinding") or {}).get("type")
        return kind if kind in ("Tooltip", "Drillthrough") else None

    def page_json(self, pid: str) -> dict:
        """page.json, or {} when it is missing or damaged (validate names that problem)."""
        try:
            d = read_json(self.pages_dir / pid / "page.json")
        except (OSError, ValueError):
            return {}
        return d if isinstance(d, dict) else {}

    def visible_pages(self, but: str) -> list[str]:
        return [x for x in self._pages_meta().get("pageOrder", [])
                if x != but and self.page_json(x).get("visibility", "") != "HiddenInViewMode" and self.page_json(x)]

    def page_or_none(self, page: str) -> Optional[str]:
        try:
            return self.resolve_page(page)
        except ReportError:
            return None

    def check_can_hide(self, pid: str) -> None:
        if not self.visible_pages(but=pid):
            raise ReportError(f"INVALID_ARGUMENT: {self._page_display(pid)!r} is the only page readers can see, and tooltip "
                              "and drillthrough pages are hidden from the page list. Use another name to create a new page.")

    def binding_fields(self, fields: Any, resolver: Resolver) -> list[dict]:
        """Checked field expressions for a tooltip or drillthrough page: columns only."""
        out = []
        for spec in [fields] if isinstance(fields, str) else list(fields or []):
            expr, _, _ = self.field_expr(spec, resolver)
            if "Column" not in expr:
                raise ReportError(f"INVALID_ARGUMENT: {spec} is not a column. These pages open for one value of a column, "
                                  "such as 'Sales[Region]'.")
            if expr not in out:
                out.append(expr)
        return out

    def _unbind(self, d: dict) -> None:
        """Make a page normal again: its binding, and the filters that belong to it, are gone."""
        bound = {x.get("boundFilter") for x in (d.pop("pageBinding", None) or {}).get("parameters", [])}
        if d.pop("type", None) == "Tooltip" and d.get("displayOption") == "ActualSize":
            d["displayOption"] = "FitToPage"
        fc = d.get("filterConfig")
        if fc and bound:
            fc["filters"] = [f for f in fc.get("filters", []) if f.get("name") not in bound]
            if not fc["filters"]:
                fc.pop("filters")
            if not fc:
                d.pop("filterConfig")

    def bind_page(self, pid: str, kind: Optional[str], exprs: list[dict] = (), keep_filters: Optional[bool] = None) -> None:
        """Make a page a 'Tooltip' or 'Drillthrough' page for these fields, or normal again (None), the way Desktop
        writes it: one filter without a value per field, and a binding that names it. Its visuals stay, and so do a
        drillthrough page's other settings. keep_filters None: as it is (on for a new one)."""
        pj = self.pages_dir / pid / "page.json"
        d = read_json(pj)
        before = d.get("pageBinding") or {}
        before = before if before.get("type") == kind == "Drillthrough" else {}
        self._unbind(d)
        if kind is None:
            d.pop("visibility", None)
            write_json(pj, d)
            return
        binding: dict[str, Any] = {"name": new_id(), "type": kind}
        for expr in exprs:
            name = new_id()
            d.setdefault("filterConfig", {}).setdefault("filters", []).append(
                {"name": name, "field": expr, "type": "Categorical", "howCreated": "Drillthrough"})
            binding.setdefault("parameters", []).append({"name": new_id(), "boundFilter": name, "fieldExpr": expr})
        for k in ("acceptsFilterContext", "referenceScope"):
            if k in before:
                binding[k] = before[k]
        if kind == "Drillthrough" and keep_filters is not None:
            binding.pop("acceptsFilterContext", None)
            if not keep_filters:
                binding["acceptsFilterContext"] = "None"
        if kind == "Tooltip":
            d["displayOption"] = "ActualSize"
        d.update({"pageBinding": binding, "visibility": "HiddenInViewMode", "type": kind})
        write_json(pj, d)
        meta = self._pages_meta()
        if meta.get("activePageName") == pid:   # the report would open on a page readers do not see
            meta["activePageName"] = self.visible_pages(but=pid)[0]
            self._save_pages_meta(meta)

    def back_button(self, pid: str) -> Optional[Path]:
        for vj in sorted((self.pages_dir / pid / "visuals").glob("*/visual.json")):
            link = visual_link(read_json(vj))
            if link and link["type"] == "Back":
                return vj
        return None

    def add_back_button(self, pid: str, size: float = 40) -> str:
        x, y, w, h, _ = self.place(pid, size, size)
        if not any((self.pages_dir / pid / "visuals").glob("*/visual.json")):
            x = y = 16.0   # where auto_layout puts it too
        vid, z = new_id(), self._next_z(pid)
        write_json(self.pages_dir / pid / "visuals" / vid / "visual.json", {
            "$schema": self.schemas()["visual"], "name": vid,
            "position": {"x": x, "y": y, "z": z, "height": h, "width": w, "tabOrder": z},
            # without an icon of its own Desktop draws an empty box; a theme's padding would shrink the icon to a dot
            "visual": {"visualType": "actionButton", "objects": {
                "icon": [{"properties": {"shapeType": lit("back")}, "selector": {"id": "default"}}],
                "outline": [{"properties": {"show": lit(False)}}]}, "visualContainerObjects": {
                "visualLink": [{"properties": {"show": lit(True), "type": lit("Back")}}],
                **{k: [{"properties": {"show": lit(False)}}] for k in ("background", "border", "dropShadow", "title")},
                "padding": [{"properties": {k: lit(0.0) for k in ("top", "bottom", "left", "right")}}],
                "general": [{"properties": {"altText": lit("Back to the previous page")}}]}}})
        return vid

    def fit_back_button(self, pid: str) -> list[dict]:
        """After a layout of a drillthrough page: the back button goes to the top left corner in its own size, and
        what is there makes room for it. A button in a group stays with its group."""
        vj = self.back_button(pid) if self.page_kind(pid) == "Drillthrough" else None
        d = read_json(vj) if vj else {}
        if vj is None or d.get("parentGroupName"):
            return []
        pos = d.setdefault("position", {})
        w, h = pos.get("width", 40), pos.get("height", 40)
        pos.update({"x": 16.0, "y": 16.0})
        write_json(vj, d)
        moved = [{"visual": "back button", "x": 16, "y": 16, "width": int(w), "height": int(h)}]
        for other in (self.pages_dir / pid / "visuals").glob("*/visual.json"):
            o = read_json(other)
            q = o.get("position", {})
            if other == vj or o.get("parentGroupName") or q.get("x", 0) >= 16 + w or q.get("y", 0) >= 16 + h \
                    or q.get("width", 0) - (16 + w + 8 - q.get("x", 0)) < 60 or q.get("x", 0) + q.get("width", 0) <= 16 or q.get("y", 0) + q.get("height", 0) <= 16:
                continue
            shift = 16 + w + 8 - q["x"]
            q["x"], q["width"] = q["x"] + shift, q["width"] - shift
            write_json(other, o)
            moved.append({"visual": _visual_title(o) or o.get("visual", {}).get("visualType"),
                          **{k: int(q[k]) for k in ("x", "y", "width", "height")}})
        return moved

    def custom_capabilities(self, visual_type: str) -> Optional[dict]:
        """What a custom visual in the report says it can do; None when its package is not in the report."""
        for f in (self.report_dir / "CustomVisuals" / visual_type / "resources").glob("*.pbiviz.json"):
            try:
                return read_json(f).get("capabilities") or {}
            except (OSError, ValueError, AttributeError):
                return None
        return None

    def set_tooltip_page(self, page: str, visual: str, tooltip_page: str) -> Optional[str]:
        """Show a tooltip page when a visual is hovered; '' goes back to Power BI's own tooltip. Returns a warning."""
        pid = self.resolve_page(page)
        vp = self._visual_path(pid, visual)
        d = read_json(vp)
        v = d.setdefault("visual", {})
        vco = v.setdefault("visualContainerObjects", {})
        note = None
        if not tooltip_page.strip():
            for e in vco.get("visualTooltip", []):
                for k in ("type", "section"):
                    e.get("properties", {}).pop(k, None)
                if list(e.get("properties", {})) == ["show"]:
                    e["properties"] = {}
            vco["visualTooltip"] = [e for e in vco.get("visualTooltip", []) if e.get("properties")]
            if not vco["visualTooltip"]:
                del vco["visualTooltip"]
            if not vco:
                del v["visualContainerObjects"]
        else:
            target = self.resolve_page(tooltip_page)
            if target == pid:
                raise ReportError("INVALID_ARGUMENT: a visual cannot show its own page as its tooltip.")
            if self.page_kind(target) != "Tooltip":
                raise ReportError(f"INVALID_ARGUMENT: {self._page_display(target)!r} is not a tooltip page. Make it one first: "
                                  "page(action='tooltip', page=...).")
            vt = v.get("visualType") or ""
            caps = self.custom_capabilities(vt)
            if caps is not None and not ((caps.get("tooltips") or {}).get("supportedTypes") or {}).get("canvas"):
                raise ReportError(f"INVALID_ARGUMENT: the custom visual {re.sub(r'[0-9A-F]{32}$', '', vt)} cannot show tooltip pages "
                                  "(its package does not support them). Use a built-in visual, or add that to the visual.")
            if vt in ("textbox", "shape", "basicShape", "image", "slicer", "listSlicer", "textSlicer"):
                note = f"A {vt} has no data points to hover, so its tooltip page may never show."
            entries = vco.setdefault("visualTooltip", [])
            e = next((e for e in entries if "selector" not in e), None)
            if e is None:
                e = {"properties": {}}
                entries.insert(0, e)
            e.setdefault("properties", {}).update({"show": lit(True), "type": lit("Canvas"), "section": lit(target)})
        write_json(vp, d)
        return note

    def links(self) -> list[dict]:
        """Every visual that opens another page: {page, visual, file, how: tooltip | drillthrough | navigation, target}.
        A target chosen by a formula (fx) is left out."""
        out = []
        for pid in self._pages_meta().get("pageOrder", []):
            for vj in sorted((self.pages_dir / pid / "visuals").glob("*/visual.json")):
                try:
                    d = read_json(vj)
                except (OSError, ValueError):
                    continue   # validate names it
                tip = _object_text(d, "visualTooltip", "section")
                if tip and _object_text(d, "visualTooltip", "type") == "Canvas":
                    out.append({"page": pid, "visual": d.get("name"), "file": vj, "how": "tooltip", "target": tip})
                link = visual_link(d)
                if link and link["target"]:
                    out.append({"page": pid, "visual": d.get("name"), "file": vj, "how": link["how"], "target": link["target"]})
        return out

    def delete_page(self, page: str) -> dict:
        """Returns what pointed at the page: tooltips are set back to normal, buttons only named."""
        pid = self.resolve_page(page)
        meta = self._pages_meta()
        if len(meta.get("pageOrder", [])) <= 1:
            raise ReportError("A report must keep at least one page.")
        visible = self.visible_pages(but=pid)
        if not visible:
            raise ReportError("INVALID_ARGUMENT: this is the only page readers can see; the others are hidden. Show another "
                              "page first: page(action='update', hidden=False), or page(action='normal').")
        out: dict[str, list] = {}
        for k in self.links():
            if k["target"] != pid or k["page"] == pid:
                continue
            d = read_json(k["file"])
            name = f"{self._page_display(k['page'])}: {_visual_title(d) or d.get('visual', {}).get('visualType')}"
            if k["how"] == "tooltip":
                self.set_tooltip_page(k["page"], k["visual"], "")
                out.setdefault("tooltipsReset", []).append(name)
            else:
                out.setdefault("buttonsWithoutPage", []).append(name)
        shutil.rmtree(self.pages_dir / pid)
        meta["pageOrder"] = [x for x in meta["pageOrder"] if x != pid]
        if meta.get("activePageName") == pid:
            meta["activePageName"] = visible[0]
        self._save_pages_meta(meta)
        return out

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
        self.check_page_name(new_display_name)
        nid = new_id()
        shutil.copytree(self.pages_dir / pid, self.pages_dir / nid)
        pj = self.pages_dir / nid / "page.json"
        p = read_json(pj)
        p["name"], p["displayName"] = nid, new_display_name
        # names of filters and of a tooltip/drillthrough binding must be unique in the whole report
        renamed = {}
        for f in (p.get("filterConfig") or {}).get("filters", []):
            renamed[f.get("name")] = f["name"] = new_id()
        if p.get("pageBinding"):
            p["pageBinding"]["name"] = new_id()
            for x in p["pageBinding"].get("parameters", []):
                x["name"] = new_id()
                if x.get("boundFilter") in renamed:
                    x["boundFilter"] = renamed[x["boundFilter"]]
        ids = {vj.parent.name: new_id() for vj in (self.pages_dir / nid / "visuals").glob("*/visual.json")}
        for x in p.get("visualInteractions") or []:   # which visual filters which: the copy's own visuals
            for k in ("source", "target"):
                x[k] = ids.get(x.get(k), x.get(k))
        write_json(pj, p)
        for old, vid in ids.items():
            vdir = self.pages_dir / nid / "visuals" / old
            d = read_json(vdir / "visual.json")
            d["name"] = vid
            if d.get("parentGroupName") in ids:
                d["parentGroupName"] = ids[d["parentGroupName"]]
            for f in (d.get("filterConfig") or {}).get("filters", []):
                f["name"] = new_id()
            write_json(vdir / "visual.json", d)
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
        visual_type = self.check_visual_type(visual_type)
        vid = new_id()
        qs, warnings = self.build_query_state(visual_type, fields or {}, resolver)
        warnings += self._retired(visual_type)
        if x is None or y is None:
            x, y, width, height, note = self.place(pid, width, height, x, y)
            if note:
                warnings.append(note)
        else:
            warnings += self._bounds_warning(pid, x, y, width, height)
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

    @staticmethod
    def textbox_fit_warning(paragraphs: list, width: float, height: float) -> Optional[str]:
        need = text_height(paragraphs, width)
        if need > height + 0.5:
            return (f"The text needs about {int(need)} px of height but the box is {int(height)} px: it will be cut "
                    f"off. Make the box at least {int(need + 4)} px high, or use a smaller font_size.")
        return None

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
                                          if field_query_ref not in (p.get("queryRef"), p.get("nativeQueryRef"), field_text(p))]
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

    @staticmethod
    def _retired(visual_type: str) -> list[str]:
        if visual_type not in ("scriptVisual", "pythonVisual"):
            return []
        from .quality import SCRIPT_NOTE
        return [SCRIPT_NOTE + " Use a built-in or custom visual instead."]

    def change_visual_type(self, page: str, visual: str, visual_type: str) -> list[str]:
        visual_type = self.check_visual_type(visual_type)
        vp = self._visual_path(self.resolve_page(page), visual)
        d = read_json(vp)
        d["visual"]["visualType"] = visual_type
        warnings = self._retired(visual_type)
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
                      font_color: Optional[str] = None, alt_text: Optional[str] = None) -> dict:
        font_color = hex_color(font_color, "font_color") if font_color else font_color
        background = hex_color(background, "background") if background else background
        border = hex_color(border, "border") if border else border
        data_color = hex_color(data_color, "data_color") if data_color else data_color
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
        if alt_text is not None:
            general = props(vco, "general")
            if alt_text.strip():
                general["altText"] = lit(alt_text.strip())
            else:
                general.pop("altText", None)
                if not general:
                    vco["general"] = [e for e in vco["general"] if e.get("properties") or "selector" in e]
                    if not vco["general"]:
                        del vco["general"]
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

    def _free_spot(self, pid: str, w: float, h: float) -> Optional[tuple[float, float]]:
        """Top-left of a w x h gap on the page that overlaps nothing, or None if there is none."""
        pw, ph = self._page_size(pid)
        if w > pw - 20 or h > ph - 20:
            return None
        rects = []
        for vj in (self.pages_dir / pid / "visuals").glob("*/visual.json"):
            d = read_json(vj)
            if d.get("parentGroupName"):
                continue   # a grouped visual's position is relative to its group
            p = d.get("position", {})
            rects.append((p.get("x", 0), p.get("y", 0), p.get("width", 0), p.get("height", 0)))
        step = 10
        for yy in range(10, int(ph - h - 10) + 1, step):
            for xx in range(10, int(pw - w - 10) + 1, step):
                if all(xx + w + 10 <= rx or rx + rw + 10 <= xx or yy + h + 10 <= ry or ry + rh + 10 <= yy
                       for rx, ry, rw, rh in rects):
                    return float(xx), float(yy)
        return None

    def place(self, pid: str, w: float, h: float, x: Optional[float] = None,
              y: Optional[float] = None) -> tuple[float, float, float, float, Optional[str]]:
        """Where a new visual goes when no position was given: a free spot of the asked size, else of a smaller
        size; on a full page it goes over the others but stays ON the page, with a note saying so.
        Returns (x, y, width, height, note)."""
        pw, ph = self._page_size(pid)
        if (w > pw - 20 or h > ph - 20) and not any((self.pages_dir / pid / "visuals").glob("*/visual.json")):
            ww, hh = min(float(w), pw - 20.0), min(float(h), ph - 20.0)   # the first visual of a small (tooltip) page
            return 10.0, 10.0, ww, hh, f"Made {ww:g}x{hh:g} to fit the {pw}x{ph} page."
        for f in (1.0, 0.75, 0.5):
            # the asked size first; smaller only when it doesn't fit (never below 120x80 when shrinking)
            ww, hh = (float(w), float(h)) if f == 1.0 else (max(min(w, 120.0), w * f), max(min(h, 80.0), h * f))
            spot = self._free_spot(pid, ww, hh)
            if spot:
                note = None if f == 1.0 else (f"No free space for {w:g}x{h:g} on this page: made it {ww:g}x{hh:g} "
                                             "to fit a gap. Resize it with visual(action='move') if needed.")
                return spot[0], spot[1], ww, hh, note
        ww, hh = min(w, pw - 20), min(h, ph - 20)
        xx = min(max(0.0, x), pw - ww) if x is not None else max(10.0, pw - ww - 10)
        yy = min(max(0.0, y), ph - hh) if y is not None else max(10.0, ph - hh - 10)
        return float(xx), float(yy), float(ww), float(hh), (
            f"The page is full: the visual was placed over other visuals at x={xx:g}, y={yy:g}. Make room "
            "(page(action='auto_layout'), visual(action='move')) or put it on another page.")

    def _bounds_warning(self, pid: str, x: float, y: float, w: float, h: float) -> list[str]:
        pw, ph = self._page_size(pid)
        if x < 0 or y < 0 or x + w > pw + 0.5 or y + h > ph + 0.5:
            return [f"The visual ({x:g},{y:g} {w:g}x{h:g}) reaches outside the {pw}x{ph} page: part of it won't "
                    "be visible."]
        return []

    def auto_layout(self, page: str, columns: int = 2, margin: int = 16, header_height: int = 0) -> list[dict]:
        """Grid layout of all non-textbox visuals: slicers in a row at the top, then cards; a few of both share a row."""
        pid = self.resolve_page(page)
        pw, ph = self._page_size(pid)
        items = []
        for vj in (self.pages_dir / pid / "visuals").glob("*/visual.json"):
            d = read_json(vj)
            items.append((vj, d))
        top = [i for i in items if i[1].get("visual", {}).get("visualType") == "textbox"]
        slicers = [i for i in items if i[1].get("visual", {}).get("visualType") == "slicer"]
        cards = [i for i in items if i[1].get("visual", {}).get("visualType") in ("card", "cardVisual", "multiRowCard", "kpi")]
        rest = [i for i in items if i not in top and i not in slicers and i not in cards
                and i[1].get("visual", {}).get("visualType") != "actionButton"]   # a button keeps its size and place
        y = margin + header_height
        result = []

        def place(row, height):
            nonlocal y
            if not row:
                return
            w = (pw - margin * (len(row) + 1)) / len(row)
            height = float(height // 8 * 8)
            for idx, (vj, d) in enumerate(row):
                pos = d.setdefault("position", {})
                # the edges go to the 8 px grid, not the sizes, so the gaps stay equal
                left, right = (round(e / 8) * 8.0 for e in (margin + idx * (w + margin), margin + idx * (w + margin) + w))
                pos.update({"x": left, "y": y, "width": right - left, "height": height})
                write_json(vj, d)
                result.append({"name": d.get("name"), **{k: round(pos[k]) for k in ("x", "y", "width", "height")}})
            y += height + margin

        for vj, d in top:
            pos = d.setdefault("position", {})
            pos.update({"x": margin, "y": y, "width": pw - 2 * margin, "height": -(-pos.get("height", 48) // 8) * 8.0})
            write_json(vj, d)
            result.append({"name": d.get("name"), **{k: round(pos[k]) for k in ("x", "y", "width", "height")}})
            y += pos["height"] + margin
        if slicers and cards and len(slicers) + len(cards) <= 5:
            place(cards + slicers, 112)   # alone in a row, one card or slicer would be stretched across the page
        else:
            place(slicers, 64)
            place(cards, 112)
        rows = [rest[i:i + columns] for i in range(0, len(rest), columns)]
        if rows:
            avail = ph - y - margin
            row_h = max(180, (avail - margin * (len(rows) - 1)) / len(rows))
            for row in rows:
                place(row, row_h)
        return result

    # ------------------------------------------------------------ filters

    @staticmethod
    def typed_value(value: Any, data_type: Optional[str], field: str) -> Any:
        """A filter value converted to the column's type, so the literal matches what the column holds (a text
        literal on a number column matches nothing and Desktop shows the visual empty). Unknown type: as given."""
        dt = (data_type or "").lower()
        if dt in ("int64", "double", "decimal", "currency"):
            if isinstance(value, bool):
                raise ReportError(f"INVALID_ARGUMENT: {field} holds numbers; got {value!r}.")
            if isinstance(value, (int, float)):
                num = value
            else:
                try:
                    num = float(str(value).strip().replace(",", ""))
                except ValueError:
                    raise ReportError(f"INVALID_ARGUMENT: {field} holds numbers; {value!r} is not a number.") from None
            if dt == "int64" and float(num).is_integer():
                return int(num)
            return float(num)
        if dt == "boolean":
            if isinstance(value, bool):
                return value
            s = str(value).strip().lower()
            if s in ("true", "1", "yes"):
                return True
            if s in ("false", "0", "no"):
                return False
            raise ReportError(f"INVALID_ARGUMENT: {field} is true/false; got {value!r}.")
        if dt in ("datetime", "date"):
            import datetime as _dt
            s = str(value).strip()
            for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
                try:
                    return _DateLit(_dt.datetime.strptime(s, fmt))
                except ValueError:
                    continue
            raise ReportError(f"INVALID_ARGUMENT: {field} holds dates; give {value!r} as 'YYYY-MM-DD'.")
        if dt == "string":
            return str(value)
        return value

    def make_filter(self, scope: str, field: str, resolver: Resolver, values: Optional[list] = None,
                    exclude: bool = False, operator: Optional[str] = None, value: Any = None,
                    page: Optional[str] = None, visual: Optional[str] = None) -> tuple[dict, Path, dict]:
        """Check a filter and build it, without writing anything. Returns (filter, target file, field info)."""
        m = FIELD_RE.match(field)
        if not m or m.group("agg"):
            raise ReportError("INVALID_ARGUMENT: Filter field must be 'Table[Column]'.")
        info = resolver(m.group("table").strip(), m.group("name").strip()) or {}
        if not info:
            self.check_field(resolver, m.group("table").strip(), m.group("name").strip())
        table = info.get("table", m.group("table").strip())
        name = info.get("name", m.group("name").strip())
        if info.get("kind") == "measure":
            raise ReportError("INVALID_ARGUMENT: Filter on a column; measure filters are visual-level 'Advanced' "
                              "filters, not supported here yet.")
        target = self._filter_target(scope, page, visual)
        label = f"{table}[{name}]"
        col_src = {"Column": {"Expression": {"SourceRef": {"Source": "t"}}, "Property": name}}
        field_ref = {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}}
        if values:
            if not isinstance(values, (list, tuple)):
                values = [values]
            typed = [self.typed_value(v, info.get("dataType"), label) for v in values]
            cond = {"In": {"Expressions": [col_src], "Values": [[_lit_expr(v)] for v in typed]}}
            if exclude:
                cond = {"Not": {"Expression": cond}}
            ftype = "Categorical"
        elif operator:
            kinds = {"=": 0, ">": 1, ">=": 2, "<": 3, "<=": 4}
            if operator not in kinds:
                raise ReportError(f"INVALID_ARGUMENT: operator must be one of {list(kinds)}")
            if value is None:
                raise ReportError("INVALID_ARGUMENT: operator needs a value.")
            typed = [self.typed_value(value, info.get("dataType"), label)]
            cond = {"Comparison": {"ComparisonKind": kinds[operator], "Left": col_src, "Right": _lit_expr(typed[0])}}
            ftype = "Advanced"
        else:
            raise ReportError("INVALID_ARGUMENT: Give either values=[...] or operator + value.")
        flt = {
            "name": new_id(), "field": field_ref, "type": ftype, "howCreated": "User",
            "filter": {"Version": 2, "From": [{"Name": "t", "Entity": table, "Type": 0}], "Where": [{"Condition": cond}]},
        }
        return flt, target, {"table": table, "name": name, "dataType": info.get("dataType"), "values": typed,
                             "categorical": bool(values)}

    def write_filter(self, flt: dict, target: Path) -> str:
        d = read_json(target)
        d.setdefault("filterConfig", {}).setdefault("filters", []).append(flt)
        write_json(target, d)
        return flt["name"]

    def add_filter(self, scope: str, field: str, resolver: Resolver, values: Optional[list] = None,
                   exclude: bool = False, operator: Optional[str] = None, value: Any = None,
                   page: Optional[str] = None, visual: Optional[str] = None) -> str:
        flt, target, _info = self.make_filter(scope, field, resolver, values, exclude, operator, value, page, visual)
        return self.write_filter(flt, target)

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
        binding = d.get("pageBinding") or {}
        if any(x.get("boundFilter") == filter_name for x in binding.get("parameters", [])):
            binding["parameters"] = [x for x in binding["parameters"] if x.get("boundFilter") != filter_name]
        write_json(target, d)
        return True

    def _filter_target(self, scope, page, visual) -> Path:
        if scope == "report":
            return self.definition / "report.json"
        if scope == "page":
            return self.pages_dir / self.resolve_page(page or "") / "page.json"
        if scope == "visual":
            return self._visual_path(self.resolve_page(page or ""), visual or "")
        raise ReportError("INVALID_ARGUMENT: scope must be report, page or visual")

    # ------------------------------------------------------------ renames

    def rename_references(self, kind: str, table: str, old: str, new: str, write: bool = True) -> list[str]:
        """Point every visual, filter, sort and bookmark that uses the old name at the new one (a rename in the
        model does not reach the report files: the visuals would show 'something's wrong with fields').
        kind: measure | column | table (for a table, `table` is its old name). Returns the files that use it."""
        t_low, o_low = table.lower(), old.lower()

        def entity(expr: Any, aliases: dict) -> Optional[str]:
            sr = (expr or {}).get("SourceRef", {}) if isinstance(expr, dict) else {}
            if "Entity" in sr:
                return sr["Entity"]
            return aliases.get(sr.get("Source"))

        def fix_str(s: str) -> str:
            # these strings are exactly 'Table.Name' or 'Agg(Table.Name)': anchor on both ends, so 'Big Sales.x'
            # or 'Sales.Total Sales YTD' are never touched by a rename of Sales / Total Sales
            if kind == "table":
                return re.sub(r"(^|\()" + re.escape(table) + r"\.", lambda m: m.group(1) + new + ".", s, flags=re.I)
            return re.sub(r"(^|\()" + re.escape(table) + r"\." + re.escape(old) + r"(?=$|\))",
                          lambda m: m.group(1) + table + "." + new, s, flags=re.I)

        def walk(node: Any, aliases: dict) -> tuple[Any, int]:
            n = 0
            if isinstance(node, list):
                out = []
                for x in node:
                    y, k = walk(x, aliases)
                    out.append(y)
                    n += k
                return out, n
            if not isinstance(node, dict):
                return node, 0
            if isinstance(node.get("From"), list):
                aliases = {**aliases, **{f.get("Name"): f.get("Entity") for f in node["From"] if isinstance(f, dict)}}
            out = {}
            for k, v in node.items():
                if kind == "table" and k == "Entity" and isinstance(v, str) and v.lower() == t_low:
                    out[k] = new
                    n += 1
                    continue
                if isinstance(v, str) and k in ("queryRef", "metadata", "queryName"):
                    nv = fix_str(v)
                    n += nv != v
                    out[k] = nv
                    continue
                y, c = walk(v, aliases)
                out[k] = y
                n += c
            # date hierarchies name their column in PropertyVariationSource
            wants = ("Measure",) if kind == "measure" else ("Column", "PropertyVariationSource") if kind == "column" else ()
            for want in wants:
                ref = out.get(want)
                if isinstance(ref, dict):
                    ent = entity(ref.get("Expression"), aliases)
                    if str(ref.get("Property", "")).lower() == o_low and (ent or "").lower() == t_low:
                        out[want] = {**ref, "Property": new}
                        n += 1
            # a projection's display name defaults to the field's own name: follow the rename (this projection only)
            fld = out.get("field")
            nq = out.get("nativeQueryRef")
            if kind != "table" and isinstance(fld, dict) and isinstance(nq, str) and nq.lower() == o_low:
                ref = fld.get("Measure" if kind == "measure" else "Column")
                if (isinstance(ref, dict) and str(ref.get("Property", "")) == new
                        and (entity(ref.get("Expression"), aliases) or "").lower() == t_low):
                    out["nativeQueryRef"] = new
                    n += 1
            return out, n

        touched = []
        for f in sorted(self.definition.rglob("*.json")):
            try:
                d = read_json(f)
            except Exception:
                continue
            nd, n = walk(d, {})
            if n:
                touched.append(f.relative_to(self.definition).as_posix())
                if write:
                    write_json(f, nd)
        return touched

    # ------------------------------------------------------------ validation

    def validate(self, fetch_schemas: bool = True, limit: int = 50) -> dict:
        """Checks every JSON file parses, ids match folders, pageOrder is consistent; optionally JSON-schema validates."""
        problems = []
        files = 0
        bad: set[Path] = set()
        for f in self.definition.rglob("*.json"):
            files += 1
            try:
                read_json(f)
            except Exception as e:
                bad.add(f)
                problems.append(f"{f.relative_to(self.report_dir)}: invalid JSON ({e})")
        known_order = self.pages_dir / "pages.json" not in bad
        meta = self._pages_meta() if known_order else {}
        for pid in meta.get("pageOrder", []):
            if not (self.pages_dir / pid / "page.json").is_file():
                problems.append(f"pages.json lists missing page {pid}")
        for pdir in (self.pages_dir.iterdir() if self.pages_dir.is_dir() else []):
            if not (pdir / "page.json").is_file():
                continue
            if known_order and pdir.name not in meta.get("pageOrder", []):
                problems.append(f"page {pdir.name} is not in pages.json pageOrder")
            if pdir / "page.json" not in bad and read_json(pdir / "page.json").get("name") != pdir.name:
                problems.append(f"page {pdir.name}: 'name' does not match folder")
            for vj in (pdir / "visuals").glob("*/visual.json"):
                try:
                    if read_json(vj).get("name") != vj.parent.name:
                        problems.append(f"visual {vj.parent.name}: 'name' does not match folder")
                except Exception:
                    pass
        schema_checked = 0
        if fetch_schemas and not bad:
            schema_checked, schema_problems = _schema_validate(self.definition)
            problems.extend(schema_problems)
        return {"ok": not [p for p in problems if not p.startswith("(")], "files": files,
                "schemaValidated": schema_checked, "problems": problems[:limit], **({"unreadable": len(bad)} if bad else {})}


def _visual_title(d: dict) -> str:
    try:
        expr = d["visual"]["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"]
        return expr.strip("'").replace("''", "'")
    except (KeyError, IndexError, TypeError):
        return ""


def _object_text(d: dict, group: str, prop: str) -> Optional[str]:
    """A plain text setting of a visual's container, e.g. visualTooltip.section; None if unset or a formula."""
    for e in ((d.get("visual") or {}).get("visualContainerObjects") or {}).get(group) or []:
        value = (e.get("properties") or {}).get(prop)
        text = value.get("expr", {}).get("Literal", {}).get("Value") if isinstance(value, dict) else None
        if text is not None:
            return str(text)[1:-1].replace("''", "'") if str(text)[:1] == "'" else str(text)
    return None


def visual_link(d: dict) -> Optional[dict]:
    """What clicking a visual does: {type, how, target}, None when it has no action. Desktop leaves the type out
    for a Back button."""
    if _object_text(d, "visualLink", "show") != "true":
        return None
    kind = _object_text(d, "visualLink", "type")
    typed = any("type" in (e.get("properties") or {}) for e in d["visual"]["visualContainerObjects"]["visualLink"])
    kind = kind or ("(fx)" if typed else "Back")
    how, prop = {"Drillthrough": ("drillthrough", "drillthroughSection"),
                 "PageNavigation": ("navigation", "navigationSection")}.get(kind, (kind, ""))
    return {"type": kind, "how": how, "target": _object_text(d, "visualLink", prop) if prop else None}


_SCHEMA_CACHE: dict[str, dict] = {}


_VALIDATORS: dict = {}
_NO_FETCH_UNTIL = 0.0   # after a failed download (offline), edits do not try again for a while


def _load_schema(url: str, timeout: float = 15) -> dict:
    """One of Microsoft's published schemas: from memory, the cache folder, or downloaded once."""
    import urllib.request

    from .paths import DATA

    if url in _SCHEMA_CACHE:
        return _SCHEMA_CACHE[url]
    cache_dir = DATA / "schema_cache"
    cache_dir.mkdir(exist_ok=True)
    fn = cache_dir / re.sub(r"[^A-Za-z0-9.]+", "_", url.split("json-schemas/")[-1])
    if fn.is_file():
        data = json.loads(fn.read_text(encoding="utf-8"))
    else:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8-sig"))
        fn.write_text(json.dumps(data), encoding="utf-8")
    _SCHEMA_CACHE[url] = data
    return data


def _schema_errors(d: Any, timeout: float = 15) -> Optional[list]:
    """The schema errors of one report file (parsed). None: it names no Microsoft schema."""
    import jsonschema

    url = d.get("$schema") if isinstance(d, dict) else None
    if not url or "developer.microsoft.com/json-schemas" not in url:
        return None
    if url not in _VALIDATORS:
        schema = _load_schema(url, timeout)
        cls = jsonschema.validators.validator_for(schema)
        try:
            from referencing import Registry, Resource
            _VALIDATORS[url] = cls(schema, registry=Registry(
                retrieve=lambda uri: Resource.from_contents(_load_schema(uri, timeout))))
        except ImportError:
            _VALIDATORS[url] = cls(schema)
    return sorted(_VALIDATORS[url].iter_errors(d), key=lambda e: [str(x) for x in e.path])


def _schema_text(rel: Any, e: Any) -> str:
    return f"{rel} at {'/'.join(str(p) for p in e.path) or '(root)'}: {e.message[:200]}"


def _schema_validate(definition: Path) -> tuple[int, list[str]]:
    """How many files were checked, and the problems; one in brackets is a file format that could not be checked."""
    import urllib.error

    problems = []
    checked = 0
    skipped: dict[str, list] = {}   # schema url -> [files, reason]
    timeout = 15.0
    for f in sorted(definition.rglob("*.json")):
        d = read_json(f)
        url = str(d.get("$schema")) if isinstance(d, dict) else ""
        if url in skipped:
            skipped[url][0] += 1
            continue
        try:
            errs = _schema_errors(d, timeout)
        except Exception as e:   # noqa: BLE001  (offline, or a schema that is not published)
            _VALIDATORS.pop(url, None)   # it may hold a part that could not be downloaded
            skipped[url] = [1, f"{type(e).__name__}: {str(e)[:120]}"]
            reason = e.__cause__ or e.__context__ or e
            if not isinstance(e, urllib.error.HTTPError) and not isinstance(reason, urllib.error.HTTPError):
                timeout = 2.0   # no internet: do not wait long for each of the others
            continue
        if errs is None:
            continue
        checked += 1
        problems += [_schema_text(f.relative_to(definition.parent), e) for e in errs[:3]]
    problems += [f"(schema check skipped for {n} file(s) with {url.split('json-schemas/')[-1]}: {why})"
                 for url, (n, why) in skipped.items()]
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
