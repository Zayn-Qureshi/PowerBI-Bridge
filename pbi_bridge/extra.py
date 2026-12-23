"""Additional PowerBI-Bridge tools: custom visuals, saved state, render checks, formatting, model helpers, audits.

Registered on the same FastMCP instance as server.py (imported at the end of server.py).
"""
from __future__ import annotations

import colorsys
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

from mcp.server.fastmcp import Image

from . import desktop
from . import report as rpt
from . import tom
from .report import lit, read_json, solid, write_json
from .server import S, _after_edit, _conn, _conn_is, _editable, _project, _snapshot, log, mcp


# ================================================================ helpers

def _open_inst(p: Optional[rpt.ReportProject] = None) -> dict:
    """The Desktop instance showing the current project (or the connected report)."""
    name = p.name if p else (S.conn.label if S.conn else None)
    return desktop.find_instance(name)


def _page_ids(p: rpt.ReportProject, page: Optional[str]) -> list[str]:
    if page:
        return [p.resolve_page(page)]
    return [pid for pid in p._pages_meta().get("pageOrder", []) if (p.pages_dir / pid / "page.json").is_file()]


def _visual_files(p: rpt.ReportProject, pid: str):
    return sorted((p.pages_dir / pid / "visuals").glob("*/visual.json"))


def _prop(container: dict, key: str, selector: Optional[dict] = None) -> dict:
    """properties dict of the entry of container[key] with this selector (created if missing)."""
    entries = container.setdefault(key, [])
    for e in entries:
        if e.get("selector") == selector:
            return e.setdefault("properties", {})
    e = {"properties": {}}
    if selector is not None:
        e["selector"] = selector
    entries.append(e)
    return e["properties"]


def _hex(c: str) -> str:
    return rpt.hex_color(c)


def _visual_screen_rect(p: rpt.ReportProject, page: str, visual: str, cv: dict) -> tuple[tuple[int, int, int, int], Optional[dict]]:
    pid = p.resolve_page(page)
    d = read_json(p._visual_path(pid, visual))
    pos = d.get("position", {})
    pw, ph = p._page_size(pid)
    rect = desktop.page_rect_to_screen(cv, pw, ph, pos.get("x", 0), pos.get("y", 0), pos.get("width", 0), pos.get("height", 0))
    hit = desktop.match_container(cv, rect)
    return (hit["rect"] if hit else rect), hit


def _canvas_for(page: Optional[str], focus: bool = False, rect_only: bool = False) -> tuple[rpt.ReportProject, dict]:
    """focus=True only for real mouse clicks/hovers: everything else works with Desktop behind other windows.
    rect_only: only the canvas rectangle is needed (visual boxes then come from the page layout)."""
    p = _project()
    inst = _open_inst(p)
    pid = p.resolve_page(page) if page else None
    if page:
        desktop.show_page(p, pid, inst["report"], unfocus=focus)
    return p, desktop.canvas(inst["report"], focus=focus, rect_only_key=pid if (rect_only and pid) else None)


def _run(cmd: list[str], cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess:
    exe = (shutil.which(cmd[0] + ".cmd") or shutil.which(cmd[0] + ".exe")) if os.name == "nt" else None
    exe = exe or shutil.which(cmd[0])
    if not exe:
        raise RuntimeError(f"{cmd[0]} not found on PATH. Install Node.js and run: npm i -g powerbi-visuals-tools")
    from .proc import run
    return run([exe, *cmd[1:]], cwd=str(cwd), timeout=timeout)


def _strip_bom(path: Path) -> None:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        path.write_bytes(raw[3:])


# ================================================================ 1. desktop / window

@mcp.tool()
def reload_report(save: bool = True, screenshot: bool = True):
    """Close the current project's report (saving first by default) and open it again, then screenshot it.
    Use after report-file edits, or when Desktop shows stale state."""
    p = _project()
    closed = None
    if desktop.is_open(p.name):
        closed = desktop.close_report(p.name, save_first=save, force=True)
    S.conn = None
    from .server import open_report
    opened = open_report(str(p.pbip))
    info = {"closed": closed, **opened}
    if not screenshot:
        return info
    cv = desktop.canvas(p.name)
    png, st = desktop.screenshot_canvas(cv, timeout=12)
    if st["stillMoving"]:
        info["stillMoving"] = st["stillMoving"]
    return [json.dumps(info, default=str), Image(data=png, format="png")]


@mcp.tool()
def dismiss_popups(report: Optional[str] = None) -> dict:
    """Close sign-in, what's-new and similar prompts in Power BI Desktop (never a save prompt)."""
    return {"clicked": desktop.dismiss_popups(report)}


@mcp.tool()
def cleanup_instances(close_untitled: bool = True) -> dict:
    """Close blank 'Untitled' Power BI Desktop windows and list duplicates of the same report."""
    r = desktop.cleanup_instances(close_untitled)
    if S.conn and not any(i["port"] == S.conn.port for i in r["open"]):
        S.conn = None
    return r


@mcp.tool()
def go_to_page(page: str) -> dict:
    """Show a page in the open report (clicks its tab in Desktop)."""
    p = _project()
    pid = p.resolve_page(page)
    return {"page": p._page_display(pid), "clicked": desktop.show_page(p, pid, _open_inst(p)["report"])}


@mcp.tool()
def doctor(windows: bool = False) -> dict:
    """Check this PC and setup (Desktop, .NET, engine libraries, open reports, UI language, scaling, project,
    Node/pbiviz/Git) with a fix for each problem. windows=True lists every Desktop window and dialog with its
    buttons: use it when something seems stuck (a dialog is often hidden behind the main window)."""
    from . import doctor as d
    try:
        inst = desktop.list_instances()
    except Exception:
        inst = []
    rep = d.run(S.project, inst)
    if S.conn:
        rep["connectedTo"] = {"report": S.conn.label, "port": S.conn.port, "alive": tom.port_alive(S.conn.port)}
    if windows:
        rep["windows"] = {}
        for i in inst:
            try:
                rep["windows"][i["report"]] = desktop.list_windows(str(i["port"]) if i["port"] else i["report"])
            except Exception as e:
                rep["windows"][i["report"]] = f"could not read: {e}"
    return rep


# ================================================================ 2. custom visuals

def _report_json(p: rpt.ReportProject) -> tuple[Path, dict]:
    rj = p.definition / "report.json"
    return rj, read_json(rj)


@mcp.tool()
def list_custom_visuals() -> list[dict]:
    """Custom visuals packaged in the current project, and which pages use them."""
    p = _project()
    _, rj = _report_json(p)
    used: dict[str, list[str]] = {}
    for pid in _page_ids(p, None):
        for vf in _visual_files(p, pid):
            t = read_json(vf).get("visual", {}).get("visualType")
            if t:
                used.setdefault(t, []).append(p._page_display(pid))
    out = []
    for pkg in rj.get("resourcePackages", []):
        if pkg.get("type") != "CustomVisual":
            continue
        g = pkg["name"]
        meta = {}
        pj = p.report_dir / "CustomVisuals" / g / "package.json"
        if pj.is_file():
            meta = read_json(pj).get("visual", {})
        out.append({"guid": g, "displayName": meta.get("displayName"), "version": meta.get("version"),
                    "usedOn": sorted(set(used.get(g, [])))})
    return out


def _install_pbiviz(p: rpt.ReportProject, pbiviz: Path) -> dict:
    z = zipfile.ZipFile(pbiviz)
    pkg = json.loads(z.read("package.json").decode("utf-8-sig"))
    guid = pkg["visual"]["guid"]
    d = p.report_dir / "CustomVisuals" / guid
    (d / "resources").mkdir(parents=True, exist_ok=True)
    (d / "package.json").write_bytes(z.read("package.json"))
    res = [n for n in z.namelist() if n.startswith("resources/") and n.endswith(".pbiviz.json")]
    if not res:
        raise RuntimeError(f"{pbiviz.name} has no resources/*.pbiviz.json")
    (d / "resources" / f"{guid}.pbiviz.json").write_bytes(z.read(res[0]))
    rj_path, rj = _report_json(p)
    pkgs = rj.setdefault("resourcePackages", [])
    if not any(x.get("name") == guid for x in pkgs):
        pkgs.append({"name": guid, "type": "CustomVisual", "items": [
            {"name": f"{guid}.pbiviz.json", "path": f"{guid}.pbiviz.json", "type": "CustomVisualMetadata"}]})
        write_json(rj_path, rj)
    return {"guid": guid, "displayName": pkg["visual"].get("displayName"), "version": pkg["visual"].get("version")}


@mcp.tool()
def install_custom_visual(pbiviz_path: str) -> dict:
    """Add (or update) a custom visual from a .pbiviz file in the current project (closed report only).
    Then use add_visual with visual_type = the returned guid."""
    p = _editable()
    b = p.backup("install-visual")
    return _after_edit(p, b, _install_pbiviz(p, Path(pbiviz_path)))


@mcp.tool()
def build_custom_visual(visual_folder: str) -> dict:
    """Run 'pbiviz package' in a custom visual project folder and return the .pbiviz path (and errors if any)."""
    folder = Path(visual_folder)
    if not (folder / "pbiviz.json").is_file():
        raise RuntimeError(f"No pbiviz.json in {folder}")
    _strip_bom(folder / "pbiviz.json")   # pbiviz refuses a UTF-8 BOM
    if not (folder / "node_modules").is_dir():
        r = _run(["npm", "install", "--no-audit", "--no-fund"], folder)
        if r.returncode:
            return {"ok": False, "step": "npm install", "output": (r.stdout + r.stderr)[-4000:]}
    started = time.time()
    r = _run(["pbiviz", "package"], folder)
    out = r.stdout + r.stderr
    files = sorted((folder / "dist").glob("*.pbiviz"), key=lambda f: f.stat().st_mtime)
    fresh = [f for f in files if f.stat().st_mtime >= started - 2]
    noise = ("certificate", "pfx", "pwsh", "some features are going to be required", "format pane", "learn.microsoft.com")
    flagged = [ln.strip() for ln in out.splitlines() if re.search(r"error", ln, re.I) and "0 error" not in ln.lower()]
    errors = [ln for ln in flagged if not any(n in ln.lower() for n in noise)]
    notices = [ln for ln in flagged if ln not in errors]
    ok = r.returncode == 0 and bool(fresh)
    from .perf import lint_animation
    anim = lint_animation(folder)
    return {"ok": ok, "pbiviz": str(fresh[-1]) if fresh else None, "seconds": round(time.time() - started),
            "errors": errors[:30], "notices": notices[:10], **({"animationChecks": anim} if anim else {}),
            **({} if ok else {"tail": out[-3000:]})}


@mcp.tool()
def custom_visual_dev_loop(visual_folder: str, page: Optional[str] = None, visual: Optional[str] = None):
    """One step of custom-visual development: build, close the report (saving), install the new build,
    reopen, and screenshot the page (or one visual)."""
    built = build_custom_visual(visual_folder)
    if not built["ok"]:
        return built
    p = _project()
    if desktop.is_open(p.name):
        desktop.close_report(p.name, save_first=True, force=True)
        S.conn = None
    b = p.backup("dev-loop")
    installed = _install_pbiviz(p, Path(built["pbiviz"]))
    from .server import open_report
    open_report(str(p.pbip))
    info = {"built": built["pbiviz"], "installed": installed, "backup": b}
    shot = screenshot_visual(page, visual) if (page and visual) else screenshot_page(page)
    return [json.dumps(info), shot]


from .templates import STYLE_LESS as _STYLE_LESS, VISUAL_TS as _VISUAL_TS  # noqa: E402


@mcp.tool()
def scaffold_custom_visual(folder: str, name: str, display_name: Optional[str] = None, template: str = "basic",
                           install_dependencies: bool = True) -> dict:
    """Create a new custom visual project (template: basic | d3 | three) with a category + measure data role,
    ready for build_custom_visual / custom_visual_dev_loop."""
    import secrets as _secrets
    if template not in _VISUAL_TS:
        raise ValueError(f"template must be one of {list(_VISUAL_TS)}")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", name):
        raise ValueError("name: letters and digits only, starting with a letter (e.g. salesRibbon)")
    root = Path(folder) / name
    if root.exists() and any(root.iterdir()):
        raise RuntimeError(f"{root} already exists and is not empty.")
    guid = name + _secrets.token_hex(16).upper()
    deps = {"powerbi-visuals-api": "5.11.1", "powerbi-visuals-utils-formattingmodel": "6.0.4"}
    if template == "d3":
        deps.update({"d3": "7.9.0", "@types/d3": "7.4.3"})
    if template == "three":
        deps.update({"three": "^0.187.0", "@types/three": "^0.187.0"})
    files = {
        "pbiviz.json": {"visual": {"name": name, "displayName": display_name or name, "guid": guid,
                                   "visualClassName": "Visual", "version": "1.0.0.0", "description": display_name or name,
                                   "supportUrl": "https://example.com", "gitHubUrl": ""},
                        "apiVersion": "5.11.1", "author": {"name": "PowerBI-Bridge", "email": "noreply@example.com"},
                        "assets": {"icon": "assets/icon.png"}, "externalJS": None, "style": "style/visual.less",
                        "capabilities": "capabilities.json", "dependencies": None, "stringResources": [], "version": "1.0.0.0"},
        "capabilities.json": {
            "dataRoles": [{"displayName": "Category", "name": "category", "kind": "Grouping"},
                          {"displayName": "Value", "name": "value", "kind": "Measure"}],
            "dataViewMappings": [{"conditions": [{"category": {"max": 1}, "value": {"max": 1}}],
                                  "categorical": {"categories": {"for": {"in": "category"}, "dataReductionAlgorithm": {"top": {"count": 500}}},
                                                  "values": {"select": [{"bind": {"to": "value"}}]}}}],
            "privileges": []},
        "package.json": {"name": "visual", "version": "1.0.0.0", "license": "MIT", "private": True,
                         "scripts": {"package": "pbiviz package", "start": "pbiviz start"},
                         "dependencies": deps, "devDependencies": {"typescript": "5.5.4"}},
        "tsconfig.json": {"compilerOptions": {"allowJs": False, "emitDecoratorMetadata": True, "experimentalDecorators": True,
                                              "target": "es2022", "sourceMap": True, "outDir": "./.tmp/build/",
                                              "moduleResolution": "node", "declaration": True, "lib": ["es2022", "dom"]},
                         "files": ["./src/visual.ts"]},
    }
    (root / "src").mkdir(parents=True)
    (root / "style").mkdir()
    (root / "assets").mkdir()
    for fn, data in files.items():
        (root / fn).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (root / "src" / "visual.ts").write_text(_VISUAL_TS[template], encoding="utf-8")
    (root / "style" / "visual.less").write_text(_STYLE_LESS, encoding="utf-8")
    from PIL import Image as PILImage, ImageDraw
    icon = PILImage.new("RGBA", (20, 20), (0, 0, 0, 0))
    dr = ImageDraw.Draw(icon)
    for i, h in enumerate((8, 14, 11)):
        dr.rectangle([2 + i * 6, 18 - h, 6 + i * 6, 18], fill=(10, 102, 194, 255))
    icon.save(root / "assets" / "icon.png")
    out = {"folder": str(root), "guid": guid, "template": template}
    if install_dependencies:
        r = _run(["npm", "install", "--no-audit", "--no-fund"], root)
        out["npmInstall"] = "ok" if r.returncode == 0 else (r.stdout + r.stderr)[-2000:]
    return out


# ================================================================ 3. saved state

def _slicer_state(d: dict) -> Optional[dict]:
    v = d.get("visual", {})
    if v.get("visualType") not in ("slicer", "advancedSlicerVisual", "listSlicer", "textSlicer"):
        return None
    for e in v.get("objects", {}).get("general", []):
        pr = e.get("properties", {})
        if "filter" in pr or "selfFilter" in pr:
            return {"filter": pr.get("filter") or pr.get("selfFilter"),
                    "inverted": "isInvertedSelectionMode" in json.dumps(pr)}
    return None


def _filter_values(f: dict) -> Any:
    try:
        where = f["filter"]["Where"][0]["Condition"]
        txt = json.dumps(where)
        vals = re.findall(r'"Value": "([^"]*)"', txt)
        return {"not": "Not" in where, "values": [v.strip("'") for v in vals]}
    except Exception:
        return "custom"


def _saved_state(p: rpt.ReportProject, page: Optional[str]) -> dict:
    out = {"reportFilters": [], "pages": []}
    rj = read_json(p.definition / "report.json")
    for f in rj.get("filterConfig", {}).get("filters", []):
        if "filter" in f:
            out["reportFilters"].append({"name": f.get("name"), "selection": _filter_values(f)})
    for pid in _page_ids(p, page):
        pj = read_json(p.pages_dir / pid / "page.json")
        entry = {"page": pj.get("displayName", pid), "pageFilters": [], "slicers": [], "visualFilters": []}
        for f in pj.get("filterConfig", {}).get("filters", []):
            if "filter" in f:
                entry["pageFilters"].append({"name": f.get("name"), "selection": _filter_values(f)})
        for vf in _visual_files(p, pid):
            d = read_json(vf)
            st = _slicer_state(d)
            title = rpt._visual_title(d) or d.get("name")
            if st:
                entry["slicers"].append({"visual": d.get("name"), "title": title,
                                         "selection": _filter_values(st) if st["filter"] else None,
                                         "invertedSelection": st["inverted"]})
            for f in d.get("filterConfig", {}).get("filters", []):
                if "filter" in f:
                    entry["visualFilters"].append({"visual": d.get("name"), "title": title, "name": f.get("name"),
                                                   "selection": _filter_values(f)})
        out["pages"].append(entry)
    return out


@mcp.tool()
def list_saved_state(page: Optional[str] = None) -> dict:
    """Selections saved in the report files: slicer selections, and report/page/visual filters with values.
    A saved slicer selection is the usual reason a page 'shows nothing' or the wrong numbers after reopening."""
    return _saved_state(_project(), page)


@mcp.tool()
def reset_report_state(page: Optional[str] = None, slicers: bool = True, filters: bool = False) -> dict:
    """Clear saved slicer selections (and with filters=True, the values of report/page/visual filters, keeping the
    filter cards). Closed report only."""
    p = _editable()
    b = p.backup("reset-state")
    cleared = []

    def clear_filters(doc: dict, where: str):
        for f in doc.get("filterConfig", {}).get("filters", []):
            if f.pop("filter", None) is not None:
                cleared.append(f"{where}: filter {f.get('name')}")

    if filters and not page:
        rjp = p.definition / "report.json"
        rj = read_json(rjp)
        clear_filters(rj, "report")
        write_json(rjp, rj)
    for pid in _page_ids(p, page):
        disp = p._page_display(pid)
        if filters:
            pjp = p.pages_dir / pid / "page.json"
            pj = read_json(pjp)
            clear_filters(pj, disp)
            write_json(pjp, pj)
        for vf in _visual_files(p, pid):
            d = read_json(vf)
            changed = False
            if slicers and _slicer_state(d):
                gen = d["visual"]["objects"]["general"]
                for e in gen:
                    pr = e.get("properties", {})
                    for k in ("filter", "selfFilter", "isInvertedSelectionMode"):
                        if pr.pop(k, None) is not None:
                            changed = True
                d["visual"]["objects"]["general"] = [e for e in gen if e.get("properties")]
                if not d["visual"]["objects"]["general"]:
                    del d["visual"]["objects"]["general"]
                cleared.append(f"{disp}: slicer {rpt._visual_title(d) or d.get('name')}")
            if filters:
                before = len(cleared)
                clear_filters(d, f"{disp}/{d.get('name')}")
                changed = changed or len(cleared) > before
            if changed:
                write_json(vf, d)
    return _after_edit(p, b, {"cleared": cleared})


# ================================================================ 4. render checks and interaction

@mcp.tool()
def screenshot_page(page: Optional[str] = None, wait_for_render: bool = True, max_width: int = 1600):
    """Screenshot of the report canvas once visuals stop loading/animating; a visual that never stops is
    named instead of delaying the shot. page: switch to it first."""
    shot = _snapshot_page(page, max_width, wait_for_render)
    p, cv = (None, None) if shot is not None else _canvas_for(page)
    if shot is not None:
        png, st = shot
    elif not wait_for_render:
        png, _ = desktop.screenshot_region(cv["host"], cv["inst"]["hwnd"], max_width, stable=False)
        return Image(data=png, format="png")
    else:
        png, st = desktop.screenshot_canvas(cv, max_width, timeout=10)
    if st["stillMoving"]:
        return [f"Taken after {st['seconds']}s. Still moving (never settles, check with performance_audit "
                f"animation_visuals): {st['stillMoving']}", Image(data=png, format="png")]
    return Image(data=png, format="png")


@mcp.tool()
def screenshot_visual(page: str, visual: str, wait_for_render: bool = True) -> Image:
    """Close-up screenshot of one visual (by name or title), after it has finished rendering."""
    p, cv = _canvas_for(page)
    rect, _ = _visual_screen_rect(p, page, visual, cv)
    pid = p.resolve_page(page)
    grab = _snapshot_grab(p, pid, cv, rect)
    if grab is not None:
        try:
            img, _ = desktop.stable_frames(grab, 8) if wait_for_render else (grab(), True)
            return Image(data=desktop._png(img, 1200), format="png")
        except desktop.DesktopError:
            pass   # Desktop's own snapshot failed: capture the window instead
    png, _ = desktop.screenshot_region(rect, cv["inst"]["hwnd"], 1200, stable=wait_for_render, timeout=8)
    return Image(data=png, format="png")


def _snapshot_grab(p: rpt.ReportProject, pid: Optional[str], cv: dict, rect):
    """A frame source for Desktop's own snapshot of `rect` (screen pixels inside the canvas) on page pid, one pixel
    per page unit (capped at 1200), or None when it can't be used (page unknown, no bridge, minimized)."""
    if not pid or not desktop.bridge_available(cv["inst"]["pid"]):
        return None
    l, t, r, b = cv["host"]
    pw, ph = p._page_size(pid)
    sx, sy = pw / max(1, r - l), ph / max(1, b - t)
    region = ((rect[0] - l) * sx, (rect[1] - t) * sy, (rect[2] - rect[0]) * sx, (rect[3] - rect[1]) * sy)
    try:
        return desktop.snapshot_source(cv["inst"]["pid"], pid, region, int(min(1200, max(200, region[2]))))
    except desktop.DesktopError:
        return None


def _snapshot_page(page: Optional[str], max_width: int, wait: bool):
    """(png, settle info) of a page rendered by Desktop itself, or None to fall back to a window capture. Needs no
    accessibility read of the canvas: visual boxes come from the page layout. The page must be known: the one asked
    for (switched to first, as before), the only page, or the page Desktop shows (from a page tab seen earlier)."""
    p = _project()
    inst = _open_inst(p)
    if not desktop.bridge_available(inst["pid"]):
        return None
    if page:
        pid = p.resolve_page(page)
        try:
            desktop.show_page(p, pid, inst["report"])
        except desktop.DesktopError:
            pass   # Desktop also draws a page it does not show, from its id
    else:
        ids = _page_ids(p, None)
        shown = desktop.shown_page(inst["report"]) if len(ids) > 1 else None
        pid = ids[0] if len(ids) == 1 else (p.resolve_page(shown) if shown else None)
    if not pid:
        return None
    pw, ph = p._page_size(pid)
    boxes = []
    for vf in _visual_files(p, pid):
        d = read_json(vf)
        pos = d.get("position") or {}
        if d.get("isHidden") or d.get("parentGroupName") or not pos:
            continue
        x, y, w, h = (float(pos.get(k, 0)) for k in ("x", "y", "width", "height"))
        vtype = re.sub(r"[0-9A-F]{32}$", "", (d.get("visual") or {}).get("visualType") or "visual")   # custom visual id
        boxes.append({"rect": (x, y, x + w, y + h), "label": rpt._visual_title(d) or f"(untitled {vtype})"})
    try:
        # one unit short of the page edge: Desktop draws its page border just inside a full-page region
        grab = desktop.snapshot_source(inst["pid"], pid, (0, 0, pw - 1, ph - 1), min(max_width, 1024))
        if not wait:
            return desktop._png(grab(), max_width), {"stillMoving": [], "seconds": 0}
        img, st = desktop.wait_settled((0, 0, pw - 1, ph - 1), inst["hwnd"], boxes, timeout=10, grab=grab)
        return desktop._png(img, max_width), st
    except desktop.DesktopError:
        return None   # minimized, bridge busy or changed: capture the window instead


@mcp.tool()
def record_gif(seconds: float = 4.0, page: Optional[str] = None, visual: Optional[str] = None, fps: int = 8,
               reload_page: bool = True) -> dict:
    """Record an animated GIF of the page (or one visual), e.g. to check entrance animations.
    reload_page re-enters the page first so animations replay. Returns the file path."""
    p, cv = _canvas_for(None)
    if page and reload_page:
        pages = _page_ids(p, None)
        pid = p.resolve_page(page)
        other = next((x for x in pages if x != pid), None)
        if other:
            desktop.show_page(p, other, _open_inst(p)["report"])
        desktop.show_page(p, pid, _open_inst(p)["report"])
        cv = desktop.canvas(p.name, focus=False)
    rect = _visual_screen_rect(p, page, visual, cv)[0] if (page and visual) else cv["host"]
    out = p.root / ".bridge_captures" / f"{time.strftime('%Y%m%d-%H%M%S')}.gif"
    return desktop.record_gif(rect, cv["inst"]["hwnd"], out, seconds, fps)


@mcp.tool()
def click_slicer(page: str, visual: str, item: str, multi_select: bool = False):
    """Click a value in a slicer of the open report (multi_select holds Ctrl), then screenshot the page.
    The click changes what Desktop shows; saving afterwards would store it as saved state."""
    p, cv = _canvas_for(page, focus=True)
    rect, hit = _visual_screen_rect(p, page, visual, cv)
    if not hit:
        raise RuntimeError("Could not find that slicer on screen.")
    header = _slicer_header_names(p, page, visual) | {hit.get("label") or ""}
    was = desktop.cursor_pos()
    try:
        dropdown = _slicer_is_dropdown(p, page, visual, hit["element"]) and cv.get("rv") is not None
        before = None if dropdown else desktop.items_on(desktop.slicer_items(hit["element"]))
        now = None
        # a dropdown's closed box shows the current choice ('All'): never click that text, use its list
        if dropdown or not desktop.click_text_in(hit["element"], item, ctrl=multi_select, exclude=header):
            names = None
            if dropdown:
                # a dropdown: open it, click the item in its popup list, close it again
                items = desktop.open_dropdown_items(cv["rv"], hit["element"])
                before = desktop.items_on(items)
                ok = desktop.click_item(items, item, ctrl=multi_select)
                if ok:
                    now = desktop.confirm_item(lambda: desktop.dropdown_items(cv["rv"]), before, item, multi_select)
                names = sorted({(e.element_info.name or "").strip() for e in items} - {""})
                time.sleep(0.4)
                if desktop.dropdown_items(cv["rv"]):
                    desktop.close_dropdown(hit["element"])
                if ok:
                    names = None
                elif not items:
                    raise RuntimeError("That dropdown slicer did not open its list.")
            else:
                low = {h.strip().lower() for h in header}
                names = sorted({n for e in hit["element"].descendants()
                                for n in [(e.element_info.name or "").strip()] if n and n.lower() not in low
                                and " . " not in n and n != desktop.DROPDOWN_CHEVRON})
            if names is not None:
                raise RuntimeError(f"No item {item!r} in that slicer. Items seen: {names[:40]}")
        else:
            now = desktop.confirm_item(lambda: desktop.slicer_items(hit["element"]), before, item, multi_select)
        desktop.park_cursor(cv["inst"]["hwnd"])
        png, _ = desktop.screenshot_canvas(cv, 1600, timeout=10)
    finally:
        desktop.put_cursor(was)
    said = f"clicked {item!r}" + (f"; selected now: {[k for k, on in now.items() if on] or 'nothing'}" if now else "")
    return [said, Image(data=png, format="png")]


def _slicer_is_dropdown(p: rpt.ReportProject, page: str, visual: str, element) -> bool:
    try:
        d = read_json(p._visual_path(p.resolve_page(page), visual))
        for o in d.get("visual", {}).get("objects", {}).get("data", []):
            mode = o.get("properties", {}).get("mode", {}).get("expr", {}).get("Literal", {}).get("Value", "")
            if "dropdown" in str(mode).lower():
                return True
    except Exception:
        pass
    try:
        return any((e.element_info.name or "") == desktop.DROPDOWN_CHEVRON for e in element.descendants())
    except Exception:
        return False


def _slicer_header_names(p: rpt.ReportProject, page: str, visual: str) -> set[str]:
    """The slicer's own title and field names (shown in its header): not items to click."""
    d = read_json(p._visual_path(p.resolve_page(page), visual))
    out = {rpt._visual_title(d) or ""}
    for st in d.get("visual", {}).get("query", {}).get("queryState", {}).values():
        for pr in st.get("projections", []):
            out.add(str(pr.get("nativeQueryRef") or ""))
            out.add(str(pr.get("displayName") or ""))
            out.add(str(pr.get("queryRef", "")).split(".")[-1])
    return {x for x in out if x}


@mcp.tool()
def hover_visual(page: str, visual: str, x: float = 0.5, y: float = 0.5):
    """Hover over a point of a visual (x, y = 0..1 within the visual) and screenshot the visual with its tooltip."""
    p, cv = _canvas_for(page, focus=True, rect_only=True)
    rect, _ = _visual_screen_rect(p, page, visual, cv)
    l, t, r, b = rect
    host, hwnd = cv["host"], cv["inst"]["hwnd"]
    was = desktop.cursor_pos()
    try:
        # the picture is the visual plus its tooltip: what appeared on the page after the hover, leaving out
        # what moves on its own (animated visuals). Looked for in the whole window: near the edge of the page
        # Power BI draws the tooltip past it
        window = desktop.window_rect(hwnd)
        desktop.park_cursor(hwnd)
        b1 = desktop._grab(window, hwnd)
        time.sleep(0.35)
        b2 = desktop._grab(window, hwnd)
        desktop.hover_at(int(l + (r - l) * x), int(t + (b - t) * y))
        # the tooltip is drawn at the pointer, so it touches the visual; changes elsewhere are other visuals
        frame, box, complete = desktop.settled_tooltip(lambda: desktop._grab(window, hwnd), window, (l, t, r, b), (b1, b2))
        png = desktop._png(desktop.crop_to(frame, window, desktop.with_margin(box, host)), 1200)
    finally:
        desktop.put_cursor(was)
    if not complete:
        return ["The tooltip page was still loading, so its values are missing in the picture: hover again.",
                Image(data=png, format="png")]
    return Image(data=png, format="png")


@mcp.tool()
def click_visual(page: str, visual: str, x: float = 0.5, y: float = 0.5, button: str = "left"):
    """Click a point of a visual (x, y = 0..1 within it), e.g. to cross-filter, then screenshot the page.
    button: left | right | double."""
    p, cv = _canvas_for(page, focus=True, rect_only=True)
    rect, _ = _visual_screen_rect(p, page, visual, cv)
    l, t, r, b = rect
    was = desktop.cursor_pos()
    try:
        desktop.click_at(int(l + (r - l) * x), int(t + (b - t) * y), double=button == "double",
                         right=button == "right")
        if button != "right":   # a right-click menu closes when the pointer leaves: keep it to show the menu
            desktop.park_cursor(cv["inst"]["hwnd"])
        png, _ = desktop.screenshot_canvas(cv, 1600, timeout=10)
    finally:
        desktop.put_cursor(was)
    return Image(data=png, format="png")


def _layout_issues(p: rpt.ReportProject, pid: str, grid: float = 8, gap_tolerance: float = 6) -> list[dict]:
    pw, ph = p._page_size(pid)
    vis = []
    for vf in _visual_files(p, pid):
        d = read_json(vf)
        if d.get("parentGroupName"):
            continue
        pos = d.get("position", {})
        vis.append({"name": d.get("name"), "title": rpt._visual_title(d) or d.get("visual", {}).get("visualType") or d.get("name"),
                    "x": pos.get("x", 0), "y": pos.get("y", 0), "w": pos.get("width", 0), "h": pos.get("height", 0),
                    "type": d.get("visual", {}).get("visualType")})
    issues = []
    for v in vis:
        if v["x"] < 0 or v["y"] < 0 or v["x"] + v["w"] > pw + 0.5 or v["y"] + v["h"] > ph + 0.5:
            issues.append({"issue": "off-page", "visual": v["title"], "detail": f"extends past the {pw}x{ph} page"})
        if v["type"] not in ("shape", "image", "textbox", "basicShape", "actionButton") and (v["w"] < 60 or v["h"] < 30):
            issues.append({"issue": "tiny", "visual": v["title"], "detail": f"{v['w']:.0f}x{v['h']:.0f}"})
    for i, a in enumerate(vis):
        for bb in vis[i + 1:]:
            ix = min(a["x"] + a["w"], bb["x"] + bb["w"]) - max(a["x"], bb["x"])
            iy = min(a["y"] + a["h"], bb["y"] + bb["h"]) - max(a["y"], bb["y"])
            if ix > 2 and iy > 2:
                small = min(a["w"] * a["h"], bb["w"] * bb["h"]) or 1
                if ix * iy / small < 0.9:   # a full containment is usually a deliberate card/background
                    issues.append({"issue": "overlap", "visual": a["title"], "with": bb["title"], "detail": f"{ix:.0f}x{iy:.0f} px"})
            # nearly aligned edges (off by 1-gap_tolerance px)
            for ea, eb, kind in ((a["x"], bb["x"], "left edges"), (a["y"], bb["y"], "top edges"),
                                 (a["x"] + a["w"], bb["x"] + bb["w"], "right edges"), (a["y"] + a["h"], bb["y"] + bb["h"], "bottom edges")):
                if 0.5 < abs(ea - eb) <= gap_tolerance:
                    issues.append({"issue": "misaligned", "visual": a["title"], "with": bb["title"],
                                   "detail": f"{kind} differ by {abs(ea - eb):.1f}px"})
    # uneven gaps between horizontal neighbours in the same row
    rows: dict[int, list[dict]] = {}
    for v in vis:
        rows.setdefault(round(v["y"] / 20), []).append(v)
    for row in rows.values():
        row.sort(key=lambda v: v["x"])
        gaps = [row[k + 1]["x"] - (row[k]["x"] + row[k]["w"]) for k in range(len(row) - 1)]
        gaps = [g for g in gaps if 0 <= g < 80]
        if len(gaps) >= 2 and max(gaps) - min(gaps) > gap_tolerance:
            issues.append({"issue": "uneven-spacing", "visual": ", ".join(v["title"] for v in row),
                           "detail": f"gaps {', '.join(f'{g:.0f}' for g in gaps)} px"})
    return issues


@mcp.tool()
def check_layout(page: Optional[str] = None, tolerance: float = 6) -> dict:
    """Layout lint from the files: overlapping, off-page and tiny visuals, nearly-aligned edges, uneven gaps."""
    p = _project()
    return {p._page_display(pid): _layout_issues(p, pid, gap_tolerance=tolerance) for pid in _page_ids(p, page)}


# ================================================================ 5. formatting

@mcp.tool()
def color_by_measure(page: str, visual: str, measure: str, target: str = "dataPoint") -> dict:
    """Conditional colour driven by a measure that returns a colour ('#RRGGBB'), e.g. one made by create_color_measure.
    target: dataPoint (bars/columns/points) | fontColor (table/card values) | background (table cells) | title."""
    p = _editable()
    b = p.backup("color-by-measure")
    pid = p.resolve_page(page)
    vp = p._visual_path(pid, visual)
    d = read_json(vp)
    from .server import _resolver
    expr, _, _ = p.field_expr(measure, _resolver(p))
    if "Measure" not in expr:
        expr = {"Measure": expr.get("Column", expr)}
    color = {"solid": {"color": {"expr": expr}}}
    v = d.setdefault("visual", {})
    wildcard = {"data": [{"dataViewWildcard": {"matchingOption": 1}}]}
    if target == "dataPoint":
        _prop(v.setdefault("objects", {}), "dataPoint", wildcard)["fill"] = color
    elif target in ("fontColor", "background"):
        key = "values"
        _prop(v.setdefault("objects", {}), key, wildcard)["fontColor" if target == "fontColor" else "backColor"] = color
        if v.get("visualType") in ("card", "cardVisual"):
            _prop(v["objects"], "labels")["color"] = color
    elif target == "title":
        _prop(v.setdefault("visualContainerObjects", {}), "title")["fontColor"] = color
    else:
        raise ValueError("target: dataPoint | fontColor | background | title")
    write_json(vp, d)
    return _after_edit(p, b, {"visual": d.get("name"), "target": target})


@mcp.tool()
def create_color_measure(table: str, name: str, value_measure: str, rules: list[dict], default_color: str = "#8A94A6") -> dict:
    """Create a measure returning a colour for color_by_measure (live). rules: [{'op': '>=', 'value': 1,
    'color': '#2E7D32'}, ...], first match wins. value_measure: '[Attainment %]' or any DAX."""
    ops = {">", ">=", "<", "<=", "=", "<>"}
    parts = []
    for r in rules:
        if r["op"] not in ops:
            raise ValueError(f"op must be one of {sorted(ops)}")
        parts.append(f"        v {r['op']} {r['value']}, \"{_hex(r['color'])}\"")
    dax = (f"VAR v = {value_measure}\nRETURN\n    SWITCH(\n        TRUE(),\n        ISBLANK(v), \"{_hex(default_color)}\",\n"
           + ",\n".join(parts) + f",\n        \"{_hex(default_color)}\"\n    )")
    c = _conn()
    _snapshot("color-measure")
    tom.upsert_measure(c, table, name, dax, description="Colour for conditional formatting (PowerBI-Bridge)")
    try:
        tom.set_property(c, "measure", name, "DataCategory", "WebUrl", table)
    except Exception:
        pass
    return {"measure": f"{table}[{name}]", "dax": dax, "next": "color_by_measure(page, visual, measure=...)"}


@mcp.tool()
def style_slicer(page: str, visual: str, style: Optional[str] = None, single_select: Optional[bool] = None,
                 select_all: Optional[bool] = None, show_header: Optional[bool] = None, font_color: Optional[str] = None,
                 font_size: Optional[int] = None, background: Optional[str] = None, orientation: Optional[str] = None,
                 search: Optional[bool] = None) -> dict:
    """Slicer look and behaviour. style: list | dropdown | tile (buttons). orientation: vertical | horizontal."""
    p = _editable()
    b = p.backup("style-slicer")
    vp = p._visual_path(p.resolve_page(page), visual)
    d = read_json(vp)
    v = d["visual"]
    if v.get("visualType") != "slicer":
        raise RuntimeError(f"{visual} is a {v.get('visualType')}, not a slicer.")
    o = v.setdefault("objects", {})
    if style:
        mode = {"list": "Basic", "dropdown": "Dropdown", "tile": "Basic"}[style.lower()]
        _prop(o, "data")["mode"] = lit(mode)
        if style.lower() == "tile":
            _prop(o, "general")["orientation"] = lit(1.0)
        elif style.lower() == "list":
            _prop(o, "general")["orientation"] = lit(0.0)
    if orientation:
        _prop(o, "general")["orientation"] = lit(1.0 if orientation.lower().startswith("h") else 0.0)
    if single_select is not None:
        _prop(o, "selection")["singleSelect"] = lit(single_select)
    if select_all is not None:
        _prop(o, "selection")["selectAllCheckboxEnabled"] = lit(select_all)
    if show_header is not None:
        _prop(o, "header")["show"] = lit(show_header)
    if font_color or font_size:
        it = _prop(o, "items")
        if font_color:
            it["fontColor"] = solid(_hex(font_color))
        if font_size:
            it["textSize"] = lit(float(font_size))
    if background:
        _prop(o, "items")["background"] = solid(_hex(background))
    if search is not None:
        _prop(o, "general")["selfFilterEnabled"] = lit(search)
    write_json(vp, d)
    return _after_edit(p, b, {"visual": d.get("name"), "objects": list(o)})


def _register_resource(p: rpt.ReportProject, file_name: str, kind: str, data: bytes) -> None:
    res_dir = p.report_dir / "StaticResources" / "RegisteredResources"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / file_name).write_bytes(data)
    rj_path, rj = _report_json(p)
    pkgs = rj.setdefault("resourcePackages", [])
    reg = next((x for x in pkgs if x.get("name") == "RegisteredResources"), None)
    if reg is None:
        reg = {"name": "RegisteredResources", "type": "RegisteredResources", "items": []}
        pkgs.append(reg)
    reg["items"] = [i for i in reg.setdefault("items", []) if i.get("name") != file_name]
    reg["items"].append({"name": file_name, "path": file_name, "type": kind})
    write_json(rj_path, rj)


THEME_PRESETS = {
    "linkedin": {"dataColors": ["#0A66C2", "#057642", "#E7A33E", "#915907", "#8F5849", "#5E6B7A", "#B24020", "#378FE9"],
                 "background": "#FFFFFF", "foreground": "#191919", "tableAccent": "#0A66C2", "page": "#F3F2EF"},
    "navy": {"dataColors": ["#14213D", "#FCA311", "#2A9D8F", "#E76F51", "#457B9D", "#8D99AE", "#E9C46A", "#264653"],
             "background": "#FFFFFF", "foreground": "#14213D", "tableAccent": "#FCA311", "page": "#F3F4F7"},
    "dark": {"dataColors": ["#4CC9F0", "#F72585", "#B5179E", "#7209B7", "#4361EE", "#4895EF", "#3A0CA3", "#80FFDB"],
             "background": "#1E1E2E", "foreground": "#E6E6F0", "tableAccent": "#4CC9F0", "page": "#12121C"},
    "earth": {"dataColors": ["#606C38", "#283618", "#DDA15E", "#BC6C25", "#8A817C", "#A3B18A", "#588157", "#3A5A40"],
              "background": "#FEFAE0", "foreground": "#283618", "tableAccent": "#BC6C25", "page": "#FAF6E6"},
}


def _theme_doc(name: str, spec: dict) -> dict:
    doc = {"name": name, "dataColors": spec["dataColors"], "background": spec["background"],
           "foreground": spec["foreground"], "tableAccent": spec["tableAccent"],
           # every text class, so card and KPI values (callout) and table headers follow the theme too
           "textClasses": {k: {"color": spec["foreground"]} for k in ("title", "label", "callout", "header")}}
    doc["visualStyles"] = {
        "*": {"*": {"background": [{"show": True, "color": {"solid": {"color": spec["background"]}}, "transparency": 0}],
                    "title": [{"fontColor": {"solid": {"color": spec["foreground"]}}}]}},
        "page": {"*": {"background": [{"color": {"solid": {"color": spec.get("page", spec["background"])}}, "transparency": 0}],
                       "outspace": [{"color": {"solid": {"color": spec.get("page", spec["background"])}}}]}},
    }
    return doc


def _apply_theme_doc(p: rpt.ReportProject, doc: dict) -> str:
    fname = re.sub(r"[^A-Za-z0-9_-]+", "", doc.get("name", "Theme")) or "Theme"
    fname += ".json"
    _register_resource(p, fname, "CustomTheme", json.dumps(doc, indent=2).encode("utf-8"))
    rj_path, rj = _report_json(p)
    tc = rj.setdefault("themeCollection", {})
    ver = (tc.get("baseTheme") or {}).get("reportVersionAtImport") or {"visual": "2.11.0", "report": "3.4.0", "page": "2.3.1"}
    tc["customTheme"] = {"name": fname, "reportVersionAtImport": ver, "type": "RegisteredResources"}
    write_json(rj_path, rj)
    return fname


@mcp.tool()
def apply_theme(preset: Optional[str] = None, theme: Optional[dict] = None, name: Optional[str] = None,
                reset_overrides: bool = False) -> dict:
    """Apply a theme. preset: linkedin | navy | dark | earth, or theme = full theme JSON. Colours set on pages
    or visuals win over the theme and are listed in overrides; reset_overrides=True removes them (background
    images stay). Custom visuals may keep their own colours: check with a screenshot."""
    if theme:
        doc = dict(theme)
        doc.setdefault("name", name or "CustomTheme")
    elif preset:
        if preset.lower() not in THEME_PRESETS:
            raise ValueError(f"INVALID_ARGUMENT: preset must be one of {list(THEME_PRESETS)}")
        doc = _theme_doc(name or f"Bridge{preset.title()}", THEME_PRESETS[preset.lower()])
    else:
        raise ValueError("INVALID_ARGUMENT: Give preset or theme.")
    p = _editable()
    b = p.backup("apply-theme")
    applied = _apply_theme_doc(p, doc)
    over = _colour_overrides(p, remove=reset_overrides)
    out = {"theme": applied, "dataColors": doc.get("dataColors")}
    if over:
        out["overridesRemoved" if reset_overrides else "overrides"] = over[:40]
        if not reset_overrides:
            out["note"] = ("These explicit colours win over the theme (they can make text unreadable on the new "
                           "background). Run apply_theme again with reset_overrides=True to remove them.")
    custom = sorted({t for t in _visual_types(p) if t not in rpt.BUILTIN_TYPES})
    if custom:
        out["customVisuals"] = (f"{custom}: custom visuals may use their own colours; check them with a screenshot "
                                "after the theme change.")
    return _after_edit(p, b, out)


def _visual_types(p: rpt.ReportProject) -> set[str]:
    out = set()
    for vf in p.pages_dir.glob("*/visuals/*/visual.json"):
        t = read_json(vf).get("visual", {}).get("visualType")
        if t:
            out.add(t)
    return out


def _colour_overrides(p: rpt.ReportProject, remove: bool = False) -> list[str]:
    """Explicit colours on pages and visuals that hide the theme's. With remove=True they are taken out
    (background images and everything else stay)."""
    found = []
    for pid in p._pages_meta().get("pageOrder", []):
        pf = p.pages_dir / pid / "page.json"
        pj = read_json(pf)
        changed = False
        for key in ("background", "outspace"):
            for e in pj.get("objects", {}).get(key, []):
                if "color" in e.get("properties", {}):
                    found.append(f"page {p._page_display(pid)!r}: {key} colour")
                    if remove:
                        e["properties"].pop("color")
                        changed = True
        if changed:
            write_json(pf, pj)
        for vf in sorted((p.pages_dir / pid / "visuals").glob("*/visual.json")):
            d = read_json(vf)
            vco = d.get("visual", {}).get("visualContainerObjects", {})
            title = rpt._visual_title(d) or d.get("name")
            changed = False
            for key, prop in (("background", "color"), ("title", "fontColor")):
                for e in vco.get(key, []):
                    if prop in e.get("properties", {}):
                        found.append(f"visual {title!r} on {p._page_display(pid)!r}: {key} {prop}")
                        if remove:
                            e["properties"].pop(prop)
                            changed = True
            if changed:
                write_json(vf, d)
    return found


@mcp.tool()
def theme_from_image(image_path: str, name: str = "ImageTheme", apply: bool = True) -> dict:
    """Build a theme from the colours of an image (logo, brand sheet, screenshot) and optionally apply it."""
    from PIL import Image as PILImage
    img = PILImage.open(image_path).convert("RGB")
    img.thumbnail((240, 240))
    q = img.quantize(colors=16, method=PILImage.Quantize.MEDIANCUT)
    pal = q.getpalette()
    counts = sorted(q.getcolors(), reverse=True)
    cols = []
    for n, idx in counts:
        r, g, bb = pal[idx * 3: idx * 3 + 3]
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, bb / 255)
        cols.append({"hex": f"#{r:02X}{g:02X}{bb:02X}", "n": n, "l": l, "s": s, "h": h})
    light = [c for c in cols if c["l"] > 0.85]
    dark = [c for c in cols if c["l"] < 0.3]
    accents = sorted([c for c in cols if 0.2 <= c["l"] <= 0.8 and c["s"] > 0.25], key=lambda c: -(c["s"] * c["n"]))
    picked = []
    for c in accents:   # keep accents that differ in hue
        if all(min(abs(c["h"] - x["h"]), 1 - abs(c["h"] - x["h"])) > 0.04 or abs(c["l"] - x["l"]) > 0.2 for x in picked):
            picked.append(c)
    data = [c["hex"] for c in picked][:8]
    filler = THEME_PRESETS["navy"]["dataColors"]
    data += [c for c in filler if c not in data][: 8 - len(data)]
    spec = {"dataColors": data, "background": "#FFFFFF",
            "foreground": dark[0]["hex"] if dark else "#252423", "tableAccent": data[0],
            "page": light[0]["hex"] if light else "#F5F5F5"}
    doc = _theme_doc(name, spec)
    out = {"palette": spec}
    if apply:
        p = _editable()
        b = p.backup("theme-from-image")
        out = _after_edit(p, b, {"theme": _apply_theme_doc(p, doc), **out})
    else:
        out["theme"] = doc
    return out


@mcp.tool()
def set_page_background(page: str, color: Optional[str] = None, image_path: Optional[str] = None,
                        transparency: float = 0, scaling: str = "Fit", wallpaper: Optional[str] = None) -> dict:
    """Page background colour and/or image (scaling: Fit | Fill | Normal), and the wallpaper (outspace) colour."""
    p = _editable()
    b = p.backup("page-background")
    pid = p.resolve_page(page)
    pjp = p.pages_dir / pid / "page.json"
    pj = read_json(pjp)
    o = pj.setdefault("objects", {})
    bg = _prop(o, "background")
    if color:
        bg["color"] = solid(_hex(color))
    bg["transparency"] = lit(float(transparency))
    if image_path:
        src = Path(image_path)
        fname = re.sub(r"[^A-Za-z0-9_.-]+", "_", src.name)
        _register_resource(p, fname, "Image", src.read_bytes())
        bg["image"] = {"image": {"name": lit(fname),
                                 "url": {"expr": {"ResourcePackageItem": {"PackageName": "RegisteredResources", "PackageType": 1, "ItemName": fname}}},
                                 "scaling": lit(scaling)}}
    if wallpaper:
        _prop(o, "outspace")["color"] = solid(_hex(wallpaper))
    write_json(pjp, pj)
    return _after_edit(p, b, {"page": p._page_display(pid)})


@mcp.tool()
def set_number_format(field: str, format_string: str) -> dict:
    """Number format of a measure or column in the live model, e.g. field='Sales[Total Sales]',
    format_string='\\$#,0;(\\$#,0)' or '0.0%' or '#,0.0,,"M"'."""
    m = rpt.FIELD_RE.match(field)
    if not m:
        raise ValueError("field: 'Table[Name]'")
    table, name = m.group("table").strip(), m.group("name").strip()
    c = _conn()
    kind = "measure" if (table, name) in [(t, n) for t, n in tom.measure_names(c)] else "column"
    _snapshot("format")
    return tom.set_property(c, kind, name, "FormatString", format_string, table)


@mcp.tool()
def lint_image_measures(fix: bool = False) -> list[dict]:
    """Find measures that return images (SVG / data: URIs / http image links) and check their Data category is
    ImageUrl, which tables, matrices and new cards need to draw them. fix=True sets it."""
    c = _conn()
    out = []
    with c.model() as (_db, model):
        for t in model.Tables:
            for m in t.Measures:
                ex = str(m.Expression or "")
                if not re.search(r"data:image|<svg|\.(png|jpe?g|gif|svg)\b", ex, re.I):
                    continue
                cat = str(m.DataCategory or "")
                item = {"measure": f"{t.Name}[{m.Name}]", "dataCategory": cat or None, "ok": cat == "ImageUrl"}
                if "<svg" in ex and "data:image/svg+xml" not in ex:
                    item["warning"] = "SVG markup must be prefixed with \"data:image/svg+xml;utf8,\""
                    item["ok"] = False
                if fix and cat != "ImageUrl":
                    m.DataCategory = "ImageUrl"
                    item["fixed"] = True
                out.append(item)
        if fix and any(i.get("fixed") for i in out):
            _snapshot("image-lint")
            c.save(model)
    return out


# ================================================================ 6. model helpers

def _scalar(c: tom.Connection, dax: str) -> Any:
    r = c.query(f"EVALUATE ROW(\"v\", {dax})", max_rows=1)
    return r["rows"][0][0] if r["rows"] else None


@mcp.tool()
def suggest_relationships(min_overlap: float = 0.8) -> list[dict]:
    """Propose missing relationships between key columns (numbers, dates, id/key/code text) with the
    same name, one side unique. Pairs already joined through other tables can only be added inactive (marked).
    Nothing is created."""
    from .star import keyish
    c = _conn()
    info = tom.describe(c, include_expressions=False)
    rels = info.get("relationships", [])
    existing = {(r.get("fromTable"), r.get("fromColumn"), r.get("toTable"), r.get("toColumn")) for r in rels}
    existing |= {(a, bb, cc, dd) for (cc, dd, a, bb) in existing}
    links: dict[str, set] = {}
    for r in rels:
        if r.get("active"):
            links.setdefault(r["fromTable"], set()).add(r["toTable"])
            links.setdefault(r["toTable"], set()).add(r["fromTable"])

    def path(a: str, b: str) -> Optional[list[str]]:
        """Tables joined by active relationships from a to b, or None."""
        prev, todo = {a: None}, [a]
        while todo:
            cur = todo.pop(0)
            if cur == b:
                out = [b]
                while prev[out[-1]] is not None:
                    out.append(prev[out[-1]])
                return out[::-1]
            for n in links.get(cur, ()):
                if n not in prev:
                    prev[n] = cur
                    todo.append(n)
        return None

    cols = []
    for t in info.get("tables", []):
        for col in t.get("columns", []):
            cols.append((t["name"], col["name"], str(col.get("dataType", "")).lower()))

    def norm(n: str) -> str:
        return re.sub(r"[^a-z0-9]", "", n.lower()).removesuffix("key").removesuffix("id").removesuffix("code") or n.lower()

    out = []
    for i, (t1, c1, d1) in enumerate(cols):
        for t2, c2, d2 in cols[i + 1:]:
            if t1 == t2 or d1 != d2 or norm(c1) != norm(c2) or "date" in d1 and c1 != c2:
                continue
            if d1 == "string" and not (keyish(c1) or keyish(c2)):
                continue   # descriptive text (City, Name, Category): same values, but not a key
            if (t1, c1, t2, c2) in existing:
                continue
            try:
                q1, q2 = f"{tom.q(t1)}{tom.b(c1)}", f"{tom.q(t2)}{tom.b(c2)}"
                r = c.query("EVALUATE ROW("
                            f"\"d1\", DISTINCTCOUNTNOBLANK({q1}), \"n1\", COUNTROWS({tom.q(t1)}), "
                            f"\"d2\", DISTINCTCOUNTNOBLANK({q2}), \"n2\", COUNTROWS({tom.q(t2)}), "
                            f"\"in12\", COUNTROWS(INTERSECT(DISTINCT({q1}), DISTINCT({q2}))))", max_rows=1)
                d1n, n1, d2n, n2, inter = r["rows"][0]
            except Exception:
                continue
            if not inter:
                continue
            for (ft, fc, ff, ftn), (tt, tc, td, ttn) in (((t1, c1, d1n, n1), (t2, c2, d2n, n2)), ((t2, c2, d2n, n2), (t1, c1, d1n, n1))):
                if td == ttn and td:   # "to" side unique
                    coverage = inter / ff if ff else 0
                    if coverage >= min_overlap:
                        item = {"from_table": ft, "from_column": fc, "to_table": tt, "to_column": tc,
                                "cardinality": "one-to-one" if ff == ftn else "many-to-one",
                                "matchingValues": f"{coverage:.0%}", "active": True}
                        via = path(ft, tt)
                        if via:
                            item["active"] = False
                            item["note"] = (f"{ft} and {tt} are already joined ({' -> '.join(via)}): a second active "
                                            "path would be ambiguous. Create it with active=False and use "
                                            "USERELATIONSHIP in the measures that need it, or skip it.")
                        out.append(item)
                        break
    return out


@mcp.tool()
def create_date_table(name: str = "Date", start: Optional[str] = None, end: Optional[str] = None,
                      fiscal_year_start_month: int = 1, relate_to: Optional[list[str]] = None) -> dict:
    """Create a calculated date table (year, quarter, month, week, day, fiscal year, sort columns), mark it
    as the date table and relate it to relate_to=['Sales[OrderDate]']. start/end default to the model's
    earliest/latest dates (whole years)."""
    c = _conn()
    if not (start and end):
        info = tom.describe(c, include_expressions=False)
        dates = [f"{tom.q(t['name'])}{tom.b(col['name'])}" for t in info["tables"] if t["name"] != name
                 for col in t.get("columns", []) if str(col.get("dataType", "")).lower() in ("datetime", "date")]
        if not dates:
            raise RuntimeError("No date columns found; give start and end ('2024-01-01').")
        lo = "MINX({" + ", ".join(f"MIN({d})" for d in dates) + "}, [Value])"
        hi = "MAXX({" + ", ".join(f"MAX({d})" for d in dates) + "}, [Value])"
        s_expr, e_expr = f"DATE(YEAR({lo}), 1, 1)", f"DATE(YEAR({hi}), 12, 31)"
    else:
        s_expr, e_expr = (f"DATE({start[:4]}, {int(start[5:7])}, {int(start[8:10])})",
                          f"DATE({end[:4]}, {int(end[5:7])}, {int(end[8:10])})")
    fy = int(fiscal_year_start_month)
    fy_expr = "YEAR([Date])" if fy == 1 else f"YEAR([Date]) + IF(MONTH([Date]) >= {fy}, 1, 0)"
    dax = f"""ADDCOLUMNS(
    CALENDAR({s_expr}, {e_expr}),
    "Year", YEAR([Date]),
    "Quarter", "Q" & QUARTER([Date]),
    "Year Quarter", YEAR([Date]) & " Q" & QUARTER([Date]),
    "Month Number", MONTH([Date]),
    "Month", FORMAT([Date], "MMM"),
    "Month Name", FORMAT([Date], "MMMM"),
    "Year Month", FORMAT([Date], "YYYY-MM"),
    "Year Month Sort", YEAR([Date]) * 100 + MONTH([Date]),
    "Week", WEEKNUM([Date], 2),
    "Day", DAY([Date]),
    "Weekday", FORMAT([Date], "ddd"),
    "Weekday Number", WEEKDAY([Date], 2),
    "Fiscal Year", "FY" & {fy_expr},
    "Is Weekend", WEEKDAY([Date], 2) > 5
)"""
    _snapshot("date-table")
    tom.create_calculated_table(c, name, dax)
    tom.refresh_model(c, [name], "calculate")
    for col, sort in (("Month", "Month Number"), ("Month Name", "Month Number"), ("Year Month", "Year Month Sort"),
                      ("Weekday", "Weekday Number")):
        try:
            tom.set_property(c, "column", col, "SortByColumn", sort, name)
        except Exception as e:
            log.warning("sort-by %s: %s", col, e)
    with c.model() as (_db, model):   # mark as date table
        t = tom.find_table(model, name)
        t.DataCategory = "Time"
        for col in t.Columns:
            if str(col.Name) == "Date":
                col.IsKey = True
        c.save(model)
    rels = []
    for ref in relate_to or []:
        m = rpt.FIELD_RE.match(ref)
        if m:
            try:
                rels.append(tom.create_relationship(c, m.group("table").strip(), m.group("name").strip(), name, "Date"))
            except Exception as e:
                rels.append({"field": ref, "error": str(e)})
    return {"table": name, "markedAsDateTable": True, "relationships": rels}


TI_VARIANTS = {
    "YTD": "CALCULATE({m}, DATESYTD({d}))",
    "QTD": "CALCULATE({m}, DATESQTD({d}))",
    "MTD": "CALCULATE({m}, DATESMTD({d}))",
    "PY": "CALCULATE({m}, SAMEPERIODLASTYEAR({d}))",
    "PY YTD": "CALCULATE({m}, DATESYTD(SAMEPERIODLASTYEAR({d})))",
    "YoY": "VAR cur = {m} VAR prev = CALCULATE({m}, SAMEPERIODLASTYEAR({d})) RETURN IF(NOT ISBLANK(cur) && NOT ISBLANK(prev), cur - prev)",
    "YoY %": "VAR cur = {m} VAR prev = CALCULATE({m}, SAMEPERIODLASTYEAR({d})) RETURN DIVIDE(cur - prev, prev)",
    "Rolling 3M": "CALCULATE({m}, DATESINPERIOD({d}, MAX({d}), -3, MONTH))",
    "Rolling 12M": "CALCULATE({m}, DATESINPERIOD({d}, MAX({d}), -12, MONTH))",
}


@mcp.tool()
def add_time_intelligence(measure: str, date_column: str = "Date[Date]", variants: Optional[list[str]] = None,
                          display_folder: Optional[str] = None) -> dict:
    """Create time-intelligence versions of a measure: YTD, QTD, MTD, PY, PY YTD, YoY, YoY %, Rolling 3M, Rolling 12M.
    measure: 'Table[Measure]'. Needs a marked date table (create_date_table)."""
    m = rpt.FIELD_RE.match(measure)
    dm = rpt.FIELD_RE.match(date_column)
    if not (m and dm):
        raise ValueError("measure and date_column: 'Table[Name]'")
    table, mname = m.group("table").strip(), m.group("name").strip()
    d = f"{tom.q(dm.group('table').strip())}{tom.b(dm.group('name').strip())}"
    variants = variants or ["YTD", "PY", "YoY", "YoY %"]
    c = _conn()
    fmt = None
    with c.model() as (_db, model):
        try:
            fmt = str(tom.find_measure(model, mname, table).FormatString or "") or None
        except Exception:
            pass
    _snapshot("time-intelligence")
    made, errors = [], {}
    for v in variants:
        if v not in TI_VARIANTS:
            errors[v] = f"unknown; use {list(TI_VARIANTS)}"
            continue
        dax = TI_VARIANTS[v].format(m=tom.b(mname), d=d)
        new = f"{mname} {v}"
        try:
            tom.upsert_measure(c, table, new, dax, format_string="0.0%" if v.endswith("%") else fmt,
                               display_folder=display_folder or f"{mname} TI")
            made.append(f"{table}[{new}]")
        except Exception as e:
            errors[v] = str(e)
    return {"created": made, "errors": errors}


@mcp.tool()
def assert_dax(tests: list[dict]) -> dict:
    """DAX unit tests. Each test: {'name', 'expression': DAX scalar (or 'query': EVALUATE ... returning one value),
    'expected': value, 'tolerance': 0.001 (optional, relative for numbers)}. Returns pass/fail per test."""
    c = _conn()
    results, passed = [], 0
    for t in tests:
        name = t.get("name") or t.get("expression") or t.get("query")
        try:
            if t.get("query"):
                r = c.query(t["query"], max_rows=1)
                got = r["rows"][0][0] if r["rows"] else None
            else:
                got = _scalar(c, t["expression"])
            exp = t.get("expected")
            if isinstance(exp, (int, float)) and isinstance(got, (int, float)):
                tol = float(t.get("tolerance", 1e-9))
                ok = abs(got - exp) <= tol * max(1.0, abs(exp))
            else:
                ok = str(got) == str(exp) if exp is not None else got is None
            results.append({"test": name, "ok": ok, "expected": exp, "got": got})
        except Exception as e:
            ok = False
            results.append({"test": name, "ok": False, "error": str(e)})
        passed += ok
    return {"passed": passed, "failed": len(tests) - passed, "results": results}


@mcp.tool()
def profile_query(query: str, runs: int = 3, clear_cache: bool = True) -> dict:
    """Time a DAX query: one cold run (cache cleared) and warm runs. Returns ms per run and row count."""
    c = _conn()
    out = {"runs": []}
    if clear_cache:
        tom.clear_cache(c)
    for i in range(max(1, runs)):
        r = c.query(query, max_rows=5)
        out["runs"].append({"run": i + 1, "cold": clear_cache and i == 0, "ms": r.get("ms")})
        out["rowCount"] = r.get("rowCount")
    ms = [x["ms"] for x in out["runs"] if x["ms"] is not None]
    if ms:
        out["coldMs"] = ms[0] if clear_cache else None
        warm = ms[1:] if clear_cache else ms
        out["warmAvgMs"] = round(sum(warm) / len(warm), 1) if warm else None
    return out


@mcp.tool()
def document_model(path: Optional[str] = None) -> dict:
    """Write a Markdown description of the live model: tables, columns, measures with DAX and descriptions,
    relationships, roles, and Power Query. Default file: <project folder>/MODEL.md."""
    c = _conn()
    info = tom.describe(c, include_expressions=True)
    lines = [f"# Model: {c.label}", "", f"_Generated by PowerBI-Bridge on {time.strftime('%Y-%m-%d %H:%M')}_", ""]
    rels = info.get("relationships", [])
    lines += ["## Tables", ""]
    for t in info.get("tables", []):
        lines += [f"### {t['name']}", ""]
        if t.get("description"):
            lines += [t["description"], ""]
        cols = [col for col in t.get("columns", []) if not col["name"].startswith("RowNumber")]
        if cols:
            lines += ["| Column | Type | Notes |", "|---|---|---|"]
            for col in cols:
                notes = ", ".join(x for x in (
                    "hidden" if col.get("hidden") else "", "calculated" if col.get("expression") else "",
                    f"format {col['format']}" if col.get("format") else "",
                    f"sorted by {col['sortBy']}" if col.get("sortBy") else "") if x)
                lines.append(f"| {col['name']} | {col.get('dataType', '')} | {notes} |")
            lines.append("")
        for m in t.get("measures", []):
            meta = ", ".join(x for x in (m.get("format", ""), f"folder {m['folder']}" if m.get("folder") else "",
                                         "hidden" if m.get("hidden") else "") if x)
            lines += [f"**{m['name']}**" + (f" ({meta})" if meta else ""), "",
                      "```dax", str(m.get("expression", "")).strip(), "```", ""]
        for part in t.get("partitions", []):
            src = part.get("expression") or part.get("query") or json.dumps(part)
            lines += ["<details><summary>Source</summary>", "", "```", str(src).strip()[:4000], "```", "", "</details>", ""]
    if rels:
        lines += ["## Relationships", "", "| From | To | Cardinality | Filter | Active |", "|---|---|---|---|---|"]
        for r in rels:
            lines.append(f"| {r.get('fromTable')}[{r.get('fromColumn')}] | {r.get('toTable')}[{r.get('toColumn')}] | "
                         f"{r.get('cardinality', '')} | {r.get('crossFilter', '')} | {r.get('active', '')} |")
        lines.append("")
    if info.get("roles"):
        lines += ["## Roles", ""]
        for r in info["roles"]:
            lines.append(f"- **{r.get('name')}**: {json.dumps(r.get('filters', r.get('tablePermissions', {})))}")
        lines.append("")
    if path:
        target = Path(path)
    elif S.project:
        target = S.project.root / "MODEL.md"
    else:
        from .paths import DATA
        target = DATA / f"{c.label}-MODEL.md"
    target.write_text("\n".join(lines), encoding="utf-8")
    return {"file": str(target), "tables": len(info.get("tables", [])),
            "measures": sum(len(t.get("measures", [])) for t in info.get("tables", []))}


# ================================================================ 7. audits, mobile, diff, git

def _used_fields(p: rpt.ReportProject) -> set[tuple[str, str]]:
    from .quality import field_refs
    used = set()
    for pid in _page_ids(p, None):
        for vf in _visual_files(p, pid):
            used |= {(t, n) for t, n in field_refs(read_json(vf)) if n}
    return used


@mcp.tool()
def review_report(page: Optional[str] = None) -> dict:
    """Audit the report: layout, design (contrast, fonts, colours, grid), saved slicer selections, untitled
    visuals, crowded pages, broken field references, unused measures, image measures without ImageUrl, missing alt
    text, R/Python visuals (they retire in May 2027), measures without a description or number format."""
    from . import quality
    p = _project()
    r_packages = quality.r_custom_visuals(p)
    findings = []
    model_fields = rpt.read_model_fields(p.model_dir) if p.model_dir else {}
    for pid in _page_ids(p, page):
        disp = p._page_display(pid)
        files = _visual_files(p, pid)
        if len(files) > 15:
            findings.append({"page": disp, "severity": "warn", "issue": f"{len(files)} visuals: slow to load and busy; consider splitting"})
        for it in _layout_issues(p, pid):
            findings.append({"page": disp, "severity": "warn" if it["issue"] in ("overlap", "off-page") else "info", **it})
        from .design import design_findings
        findings += design_findings(p, pid)
        findings += quality.visual_findings(p, pid, r_packages)
        findings += quality.field_findings(p, pid, model_fields)
        for vf in files:
            d = read_json(vf)
            v = d.get("visual", {})
            vt = v.get("visualType")
            if vt and vt not in ("textbox", "shape", "image", "slicer", "actionButton", "basicShape", "card", "cardVisual") \
                    and not rpt._visual_title(d) and not d.get("parentGroupName"):
                findings.append({"page": disp, "severity": "info", "issue": "no title", "visual": d.get("name"), "type": vt})
    if not page:
        findings += quality.page_findings(p)
    st = _saved_state(p, page)
    for pg in st["pages"]:
        for s in pg["slicers"]:
            if s["selection"]:
                findings.append({"page": pg["page"], "severity": "warn", "issue": "slicer has a saved selection",
                                 "visual": s["title"], "detail": s["selection"]})
    if model_fields and not page:
        findings += quality.field_findings(p, None, model_fields)
        used = _used_fields(p)
        unused = [f"{t}[{n}]" for t, cols in model_fields.items() for n, i in cols.items()
                  if i["kind"] == "measure" and (t, n) not in used]
        if unused and not S.conn:   # a measure that another one uses is not unused
            all_dax = " ".join(m["expression"] for m in quality.file_measures(p.model_dir))
            unused = [u for u in unused if f"[{u.split('[', 1)[1]}" not in all_dax]
        elif unused:
            try:
                info = tom.describe(S.conn, include_expressions=True)
                all_dax = " ".join(str(m.get("expression", "")) for t in info["tables"] for m in t.get("measures", []))
                unused = [u for u in unused if f"[{u.split('[', 1)[1]}" not in all_dax]
            except Exception:
                pass
        if unused:
            findings.append({"severity": "info", "issue": "measures not used by any visual", "detail": unused[:40]})
    if S.conn:
        try:
            for i in lint_image_measures(False):
                if not i["ok"]:
                    findings.append({"severity": "warn", "issue": "image measure not categorised as ImageUrl", "detail": i})
        except Exception:
            pass
    if not page:
        measures, source = [], "model files"
        if S.conn and _conn_is(p):
            try:
                measures, source = tom.measure_info(S.conn), "open model"
            except Exception:
                pass
        if source == "model files" and p.model_dir:
            measures = quality.file_measures(p.model_dir)
        findings += quality.measure_findings(measures, source)
    sev = {"error": 0, "warn": 1, "info": 2}
    findings.sort(key=lambda f: sev.get(f["severity"], 3))
    return {"errors": sum(f["severity"] == "error" for f in findings), "warnings": sum(f["severity"] == "warn" for f in findings),
            "findings": findings}


@mcp.tool()
def check_copilot() -> dict:
    """Is the model ready for Copilot and other AI, which only see names and descriptions: missing or too long
    descriptions, unclear or repeated names, visible key columns, dates stored as text, tables without relationships.
    Reads the open report's model, else the saved files."""
    from . import copilot
    return copilot.check(*_model_source())


@mcp.tool()
def check_star_schema() -> dict:
    """Is the model a star schema (fact tables linked to the tables that describe them)? Sorts the tables into facts and
    dimensions and finds: links between facts, many-to-many and two-way links, snowflakes, descriptions repeated in fact
    tables, facts without a date table, unlinked tables and (report open) rows whose key has no match. Nothing is
    changed: ask the user before restructuring a model."""
    from . import star
    return star.check(*_model_source())


def _model_source() -> tuple[Any, Optional[Path]]:
    """(connection, None) when the project's report is open, else (None, its model folder)."""
    p = S.project
    if S.conn is None and any(i["port"] for i in desktop.list_instances()):
        _conn()
    if S.conn is not None and (p is None or _conn_is(p)):
        return _conn(), None
    p = _project()
    if not p.model_dir:
        raise RuntimeError("NOT_FOUND: this project has no semantic model of its own (it uses a published one).")
    return None, p.model_dir


MOBILE_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainerMobileState/2.3.0/schema.json"


@mcp.tool()
def generate_mobile_layout(page: str, width: int = 320, gap: int = 8, overwrite: bool = False) -> dict:
    """Create a page's phone layout: visuals stacked in reading order, cards/KPIs two per row.
    Visuals already placed are kept unless overwrite=True."""
    p = _editable()
    b = p.backup("mobile-layout")
    pid = p.resolve_page(page)
    items = []
    for vf in _visual_files(p, pid):
        d = read_json(vf)
        if d.get("parentGroupName"):
            continue
        vt = d.get("visual", {}).get("visualType", "")
        if vt in ("shape", "basicShape", "image") and not rpt._visual_title(d):
            continue   # decoration
        pos = d.get("position", {})
        items.append((pos.get("y", 0), pos.get("x", 0), vf, vt, pos))
    items.sort(key=lambda t: (round(t[0] / 40), t[1]))
    y, half, placed = 0.0, None, []
    small = {"card", "cardVisual", "kpi", "multiRowCard", "gauge"}
    for _, _, vf, vt, pos in items:
        mf = vf.parent / "mobile.json"
        if mf.is_file() and not overwrite:
            continue
        aspect = (pos.get("height", 100) / max(1.0, pos.get("width", 100)))
        if vt in small or "kpi" in vt.lower() or "card" in vt.lower():   # custom KPI/card visuals too
            w = (width - gap) / 2
            h = 110
            if half is None:
                x, half = 0.0, y
            else:
                x, y, half = w + gap, half, None
            rect = {"x": x, "y": y, "width": w, "height": h}
            if half is None:
                y = rect["y"] + h + gap
        else:
            if half is not None:
                y, half = y + 110 + gap, None
            h = 60 if vt in ("textbox",) else (90 if vt == "slicer" else max(180, min(420, width * aspect)))
            w = float(width)
            if vt == "actionButton":   # a button keeps its size
                w, h = min(w, float(pos.get("width", 40))), float(pos.get("height", 40))
            rect = {"x": 0.0, "y": y, "width": w, "height": float(h)}
            y += h + gap
        write_json(mf, {"$schema": MOBILE_SCHEMA, "position": {**{k: float(v) for k, v in rect.items()}, "z": 0.0,
                                                                  "tabOrder": float(len(placed))}})
        placed.append(vf.parent.name)
    return _after_edit(p, b, {"page": p._page_display(pid), "placed": len(placed), "height": y})


def _definition_map(root: Path) -> dict[str, str]:
    return {str(f.relative_to(root)).replace("\\", "/"): f.read_text(encoding="utf-8-sig")
            for f in root.rglob("*.json")}


def _describe_path(p: rpt.ReportProject, rel: str, doc_text: Optional[str]) -> str:
    parts = rel.split("/")
    label = rel
    try:
        if len(parts) >= 4 and parts[0] == "pages" and parts[2] == "visuals":
            label = f"{p._page_display(parts[1])} / visual {parts[3]}"
            if parts[-1] == "mobile.json":
                label += " (phone layout)"
            elif doc_text:
                d = json.loads(doc_text)
                label += f" ({rpt._visual_title(d) or d.get('visual', {}).get('visualType')})"
        elif len(parts) >= 2 and parts[0] == "pages" and parts[1] != "pages.json":
            label = f"page {p._page_display(parts[1])} ({parts[-1]})"
    except Exception:
        pass
    return label


def _json_diff(a: Any, b: Any, path: str = "", out: Optional[list] = None, limit: int = 12) -> list[str]:
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append(f"+ {path}/{k}")
            elif k not in b:
                out.append(f"- {path}/{k}")
            elif a[k] != b[k]:
                _json_diff(a[k], b[k], f"{path}/{k}", out, limit)
    elif a != b:
        sa, sb = json.dumps(a)[:80], json.dumps(b)[:80]
        out.append(f"~ {path}: {sa} -> {sb}")
    return out


@mcp.tool()
def diff_report(backup_id: Optional[str] = None, other_backup_id: Optional[str] = None) -> dict:
    """What changed in the report files: current state vs a backup (default: the newest backup), or between two
    backups. Lists added/removed/changed pages and visuals with the changed JSON paths."""
    p = _project()
    backups = p.list_backups()
    if not backups:
        raise RuntimeError("No backups yet.")
    old_id = backup_id or backups[0]
    old_root = p.backup_root / old_id / "definition"
    new_root = (p.backup_root / other_backup_id / "definition") if other_backup_id else p.definition
    a, bmap = _definition_map(old_root), _definition_map(new_root)
    added = [_describe_path(p, k, bmap[k]) for k in sorted(set(bmap) - set(a))]
    removed = [_describe_path(p, k, a[k]) for k in sorted(set(a) - set(bmap))]
    changed = []
    for k in sorted(set(a) & set(bmap)):
        if a[k] != bmap[k]:
            try:
                det = _json_diff(json.loads(a[k]), json.loads(bmap[k]))
            except Exception:
                det = ["(not JSON)"]
            changed.append({"file": _describe_path(p, k, bmap[k]), "changes": det})
    return {"from": old_id, "to": other_backup_id or "current", "added": added, "removed": removed, "changed": changed}


@mcp.tool()
def git_commit_project(message: str, init: bool = True) -> dict:
    """Commit the current project folder to Git (creates a repository with a .gitignore for Power BI caches if needed).
    Nothing is pushed."""
    p = _project()
    root = p.root
    git = shutil.which("git")
    if not git:
        raise RuntimeError("git is not installed.")

    def g(*args):
        from .proc import run
        r = run([git, *args], cwd=str(root), timeout=120)
        return r.returncode, (r.stdout + r.stderr).strip()

    # Only ever commit in a repository whose root IS the project folder. A project that merely sits inside a
    # bigger repository (e.g. a whole home folder under Git) must never get 'git add -A' run on that repository.
    code, top = g("rev-parse", "--show-toplevel")
    created = False
    same = code == 0 and Path(top).resolve() == root.resolve()
    if not same:
        if not init:
            raise RuntimeError(f"{root} is not the root of a Git repository"
                               + (f" (it is inside {top}, which this tool will not touch)." if code == 0 else "."))
        code, out = g("init")
        if code != 0:
            raise RuntimeError(out)
        created = True
        code, top = g("rev-parse", "--show-toplevel")
        if code != 0 or Path(top).resolve() != root.resolve():
            raise RuntimeError(f"Could not create a repository at {root}.")
    gi = root / ".gitignore"
    wanted = ["**/.pbi/localSettings.json", "**/.pbi/cache.abf", ".bridge_backups/", ".bridge_captures/",
              "**/node_modules/", "**/.tmp/", "**/webpack.statistics.*.html", ".pbi-bridge.lock"]
    have = gi.read_text(encoding="utf-8").splitlines() if gi.is_file() else []
    if any(w not in have for w in wanted):
        gi.write_text("\n".join(have + [w for w in wanted if w not in have]) + "\n", encoding="utf-8")
    g("add", "-A", "--", ".", ":(exclude).pbi-bridge.lock")
    code, out = g("commit", "-m", message)
    if code != 0 and "nothing to commit" in out:
        return {"committed": False, "note": "nothing to commit", "repo": str(root)}
    if code != 0:
        raise RuntimeError(out[-1500:])
    _, head = g("log", "-1", "--format=%h %s")
    return {"committed": True, "commit": head, "repo": str(root), "createdRepo": created}


@mcp.tool()
def publish_report(report: Optional[str] = None) -> Image:
    """Open Power BI Desktop's Publish dialog for the open report (you then pick the workspace there and sign in
    if asked). Returns a screenshot of the dialog. Nothing is uploaded until you confirm in Desktop."""
    desktop.click_ribbon(report or (S.conn.label if S.conn else None), ("Publish",), tab="Home")
    time.sleep(3)
    return Image(data=desktop.screenshot(report), format="png")
