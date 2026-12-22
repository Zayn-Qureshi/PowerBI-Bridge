"""PowerBI-Bridge.exe --check: check report projects from their files alone, for GitHub, Azure DevOps or a terminal.
Needs no Power BI Desktop, changes nothing, and says what it could not check.

Exit codes: 0 nothing that fails the check, 1 problems found, 2 something could not be checked."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

from . import quality
from . import report as rpt
from .report import read_json

OK, FAILED, NOT_CHECKED = 0, 1, 2
_SKIP_DIRS = {"node_modules", "__pycache__"}
_TEXT = {".json", ".tmdl", ".pbir", ".pbism", ".bim", ".pbip"}
# Keywords this version's Microsoft library does not know: a newer Power BI Desktop may write them
_NEWER = re.compile(r"UnknownKeyword|UnsupportedObjectType|not (?:a )?supported property|Unrecognized JSON property|compatibility level", re.I)


class NotChecked(Exception):
    """This path or project cannot be checked at all."""


# ---------------------------------------------------------------- what to check

def _visible(folder: Path, pattern: str) -> list[Path]:
    out = []
    for f in sorted(folder.rglob(pattern)):
        parents = f.relative_to(folder).parts[:-1]
        if not any(x.startswith(".") or x in _SKIP_DIRS for x in parents):
            out.append(f)
    return out


def used_model(p: rpt.ReportProject) -> tuple[Optional[Path], str]:
    """The model folder the report really uses, or None and why: 'gone', 'published' or 'none'. (ReportProject falls
    back to a model folder with the same name, which a report on a published model does not use.)"""
    try:
        ref = read_json(p.report_dir / "definition.pbir").get("datasetReference") or {}
        path = (ref.get("byPath") or {}).get("path")
    except (OSError, ValueError, AttributeError):
        ref, path = {}, None
    if path:
        return (p.model_dir, "") if (p.report_dir / path).is_dir() else (None, "gone")
    if ref.get("byConnection"):
        return None, "published"
    return p.model_dir, "" if p.model_dir else "none"


def find_targets(path: Path) -> list[Path]:
    """The .pbip files at this path. A folder is searched, also for reports and models without a .pbip (that is how
    Fabric's Git integration stores them): those come back as their definition.pbir or definition.pbism."""
    if path.is_file():
        if path.suffix.lower() != ".pbip":
            raise NotChecked(f"{path} is not a .pbip file. A .pbix has to be saved as a Power BI project (.pbip) first.")
        return [path]
    if not path.is_dir():
        raise NotChecked(f"{path} does not exist.")
    found = [f for f in _visible(path, "*.pbip") if f.is_file()]
    seen: set[Path] = set()
    for f in found:
        try:
            p = rpt.ReportProject(f)
            seen |= {d.resolve() for d in (p.report_dir, used_model(p)[0]) if d}
        except rpt.ReportError:
            pass
    for f in _visible(path, "definition.pbir"):
        if f.parent.resolve() not in seen:
            found.append(f)
            try:
                p = rpt.ReportProject.from_report_folder(f.parent)
                seen |= {d.resolve() for d in (p.report_dir, used_model(p)[0]) if d}
            except rpt.ReportError:
                pass
    found += [f for f in _visible(path, "definition.pbism") if f.parent.resolve() not in seen]
    if not found:
        raise NotChecked(f"No Power BI project (.pbip, .Report or .SemanticModel) in {path}. A .pbix file cannot be checked.")
    return found


# ---------------------------------------------------------------- the checks

def _error(issue: str, file: Any = None, line: Optional[int] = None, **more: Any) -> dict:
    return {"severity": "error", "issue": issue, **({"file": str(file)} if file else {}),
            **({"line": line} if line else {}), **more}


def merge_markers(files: list[Path]) -> list[dict]:
    """Leftovers of a merge that was not finished."""
    out = []
    for f in files:
        lines = f.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        start = next((i for i, x in enumerate(lines, 1) if x.startswith("<<<<<<< ")), None)
        if start and any(x.startswith(">>>>>>> ") for x in lines):
            out.append(_error("unfinished merge: the file still has <<<<<<< and >>>>>>> lines", f, start))
    return out


def model_findings(folder: Path) -> tuple[list[dict], list[str]]:
    """The model files read with Microsoft's own library, and measures defined twice. Also what was not checked."""
    from . import tom

    out: list[dict] = []
    notes: list[str] = []
    definition, bim = folder / "definition", folder / "model.bim"
    try:
        tom.load_clr()
        from Microsoft.AnalysisServices.Tabular import JsonSerializer, TmdlSerializer  # type: ignore
    except Exception as e:
        notes.append(f"The model files were not read with Microsoft's library: {str(e)[:200]}")
    else:
        try:
            if definition.is_dir():
                TmdlSerializer.DeserializeDatabaseFromFolder(str(definition))
            elif bim.is_file():
                JsonSerializer.DeserializeDatabase(bim.read_text(encoding="utf-8-sig"))
            else:
                return [_error("the model has no definition folder and no model.bim", folder)], notes
        except Exception as e:
            text = str(getattr(e, "Message", None) or e)
            detail = re.search(r"Detailed error - (.+)", text)
            issue = " ".join((detail[1] if detail else text).split())[:400]
            doc, line = str(getattr(e, "Document", None) or ""), getattr(e, "Line", None)
            in_json = re.search(r"Check path .*?, line (\d+), position", text)
            if in_json:
                line = in_json[1]
            file: Path = bim if bim.is_file() and not definition.is_dir() else definition
            if doc and doc != "None":
                file = definition / (doc.removeprefix("./") + ".tmdl")
            f = _error(f"Microsoft's model reader refuses the model: {issue}", file, int(line) if line else None)
            if _NEWER.search(text):
                f.update(severity="warn", issue=f"the model was not fully checked: {issue} It may come from a newer Power BI "
                                                "Desktop than this PowerBI-Bridge knows.")
            out.append(f)
    # A merge that git calls clean can leave a measure twice; Microsoft's reader does not mind, Power BI does
    seen: dict[str, dict] = {}
    try:
        measures = quality.file_measures(folder)
    except ValueError as e:   # model.bim is not JSON
        return out or [_error(f"invalid JSON ({e})", bim)], notes
    for m in measures:
        first = seen.setdefault(m["name"].casefold(), m)
        if first is not m:
            where = sorted({first["table"], m["table"]})
            out.append(_error(f"measure [{m['name']}] is defined more than once (in {' and '.join(where)})", folder))
    return out, notes


def report_findings(p: rpt.ReportProject) -> tuple[list[dict], list[str]]:
    """The report files against Microsoft's format and the model, then the same review as check_report."""
    out: list[dict] = []
    notes: list[str] = []
    v = p.validate(fetch_schemas=True, limit=1000)
    for text in v["problems"]:
        if text.startswith("("):
            notes.append(text.strip("()"))
            continue
        rel = re.match(r"(definition[\\/][^:]+?\.json)(?: at |: )", text)
        out.append(_error(text, p.report_dir / rel[1].replace("\\", "/") if rel else p.report_dir))
    if v.get("unreadable"):
        notes.append("The review was skipped: some report files cannot be read.")
        return out, notes
    from .server import S
    keep, S.project, S.conn = (S.project, S.conn), p, None   # files only, also when the report is open here
    try:
        from .extra import review_report
        for f in review_report()["findings"]:
            if f.get("category") == "retired":   # never fail a check because of today's date
                f["severity"] = "warn"
            out.append(f)
    finally:
        S.project, S.conn = keep
    return out, notes


def check_one(target: Path) -> dict:
    """One project: its findings, and notes on what was not checked."""
    res: dict = {"name": target.stem, "path": str(target), "findings": [], "notes": [], "checked": True}
    model: Optional[Path]
    if target.suffix.lower() == ".pbism":
        p, model = None, target.parent
        res["name"] = model.stem
        res["notes"].append("A model without a report.")
    else:
        folder = target.parent if target.suffix.lower() == ".pbir" else None
        if folder:
            res["name"] = folder.stem
        try:
            p = rpt.ReportProject.from_report_folder(folder) if folder else rpt.ReportProject(target)
        except rpt.ReportError as e:
            return {**res, "checked": False, "notes": [str(e)]}
        model, why = used_model(p)
        p.model_dir = model
    roots = ([p.report_dir] if p else []) + ([model] if model else [])
    files = [f for r in roots for f in r.rglob("*") if f.suffix.lower() in _TEXT and f.is_file() and ".pbi" not in f.parts]
    if target not in files:
        files.append(target)
    found = merge_markers(files)
    marked = {f["file"] for f in found}
    for f in [target] + ([p.report_dir / "definition.pbir"] if p else []):
        if f.is_file() and str(f) not in marked:
            try:
                read_json(f)
            except ValueError as e:
                found.append(_error(f"invalid JSON ({e})", f))
    if p:
        if why == "gone":
            pbir = p.report_dir / "definition.pbir"
            path = read_json(pbir)["datasetReference"]["byPath"]["path"]
            found.append(_error(f"the report points to a model folder that does not exist: {path}", pbir))
        elif why == "published":
            res["notes"].append("The report uses a published model, so fields and measures were not checked.")
        elif why:
            res["notes"].append("No model folder found, so fields and measures were not checked.")
    if model and not (model / "definition").is_dir() and (model / "model.bim").is_file():
        try:
            read_json(model / "model.bim")
        except ValueError:   # model_findings names the problem; the fields cannot be compared with it
            if p:
                p.model_dir = None
                res["notes"].append("The model file cannot be read, so fields and measures were not checked.")
    parts = ([lambda: model_findings(model)] if model else []) + ([lambda: report_findings(p)] if p else [])
    for part in parts:
        try:
            more, notes = part()
        except Exception as e:   # noqa: BLE001  (never a green result for a check that broke off)
            res["checked"] = False
            res["notes"].append(f"A check broke off: {type(e).__name__}: {str(e)[:300]}")
            continue
        # a file with merge lines is named once
        found += [f for f in more if f.get("file") not in marked]
        res["notes"] += notes
    if not p and model:
        try:
            found += quality.measure_findings(quality.file_measures(model), "model files")
        except ValueError:
            pass   # named above
    order = {"error": 0, "warn": 1, "info": 2}
    res["findings"] = sorted(found, key=lambda f: order.get(f["severity"], 3))
    return res


def run(path: Path) -> list[dict]:
    return [check_one(t) for t in find_targets(path)]


def exit_code(results: list[dict], fail_on: str = "error") -> int:
    bad = {"error": {"error"}, "warning": {"error", "warn"}}[fail_on]
    if any(f["severity"] in bad for r in results for f in r["findings"]):
        return FAILED
    return OK if results and all(r["checked"] for r in results) else NOT_CHECKED


# ---------------------------------------------------------------- output

def _one_line(v: Any) -> str:
    return " ".join(str(v).split())


def _text(f: dict) -> str:
    where = f"{f['page']}: " if f.get("page") else ""
    visual = f" [{f['visual']}]" if f.get("visual") else ""
    detail = f.get("detail")
    more = "" if not detail else ": " + (", ".join(map(str, detail)) if isinstance(detail, list) else str(detail))
    return _one_line(f"{where}{f['issue']}{visual}{more}")[:600]


def _relative(file: str, base: Path) -> str:
    try:
        return Path(file).resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return Path(file).as_posix()


def github_line(f: dict, base: Path) -> str:
    """A GitHub workflow command that shows the finding on the run (and on the file, in a pull request)."""
    def esc(s: str, prop: bool = False) -> str:
        s = s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        return s.replace(":", "%3A").replace(",", "%2C") if prop else s
    props = f"file={esc(_relative(f['file'], base), True)}" if f.get("file") and Path(f["file"]).is_file() else ""
    if props and f.get("line"):
        props += f",line={f['line']}"
    return f"::{'error' if f['severity'] == 'error' else 'warning'}{' ' + props if props else ''}::{esc(_text(f))}"


def format_text(results: list[dict], base: Path, show_all: bool = False) -> str:
    out = []
    label = {"error": "ERROR", "warn": "WARN ", "info": "INFO "}
    for r in results:
        n = {s: sum(f["severity"] == s for f in r["findings"]) for s in label}
        out.append(f"{_one_line(r['name'])}: " + (f"{n['error']} errors, {n['warn']} warnings, {n['info']} suggestions"
                                                 if r["checked"] or r["findings"] else "NOT CHECKED"))
        for f in r["findings"]:
            if f["severity"] == "info" and not show_all:
                continue
            at = f"  ({_relative(f['file'], base)}{':' + str(f['line']) if f.get('line') else ''})" if f.get("file") else ""
            out.append(f"  {label.get(f['severity'], 'INFO ')}  {_text(f)}{at}")
        if n["info"] and not show_all:
            out.append(f"  {n['info']} suggestions not shown; add --all to see them")
        out += [f"  NOTE   {_one_line(x)}" for x in r["notes"]]
    return "\n".join(out)


def main(argv: list[str], cwd: Optional[Path] = None) -> int:
    """argv: everything after --check. cwd: the folder a relative path starts from."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):   # names in any language, also when a runner's console cannot show them
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="PowerBI-Bridge --check", description="Check Power BI projects (.pbip) without "
                                 "Power BI Desktop. DAX and data are not checked. Exit code: 0 passed, 1 problems found, "
                                 "2 something could not be checked.")
    ap.add_argument("path", nargs="?", default=".", help="a .pbip file, or a folder to search (default: this folder)")
    ap.add_argument("--fail-on", choices=("error", "warning"), default="error", help="what fails the check (default: error)")
    ap.add_argument("--all", action="store_true", help="also show suggestions")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    a = ap.parse_args(argv)
    cwd = Path(cwd or Path.cwd())
    try:
        results = run((cwd / Path(a.path).expanduser()).resolve())
    except NotChecked as e:
        print(json.dumps({"exitCode": NOT_CHECKED, "error": str(e)}, ensure_ascii=False) if a.json else f"NOT CHECKED: {_one_line(e)}")
        return NOT_CHECKED
    code = exit_code(results, a.fail_on)
    if a.json:
        print(json.dumps({"exitCode": code, "projects": results}, ensure_ascii=False, indent=1))
        return code
    print(format_text(results, cwd, a.all))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        base = Path(os.environ.get("GITHUB_WORKSPACE") or cwd)
        for r in results:
            for f in r["findings"]:
                if f["severity"] in ("error", "warn"):
                    print(github_line(f, base))
            for x in r["notes"]:   # a green check must not hide that a part was left out
                print(f"::{'notice' if r['checked'] else 'error'}::" + _one_line(f"{r['name']}: {x}").replace("%", "%25"))
    print({OK: "PASSED", FAILED: "FAILED", NOT_CHECKED: "NOT CHECKED: see the notes above"}[code]
          + " (DAX and data are not part of this check)")
    return code
