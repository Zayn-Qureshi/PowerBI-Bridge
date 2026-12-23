"""PowerBI-Bridge test suite. Always works on a throwaway copy of a project, never on the original.

    .venv\\Scripts\\python.exe tests\\run_tests.py --part=1/3         # a third of them (run 1/3, 2/3 and 3/3 side by side)
    .venv\\Scripts\\python.exe tests\\run_tests.py                    # offline tests on tests/sample (Desktop not needed)
    .venv\\Scripts\\python.exe tests\\run_tests.py --live             # also open the copy in Power BI Desktop
    .venv\\Scripts\\python.exe tests\\run_tests.py <path to a .pbip>  # another project instead of the sample

The copy goes to a new temp folder; the run stops if that folder is inside a git repository, so nothing can be
committed or staged by accident. The copy is deleted at the end (keep it with --keep).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def test(name):
    def deco(fn):
        def run(*a):
            t = time.time()
            try:
                note = fn(*a) or ""
                RESULTS.append((name, True, f"{note} ({time.time() - t:.1f}s)"))
            except Exception as e:
                RESULTS.append((name, False, f"{type(e).__name__}: {e}"))
                traceback.print_exc()
        run.__name__ = fn.__name__
        return run
    return deco


def make_copy(pbip: Path) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="pbi-bridge-test-"))
    # The temp folder can sit inside a repository (e.g. a git repo at the user's home). Make the copy its own
    # repository root so no git command from the tests can ever reach a parent repository, then verify that.
    if shutil.which("git"):
        subprocess.run(["git", "init", "-q", str(tmp)], capture_output=True)
        top = subprocess.run(["git", "-C", str(tmp), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() != tmp.resolve():
            shutil.rmtree(tmp, ignore_errors=True)
            sys.exit(f"Refusing to run: could not isolate {tmp} from the git repository at {top.stdout.strip()}.")
    stem = pbip.stem
    for part in (f"{stem}.Report", f"{stem}.SemanticModel"):
        shutil.copytree(pbip.parent / part, tmp / part,
                        ignore=shutil.ignore_patterns("localSettings.json", ".bridge_*"))   # cache.abf = the data
    shutil.copy2(pbip, tmp / f"{stem}.pbip")
    # a different name, so Desktop never mixes the copy up with the original
    copy = tmp / "BridgeTestCopy.pbip"
    (tmp / f"{stem}.pbip").rename(copy)
    return copy


# ---------------------------------------------------------------- offline

@test("server loads: combined tools, every old tool routed once, argument checks, old names translated")
def t_tools():
    import inspect
    from pbi_bridge import tools
    from pbi_bridge.server import mcp
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert len(names) <= 30, len(names)
    for need in ("status", "doctor", "edit_report", "performance_audit", "visual", "page", "screenshot", "desktop"):
        assert need in names, need
    routed = [o for _, acts, _ in tools.GROUPS.values() for o in acts.values()]
    assert len(routed) == len(set(routed)) and set(routed) | set(tools.KEEP) == set(tools.ORIGINALS), "routes"
    # every action's parameters are on its combined tool
    for tool, (_, acts, _) in tools.GROUPS.items():
        params = inspect.signature(tools.COMBINED[tool]).parameters
        for old in acts.values():
            for n in inspect.signature(tools.ORIGINALS[old]).parameters:
                assert n in params, (tool, old, n)
    for args, expect in (({"action": "add"}, "needs ['page', 'visual_type', 'fields']"),
                         ({"action": "list", "page": "x", "title": "t"}, "does not take ['title']")):
        try:
            call("visual", args)
            raise AssertionError("no error")
        except Exception as e:
            assert "[BAD_ARGUMENTS]" in str(e) and expect in str(e), str(e)[:300]
    assert tools.modernize("{'tool': 'page', 'action': 'auto_layout'}") == "{'tool': 'page', 'action': 'auto_layout'}"
    assert tools.modernize("call list_visuals, then close_report(force=True) or set_project()") == \
        "call visual(action='list'), then desktop(action='close', force=True) or project(action='set')"
    size = len(json.dumps([t.model_dump(exclude_none=True) for t in __import__("asyncio").run(mcp.list_tools())]))
    return f"{len(names)} tools ({len(tools.ORIGINALS)} functions), {size} chars of tool descriptions"


@test("edit_report: new and old step formats, refuses non-edit actions, undo hint")
def t_edit_batch(copy: Path):
    call("project", {"action": "set", "pbip_path": str(copy)})
    try:
        call("edit_report", {"steps": [{"tool": "desktop", "action": "open"}]})
        raise AssertionError("desktop step accepted")
    except Exception as e:
        assert "Not report edits" in str(e), str(e)[:300]
    page = call_json("page", {"action": "list"})
    page = (page["pages"] if isinstance(page, dict) else page)[0]
    page = page.get("displayName") or page.get("name")
    out = call_json("edit_report", {"reopen": False, "steps": [
        {"tool": "visual", "action": "add_textbox", "args": {"page": page, "text": "new style", "y": 690, "height": 20}},
        {"tool": "add_textbox", "args": {"page": page, "text": "old style", "x": 700, "y": 690, "height": 20}}]})
    assert out["ok"] and len(out["steps"]) == 2, out
    assert out["undo"].startswith("backup(action='undo', point="), out["undo"]
    call("backup", {"action": "rollback", "backup_id": out["undo"].split("'")[-2]})
    return "2 steps, rolled back"


@test("errors carry a code and a next step")
def t_errors():
    from pbi_bridge import errors
    for msg, code in [("NOT_CONNECTED: x", "NOT_CONNECTED"), ("'R' is open in Power BI Desktop", "REPORT_OPEN"),
                      ("PROJECT_LOCKED: y", "PROJECT_LOCKED"), ("FILE_LOCKED: z", "FILE_LOCKED"),
                      ("f() got an unexpected keyword argument 'a'", "BAD_ARGUMENTS")]:
        out = errors.explain(RuntimeError(msg))
        assert out.startswith(f"[{code}]") and "Next step:" in out, out


@test("doctor runs")
def t_doctor():
    from pbi_bridge import doctor
    rep = doctor.run(quick=True)
    return f"overall={rep['overall']}"


@test("animation lint: templates clean, bad code flagged")
def t_lint(tmp: Path):
    from pbi_bridge import perf
    from pbi_bridge.templates import STYLE_LESS, VISUAL_TS
    for name, ts in VISUAL_TS.items():
        d = tmp / "lint" / name
        (d / "src").mkdir(parents=True)
        (d / "style").mkdir()
        (d / "src" / "visual.ts").write_text(ts, encoding="utf-8")
        (d / "style" / "visual.less").write_text(STYLE_LESS, encoding="utf-8")
        bad = [f for f in perf.lint_animation(d) if f["severity"] == "warn"]
        assert not bad, (name, bad)
    d = tmp / "lint" / "bad"
    (d / "src").mkdir(parents=True)
    (d / "src" / "visual.ts").write_text(
        "const loop = () => { draw(); requestAnimationFrame(loop); };\n"
        "setInterval(tick, 16);\nsel.attr('repeatCount', 'indefinite');\n"
        "d3.timer(e => { move(e); });\n", encoding="utf-8")
    issues = " | ".join(f["issue"] for f in perf.lint_animation(d))
    for word in ("setInterval", "requestAnimationFrame", "repeatCount", "d3.timer"):
        assert word in issues, (word, issues)


@test("design review + layout templates on the copy")
def t_design(copy: Path):
    from pbi_bridge import extra, server as s
    s.set_project(str(copy))
    r = extra.review_report()
    cats = {f.get("category") for f in r["findings"]}
    page = s.S.project._page_display(s.S.project._pages_meta()["pageOrder"][0])
    for tpl in ("dashboard", "focus"):
        out = s.auto_layout(page, template=tpl)
        assert out["ok"], out
        issues = extra.check_layout(page)[page]
        assert not [i for i in issues if i["issue"] in ("overlap", "off-page", "uneven-spacing")], (tpl, issues)
    return f"{len(r['findings'])} review findings, categories {sorted(c for c in cats if c)}"


@test("file IO: long paths, lock retries, project lock")
def t_io(tmp: Path, copy: Path):
    import psutil
    from pbi_bridge import report as rpt, server as s
    deep = tmp / ("a" * 70) / ("b" * 70) / ("c" * 70) / "d.json"
    rpt.write_json(deep, {"x": 1})
    assert rpt.read_json(deep) == {"x": 1}
    n = {"c": 0}

    def flaky():
        n["c"] += 1
        if n["c"] < 3:
            raise PermissionError("[WinError 32] in use")
        return 1
    assert rpt._retry_io(flaky, "f") == 1 and n["c"] == 3
    s.set_project(str(copy))
    lock = s._lock_path(s.S.project)
    other = psutil.Process(os.getpid()).parent().pid   # another running process holds the lock
    lock.write_text(json.dumps({"pid": other, "at": time.time()}))
    try:
        s._editable()
        raise AssertionError("lock not enforced")
    except RuntimeError as e:
        assert "PROJECT_LOCKED" in str(e)
    lock.write_text(json.dumps({"pid": other, "at": time.time() - 9999}))
    s._editable()   # stale: taken over
    s._release_lock()
    assert not lock.exists()


# ---------------------------------------------------------------- live (Power BI Desktop)

def call(name: str, args: dict):
    """Call a tool exactly as Claude does (argument validation, error codes, result conversion)."""
    import asyncio
    from pbi_bridge.server import mcp
    return asyncio.run(mcp.call_tool(name, args))


def call_json(name: str, args: dict):
    texts, _ = _texts_images(call(name, args))
    items = [json.loads(t) for t in texts]   # FastMCP sends a list as one text block per item
    return items[0] if len(items) == 1 else items


def _texts_images(result) -> tuple[list[str], int]:
    blocks = result[0] if isinstance(result, tuple) else result
    texts = [getattr(b, "text", "") for b in blocks if getattr(b, "type", "") == "text"]
    images = sum(1 for b in blocks if getattr(b, "type", "") == "image")
    return texts, images


@test("live: open, edit_report + screenshot, animation, screenshot speed, NOT_CONNECTED after close")
def t_live(copy: Path):
    from pbi_bridge import desktop, perf, server as s
    call("project", {"action": "set", "pbip_path": str(copy)})
    t = time.time()
    call("desktop", {"action": "open"})
    opened = time.time() - t
    page = s.S.project._page_display(s.S.project._pages_meta()["pageOrder"][0])
    t = time.time()
    texts, images = _texts_images(call("edit_report", {
        "steps": [{"tool": "visual", "action": "add_textbox", "args": {"page": page, "text": "test", "y": 690, "height": 24, "font_size": 9}}],
        "screenshot_page": page}))
    batch = time.time() - t
    assert images == 1, (texts, images)
    assert '"ok": true' in texts[0], texts
    assert "reloaded in the open Desktop" in texts[0], texts[0][:600]   # no close/reopen for a report edit
    m = perf.measure_animation(page, None, 4.0, slicer_test=False)
    assert not m["stillMovingAtEnd"], m
    dc = call_json("check_report", {"action": "data"})
    assert not dc["summary"].get("error") and not dc["summary"].get("mismatch"), dc["summary"]
    assert dc["screen"] and dc["screen"].startswith("compared with the screen"), dc["screen"]
    t = time.time()
    _, images = _texts_images(call("screenshot", {"page": page}))
    shot = time.time() - t
    assert images == 1 and shot < 10, shot
    visuals = call_json("visual", {"action": "list", "page": page})
    visuals = visuals if isinstance(visuals, list) else [visuals]
    first = next(v for v in visuals if v.get("type") not in ("textbox", "shape", "image"))
    for tool, args in (("screenshot", {"action": "visual", "page": page, "visual": first["name"]}),
                       ("screenshot", {"action": "window", "report": copy.stem}),
                       ("interact", {"action": "hover", "page": page, "visual": first["name"]})):
        texts, images = _texts_images(call(tool, args))
        assert images >= 1, (tool, args, texts[:1])
    gif = call_json("screenshot", {"action": "gif", "seconds": 1, "fps": 4, "reload_page": False})   # saved as a file
    assert gif["frames"] > 0 and Path(gif["gif"]).is_file(), gif
    desktop.close_report(copy.stem, save_first=False, force=True)
    try:
        call("run_dax_query", {"query": "EVALUATE {1}"})
        raise AssertionError("query worked after Desktop closed")
    except Exception as e:
        assert "[NOT_CONNECTED]" in str(e), str(e)[:200]
    return (f"open {opened:.0f}s, edit (reload) with screenshot {batch:.0f}s, page settles after "
            f"{m['endsAfterS']}s, data check {dc['summary']}, screenshot {shot:.1f}s")


def _close_copy(copy: Path) -> None:
    from pbi_bridge import desktop
    if desktop.is_open(copy.stem):
        desktop.close_report(copy.stem, save_first=False, force=True)


@test("new: number parsing, filter translation, undo timeline, --version, multi-path app config")
def t_new(tmp: Path, copy: Path):
    import pbi_bridge.server  # noqa: F401  (registers every tool first)
    from pbi_bridge import datacheck as dc, report as rpt, register as reg
    # numbers as Desktop shows them, with the shown precision as tolerance
    assert dc._close("387,933", 387933.4) and not dc._close("387,933", 387000)
    assert dc._close("1M", 1487101.46) and not dc._close("2M", 1487101.46)
    assert dc._close("96.9%", 0.9688) and dc._close("(1,234)", -1234) and dc.parse_shown("West") is None
    flt = {"Version": 2, "From": [{"Name": "r", "Entity": "Region", "Type": 0}], "Where": [{"Condition": {"Not": {
        "Expression": {"In": {"Expressions": [{"Column": {"Expression": {"SourceRef": {"Source": "r"}},
                                                          "Property": "Region"}}],
                              "Values": [[{"Literal": {"Value": "'West'"}}]]}}}}}]}
    text, d = dc.filter_dax(flt)[0]
    assert text == 'NOT (Region[Region] IN {"West"})', text
    assert "NOT ('Region'[Region] IN {\"West\"})" in d, d
    cmpf = {"From": [{"Name": "s", "Entity": "Sales"}], "Where": [{"Condition": {"Comparison": {
        "ComparisonKind": 2, "Left": {"Column": {"Expression": {"SourceRef": {"Source": "s"}}, "Property": "Qty"}},
        "Right": {"Literal": {"Value": "5L"}}}}}]}
    assert ">= 5" in dc.filter_dax(cmpf)[0][1]
    try:
        dc.filter_dax({"From": [], "Where": [{"Condition": {"TopN": {}}}]})
        raise AssertionError("TopN should be untranslatable")
    except dc.Untranslatable:
        pass
    # undo timeline: report + model backups, restore both
    p = rpt.ReportProject(str(copy))
    before = (p.model_dir / "definition" / "model.tmdl").read_text(encoding="utf-8")
    b1 = p.backup("t-both", model=True)
    (p.model_dir / "definition" / "model.tmdl").write_text(before + "\n// changed by test\n", encoding="utf-8")
    vis = next(p.pages_dir.glob("*/visuals/*/visual.json"))
    keep = vis.read_text(encoding="utf-8")
    vis.unlink()
    tl = p.timeline()
    assert tl and tl[-1]["id"] == b1 and tl[-1]["kind"] == "both", tl[-1:]
    p.restore_model_definition(p.backup_root / b1 / "model")
    p.restore_report_definition(b1)
    assert (p.model_dir / "definition" / "model.tmdl").read_text(encoding="utf-8") == before
    assert vis.read_text(encoding="utf-8") == keep
    # --version
    r = subprocess.run([sys.executable, str(ROOT / "run_server.py"), "--version"], capture_output=True, text=True,
                       timeout=60)
    assert r.stdout.startswith("PowerBI-Bridge "), r.stdout + r.stderr
    # an app with two possible config files: both written, old env setting dropped, other servers kept
    a, b = tmp / "home" / "config" / "mcp.json", tmp / "home" / "antigravity" / "mcp.json"
    for x in (a, b):
        x.parent.mkdir(parents=True)
    a.write_text(json.dumps({"mcpServers": {"other": {"command": "x"},
                                            reg.KEY: {"command": "old", "env": {"PBI_BRIDGE_TOOLS": "all"}}}}))
    b.write_text(json.dumps({"mcpServers": {}}))
    add, remove = reg._multi_json_client([a, b], "mcpServers", reg.KEY)
    add({"command": "new.exe", "args": [], "env": {"PBI_BRIDGE_TOOLS": "all"}})
    for x in (a, b):
        e = json.loads(x.read_text())["mcpServers"]
        assert e[reg.KEY]["command"] == "new.exe" and "env" not in e[reg.KEY], e
    assert "other" in json.loads(a.read_text())["mcpServers"]
    remove()
    assert reg.KEY not in json.loads(a.read_text())["mcpServers"] and reg.KEY not in json.loads(b.read_text())["mcpServers"]
    json.loads(reg.mcp_json())
    return f"{len(tl)} timeline points"


@test("scenario fixes: bad input refused, failed edits leave nothing, backups keep images, renames reach visuals")
def t_fixes(tmp: Path, copy: Path):
    from pbi_bridge import errors, report as rpt, server as s
    from pbi_bridge.design import design_findings, layout_page

    def fails(tool: str, args: dict, *want: str) -> str:
        try:
            call(tool, args)
        except Exception as e:   # noqa: BLE001
            for w in want:
                assert w in str(e), (tool, w, str(e)[:400])
            return str(e)
        raise AssertionError(f"{tool} {args} was accepted")

    call("project", {"action": "set", "pbip_path": str(copy)})
    p = s.S.project
    pid = p._pages_meta()["pageOrder"][0]
    page = p._page_display(pid)
    pj = p.pages_dir / pid / "page.json"

    def undo_state():
        return sorted(p.list_backups()), len(p.timeline())

    # colours
    assert rpt.hex_color("#abc") == "#AABBCC" and rpt.hex_color("1f77b4") == "#1F77B4"
    # every visual type of Desktop's own theme is known (else valid visuals would be refused)
    theme = json.loads((ROOT / "tests" / "base_theme_CY26SU07.json").read_text(encoding="utf-8-sig"))
    missing = set(theme["visualStyles"]) - {"*", "page", "group"} - rpt.BUILTIN_TYPES
    assert not missing, missing
    # page background: the colour changes, the background image stays; a bad colour changes nothing
    d = rpt.read_json(pj)
    img = {"image": {"name": rpt.lit("bg.png"), "url": {"expr": {"ResourcePackageItem": {
        "PackageName": "RegisteredResources", "PackageType": 1, "ItemName": "bg.png"}}}}}
    d.setdefault("objects", {})["background"] = [{"properties": {**img, "transparency": rpt.lit(20.0)}}]
    rpt.write_json(pj, d)
    res = p.report_dir / "StaticResources" / "RegisteredResources" / "bg.png"
    res.parent.mkdir(parents=True, exist_ok=True)
    res.write_bytes(b"PNG-1")
    before = undo_state()
    fails("page", {"action": "update", "page": page, "background_color": "reddish"}, "[INVALID_ARGUMENT]")
    assert undo_state() == before, "a refused edit left an undo point"
    call("page", {"action": "update", "page": page, "background_color": "#112233"})
    props = rpt.read_json(pj)["objects"]["background"][0]["properties"]
    assert "image" in props and props["transparency"] == rpt.lit(20.0), props
    assert "#112233" in json.dumps(props["color"]), props
    # backups keep resource files: an undo brings a deleted image back and removes one added since
    b = p.backup("t-res")
    res.unlink()
    extra_file = res.parent / "later.png"
    extra_file.write_bytes(b"x")
    p.restore_report_definition(b)
    assert res.read_bytes() == b"PNG-1" and not extra_file.exists()
    res.write_bytes(b"PNG-2")
    p.rollback(b)
    assert res.read_bytes() == b"PNG-1"
    p.drop_backup(b)
    assert b not in p.list_backups() and all(e["id"] != b for e in p.timeline())
    # pages: no duplicate names
    fails("page", {"action": "add", "display_name": page.upper()}, "[NAME_CONFLICT]")
    # visuals: unknown field / type refused, nothing left behind
    before = undo_state()
    n_vis = len(list((p.pages_dir / pid / "visuals").glob("*/visual.json")))
    fails("visual", {"action": "add", "page": page, "visual_type": "clusteredColumnChart",
                     "fields": {"Category": ["Sales[Prodcut]"], "Y": ["Sales[Total Sales]"]}},
          "[NOT_FOUND]", "Did you mean", "Product")
    fails("visual", {"action": "add", "page": page, "visual_type": "barChartt", "fields": {}},
          "[INVALID_ARGUMENT]", "barChart")
    assert undo_state() == before, "a failed edit left an undo point"
    assert len(list((p.pages_dir / pid / "visuals").glob("*/visual.json"))) == n_vis
    # placement without a position stays on the page, even when the page is full
    pw, ph = p._page_size(pid)
    for _ in range(6):
        r = call_json("visual", {"action": "add", "page": page, "visual_type": "CLUSTEREDCOLUMNCHART",
                                 "width": 600, "height": 400,
                                 "fields": {"Category": ["Sales[Product]"], "Y": ["Sales[Total Sales]"]}})
        v = rpt.read_json(p._visual_path(pid, r["visual"]))
        pos = v["position"]
        assert v["visual"]["visualType"] == "clusteredColumnChart"
        assert pos["x"] >= 0 and pos["y"] >= 0 and pos["x"] + pos["width"] <= pw and pos["y"] + pos["height"] <= ph, pos
    # filters: value types follow the column
    fails("filter", {"action": "add", "scope": "page", "page": page, "field": "Sales[Amount]", "operator": ">",
                     "value": "abc"}, "[INVALID_ARGUMENT]", "number")
    fails("filter", {"action": "add", "scope": "page", "page": page, "field": "Sales[Regoin]", "values": ["West"]},
          "[NOT_FOUND]")
    r = call_json("filter", {"action": "add", "scope": "page", "page": page, "field": "Sales[Amount]",
                             "operator": ">=", "value": "100"})
    flt = next(f for f in rpt.read_json(pj)["filterConfig"]["filters"] if f["name"] == r["filter"])
    assert flt["filter"]["Where"][0]["Condition"]["Comparison"]["Right"] == {"Literal": {"Value": "100L"}}, flt
    # renames never touch look-alike names: a measure 'Total Sales PY', a table 'Big Sales'
    look = p.pages_dir / pid / "visuals" / "lookalike" / "visual.json"
    def proj(ent, kind, prop):
        return {"field": {kind: {"Expression": {"SourceRef": {"Entity": ent}}, "Property": prop}},
                "queryRef": f"{ent}.{prop}", "nativeQueryRef": prop}
    rpt.write_json(look, {"name": "lookalike", "position": {"x": 0, "y": 0, "width": 10, "height": 10},
                          "visual": {"visualType": "tableEx", "query": {"queryState": {"Values": {"projections": [
                              proj("Sales", "Measure", "Total Sales PY"), proj("Big Sales", "Column", "Amount"),
                              proj("Customers", "Column", "Region")]}}}}})
    keep_look = look.read_text(encoding="utf-8")
    p.rename_references("measure", "Sales", "Total Sales", "Revenue")
    assert look.read_text(encoding="utf-8") == keep_look, "measure rename touched 'Total Sales PY'"
    p.rename_references("column", "Sales", "Region", "Area")
    assert look.read_text(encoding="utf-8") == keep_look, "column rename touched Customers[Region]"
    p.rename_references("table", "Sales", "Sales", "Orders")
    t = look.read_text(encoding="utf-8")
    assert "Big Sales.Amount" in t and "Big Orders" not in t and "Orders.Total Sales PY" in t, t
    p.rename_references("table", "Orders", "Orders", "Sales")
    p.rename_references("column", "Sales", "Area", "Region")
    p.rename_references("measure", "Sales", "Revenue", "Total Sales")
    assert look.read_text(encoding="utf-8") == keep_look
    shutil.rmtree(look.parent)
    # renames reach visuals, filters and sorts
    used = p.rename_references("measure", "Sales", "Total Sales", "Revenue")
    txt = " ".join((p.definition / f).read_text(encoding="utf-8") for f in used)
    assert used and '"Revenue"' in txt and "Sales.Revenue" in txt and "Total Sales" not in txt, used
    p.rename_references("measure", "Sales", "Revenue", "Total Sales")
    used = p.rename_references("column", "Sales", "Amount", "Value")
    assert any("page.json" in f for f in used), used   # the filter above
    assert not p.rename_references("column", "Sales", "Amount", "Value", write=False)
    p.rename_references("column", "Sales", "Value", "Amount")
    used = p.rename_references("table", "Sales", "Sales", "Orders")
    allj = " ".join(f.read_text(encoding="utf-8") for f in p.definition.rglob("*.json"))
    assert '"Entity": "Sales"' not in allj and "Orders.Product" in allj, used
    p.rename_references("table", "Orders", "Orders", "Sales")
    # text that doesn't fit its box
    para = [{"textRuns": [{"value": "Sales overview", "textStyle": {"fontSize": "20pt", "fontWeight": "bold"}}]}]
    assert rpt.ReportProject.textbox_fit_warning(para, 600, 40) and not rpt.ReportProject.textbox_fit_warning(para, 600, 60)
    r = call_json("visual", {"action": "add_textbox", "page": page, "text": "Sales overview", "x": 10, "y": 650,
                             "height": 40, "font_size": 20})
    assert r.get("warnings") and "cut" in r["warnings"][0], r
    assert any(f["issue"] == "text box text is cut off" for f in design_findings(p, pid))
    # edit_report: a failed step changes nothing; all_or_nothing undoes the whole batch
    before = undo_state()
    out = call_json("edit_report", {"reopen": False, "steps": [
        {"tool": "page", "action": "add", "args": {"display_name": "Batch A"}},
        {"tool": "visual", "action": "add", "args": {"page": "Batch A", "visual_type": "card",
                                                       "fields": {"Values": ["Sales[Nope]"]}}}]})
    assert not out["ok"] and out["steps"][0]["ok"] and not out["steps"][1]["ok"], out
    assert "[NOT_FOUND]" in out["steps"][1]["error"] and "list_visuals" not in out["steps"][1]["error"]
    names = [p._page_display(x) for x in p._pages_meta()["pageOrder"]]
    assert "Batch A" in names
    pages_before = list(p._pages_meta()["pageOrder"])
    backups_before = sorted(p.list_backups())
    out = call_json("edit_report", {"reopen": False, "all_or_nothing": True, "steps": [
        {"tool": "page", "action": "add", "args": {"display_name": "Batch B"}},
        {"tool": "page", "action": "add", "args": {"display_name": "Batch B"}}]})
    assert out.get("undone") and list(p._pages_meta()["pageOrder"]) == pages_before, out
    leftover = set(p.list_backups()) - set(backups_before)
    assert all("add-page" not in x for x in leftover), leftover   # failed/undone steps leave no undo points
    # layout: cards keep their height, a list slicer is not squeezed into the 56 px bar, tables get rows
    lay = layout_page(p, page, "dashboard")
    assert "placed" in lay and "warnings" in lay
    for it in lay["placed"]:
        if it["visual"] and "slicer" in str(it["visual"]).lower():
            assert it["height"] > 56, it
    # a crowded page (4 cards, one of them tall; a horizontal list slicer and a dropdown; 3 charts; a table):
    # both templates keep every visual on the page and give the table room for rows
    res = p.make_resolver()
    crowd = p.add_page("Crowded")
    for i in range(4):
        vid, _ = p.add_visual(crowd, "card", {"Values": ["Sales[Total Sales]"]}, res, x=20 + i * 300, y=100,
                              width=280, height=260 if i == 3 else 100)
    hs, _ = p.add_visual(crowd, "slicer", {"Values": ["Sales[Region]"]}, res, x=560, y=16, width=500, height=52)
    hd = rpt.read_json(p._visual_path(crowd, hs))
    hd["visual"].setdefault("objects", {})["general"] = [
        {"properties": {"orientation": {"expr": {"Literal": {"Value": "1D"}}}}}]
    rpt.write_json(p._visual_path(crowd, hs), hd)
    p.add_visual(crowd, "slicer", {"Values": ["Sales[Product]"]}, res, x=1080, y=16, width=180, height=52,
                 slicer_mode="Dropdown")
    for i in range(3):
        p.add_visual(crowd, "clusteredColumnChart", {"Category": ["Sales[Region]"], "Y": ["Sales[Total Sales]"]},
                     res, x=20 + i * 420, y=400, width=400, height=200)
    p.add_visual(crowd, "tableEx", {"Values": ["Sales[Region]", "Sales[Total Sales]"]}, res, x=20, y=620,
                 width=600, height=90)
    pw, ph = p._page_size(crowd)
    for tpl in ("dashboard", "focus"):
        lay = layout_page(p, crowd, tpl)
        assert len(lay["placed"]) == 10, (tpl, lay)
        for it in lay["placed"]:
            assert it["x"] >= 0 and it["y"] >= 0 and it["x"] + it["width"] <= pw and it["y"] + it["height"] <= ph, (tpl, it)
            if it["visual"] in ("tableEx",) or "table" in str(it["visual"]).lower():
                assert it["height"] >= 200, (tpl, it)
        boxes = [(it["x"], it["y"], it["x"] + it["width"], it["y"] + it["height"]) for it in lay["placed"]]
        for i, a1 in enumerate(boxes):   # no two visuals overlap
            for b1 in boxes[i + 1:]:
                assert a1[2] <= b1[0] or b1[2] <= a1[0] or a1[3] <= b1[1] or b1[3] <= a1[1], (tpl, a1, b1)
    if True:
        dash = layout_page(p, crowd, "dashboard")["placed"]
        tall = [it for it in dash if it["height"] >= 200 and str(it["visual"]).lower() == "card"]
        assert tall, dash   # the tall card got a chart-sized cell, not a 104 px slot
    # error codes for what used to be a bare [ERROR]
    for msg, code in [("Failed to save modifications to the server. Error returned: 'The 'Quantity' measure cannot "
                       "be created because a column with the same name already exists.", "NAME_CONFLICT"),
                      ("There are ambiguous paths between 'Sales' and 'Region'", "AMBIGUOUS_PATH"),
                      ("Either the user does not have permission to access the referenced mining model", "BAD_QUERY"),
                      ("No item 'Atlantis' in that slicer.", "NOT_FOUND"),
                      ("preset must be one of ['dark']", "INVALID_ARGUMENT"),
                      ("MdxScript(Model) (1, 23) Calculation error in measure 'Sales'[x]", "DAX_ERROR"),
                      ("Sales has no partition.", "NOT_FOUND")]:
        assert errors.explain(RuntimeError(msg)).startswith(f"[{code}]"), (msg, errors.explain(RuntimeError(msg)))
    assert "visual(action='list')" in errors.explain(RuntimeError("Visual not found: x"))
    fails("run_dax_query", {"query": "SELECT * FROM Sales"}, "[BAD_QUERY]")
    # no lock file is left in the project after a tool call (success or failure)
    assert not s._lock_path(p).exists(), "lock left behind"
    return "colour, background, backups, pages, visuals, placement, filters, renames, text fit, batches, errors"


@test("no hangs: server answers during a slow call, stuck call given up, model calls still work, clean-up runs")
def t_lane(tmp: Path, copy: Path):
    import asyncio
    import threading
    from mcp.server.fastmcp import FastMCP
    from pbi_bridge import errors, lane
    release = threading.Event()
    started, ended = [], []
    m = FastMCP("lane-test")

    @m.tool()
    def slow(action: str = "") -> str:
        release.wait(60)
        return "slow done"

    @m.tool()
    def quick() -> str:
        return "quick done"

    @m.tool()
    def status() -> str:
        return "status answers"

    @m.tool()
    def run_dax_query(query: str = "") -> str:
        return "model answers"
    errors.wrap_tools(m, on_start=lambda: started.append(1), on_end=lambda: ended.append(1))
    old = dict(lane.DEADLINES)
    lane.DEADLINES.update({"slow": 6, "quick": 10})

    def text(r):
        blocks = r[0] if isinstance(r, tuple) else r
        return " ".join(getattr(b, "text", "") for b in blocks)

    async def scenario():
        t0 = time.time()
        slow_call = asyncio.ensure_future(m.call_tool("slow", {"action": "x"}))
        await asyncio.sleep(0.3)
        assert "status answers" in text(await m.call_tool("status", {})), "status did not answer"
        model = asyncio.ensure_future(m.call_tool("run_dax_query", {"query": "q"}))   # waits its turn...
        queued = asyncio.ensure_future(m.call_tool("quick", {}))
        during = time.time() - t0
        try:
            await slow_call
            raise AssertionError("the stuck call was not given up")
        except Exception as e:
            assert "[DESKTOP_UNRESPONSIVE]" in str(e) and "slow(x)" in str(e), str(e)
        gave_up = time.time() - t0
        try:
            await queued
            raise AssertionError("a call queued behind the stuck one ran")
        except Exception as e:
            assert "[DESKTOP_BUSY]" in str(e), str(e)
        assert "model answers" in text(await model), "queued model call refused"   # ...then runs beside it
        return during, gave_up

    try:
        during, gave_up = asyncio.run(scenario())
        assert during < 2, f"the server was blocked for {during:.1f} s by a slow call"
        assert 5.5 < gave_up < 9, gave_up
        assert ended == [], "clean-up ran while the stuck call may still be working"

        def call(name, args=None):
            return text(asyncio.run(m.call_tool(name, args or {})))
        try:
            call("quick")
            raise AssertionError("a new call ran while the stuck one was still working")
        except Exception as e:
            assert "[DESKTOP_BUSY]" in str(e) and "still work" in str(e), str(e)
        assert "model answers" in call("run_dax_query", {"query": "q"}), "model calls refused while stuck"
        assert "status answers" in call("status")
        assert started == [1] and ended == [], (started, ended)   # only the slow call ran hooks; beside calls none
        release.set()
        for _ in range(50):
            if lane.stuck() is None:
                break
            time.sleep(0.1)
        assert lane.stuck() is None and ended == [1], ended            # its own clean-up ran when it ended
        assert "quick done" in call("quick") and ended == [1, 1]
        # deadline counts from the start of the call, not while it waits its turn
        lane.DEADLINES["quick"] = 5
        release.clear()

        async def in_line():
            a = asyncio.ensure_future(m.call_tool("slow", {"action": "y"}))
            await asyncio.sleep(0.2)
            b = asyncio.ensure_future(m.call_tool("quick", {}))
            await asyncio.sleep(4.5)
            release.set()
            return text(await a), text(await b)
        lane.DEADLINES["slow"] = 30
        ra, rb = asyncio.run(in_line())
        assert "slow done" in ra and "quick done" in rb, (ra, rb)
        # the client cancels a hung call: the lane must still give it up at its deadline, and a call that was
        # cancelled while waiting its turn must never run
        release.clear()
        lane.DEADLINES.update({"slow": 6, "quick": 10})
        n_started = len(started)

        async def cancelled():
            a = asyncio.ensure_future(m.call_tool("slow", {"action": "z"}))
            await asyncio.sleep(0.3)
            b = asyncio.ensure_future(m.call_tool("quick", {}))   # waits its turn...
            await asyncio.sleep(0.3)
            b.cancel()                                             # ...and is cancelled before it starts
            a.cancel()                                             # the client gives up on the hung call
            for t in (a, b):
                try:
                    await t
                except BaseException:
                    pass
            t0 = time.time()
            try:
                await m.call_tool("quick", {})
                raise AssertionError("a call ran while the hung (cancelled) call was still running")
            except Exception as e:
                assert "[DESKTOP_BUSY]" in str(e), str(e)
            return time.time() - t0
        waited = asyncio.run(cancelled())
        assert waited < 8, f"the next call waited {waited:.1f} s behind a cancelled hung call"
        assert lane.stuck() is not None and len(started) == n_started + 1, (lane.stuck(), started)
        release.set()
        for _ in range(50):
            if lane.stuck() is None:
                break
            time.sleep(0.1)
        time.sleep(0.3)
        assert lane.stuck() is None and len(started) == n_started + 1, "the cancelled queued call ran later"
    finally:
        release.set()
        lane.DEADLINES.clear()
        lane.DEADLINES.update(old)
    from pbi_bridge import compat
    assert lane.deadline_for("desktop", {"action": "refresh"}) is None
    assert lane.deadline_for("screenshot", {"action": "gif", "seconds": 30}) == 210
    assert lane.deadline_for("visual", {"action": "add"}) == 420
    assert lane.allowed_while_stuck("table", {"action": "calculated"})
    assert not lane.allowed_while_stuck("table", {"action": "import"})
    assert not lane.allowed_while_stuck("visual", {"action": "add"})
    # version awareness
    assert compat.clean_version("2.156.951.0 (26.07)+c9381f8e") == "2.156.951.0"
    assert compat.version_tuple("2.157.0.0") > compat.version_tuple("2.156.951.0")
    assert compat.assess(compat.TESTED_DESKTOP, {})["status"] == "ok"
    newer = compat.assess("9.0.0.0", {})
    assert newer["status"] == "warn" and "--compat-check" in newer["message"], newer
    assert compat.assess("9.0.0.0", {"desktop": "9.0.0.0", "passed": True})["status"] == "ok"
    assert "FAILED" in compat.assess("9.0.0.0", {"desktop": "9.0.0.0", "passed": False})["message"]
    assert compat.assess("1.0.0.0", {})["status"] == "ok"
    assert (compat.sample_dir() / "Sample.pbip").is_file()
    # Desktop's Recent list: deleted test copies are removed, everything else is kept as Desktop wrote it
    import html as _html
    import json as _json
    import zipfile
    from pbi_bridge import desktop
    real = tmp / "real.pbip"
    real.write_text("{}", encoding="utf-8")
    entries = [{"filePath": str(real), "id": "1", "lastAccessedDate": "/Date(1797757691900)/", "pinned": False},
               {"filePath": str(tmp / "pbi-bridge-compat-x" / "A.pbip"), "id": "2",
                "lastAccessedDate": "/Date(1797757691901)/", "pinned": False},
               {"filePath": str(tmp / "pbi-bridge-compat-y" / "B.pbip"), "id": "3",
                "lastAccessedDate": "/Date(1797757691902)/", "pinned": True},
               {"filePath": str(tmp / "users-own-moved" / "C.pbix"), "id": "4",
                "lastAccessedDate": "/Date(1797757691903)/", "pinned": False}]
    xml = ('<?xml version="1.0" encoding="utf-8"?><UISettingsConfig><Entries><Entry Type="Other" Value="l0" />'
           f'<Entry Type="FileHistory" Value="s{desktop._history_value(entries)}" /></Entries></UISettingsConfig>')
    fake = tmp / "User.zip"
    with zipfile.ZipFile(fake, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("UserInterface/Settings.xml", b"\xef\xbb\xbf" + xml.encode("utf-8"))
        z.writestr("Credentials/Credentials.bin", b"\x00secret\x01")
    old_zips, old_procs = desktop._user_settings_zips, desktop._desktop_procs
    desktop._user_settings_zips = lambda: [fake]
    try:
        desktop._desktop_procs = lambda: ["running"]
        assert desktop.forget_recent(gone_like=["pbi-bridge-compat-"]) == [], "changed the list while Desktop runs"
        desktop._desktop_procs = lambda: []
        gone = desktop.forget_recent(gone_like=["pbi-bridge-compat-"])
        assert gone == [str(tmp / "pbi-bridge-compat-x" / "A.pbip")], gone
        with zipfile.ZipFile(fake) as z:
            assert z.read("Credentials/Credentials.bin") == b"\x00secret\x01"
            text = z.read("UserInterface/Settings.xml")
        assert text.startswith(b"\xef\xbb\xbf") and b'<Entry Type="Other" Value="l0" />' in text
        left = _json.loads(_html.unescape(text.decode("utf-8-sig").split('Value="s')[1].split('" />')[0]))
        assert [e["id"] for e in left] == ["1", "3", "4"], left            # pinned and other missing files kept
        assert "\\/Date(1797757691900)\\/" in text.decode("utf-8-sig")    # Desktop's own date format
    finally:
        desktop._user_settings_zips, desktop._desktop_procs = old_zips, old_procs
    assert compat.newer_schemas(copy.parent / f"{copy.stem}.Report" / "definition") == []
    return f"status answered in {during:.1f} s during a slow call; given up after {gave_up:.1f} s"


@test("screenshots from Desktop's own snapshots: settle per visual at any scale, sizing, fallback")
def t_snapshot(tmp: Path):
    from PIL import Image as PILImage, ImageDraw
    from pbi_bridge import desktop

    # a page 1280x720 rendered at 2x: visual A settles after 3 frames, visual B moves forever
    n = {"i": 0}

    def frame():
        n["i"] += 1
        img = PILImage.new("RGB", (2560, 1440), "white")
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, 2 * min(n["i"], 3) * 100, 200), fill="blue")            # A: 0..600 x 0..100 (page units)
        d.rectangle((1400, 800 + (n["i"] % 2) * 200, 1600, 1000 + (n["i"] % 2) * 200), fill="red")  # B moves
        return img
    boxes = [{"rect": (0, 0, 600, 100), "label": "A"}, {"rect": (640, 360, 1000, 700), "label": "B"}]
    img, st = desktop.wait_settled((0, 0, 1280, 720), -12345, boxes, timeout=6, interval=0.01, grace=0.3,
                                   grab=frame)
    assert img.size == (2560, 1440) and st["stillMoving"] == ["B"] and not st["settled"], st

    # sizing: Desktop's first frame is measured, then the scale is set (1 to 3) for about the wanted width
    calls = []
    keep = desktop.snapshot
    try:
        desktop.snapshot = lambda pid, page, region, scale: (calls.append(scale),
                                                             PILImage.new("RGB", (int(400 * scale), 200)))[1]
        grab = desktop.snapshot_source(1, "p", (0, 0, 1280, 720), 1000)
        assert grab().width == 1000 and calls == [1.0, 2.5], calls          # the measuring frame is not reused
        grab = desktop.snapshot_source(1, "p", (0, 0, 1280, 720), 300)
        assert grab().width == 400 and calls[-1] == 1.0                    # never below 1: the first frame is used
    finally:
        desktop.snapshot = keep

    # minimized or no bridge: snapshot refuses at once, so the tools fall back to a window capture
    try:
        desktop.snapshot(-1, "p")
        raise AssertionError("snapshot of a missing Desktop should fail")
    except desktop.DesktopError:
        pass


def fails(tool: str, args: dict) -> str:
    try:
        r = call(tool, args)
    except Exception as e:
        return str(e)
    raise AssertionError(f"{tool}({args}) should have been refused: {str(r)[:200]}")


@test("a report edit that breaks Microsoft's format is undone; problems from before never block an edit")
def t_schema_undo(tmp: Path, copy: Path):
    import json
    import shutil
    from pbi_bridge import report as rpt, server as s

    root = tmp / "schema"
    shutil.copytree(copy.parent, root, ignore=shutil.ignore_patterns(".bridge_backups", "schema", ".git"))
    call("project", {"action": "set", "pbip_path": str(root / copy.name)})
    p = s.S.project
    page = p._page_display(p._pages_meta()["pageOrder"][0])
    snap = lambda: {f.relative_to(p.definition).as_posix(): f.read_bytes() for f in p.definition.rglob("*") if f.is_file()}  # noqa: E731
    vis = call_json("visual", {"action": "list", "page": page})
    name = next(v["name"] for v in vis if v["type"] not in ("textbox", "slicer"))
    good = p.get_visual_json(page, name)
    bad = json.loads(json.dumps(good))
    bad["position"]["x"] = "left"

    was, points = snap(), p.list_backups()
    err = fails("visual", {"action": "set_json", "page": page, "visual": name, "visual_json": bad})
    assert "[SCHEMA_INVALID]" in err and "position/x" in err and "undone" in err, err
    assert snap() == was and p.list_backups() == points, "a refused edit must leave nothing behind"

    # in a batch: the bad step is undone, the good one stays
    r = call_json("edit_report", {"stop_on_error": False, "reopen": False, "steps": [
        {"tool": "visual", "action": "set_json", "args": {"page": page, "visual": name, "visual_json": bad}},
        {"tool": "page", "action": "add", "args": {"display_name": "Kept"}}]})
    assert [x["ok"] for x in r["steps"]] == [False, True] and "SCHEMA_INVALID" in r["steps"][0]["error"], r
    assert p.get_visual_json(page, name) == good and "Kept" in str(p.summary())

    # a problem that was there before does not block other edits, nor a copy of that page; a second one does
    vf = next(p.definition.rglob(f"{name}/visual.json"))
    vf.write_text(json.dumps(bad), encoding="utf-8")
    r = call_json("visual", {"action": "move", "page": page, "visual": name, "y": 40})
    assert r["ok"], r
    r = call_json("page", {"action": "duplicate", "page": page, "new_display_name": "Copy"})
    assert r["ok"], r
    worse = json.loads(vf.read_text(encoding="utf-8"))
    worse["position"]["height"] = "tall"
    err = fails("visual", {"action": "set_json", "page": page, "visual": name, "visual_json": worse})
    assert "[SCHEMA_INVALID]" in err, err

    # offline: the edit goes through and says the check was skipped
    keep = rpt._load_schema, dict(rpt._VALIDATORS), rpt._NO_FETCH_UNTIL
    def offline(*a, **k):
        raise OSError("no network")
    try:
        rpt._load_schema = offline
        rpt._VALIDATORS.clear()
        r = call_json("page", {"action": "add", "display_name": "Offline"})
        assert r["ok"] and "skipped" in r["schemaCheck"], r
    finally:
        rpt._load_schema, rpt._NO_FETCH_UNTIL = keep[0], keep[2]
        rpt._VALIDATORS.clear()
    call("project", {"action": "set", "pbip_path": str(copy)})


class _El:
    """A stand-in for a Desktop UI element."""

    def __init__(self, kind="Group", name="", cls="", aid="", box=(0, 0, 10, 10), kids=(), **state):
        from types import SimpleNamespace as NS
        self.element_info = NS(control_type=kind, name=name, class_name=cls, automation_id=aid)
        self.box, self.kids, self.up, self.log = box, list(kids), None, []
        self.on, self.visible, self.enabled, self.takes, self.acts = False, True, True, True, None
        self.__dict__.update(state)
        for k in self.kids:
            k.up = self

    def children(self): return self.kids
    def descendants(self, control_type=None):
        out = [x for k in self.kids for x in (k, *k.descendants())]
        return [x for x in out if control_type in (None, x.element_info.control_type)]
    def parent(self): return self.up
    def window_text(self): return self.element_info.name
    def is_visible(self): return self.visible
    def is_enabled(self): return self.enabled
    def rectangle(self):
        from types import SimpleNamespace as NS
        left, top, w, h = self.box
        return NS(left=left, top=top, right=left + w, bottom=top + h, width=lambda: w, height=lambda: h)
    def is_selected(self):
        if self.on is None:
            raise RuntimeError("no selection pattern")
        return self.on
    def _use(self, how):
        self.log.append(how)
        if self.takes is False or how == "invoke" and "hasMenu" in self.element_info.class_name:
            from pywinauto.uia_defines import NoPatternInterfaceError
            raise NoPatternInterfaceError()
        if isinstance(self.takes, list) and self.takes:
            raise self.takes.pop()
        if self.acts:
            self.acts(self)
    def select(self): self._use("select")
    def invoke(self): self._use("invoke")
    def expand(self): self._use("expand")
    def collapse(self): self._use("collapse")
    def click_input(self): self._use("click")
    @property
    def iface_toggle(self):
        from types import SimpleNamespace as NS
        if self.element_info.control_type != "CheckBox":
            raise RuntimeError("no toggle pattern")
        return NS(CurrentToggleState=int(self.on), Toggle=lambda: self._use("toggle"))


@test("backup ways: pages, ribbon buttons and slicers are still found when Desktop's screen parts change")
def t_backup_ways(tmp: Path):
    import contextlib
    from types import SimpleNamespace as NS
    import pywinauto
    from pbi_bridge import desktop as d, errors

    clock = [0.0]
    fake_time = NS(time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    patches = [(d, "time", fake_time), (d, "find_instance", lambda r=None: {"hwnd": 1, "pid": 2, "report": "R"}),
               (d, "_show_without_focus", lambda h: None), (d, "_focus", lambda h: None),
               (d, "keep_user_focus", lambda *a: contextlib.nullcontext()), (d, "_step", lambda s: None)]
    keep = [(o, n, getattr(o, n)) for o, n, _ in patches] + [(d, "_report_view", d._report_view), (pywinauto, "Application", pywinauto.Application)]

    def raises(fn, *want):
        try:
            fn()
        except d.DesktopError as e:
            assert all(w in str(e) for w in want), e
            return str(e)
        raise AssertionError("should have failed")
    try:
        for o, n, v in patches:
            setattr(o, n, v)

        # --- pages: a report whose pages are named like Desktop's own tabs
        def report(names, cls="section thumbnail-container", strip="carouselScrollPane", moves=True):
            def go(tab):
                if moves:
                    for t in tabs:
                        t.on = t is tab
            tabs = [_El("TabItem", n, cls, box=(100 * i, 900, 90, 50), acts=go) for i, n in enumerate(names)]
            tabs[0].on = True
            ribbon = [_El("TabItem", n, "ms-Button", n.lower(), (100 * i, 50, 90, 40), on=n == "Home") for i, n in enumerate(("Home", "View"))]
            panes = [_El("TabItem", n, box=(1400, 250, 40, 40), on=True) for n in ("Theme", "Table view")]
            rv = _El(kids=[_El("Tab", kids=ribbon), _El(kids=panes), _El("Tab", cls=strip, kids=reversed(tabs)),
                           _El(cls="visualContainerHost", box=(80, 200, 1200, 690))])
            d._RV_CACHE.clear(), d._TAB_CACHE.clear()
            d._RV_CACHE[1] = rv
            d._report_view = lambda win: rv
            return tabs
        shown = lambda tabs: [t.element_info.name for t in tabs if t.on]   # noqa: E731
        for signs in ({}, {"cls": "new"}, {"cls": "new", "strip": "new"}):   # by class, by strip, by place on screen
            tabs = report(["Overview", "Home", "Theme", "Table view"], **signs)
            for n in ("Home", "Theme", "Table view", "Overview"):
                assert d.goto_page("R", n) and shown(tabs) == [n], (signs, n, shown(tabs))
        assert d.goto_page("R", "Overview") and len(tabs[0].log) == 1, "a showing page must not be clicked again"
        tabs = report(["Overview", "Verkauf\u00a0(2)", "Same", "Same"])
        assert d.goto_page("R", "Verkauf (2)") and tabs[1].on
        assert d.goto_page("R", "Same", place=(3, 4)) and tabs[3].on and not tabs[2].on
        assert d.goto_page("R", "Renamed", place=(1, 4)) and tabs[1].on
        err = raises(lambda: d.goto_page("R", "Nope", place=(1, 9)), "PAGE_NOT_SHOWN", "Overview")
        assert errors.explain(d.DesktopError(err)).startswith("[PAGE_NOT_SHOWN]")
        report(["Overview", "Stuck"], moves=False)
        raises(lambda: d.goto_page("R", "Stuck"), "did not switch")
        tabs = report(["Overview", "Other"])   # Desktop stopped saying which tab is selected
        for t in tabs:
            t.on, t.acts = None, None
        assert d.goto_page("R", "Other") and tabs[1].log == ["select"]

        # --- ribbon
        def ribbon(*buttons):
            win = _El(kids=[_El("TabItem", "Start", aid="home"), *buttons])
            app = NS(connect=lambda **k: NS(window=lambda **k: win))
            pywinauto.Application = lambda **k: app
        def split(name, x, **k):
            return [_El("Button", name, "splitButtonContainer-257", box=(x, 105, 70, 60), takes=False, **k),
                    _El("Button", name, "splitPrimaryButton root", box=(x, 105, 48, 60), **k)]
        press = lambda n: d.click_ribbon("R", (n,))   # noqa: E731
        hidden, real = split("Refresh", 200, visible=False), split("Refresh", 200)
        ribbon(*hidden, *real)
        press("Refresh")
        assert real[1].log == ["invoke"] and not real[0].log and not hidden[1].log, "pressed the wrapper or a hidden view"
        new = _El("Button", "?", aid="insertVisual", box=(400, 105, 60, 60))
        data, refresh = split("Daten", 100), split("Neu laden", 200)
        others = _El(kids=[*split("Daten", 97), *split("Neu laden", 182)])   # another view's hidden ribbon
        ribbon(others, _El(kids=[*data, *refresh, _El(kids=[new])]))
        press("Refresh")
        assert refresh[1].log == ["invoke"] and not data[1].log
        ribbon(*data, new)   # not the expected two split buttons: never guess
        raises(lambda: press("Refresh"), "Could not find")
        pub = _El("Button", "Ver\u200b\u00f6ffentlichen", enabled=False)
        ribbon(pub)
        raises(lambda: press("Publish"), "greyed out")
        item = _El("MenuItem", "Publish", visible=False)
        more = _El("Button", cls="ms-Button--hasMenu", aid="RibbonOverflowMenu-overflow", acts=lambda e: setattr(item, "visible", True))
        ribbon(more, item)
        press("Publish")
        assert more.log == ["invoke", "expand"] and item.log == ["invoke"]
        redrawn = _El("Button", "Publish", takes=[OSError("element is gone")])   # the ribbon was being redrawn
        ribbon(redrawn)
        press("Publish")
        assert redrawn.log == ["invoke", "invoke"]

        # --- slicers
        def slicer(on=()):
            def flip(e):
                e.on = not e.on
            return [_El("CheckBox", n, "slicerItemContainer", on=n in on, acts=flip) for n in ("East", "West")]
        its = slicer()
        assert d.slicer_items(_El(kids=its)) == its and d.slicer_items(_El(kids=[_El("ListItem", "East")]))
        before = d.items_on(its)
        its[0].on = True   # the click worked
        assert d.confirm_item(lambda: its, before, "East") == {"east": True, "west": False} and not its[0].log
        its = slicer()   # the click missed: pressed without the mouse
        assert d.confirm_item(lambda: its, d.items_on(its), "East")["east"] and its[0].log == ["toggle"]
        its = slicer()   # with Ctrl that would drop other selections: say so instead
        raises(lambda: d.confirm_item(lambda: its, d.items_on(its), "East", ctrl=True), "SLICER_NOT_SET")
        its = slicer(on=("East",))   # already the only one selected (a single-select slicer keeps it)
        assert d.confirm_item(lambda: its, d.items_on(its), "East")["east"] and not its[0].log
        assert d.confirm_item(lambda: [], None, "East") is None   # nothing to read: not an error
    finally:
        for o, n, v in keep:
            setattr(o, n, v)
        d._RV_CACHE.clear(), d._TAB_CACHE.clear()


@test("review: alt text, R/Python visuals, measures without description or number format")
def t_quality(tmp: Path, copy: Path):
    import datetime
    import shutil
    from pbi_bridge import quality as q, server as s

    root = tmp / "quality"
    shutil.copytree(copy.parent, root, ignore=shutil.ignore_patterns(".bridge_backups", "schema", "quality", ".git"))
    call("project", {"action": "set", "pbip_path": str(root / copy.name)})
    p = s.S.project
    call("page", {"action": "add", "display_name": "Q"})
    pid = p.resolve_page("Q")

    def put(name, vtype, alt=None, title=None, **more):
        vco = {}
        if alt is not None:
            vco["general"] = [{"properties": {"altText": alt}}]
        if title:
            vco["title"] = [{"properties": {"text": rpt_lit(title)}}]
        doc = {"$schema": p.schemas()["visual"], "name": name, "position": {"x": 0, "y": 0, "z": 0, "width": 100, "height": 100},
               "visual": {"visualType": vtype, **({"visualContainerObjects": vco} if vco else {})}, **more}
        f = p.pages_dir / pid / "visuals" / name / "visual.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(doc), encoding="utf-8")
    from pbi_bridge.report import lit as rpt_lit
    fx = {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": "Sales"}}, "Property": "Alt"}}}
    for a in (("bare", "lineChart", None, "Bare"), ("empty", "barChart", rpt_lit(" "), "Empty"), ("ok", "card", rpt_lit("It's fine")),
              ("fx", "card", fx), ("long", "card", rpt_lit("x" * 251), "Long"), ("deco", "shape"), ("logo", "image"),
              ("photo", "image", None, "Photo"), ("py", "pythonVisual", rpt_lit("a"), "Py"), ("rv", "myR", rpt_lit("a"), "RV")):
        put(*a)
    put("hid", "lineChart", None, "Hidden", isHidden=True)
    for name, mapping in (("myR", {"scriptResult": {}}), ("plain", {"categorical": {}})):
        f = p.report_dir / "CustomVisuals" / name / "resources" / f"{name}.pbiviz.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"capabilities": {"dataViewMappings": [mapping]}}), encoding="utf-8")
    assert q.r_custom_visuals(p) == {"myR"}
    by = {f["issue"].split(" ", 1)[1][:14] if f["issue"][0].isdigit() else "long": f
          for f in q.visual_findings(p, pid, today=datetime.date(2027, 4, 30))}
    assert by["visual(s) with"]["detail"] == ["Bare", "Empty", "Photo"], by
    assert by["long"]["detail"] == ["Long: 251 characters"], by
    assert sorted(by["R or Python vi"]["detail"]) == ["Py: Python visual", "RV: custom visual that uses R"], by
    assert by["R or Python vi"]["severity"] == "warn"
    assert "error" in {f["severity"] for f in q.visual_findings(p, pid, today=datetime.date(2027, 5, 1))}

    # the fix: set, quote, replace, remove; the rest of the visual stays
    fmt = lambda **a: call_json("format_visual", {"action": "format", "page": "Q", "visual": "bare", **a})   # noqa: E731
    was = p.get_visual_json("Q", "bare")
    assert fmt(alt_text="Sales by month; the \"best\" is Q4's peak")["ok"]
    assert q.alt_text(p.get_visual_json("Q", "bare")) == "Sales by month; the \"best\" is Q4's peak"
    assert fmt(alt_text="")["ok"] and p.get_visual_json("Q", "bare") == was
    assert "[INVALID_ARGUMENT]" in fails("format_visual", {"action": "format", "page": "Q", "visual": "bare", "alt_text": "x" * 251})
    r = call_json("visual", {"action": "add", "page": "Q", "visual_type": "pythonVisual", "fields": {}})
    assert "May 2027" in str(r["warnings"]), r

    # measures, from the model files
    tmdl = ("table 'My Sales'\n\n\t/// Net sales\n\t/// in euro\n\tmeasure 'It''s Net' = SUM(S[A])\n\t\tformatString: #,0\n\n"
            "\tmeasure Raw = SUM(S[A]) // says \"hi\"\n\t\tlineageTag: 1\n\n\tmeasure Label =\n\t\t\tVAR x = 1\n\t\t\tRETURN \"a\" & x\n"
            "\t\tdisplayFolder: F\n\n\tmeasure Fenced = ```\n\t\t\tmeasure Fake = 1\n\t\tformatString: no\n\t\t\t```\n\t\tisHidden\n\n"
            "\tmeasure Dyn = 1\n\t\tformatStringDefinition =\n\t\t\t\tIF(TRUE(), \"0\")\n\n\t/// a column\n\tcolumn C\n\t\tformatString: 0\n\n"
            "\tmeasure After = COUNTROWS(S)\n")
    ms = {m["name"]: m for m in q._tmdl_measures(tmdl)}
    assert list(ms) == ["It's Net", "Raw", "Label", "Fenced", "Dyn", "After"], list(ms)
    assert ms["It's Net"]["description"] == "Net sales\nin euro" and ms["It's Net"]["table"] == "My Sales"
    assert [n for n, m in ms.items() if m["format"]] == ["It's Net", "Dyn"] and ms["Fenced"]["hidden"]
    assert not ms["After"]["description"], "a column's description went to the next measure"
    found = q.measure_findings(list(ms.values()), "model files")
    assert found[0]["issue"].startswith("4 of 5 ") and found[1]["detail"] == ["My Sales[Raw]", "My Sales[After]"], found
    for m in ms.values():
        m["dataType"] = "String" if m["name"] == "Raw" else "Double"   # the open model knows the type
    assert q.measure_findings(list(ms.values()), "open model")[1]["detail"] == ["My Sales[Label]", "My Sales[After]"]
    issues = str(call_json("check_report", {"action": "review"}))
    assert "without alt text" in issues and "no description" in issues and "'source': 'model files'" in issues
    call("project", {"action": "set", "pbip_path": str(copy)})


@test("tooltip and drillthrough pages: made, linked, copied, renamed, deleted, reviewed; mistakes change nothing")
def t_pages(tmp: Path, copy: Path):
    import shutil
    from pbi_bridge import extra, server as s
    from pbi_bridge.report import lit, read_json as rj, visual_link, write_json

    root = tmp / "pages"
    shutil.copytree(Path(__file__).parent / "sample", root)   # a fresh one: other tests add pages to the copy
    call("project", {"action": "set", "pbip_path": str(root / "Sample.pbip")})
    p = s.S.project
    page = lambda n: rj(p.pages_dir / p.resolve_page(n) / "page.json")   # noqa: E731
    nav = lambda: [f for f in extra.review_report()["findings"] if f.get("category") == "navigation"]   # noqa: E731
    files = lambda: {f: f.read_bytes() for f in p.definition.rglob("*") if f.is_file()}   # noqa: E731
    first = p._page_display(p._pages_meta()["pageOrder"][0])
    chart = next(v["name"] for v in p.list_visuals(first) if "Chart" in v["type"])
    before_chart = p.get_visual_json(first, chart)
    assert nav() == []
    others = lambda: [(f.get("page"), f["issue"], str(f.get("visual"))) for f in extra.review_report()["findings"]]   # noqa: E731
    found_before = others()

    # everything in one batch: page, its visual, the link
    r = call_json("edit_report", {"steps": [
        {"tool": "page", "action": "tooltip", "args": {"page": "Tip"}},
        {"tool": "visual", "action": "add", "args": {"page": "Tip", "visual_type": "card", "fields": {"Values": ["Sales[Total Sales]"]}}},
        {"tool": "format_visual", "args": {"page": first, "visual": chart, "tooltip_page": "Tip"}},
        {"tool": "page", "action": "drillthrough", "args": {"page": "Details", "fields": ["Sales[Region]"], "keep_filters": False}}]})
    assert r["ok"] and all(x["ok"] for x in r["steps" if "steps" in r else "results"]), r
    tip, det = page("Tip"), page("Details")
    assert (tip["type"], tip["pageBinding"]["type"], tip["width"], tip["height"], tip["displayOption"], tip["visibility"]) == \
        ("Tooltip", "Tooltip", 320, 240, "ActualSize", "HiddenInViewMode") and "filterConfig" not in tip, tip
    flt, par = det["filterConfig"]["filters"][0], det["pageBinding"]["parameters"][0]
    assert det["type"] == "Drillthrough" and flt["howCreated"] == "Drillthrough" and "filter" not in flt
    assert par["boundFilter"] == flt["name"] and par["fieldExpr"] == flt["field"] and det["pageBinding"]["acceptsFilterContext"] == "None"
    card = p.list_visuals("Tip")[0]
    assert "300" in json.dumps(card) and "220" in json.dumps(card), f"the first visual fills the small page: {card}"
    link = p.get_visual_json(first, chart)["visual"]["visualContainerObjects"]["visualTooltip"][0]["properties"]
    assert link == {"show": lit(True), "type": lit("Canvas"), "section": lit(p.resolve_page("Tip"))}
    back = p.back_button(p.resolve_page("Details"))
    assert visual_link(rj(back))["type"] == "Back" and rj(back)["visual"]["objects"]["icon"][0]["properties"]["shapeType"] == lit("back")
    assert nav() == [] and p.validate(True)["ok"], (nav(), p.validate(True))
    assert [x.get("type") for x in call_json("page", {"action": "list"})["pages"]].count("Tooltip") == 1

    extra_findings = [f for f in others() if f not in found_before]
    assert not [f for f in extra_findings if f[0] == "Details"], extra_findings   # an empty page with its button
    # a batch is one undo point, however long; a step that fails half-way is undone without one
    had, files_now = p.list_backups(), files()
    move = lambda i: {"tool": "visual", "action": "move", "args": {"page": "Tip", "visual": card["name"], "x": i % 9, "y": 10}}   # noqa: E731
    r = call_json("edit_report", {"steps": [move(i) for i in range(45)]})
    now = p.list_backups()
    assert r["ok"] and len(set(now) - set(had)) == 1 and not (p.backup_root / "_steps").exists(), (len(now), len(had))
    assert "backup" not in str(r["steps"]) and r["undo"].count(next(iter(set(now) - set(had)))) == 1
    p.restore_report_definition(next(iter(set(now) - set(had))))
    assert files() == files_now, "the undo point of a long batch is the state before its first step"
    real = p.format_visual

    def breaks(*a, **k):
        real(*a, **k)
        raise ValueError("half-way")
    p.format_visual = breaks
    try:
        r = call_json("edit_report", {"stop_on_error": False, "steps": [
            move(3), {"tool": "format_visual", "args": {"page": "Tip", "visual": card["name"], "title": "HALF"}}, move(5)]})
    finally:
        del p.format_visual
    assert [x["ok"] for x in r["steps"]] == [True, False, True], r
    v = p.get_visual_json("Tip", card["name"])
    assert v["position"]["x"] == 5 and "HALF" not in json.dumps(v)
    p.restore_report_definition(r["undo"].split("'")[-2])
    pad = rj(back)["visual"]["visualContainerObjects"]["padding"][0]["properties"]
    assert set(pad) == {"top", "bottom", "left", "right"} and all(x == lit(0.0) for x in pad.values())

    # once more on the same page: no second binding, filter or button
    r = call_json("page", {"action": "drillthrough", "page": "Details", "fields": ["Sales[Region]", "Sales[Product]"]})
    det = page("Details")
    assert len(det["filterConfig"]["filters"]) == len(det["pageBinding"]["parameters"]) == 2 and "backButton" not in r
    assert det["pageBinding"]["acceptsFilterContext"] == "None" and any(first in x for x in r["reachedFrom"]), r
    # layouts leave the button its size, and nothing lies on it
    call("visual", {"action": "add", "page": "Details", "visual_type": "tableEx", "fields": {"Values": ["Sales[Region]"]}})
    for args in ({}, {"template": "dashboard"}, {"template": "focus"}):
        call("page", {"action": "auto_layout", "page": "Details", **args})
        b, t = (v["position"] for v in sorted((rj(f) for f in (p.pages_dir / p.resolve_page("Details") / "visuals").glob("*/visual.json")),
                                              key=lambda d: d["visual"]["visualType"]))
        assert b["width"] <= 48 and (t["x"] >= b["x"] + b["width"] or t["y"] >= b["y"] + b["height"]), (args, b, t)

    # a copy gets its own names; removing the filter removes the field
    call("page", {"action": "duplicate", "page": "Details", "new_display_name": "Copy"})
    a, c = page("Details"), page("Copy")
    names = lambda d: {d["pageBinding"]["name"], *(x["name"] for x in d["pageBinding"]["parameters"]), *(f["name"] for f in d["filterConfig"]["filters"])}   # noqa: E731
    assert not names(a) & names(c) and {x["boundFilter"] for x in c["pageBinding"]["parameters"]} == {f["name"] for f in c["filterConfig"]["filters"]}
    call("filter", {"action": "remove", "scope": "page", "page": "Copy", "filter_name": c["filterConfig"]["filters"][0]["name"]})
    assert len(page("Copy")["pageBinding"]["parameters"]) == 1
    call("page", {"action": "normal", "page": "Copy"})
    c = page("Copy")
    assert not {"type", "pageBinding", "visibility", "filterConfig"} & set(c), c
    call("page", {"action": "delete", "page": "Copy"})
    # settings somebody chose survive a second call; None of the review's advice changes them
    f = p.pages_dir / p.resolve_page("Details") / "page.json"
    d = rj(f)
    d["pageBinding"].update({"acceptsFilterContext": "None", "referenceScope": "CrossReport"})
    write_json(f, d)
    again = {"action": "drillthrough", "page": "Details", "fields": ["Sales[Region]"]}
    call("page", again)
    assert page("Details")["pageBinding"]["acceptsFilterContext"] == "None" and page("Details")["pageBinding"]["referenceScope"] == "CrossReport"
    call("page", {**again, "keep_filters": True})
    assert "acceptsFilterContext" not in page("Details")["pageBinding"]
    call("page", {"action": "mobile_layout", "page": "Details"})
    assert rj(back.parent / "mobile.json")["position"]["width"] == rj(back)["position"]["width"], "the phone layout stretched the button"
    # a copied page: its visuals' filters, groups and interactions are its own
    src = p.pages_dir / p.resolve_page(first)
    vis = sorted((src / "visuals").glob("*/visual.json"))[:2]
    keep = {f: f.read_bytes() for f in (*vis, src / "page.json")}
    a, b = rj(vis[0]), rj(vis[1])
    a["filterConfig"] = {"filters": [{**flt, "name": "vf1"}]}
    b["parentGroupName"] = a["name"]
    write_json(vis[0], a)
    write_json(vis[1], b)
    write_json(src / "page.json", {**rj(src / "page.json"), "visualInteractions": [{"source": a["name"], "target": b["name"], "type": "NoFilter"}]})
    p.duplicate_page(first, "Copy2")
    dst = p.pages_dir / p.resolve_page("Copy2")
    new = {x.parent.name: rj(x) for x in (dst / "visuals").glob("*/visual.json")}
    act = rj(dst / "page.json")["visualInteractions"][0]
    assert act["source"] in new and act["target"] in new and new[act["target"]]["parentGroupName"] == act["source"]
    assert new[act["source"]]["filterConfig"]["filters"][0]["name"] != "vf1" and all(k == v["name"] for k, v in new.items())
    p.delete_page("Copy2")
    for f, data in keep.items():
        f.write_bytes(data)
    # tooltip page to normal: fits the window again; the last visible page cannot be deleted
    call("page", {"action": "tooltip", "page": "Tmp"})
    call("page", {"action": "normal", "page": "Tmp"})
    assert page("Tmp")["displayOption"] == "FitToPage"
    call("page", {"action": "delete", "page": "Tmp"})
    assert "only page readers can see" in fails("page", {"action": "delete", "page": first})
    # a renamed column reaches the binding too
    p.rename_references("column", "Sales", "Region", "Area")
    text = json.dumps(page("Details"))
    assert text.count('"Area"') == 2 and '"Region"' not in text
    p.rename_references("column", "Sales", "Area", "Region")

    # mistakes: refused, nothing changed
    was = files()
    for args, says in (({"action": "drillthrough", "page": "X", "fields": ["Sales[Total Sales]"]}, "not a column"),
                       ({"action": "drillthrough", "page": "X", "fields": []}, "at least one column"),
                       ({"action": "drillthrough", "page": "X", "fields": ["Sales[Nope]"]}, "Nope"),
                       ({"action": "normal", "page": first}, "already a normal page")):
        assert says in fails("page", args), args
    for args, says in (({"page": first, "visual": chart, "tooltip_page": "Details"}, "not a tooltip page"),
                       ({"page": first, "visual": chart, "tooltip_page": "Nowhere"}, "Page not found"),
                       ({"page": "Tip", "visual": card["name"], "tooltip_page": "Tip"}, "its own page")):
        assert says in fails("format_visual", args), args
    assert files() == was, "a refused call changed files"
    assert "only page readers can see" in fails("page", {"action": "tooltip", "page": first})
    # a custom visual whose package cannot show tooltip pages is refused, one that can is not
    for name, caps, ok in (("noTips", {}, False), ("tips", {"tooltips": {"supportedTypes": {"canvas": True}}}, True)):
        f = p.report_dir / "CustomVisuals" / name / "resources" / f"{name}.pbiviz.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"capabilities": caps}), encoding="utf-8")
        d = p.get_visual_json(first, chart)
        d["visual"]["visualType"] = name
        write_json(p._visual_path(p.resolve_page(first), chart), d)
        args = {"page": first, "visual": chart, "tooltip_page": "Tip"}
        assert call_json("format_visual", args)["ok"] if ok else "cannot show tooltip pages" in fails("format_visual", args)
    write_json(p._visual_path(p.resolve_page(first), chart), before_chart)

    # review: each problem is named
    call("format_visual", {"page": first, "visual": chart, "tooltip_page": "Tip"})
    r = call_json("page", {"action": "delete", "page": "Tip"})
    assert len(r["tooltipsReset"]) == 1 and p.get_visual_json(first, chart) == before_chart, r
    d = p.get_visual_json(first, chart)
    d["visual"].setdefault("visualContainerObjects", {})["visualTooltip"] = [{"properties": {"show": lit(True), "type": lit("Canvas"), "section": lit("gone")}}]
    write_json(p._visual_path(p.resolve_page(first), chart), d)
    shutil.rmtree(back.parent)
    call("page", {"action": "tooltip", "page": "Unused"})
    dp = p.pages_dir / p.resolve_page("Details") / "page.json"
    d = rj(dp)
    d["filterConfig"]["filters"].pop()
    d.pop("visibility")
    write_json(dp, d)
    text = str(nav())
    for says in ("its tooltip page no longer exists", "lost their filter", "without a back button", "tooltip page that no visual uses", "visible in the page list"):
        assert says in text, (says, text)
    assert not [f for f in nav() if f["severity"] == "error"]
    from pbi_bridge import check, quality
    import contextlib
    import io
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        check.main([str(root)])
    assert "its tooltip page no longer exists" in said.getvalue(), said.getvalue()
    # damaged files do not stop these checks
    (p.pages_dir / p.resolve_page("Unused") / "page.json").write_text("{", encoding="utf-8")
    vis[0].write_text("{", encoding="utf-8")
    meta = p._pages_meta()
    meta["pageOrder"].append("nofolder")
    p._save_pages_meta(meta)
    assert "lost their filter" in str(quality.page_findings(p))
    call("project", {"action": "set", "pbip_path": str(copy)})


@test("AI round fixes: model from files, undo points in words, reusable field names, shared layout row, hidden tabs")
def t_ai_findings(tmp: Path):
    import shutil
    from types import SimpleNamespace as NS
    from pbi_bridge import desktop, server as s
    root = tmp / "ai"
    shutil.copytree(Path(__file__).parent / "sample", root)
    call("project", {"action": "set", "pbip_path": str(root / "Sample.pbip")})
    p, conn, real = s.S.project, s.S.conn, desktop.list_instances
    f = p.model_dir / "definition" / "tables" / "Sales.tmdl"
    f.write_text(f.read_text(encoding="utf-8").replace("\tpartition Sales", "\tcolumn 'Big = one' = Sales[Amount] > 100\n"
                 "\t\tisHidden\n\n\tpartition Sales", 1), encoding="utf-8")
    (f.parent.parent / "relationships.tmdl").write_text(
        "relationship r1\n\tisActive: false\n\tfromColumn: Sales.Region\n\ttoColumn: 'My Regions'.'The Region'\n", encoding="utf-8")
    desktop.list_instances, s.S.conn = (lambda: []), None
    try:
        m = call_json("describe_model", {})
        cols = {c["name"]: c for c in m["tables"][0]["columns"]}
        assert m["source"] == "files" and "roles" in m["note"] and "roles" not in m, m
        assert cols["Big = one"]["type"] == "Calculated" and cols["Big = one"]["hidden"] and cols["Amount"]["dataType"] == "int64", cols
        assert {x["name"]: x["expression"] for x in m["tables"][0]["measures"]}["Total Sales"] == "SUM(Sales[Amount])"
        r = m["relationships"][0]
        assert (r["fromTable"], r["toTable"], r["toColumn"], r["active"]) == ("Sales", "My Regions", "The Region", False), r
        two = [{"port": 1, "report": "A", "pid": 1}, {"port": 2, "report": "B", "pid": 2}]
        desktop.list_instances = lambda: two
        try:
            call("describe_model", {})
            raise AssertionError("with two reports open the files must not be used silently")
        except Exception as e:
            assert "MULTIPLE_REPORTS" in str(e), e
        desktop.list_instances = lambda: []
        chart = next(v for v in p.list_visuals("Overview") if "Chart" in v["type"])
        assert chart["fields"] == {"Category": ["Sales[Product]"], "Y": ["Sales[Total Sales]"]}, chart
        card = next(v for v in p.list_visuals("Overview") if v["title"] == "Average sale")
        out = call_json("edit_report", {"steps": [
            {"tool": "visual", "action": "delete", "args": {"page": "Overview", "visual": card["name"]}},
            {"tool": "page", "action": "auto_layout", "args": {"page": "Overview"}}]})
        top = [v["position"] for v in p.list_visuals("Overview") if v["type"] in ("card", "slicer")]
        assert len(top) == 2 and top[0]["y"] == top[1]["y"] and top[0]["width"] < 700, top
        assert p.timeline()[-1]["label"] == "visual delete: 'Average sale' on Overview; page auto_layout on Overview", p.timeline()[-1]
        call("visual", {"action": "delete", "page": "Overview", "visual": "Sales by product"})
        assert p.timeline()[-1]["label"] == "visual delete: 'Sales by product' on Overview", p.timeline()[-1]
        point = out["undo"].split("point='")[1][:-2]
        call("backup", {"action": "undo", "point": point})
        assert len(p.list_visuals("Overview")) == 6
    finally:
        desktop.list_instances, s.S.conn = real, conn
    # what the second AI round asked for: alt text and place in one step, readable filters, the grid, the back button
    r = call_json("visual", {"action": "add", "page": "Overview", "visual_type": "card", "fields": {"Values": ["Sales[Total Sales]"]},
                             "title": "Sum", "alt_text": "Total sales"})
    assert r["position"]["width"] and "Total sales" in json.dumps(p.get_visual_json("Overview", r["visual"])), r
    try:
        call("visual", {"action": "add", "page": "Overview", "visual_type": "card", "fields": {"Values": ["Sales[Total Sales]"]}, "alt_text": "x" * 251})
        raise AssertionError("alt text over 250 characters must be refused")
    except Exception as e:
        assert "250" in str(e), e
    assert not [v for v in p.list_visuals("Overview") if v["name"] != r["visual"] and v["title"] is None and v["type"] == "card"], "a refused visual leaves nothing"
    r = call_json("filter", {"action": "add", "scope": "page", "page": "Overview", "field": "Sales[Region]", "values": ["North", "South"]})
    assert r["applied"] == 'Sales[Region] IN {"North", "South"}', r
    assert call_json("filter", {"action": "list", "scope": "page", "page": "Overview"})["applied"] == r["applied"]
    assert call_json("format_visual", {"page": "Overview", "visual": "Sum", "data_labels": False, "title": "Sum 2"})["formatted"] == ["title", "data_labels"]
    for columns in (1, 2, 3):
        call("page", {"action": "auto_layout", "page": "Overview", "columns": columns})
        places = [v["position"] for v in p.list_visuals("Overview")]
        assert all(v[k] % 8 == 0 for v in places for k in ("x", "y", "width", "height")), (columns, places)
        assert all(v["x"] + v["width"] <= 1280 for v in places), places
    r = call_json("page", {"action": "drillthrough", "page": "Detail", "fields": ["Sales[Region]"]})
    assert r["backButtonPosition"] == {"x": 16.0, "y": 16.0, "width": 40, "height": 40}, r
    # every way to add up a column can be typed the way it is listed
    from pbi_bridge.report import AGG_FUNCS, field_text
    for agg in AGG_FUNCS:
        expr, ref, _name = p.field_expr(f"{agg}(Sales[Amount])", p.make_resolver())
        text = field_text({"field": expr, "queryRef": ref})
        assert p.field_expr(text, p.make_resolver())[0] == expr, (agg, text)
    tab = lambda n: NS(element_info=NS(name=n))   # noqa: E731
    pages, get = [tab("Overview"), tab("Hidden Region details")], desktop._page_tabs
    desktop._page_tabs = lambda *a: pages
    try:
        assert desktop._find_page_tab(None, desktop.plain("Region details"), None)[0] is pages[1]
        pages.append(tab("Old Region details"))
        assert desktop._find_page_tab(None, desktop.plain("Region details"), None)[0] is None, "two candidates: no guess"
    finally:
        desktop._page_tabs = get
        desktop._TAB_CACHE.clear()


@test("slow visuals: the value, the measure behind it and the DAX pattern are named; fast ones are left alone")
def t_slow():
    from pbi_bridge import slow
    measures = {n.lower(): {"name": n, "table": "Sales", "expression": e} for n, e in {
        "Sold": "SUM(Sales[Amount])",
        "Margin": "DIVIDE([Heavy], [Sold]) // SUMX(Sales, [Sold])",
        "Heavy": "SUMX('Sales', [Sold] * 2) + CALCULATE([Sold], FILTER(Sales, Sales[Region] = \"a, (b\"))"}.items()}
    rows = {"sales": 50_000, "region": 4}
    issues = lambda dax: " | ".join(r["issue"] for r in slow.dax_reasons(dax, rows, measures))   # noqa: E731
    assert "SUMX works out [Sold] again for each of the 50,000 rows of Sales" in issues(measures["heavy"]["expression"])
    assert "FILTER goes through all 50,000 rows of Sales" in issues(measures["heavy"]["expression"])
    for fine in ("SUMX(Region, [Sold])", "SUMX(Sales, Sales[Amount] * 2)", "CALCULATE([Sold], Sales[Region] = \"x\")",
                 "\"FORMAT(\" & [Sold]", "SUM('FORMAT (old)'[x])", "SUM(Sales[Amount]) -- DISTINCTCOUNT(x)", "SUMX(", ""):
        assert issues(fine) == "", (fine, issues(fine))
    assert "FILTER goes" not in issues("CALCULATE([Sold], FILTER(Sales, [Sold] > 100))"), "a condition on a measure needs its FILTER"
    assert "through a table again" in issues("SUMX(Sales, COUNTROWS(FILTER(Sales, Sales[a] = 1)))")
    assert [n for n, _a in slow.calls("A(B(1, 2), {3, 4}, 'x)'[y(])")] == ["A", "B"]
    assert next(slow.calls("A(B(1, 2), {3, 4}, 'x)'[y(])"))[1] == ["B(1, 2)", "{3, 4}", "'x)'[y(]"]
    asked: list[str] = []

    class Model:   # Heavy is slow per region, everything that uses it too
        def query(self, dax, max_rows=1):
            asked.append(dax)
            heavy = "[Heavy]" in dax or "[Margin]" in dax
            return {"ms": (1900 if "SUMMARIZECOLUMNS" in dax else 100) if heavy else 40}
    f = lambda n, kind="value": {"name": n, "kind": kind, "tables": ["Sales"], "dax": f"'Sales'[{n}]"}   # noqa: E731
    clear, slow.tom.clear_cache = slow.tom.clear_cache, lambda c: None
    try:
        go = lambda fields, until: slow.explain(Model(), fields, ["KEEPFILTERS(x)"], measures, lambda t: rows.get(t, 0), until)   # noqa: E731
        r = go([f("Region", "group"), f("Sold"), f("Margin")], time.time() + 60)
        why = " | ".join(r["why"])
        assert "Margin is the slowest value" in why and "for every Region" in why and "[Margin] spends its time in [Heavy]" in why, why
        assert "the DAX of [Heavy]: SUMX works out [Sold]" in why and any("KEEPFILTERS(Sales[Column]" in x for x in r["fix"]), r
        assert all("KEEPFILTERS(x)" in q for q in asked), "every part is timed with the visual's own filters"
        assert go([f("Region", "group"), f("Sold")], time.time() + 60) is None
        # a measure whose parts all look fast on their own: the ones it uses are read all the same
        measures["margin"]["expression"], measures["mid"] = "[Mid]", {"name": "Mid", "table": "Sales", "expression": "[Heavy] + [Margin]"}
        orig = Model.query
        Model.query = lambda self, dax, max_rows=1: {"ms": 900 if "[Margin]" in dax else 40}
        why = " | ".join(go([f("Margin")], time.time() + 60)["why"])
        # a busy computer: two values near each other are not also called "the slowest", an impossible time is flagged
        Model.query = lambda self, dax, max_rows=1: {"ms": 660 if "[Sold]" in dax and "[Margin]" in dax else 400 if "[Sold]" in dax
                                                     else 420 if "[Margin]" in dax else 2300 if "[Mid]" in dax else 200}
        r = go([f("Region", "group"), f("Sold"), f("Margin")], time.time() + 60)
        busy = " | ".join(r["why"])
        assert "spread over the values, slowest first: Margin" in busy and "is the slowest value" not in busy and "2300" not in busy, r
        assert "unsteady" in r["note"], r
        Model.query = orig
        assert "spends" not in why and "the DAX of [Heavy]: SUMX works out [Sold]" in why, why
        assert "time limit" in go([f("Region", "group"), f("Margin")], 0)["note"], "out of time: says so, does not go on"
    finally:
        slow.tom.clear_cache = clear


@test("Copilot check: descriptions, names, keys, text dates, date table; same answer from TMDL as written; nothing changed")
def t_copilot(tmp: Path):
    import shutil
    from pbi_bridge import copilot, desktop, server as s
    assert copilot.name_problem("Total Sales") is None and copilot.name_problem("Region") is None
    for ok in ("Order ID", "SKU", "VAT %", "Sales YTD", "Year", "Umsatz je Kunde", "Why", "Менеджер", "Km"):
        assert copilot.name_problem(ok) is None, (ok, copilot.name_problem(ok))
    for bad in ("CustAmt", "Column1", "Table 2", "avg_price", "Sls Rgn", "Cstmr"):
        assert copilot.name_problem(bad), bad
    long = "Long. " * 40
    t = copilot.tmdl_objects(
        "/// All orders\ntable Orders\n\tlineageTag: x\n\n\t/// " + long + "\n\tmeasure 'Total: = Sales' = ```\n\t\t\tVAR column = 1\n\t\t\tRETURN 2\n\t\t\t```\n"
        "\t\tformatString: 0\n\n\tmeasure Hid =\n\t\t\t1 + 1\n\t\tisHidden\n\n\tcolumn CustID\n\t\tdataType: int64\n\t\tsummarizeBy: sum\n\t\tsourceColumn: CustID\n\n"
        "\t\tannotation SummarizationSetBy = Automatic\n\n\tcolumn 'Ship Date' = \"x\"\n\t\tdataType: string\n\n\tpartition Orders = m\n\t\tmode: import\n\t\tsource =\n\t\t\t\tcolumn = 1\n")
    assert len(t) == 1 and t[0]["description"] == "All orders" and not t[0]["hidden"], t
    assert [(m["name"], m["hidden"]) for m in t[0]["measures"]] == [("Total: = Sales", False), ("Hid", True)], t[0]["measures"]
    assert [(c["name"], c["dataType"], c["summarizeBy"]) for c in t[0]["columns"]] == [("CustID", "int64", "sum"), ("Ship Date", "string", "")], t
    customers = {"name": "Customers", "description": "Who buys", "hidden": False, "dateTable": False, "measures": [],
                 "columns": [{"name": "CustID", "description": "Key", "hidden": False, "dataType": "int64", "summarizeBy": "none"},
                             {"name": "Since", "description": "First order", "hidden": False, "dataType": "datetime", "summarizeBy": "none"}]}
    secret = {**customers, "name": "Tmp1", "hidden": True}
    f = copilot.findings({"tables": t + [customers, secret], "relationships": [
        {"fromTable": "Orders", "fromColumn": "CustID", "toTable": "Customers", "toColumn": "CustID"}]})
    text = " | ".join(f"{x['issue']} {x['detail']}" for x in f)
    for want in ("longer than 200", "Orders[CustID]: short for customer?", "Customers[CustID] = ", "1 visible key column(s) that only link tables ['Orders[CustID]']",
                 "added up ['Orders[CustID]']", "stored as text ['Orders[Ship Date]']", "no date table", "2 column(s) without a description"):
        assert want in text or (want.startswith("Customers[CustID] = ") and "Orders[CustID] = Customers[CustID]" in text), (want, text)
    assert "Hid" not in text and "Tmp1" not in text and "table(s) without" not in text, text
    root = tmp / "copilot"
    shutil.copytree(Path(__file__).parent / "sample", root)
    call("project", {"action": "set", "pbip_path": str(root / "Sample.pbip")})
    before = {x: x.read_bytes() for x in root.rglob("*.tmdl")}
    conn, real = s.S.conn, desktop.list_instances
    desktop.list_instances, s.S.conn = (lambda: []), None
    try:
        r = call_json("check_report", {"action": "copilot"})
    finally:
        desktop.list_instances, s.S.conn = real, conn
    assert r["source"] == "model files" and "Prep data for AI" in r["notChecked"] and "2 measure(s) without" in r["findings"][0]["issue"], r
    assert before == {x: x.read_bytes() for x in root.rglob("*.tmdl")}


@test("reports with the same name: found by file, never guessed; the right one is saved, closed, connected and edited")
def t_same_name(tmp: Path):
    import pbi_bridge.server  # noqa: F401
    from pbi_bridge import desktop as d, errors, server as s
    from pbi_bridge.panel import Api
    files = {}
    for k in "ab":
        shutil.copytree(Path(__file__).parent / "sample", tmp / "same" / k)
        files[k] = tmp / "same" / k / "Sample.pbip"
    win = lambda pid, title="Sample", port=True: {"pid": pid, "port": 7000 + pid if port else None, "report": title,   # noqa: E731
                                                  "title": title, "hwnd": pid}
    A, B = win(1), win(2)
    state = {"open": [A, B], "says": {1: files["a"], 2: files["b"]}, "cmd": {}, "pipes": {1, 2}, "asks": 0, "after": 0}
    clock, log = {"t": 1000.0}, []

    class Clock:
        time = staticmethod(lambda: clock["t"])

        @staticmethod
        def sleep(x):
            clock["t"] += x

    def app_state(pid, timeout=20):
        state["asks"] += 1
        path = state["says"].get(pid)
        if path is None or state["asks"] <= state["after"]:
            clock["t"] += min(timeout, 2)
            return None
        return {"currentFilePath": str(path), "hasUnsavedChanges": pid in state.get("dirty", ())}

    fakes = [(d, "IS_WIN", True), (d, "time", Clock), (d, "list_instances", lambda: list(state["open"])),
             (d, "bridge_available", lambda pid: pid in state["pipes"]), (d, "app_state", app_state),
             (d, "started_with", lambda pid: str(state["cmd"][pid]) if pid in state["cmd"] else None),
             (s, "_search_projects", lambda name=None: [str(files["a"])])]
    keep = [(o, n, getattr(o, n)) for o, n, _ in fakes]
    conn, project = s.S.conn, s.S.project

    def setup(**kw):
        state.update({"open": [A, B], "says": {1: files["a"], 2: files["b"]}, "cmd": {}, "pipes": {1, 2}, "asks": 0, "after": 0,
                      "dirty": (), **kw})
        clock["t"] = 1000.0
        log.clear()

    def refused(fn, *codes):
        try:
            got = fn()
        except Exception as e:   # noqa: BLE001
            text = errors.explain(e)
            assert any(f"[{c}]" in text for c in codes), text
            return text
        raise AssertionError(f"not refused: {got}")
    pa, pb = s.rpt.ReportProject(str(files["a"])), s.rpt.ReportProject(str(files["b"]))
    try:
        for o, n, v in fakes:
            setattr(o, n, v)
        # by file, in any order; a third copy that is not open is not one of them
        for order in ([A, B], [B, A]):
            setup(open=order)
            assert s._open_instance(pa) is A and s._open_instance(pb) is B and clock["t"] == 1000.0
        setup(open=[A])
        assert s._open_instance(pb) is None
        # Desktop does not answer for a while: asked again. Never: the file it was started with counts, else refused
        setup(after=3)
        assert s._open_instance(pb) is B
        setup(says={}, cmd={2: files["b"]})
        assert s._open_instance(pb) is B and clock["t"] < 1000 + d.ASK_SECONDS + 5
        setup(says={})
        text = refused(lambda: s._open_instance(pb), "WHICH_REPORT")
        assert "port 7001" in text and "port 7002" in text, text
        setup(says={}, open=[A])
        refused(lambda: s._open_instance(pb), "WHICH_REPORT")
        # saved under another name since it was started: Desktop's own answer wins
        setup(cmd={1: files["b"]}, open=[A])
        assert s._open_instance(pb) is None and s._open_instance(pa) is A
        # a .pbix with the same name is another file
        setup(says={1: files["a"].with_suffix(".pbix")}, open=[A])
        assert s._open_instance(pa) is None
        # older Desktop that never tells its file: works as before with one such report, refused with two; no waiting
        setup(pipes=set(), open=[A])
        assert s._open_instance(pa) is A and clock["t"] == 1000.0
        setup(pipes=set())
        refused(lambda: s._open_instance(pa), "WHICH_REPORT")
        # still opening: titled 'Untitled', known from its command line
        loading = win(3, "Untitled", port=False)
        setup(open=[A, loading], cmd={3: files["b"]}, pipes={1, 3})
        refused(lambda: s._open_instance(pb), "STILL_OPENING")
        assert s._open_instance(pa) is A
        # by name: refused when two have it, the message tells them apart; the port and the window reference work
        setup()
        text = refused(lambda: d.find_instance("sample"), "MULTIPLE_REPORTS")
        assert str(files["a"]) in text and "port 7002" in text and "port" in text.split("Next step")[1], text
        refused(lambda: d.find_instance("samp"), "MULTIPLE_REPORTS")
        assert d.find_instance("7002") is B and d.find_instance(d.ref(A)) is A
        refused(lambda: d.find_instance("pid:99"), "NOT_CONNECTED")
        # the connection belongs to one of them
        s.S.conn = type("C", (), {"port": 7001, "label": "Sample"})()
        assert s._conn_is(pa) and not s._conn_is(pb) and s._which(None) == "pid:1"
        # numbers of the project's own report, never of the connected one that shares its name
        alive, s.tom.port_alive = s.tom.port_alive, lambda port: True
        try:
            assert s._conn_to(pa) is s.S.conn
            refused(lambda: s._conn_to(pb), "WRONG_REPORT")
        finally:
            s.tom.port_alive = alive
        # the project of the open file, not the only one found with that name
        assert s._project_file(B, "Sample") == str(files["b"])
        state["says"][2] = files["b"].with_suffix(".pbix")
        assert s._project_file(B, "Sample") is None

        # closing by port saves and closes that window
        class Stop(Exception):
            pass

        def save(report=None, **k):
            log.append(("save", report))
            raise Stop
        real_save, d.save = d.save, save
        try:
            setup()
            for tool in (lambda: s.close_report("7002"), lambda: s.save_report("7002")):
                try:
                    tool()
                except Stop:
                    pass
            assert log == [("save", "pid:2")] * 2, log
            refused(lambda: s.close_report("Sample"), "MULTIPLE_REPORTS")
            setup(says={})
            before = {f: f.read_bytes() for f in (tmp / "same").rglob("*") if f.is_file()}
            s.S.project = pb
            refused(lambda: call("visual", {"action": "add_textbox", "page": "Overview", "text": "x"}), "WHICH_REPORT")
            undone = Api().rollback(str(files["b"]), "x")
            assert not undone["ok"] and "WHICH_REPORT" in undone["error"], undone
            assert not log and before == {f: f.read_bytes() for f in (tmp / "same").rglob("*") if f.is_file()}
        finally:
            d.save = real_save
        # opening: the window of this file, also when the other one is open already
        launched = []
        real = d._launch, d.canvas, d._show_without_focus, d.keep_user_focus

        class NoGuard:
            hwnd = None

            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        def launch(p):
            launched.append(p)
            state["open"].append(B)
        d._launch, d.canvas = launch, lambda r=None, **k: {"visuals": [r]}
        d._show_without_focus, d.keep_user_focus = (lambda h: None), NoGuard
        try:
            setup(open=[A])
            assert d.open_report(str(files["b"]))["pid"] == 2 and launched == [files["b"]]
            assert d.open_report(str(files["b"]))["pid"] == 2 and len(launched) == 1   # open already: no second window
            setup(open=[A], says={1: files["a"]})                                      # the new window does not answer yet
            assert d.open_report(str(files["b"]))["pid"] == 2
        finally:
            d._launch, d.canvas, d._show_without_focus, d.keep_user_focus = real
        # blank windows are closed; one that is opening a file or holds unsaved work is not
        real_close, d.close_report = d.close_report, lambda report=None, **k: log.append(report)
        try:
            blank, new = win(4, "Untitled"), win(5, "Untitled")
            setup(open=[A, B, loading, blank, new], says={1: files["a"], 2: files["b"], 4: "", 5: ""}, cmd={3: files["b"]},
                  pipes={1, 2, 3, 4, 5}, dirty=(5,))
            r = d.cleanup_instances()
            assert log == ["pid:4"] and r["duplicates"] == [], (log, r)
            setup(says={1: files["a"], 2: files["a"]})
            assert d.cleanup_instances()["duplicates"] == ["sample"]
        finally:
            d.close_report = real_close
        # the control panel shows and closes the right project
        setup(open=[A])
        s._search_projects = lambda name=None: [str(files["a"]), str(files["b"])]
        shown = Api().reports()["data"]
        assert [x["open"] for x in shown["projects"]] == [True, False], shown
    finally:
        for o, n, v in keep:
            setattr(o, n, v)
        s.S.conn, s.S.project = conn, project


@test("star schema check: good models pass, each fault is named once, a shared outer table is no fault; nothing changed")
def t_star(tmp: Path):
    import shutil
    from pbi_bridge import copilot, desktop, server as s, star
    from pbi_bridge.report import read_model_relationships

    def table(name, cols, measures=(), hidden=False, date=False):
        """cols: 'Name:type' (t text, d date, n number, k whole-number key); a leading - hides the column."""
        kinds = {"t": ("string", "none"), "d": ("datetime", "none"), "n": ("double", "sum"), "k": ("int64", "none")}
        out = [dict(zip(("dataType", "summarizeBy"), kinds[c.split(":")[1]]), name=c.split(":")[0].lstrip("-"), description="",
                    hidden=c.startswith("-")) for c in cols.split()]
        return {"name": name, "description": "", "hidden": hidden, "dateTable": date, "columns": out,
                "measures": [{"name": m, "description": "", "hidden": False} for m in measures]}

    def link(text, cardinality="*:1", **more):
        a, b = text.split(">")
        return {"fromTable": a.split(".")[0], "fromColumn": a.split(".")[1], "toTable": b.split(".")[0], "toColumn": b.split(".")[1],
                "cardinality": cardinality, "crossFilter": "OneDirection", "active": True, **more}
    go = lambda tables, links: star.analyse({"tables": tables, "relationships": links})   # noqa: E731
    issues = lambda r: [f"{f['severity']}: {f['issue']} {f['detail']}" for f in r["findings"]]   # noqa: E731
    sales = table("Sales", "OrderID:t OrderDate:d ProductID:k StoreID:k Amount:n Channel:t")
    products = table("Products", "ProductID:k Product:t Category:t Brand:t Color:t")
    stores, region = table("Stores", "StoreID:k Store:t Region:t"), table("Region", "Region:t")
    targets, date = table("Targets", "Region:t Month:d Target:n"), table("Date", "Date:d Year:k", date=True)
    base = [link("Sales.ProductID>Products.ProductID"), link("Sales.StoreID>Stores.StoreID"), link("Sales.OrderDate>Date.Date")]
    # a clean star; a table for measures only and a hidden auto date table are no fault
    auto = table("LocalDateTable_1", "Date:d", hidden=True)
    r = go([sales, products, stores, date, table("Key Measures", "-x:t", ["Total"]), auto], [*base, link("Sales.OrderDate>LocalDateTable_1.Date")])
    assert r["verdict"] == "a star schema" and not r["findings"] and len(r["links"]) == 3, r
    assert r["tables"] == {"facts (what happened)": ["Sales"], "dimensions (who, what, where)": ["Products", "Stores"], "date": ["Date"],
                           "only measures": ["Key Measures"]}, r["tables"]
    # Stores links on to Region, which Targets needs too: right as it is. Used by Stores alone it is a snowflake
    outer = link("Stores.Region>Region.Region")
    r = go([sales, products, stores, region, targets, date], [*base, outer, link("Targets.Region>Region.Region"), link("Targets.Month>Date.Date")])
    assert r["verdict"] == "a star schema" and not r["findings"], r
    r = go([sales, products, stores, region, date], [*base, outer])
    assert issues(r) == ["info: 1 describing table(s) that link on to another one (a snowflake) ['Stores[Region] -> Region[Region]']"], r
    assert r["verdict"] == "a star schema, with small things that could be tidier", r
    # an order header is a fact of its own, so its link to the lines joins two facts
    orders = table("Orders", "OrderID:t Date:d CustomerID:k")
    lines = table("Lines", "OrderID:t ProductID:k Amount:n")
    r = go([orders, lines, products, date], [link("Lines.OrderID>Orders.OrderID"), link("Orders.Date>Date.Date"), link("Lines.ProductID>Products.ProductID")])
    assert issues(r)[0].startswith("warn: 1 link(s) between two fact tables") and r["verdict"].startswith("partly"), r
    # without a date table such a header cannot be told from a store with an opening date: no advice to merge, no clean verdict
    customers = table("Customers", "CustomerID:k Name:t")
    r = go([orders, lines, products, customers], [link("Lines.OrderID>Orders.OrderID"), link("Orders.CustomerID>Customers.CustomerID"),
                                                  link("Lines.ProductID>Products.ProductID")])
    text = " | ".join(issues(r))
    assert "snowflake" not in text and "can be two things" in text and "['Orders[Date]']" in text and r["tables"]["unclear"] == ["Orders"], r
    assert r["verdict"] == "mostly a star schema, but the part of Orders is not clear", r
    opened = table("Stores", "StoreID:k Store:t Region:t Opened:d")
    r = go([sales, products, opened, region], [base[0], base[1], outer])
    assert "snowflake" not in str(r) and r["tables"]["facts (what happened)"] == ["Sales"] and r["tables"]["unclear"] == ["Stores"], r
    r = go([sales, products, opened, region, targets, date], [*base, outer, link("Targets.Region>Region.Region"), link("Targets.Month>Date.Date")])
    assert r["verdict"] == "a star schema" and not r["findings"], r   # Sales has the date, so Stores only describes
    # a date table nobody marked, found by its name or by the date that links to it (its own types may be unknown)
    for name in ("DateTable", "Dim Calendar", "Tage"):
        days = table(name, "Date:t")
        days["columns"][0]["dataType"] = ""
        r = go([sales, products, stores, days], [base[0], base[1], link(f"Sales.OrderDate>{name}.Date")])
        assert r["verdict"] == "a star schema" and not r["findings"] and r["tables"]["date"] == [name], r
        assert "no date table" not in str(copilot.findings({"tables": [sales, days], "relationships": [link(f"Sales.OrderDate>{name}.Date")]})), name
    assert "no date table" in str(copilot.findings({"tables": [sales, table("Update", "x:t")], "relationships": []}))
    # many-to-many, two-way, one-to-one, inactive, no link to the date table, no link at all
    r = go([sales, products, stores, targets, date, table("Extra", "ProductID:k Note:t"), table("Notes", "Text:t")], [
        base[0], link("Sales.StoreID>Stores.StoreID", crossFilter="BothDirections"), link("Sales.OrderDate>Date.Date", active=False),
        link("Targets.Region>Stores.Region", "*:*"), link("Extra.ProductID>Products.ProductID", "1:1", crossFilter="BothDirections")])
    text = " | ".join(issues(r))
    for want in ("warn: 1 many-to-many link(s)", "warn: 1 link(s) that filter in both directions", "info: 1 one-to-one link(s)", "info: 1 inactive link(s)",
                 "warn: 1 date column(s) in fact tables that have no active link", "'Sales[OrderDate]'", "without any link", "['Notes']"):
        assert want in text, (want, text)
    # everything in one table: a warning when it is wide, not when it is small
    wide = table("Data", "Date:d Product:t Category:t Brand:t Customer:t City:t OrderID:t Amount:n")
    r = go([wide], [])
    assert r["verdict"] == "one flat table, not a star schema" and "5 text column(s) in Data" in issues(r)[0] and "OrderID" not in issues(r)[0], r
    r = go([table("Data", "Date:d Product:t Amount:n")], [])
    assert r["verdict"].endswith("fine for a model this small") and not any(x.startswith("warn") for x in issues(r)), r
    assert "warn: 1 date column(s)" in issues(go([table("Data", "Date:d Product:t Amount:n"), date], []))[0]
    assert go([sales, products], [])["verdict"].startswith("no star schema yet") and go([], [])["verdict"] == "no data tables found"
    # one-to-many written the other way round is the same link
    assert go([sales, products], [link("Products.ProductID>Sales.ProductID", "1:*")])["tables"]["facts (what happened)"] == ["Sales"]
    # rows without a match: named with examples; a link that cannot be asked is said, and stops nothing
    asked = []

    class Conn:
        def query(self, dax, max_rows=1):
            asked.append(dax)
            if "'Stores'" in dax:
                raise RuntimeError("no")
            return {"rows": [["X9"], [None]] if "EXCEPT" in dax else [[1200 if "'Products'" in dax else None]]}
    found, skipped = star.lost_rows(Conn(), star._links({"relationships": base}))
    assert found == ["Sales[ProductID] -> Products[ProductID]: 1,200 rows, e.g. X9, (empty)"] and skipped == ["Sales[StoreID] -> Stores[StoreID]: no"], (found, skipped)
    assert star.lost_rows(Conn(), star._links({"relationships": base}), -1)[1] and len(asked) == 4, asked
    # the relationship types as the files have them
    root = tmp / "star"
    shutil.copytree(Path(__file__).parent / "sample", root)
    model = next(root.glob("*.SemanticModel"))
    (model / "definition" / "relationships.tmdl").write_text(
        "relationship a\n\tfromColumn: Sales.Region\n\ttoColumn: 'My Regions'.Region\n\nrelationship b\n\tisActive: false\n\ttoCardinality: many\n"
        "\tcrossFilteringBehavior: bothDirections\n\tfromColumn: Sales.x\n\ttoColumn: T.x\n\nrelationship c\n\tfromCardinality: one\n\tfromColumn: A.x\n\ttoColumn: B.x\n", encoding="utf-8")
    rels = read_model_relationships(model)
    assert [(x["cardinality"], x["active"]) for x in rels] == [("*:1", True), ("*:*", False), ("1:1", True)], rels
    (model / "definition" / "relationships.tmdl").unlink()
    call("project", {"action": "set", "pbip_path": str(root / "Sample.pbip")})
    before = {x: x.read_bytes() for x in root.rglob("*.tmdl")}
    conn, real = s.S.conn, desktop.list_instances
    desktop.list_instances, s.S.conn = (lambda: []), None
    try:
        r = call_json("check_report", {"action": "star_schema"})
    finally:
        desktop.list_instances, s.S.conn = real, conn
    assert r["source"] == "model files" and r["verdict"].startswith("one flat table") and "open the report" in r["notChecked"], r
    assert before == {x: x.read_bytes() for x in root.rglob("*.tmdl")}


@test("hover picture: the whole tooltip page, also the part outside the visual; other changes are left out")
def t_hover_box():
    from PIL import Image, ImageDraw
    from pbi_bridge import desktop as d

    before = Image.new("RGB", (800, 600), "white")
    ImageDraw.Draw(before).rectangle((100, 300, 400, 500), fill=(240, 100, 60))
    after = before.copy()
    dr = ImageDraw.Draw(after)
    dr.rectangle((300, 120, 700, 420), fill="white", outline=(40, 40, 40))   # a tooltip page: mostly empty, thin outline
    dr.rectangle((560, 200, 600, 220), fill=(20, 30, 60))                    # its number, far from the visual
    dr.rectangle((20, 20, 60, 60), fill=(20, 30, 60))                        # another visual changed
    visual = (110, 350, 410, 550)                                            # screen position: the area starts at 10, 50
    box = d.tooltip_box((10, 50, 810, 650), visual, (before, before), after)
    assert all(abs(x - y) <= 8 for x, y in zip(box, (110, 170, 711, 550))), box
    assert d.tooltip_box((10, 50, 810, 650), visual, (before, before), before) == list(visual)
    # a page that ends at x = 500: the tooltip reaches past it and stays whole, the margin does not leave the page
    page = (30, 60, 500, 640)
    assert d.with_margin(box, page) == (box[0] - 16, box[1] - 16, box[2], box[3] + 16), d.with_margin(box, page)
    assert d.with_margin((40, 70, 495, 630), page) == page
    # it fades in, and its number comes last: the picture waits for both, and is the frame that was measured
    empty = after.copy()
    ImageDraw.Draw(empty).rectangle((560, 200, 600, 220), fill="white")
    frames = [before, Image.blend(before, empty, 0.1), Image.blend(before, empty, 0.5)] + [empty] * 8 + [after] * 9
    seen = []
    frame, got, complete = d.settled_tooltip(lambda: seen.append(1) or frames[len(seen) - 1], (10, 50, 810, 650), visual, (before, before), 30, 0)
    assert complete and frame is after and all(abs(x - y) <= 8 for x, y in zip(got, box)) and len(seen) < len(frames), (got, len(seen))
    assert d.crop_to(frame, (10, 50, 810, 650), (110, 170, 710, 550)).size == (600, 380)
    # something that never stops moving: ends at the timeout, with the tooltip in the picture
    n = [0]

    def restless():
        n[0] += 1
        im = after.copy()
        ImageDraw.Draw(im).rectangle((120, 310 + 40 * (n[0] % 3), 160, 340 + 40 * (n[0] % 3)), fill="black")
        return im
    frame, got, complete = d.settled_tooltip(restless, (10, 50, 810, 650), visual, (before, before), 0.3, 0)
    assert got[2] >= 700 and complete, got
    # one that never finishes loading is said to be unfinished; no tooltip at all is not
    assert d.settled_tooltip(lambda: empty, (10, 50, 810, 650), visual, (before, before), 0.1, 0, 0.3)[2] is False
    assert d.settled_tooltip(lambda: before, (10, 50, 810, 650), visual, (before, before), 0.1, 0, 0.3)[1:] == (list(visual), True)


@test("check command: good projects pass, broken files fail, nothing to check is never a pass, nothing is changed")
def t_check(tmp: Path):
    import contextlib
    import io
    import os
    import shutil
    from pbi_bridge import check, report as rpt

    sample, base, n = Path(__file__).parent / "sample", tmp / "check", [0]

    def run(argv, cwd):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = check.main(argv, cwd)
        return code, out.getvalue()

    def trial(*changes, args=(), fabric=False):
        """The sample with changes [(file pattern, old text, new text)], checked from another folder."""
        n[0] += 1
        d = base / str(n[0])
        shutil.copytree(sample, d)
        for pattern, old, new in changes:
            files = [f for f in d.rglob(pattern) if f.is_file()]
            texts = {f: f.read_text(encoding="utf-8-sig") for f in files}
            hit = [f for f in files if old in texts[f]]
            assert hit, (pattern, old)
            for f in hit:
                f.write_text(texts[f].replace(old, new), encoding="utf-8")
        if fabric:
            (d / "Sample.pbip").unlink()
        before = {f: f.read_bytes() for f in d.rglob("*") if f.is_file()}
        code, out = run([d.name, *args], base)
        assert before == {f: f.read_bytes() for f in d.rglob("*") if f.is_file()}, "the check changed files"
        return code, out

    base.mkdir()
    good = trial()
    assert good[0] == 0 and "PASSED" in good[1] and "NOTE" not in good[1], good
    assert trial(fabric=True)[0] == 0, "Fabric's Git layout has no .pbip"
    code, out = trial(("*.tmdl", "Region", "Gr\u00f6\u00dfe"), ("*.json", "Region", "Gr\u00f6\u00dfe"))
    assert code == 0, out
    ext = '"Schema": "extension", "Entity": "Elsewhere"'
    code, out = trial(("visual.json", '"Entity": "Sales"', ext))
    assert code == 0, out
    code, out = trial(("Sales.tmdl", "\t\tformatString: #,0\n", "\t\tformatString: #,0\n\t\tbrandNew: 1\n"))
    assert code == 0 and "not fully checked" in out, out
    assert trial(("Sales.tmdl", "\t\tformatString: #,0\n", "\t\tformatString: #,0\n\t\tbrandNew: 1\n"), args=["--fail-on", "warning"])[0] == 1

    mark = "<<<<<<< HEAD\n"
    for name, first in (("pages.json", "{"), ("page.json", "{"), ("report.json", "{"), ("Sample.pbip", "{"),
                        ("definition.pbir", "{"), ("Sales.tmdl", "table Sales"), ("model.tmdl", "model Model")):
        target = next(sample.rglob(name)).read_text(encoding="utf-8-sig")
        assert target.startswith(first), (name, target[:20])
        code, out = trial((name, target, mark + target + "\n=======\n>>>>>>> branch\n"))
        assert code == 1 and "unfinished merge" in out, (name, code, out)
    for change, says in (
            (("page.json", "{", "{,"), "invalid JSON"),
            (("definition.pbir", "../Sample.SemanticModel", "../Gone.SemanticModel"), "does not exist: ../Gone"),
            (("visual.json", '"Property": "Region"', '"Property": "Nope"'), "field Sales[Nope] not in model"),
            (("visual.json", '"Entity": "Sales"', '"Entity": "Gone"'), "table Gone not in model"),
            (("Sales.tmdl", "dataType: string", "dataType: strin"), "Sales.tmdl:"),
            (("Sales.tmdl", "\tmeasure 'Average Sale'", "\tmeasure 'TOTAL SALES' = 1\n\n\tmeasure 'Average Sale'"), "defined more than once"),
            (("visual.json", '"position": {', '"nonsense": 1, "position": {'), "nonsense")):
        code, out = trial(change)
        assert code == 1 and says in out and "FAILED" in out, (change, code, out)

    # a report on a published model: the model folder next to it is still checked, by itself
    pbir = next(sample.rglob("definition.pbir")).read_text(encoding="utf-8-sig")
    published = json.dumps({**json.loads(pbir), "datasetReference": {"byConnection": {"connectionString": "x"}}})
    twice = ("Sales.tmdl", "\tmeasure 'Average Sale'", "\tmeasure 'Total sales' = 1\n\n\tmeasure 'Average Sale'")
    code, out = trial(("definition.pbir", pbir, published))
    assert code == 0 and "published model" in out and "A model without a report" in out, out
    code, out = trial(("definition.pbir", pbir, published), twice)
    assert code == 1 and "defined more than once" in out, out

    # the older model format, one model.bim file
    def bim_trial(old="", new=""):
        n[0] += 1
        d = base / str(n[0])
        shutil.copytree(sample, d)
        folder = d / "Sample.SemanticModel"
        shutil.rmtree(folder / "definition")
        columns = [{"name": c, "dataType": t, "sourceColumn": c} for c, t in
                   (("Region", "string"), ("Product", "string"), ("Amount", "double"))]
        measures = [{"name": m, "expression": "SUM(Sales[Amount])"} for m in ("Total Sales", "Average Sale")]
        text = json.dumps({"compatibilityLevel": 1606, "model": {"tables": [{"name": "Sales", "columns": columns, "measures": measures,
                          "partitions": [{"name": "p", "source": {"type": "m", "expression": "x"}}]}]}}, indent=1)
        assert old in text, old
        (folder / "model.bim").write_text(text.replace(old, new, 1) if old else text, encoding="utf-8")
        return run([d.name], base)
    if os.name == "nt":
        code, out = bim_trial()
        assert code == 0 and "NOTE" not in out, out
        code, out = bim_trial('"tables": [', '"brandNew": 1, "tables": [')
        assert code == 0 and "not fully checked" in out, out
        for old, new, says in (('"tables": [', '"tables": [,', "model.bim"), ('"string"', '"strin"', "model.bim:"),
                               ('"name": "Average Sale"', '"name": "TOTAL SALES"', "TOTAL SALES"), ('"Region"', '"Rgion"', "Sales[Region] not in model")):
            code, out = bim_trial(old, new)
            assert code == 1 and says.lower() in out.lower(), (new, code, out)

    # nothing to check, or something that cannot be: never a pass
    (base / "empty").mkdir()
    assert run(["empty"], base)[0] == run(["missing"], base)[0] == 2
    legacy = base / "legacy"
    shutil.copytree(sample, legacy)
    shutil.rmtree(legacy / "Sample.Report" / "definition")
    (legacy / "Sample.Report" / "report.json").write_text("{}", encoding="utf-8")
    code, out = run(["legacy"], base)
    assert code == 2 and "PBIR-Legacy" in out and "PASSED" not in out, out
    # no internet: passes, but says what was left out
    keep, rpt._load_schema = rpt._load_schema, lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
    validators = dict(rpt._VALIDATORS)
    rpt._VALIDATORS.clear()
    try:
        code, out = trial()
        assert code == 0 and "schema check skipped" in out, out
    finally:
        rpt._load_schema = keep
        rpt._VALIDATORS.update(validators)
    # GitHub: file, line, and no way for a name in a report to give GitHub a command
    os.environ.update(GITHUB_ACTIONS="true", GITHUB_WORKSPACE=str(base))
    try:
        code, out = trial(("Sales.tmdl", "dataType: string", "dataType: strin"))
        assert f"::error file={n[0]}/Sample.SemanticModel/definition/tables/Sales.tmdl,line=" in out, out
        line = check.github_line({"severity": "error", "issue": "a\n::stop-commands::x 100%"}, base)
        assert "\n" not in line and line == "::error::a ::stop-commands::x 100%25", line
    finally:
        del os.environ["GITHUB_ACTIONS"], os.environ["GITHUB_WORKSPACE"]
    r = json.loads(run([str(sample), "--json"], base)[1])
    assert r["exitCode"] == 0 and r["projects"][0]["name"] == "Sample"
    return f"{n[0]} variants"


@test("save: measures that did not reach the files are saved again, or reported")
def t_save_complete(tmp: Path):
    from pbi_bridge import desktop, quality as q, report as rpt, server as s, tom

    pbip = Path(__file__).parent / "sample" / "Sample.pbip"
    real = q.file_measures(rpt.ReportProject(pbip).model_dir)
    keep = (desktop._save_once, desktop.app_state, desktop.NOT_IN_FILES, desktop.TOUCH_MODEL, tom.measure_info, s._conn_for)
    saves, touched, answers = [], [], []
    try:
        s._conn_for = lambda inst: None
        inst = {"port": 1, "pid": 2, "report": "Sample"}

        def differs(live, **more):
            tom.measure_info = lambda conn: live
            return s._measures_not_in_files({**inst, **more}, str(pbip))
        changed = [{**real[0], "expression": "1"}, *real[1:]]
        gone = f"{real[0]['table']}[{real[0]['name']}]"
        assert differs(real) == [] and differs([*real, {**real[0], "name": "New"}]) == ["Sales[New]"]
        assert differs(real[1:]) == [gone] and differs(changed) == [gone]
        assert differs(changed, savedTwice=True) == [gone] and differs(changed) == [], "reported once, then accepted"

        desktop._save_once = lambda *a: saves.append(a) or {**inst, "saved": True, "verified": True}
        desktop.app_state = lambda pid, **k: {"currentFilePath": str(pbip)}
        desktop.TOUCH_MODEL = lambda i: touched.append(i)
        desktop.NOT_IN_FILES = lambda i, path: answers.pop(0) if len(answers) > 1 else answers[0]
        wait, desktop._not_in_files.__defaults__ = desktop._not_in_files.__defaults__, (0.0,)
        try:
            answers[:] = [[]]
            assert desktop.save("Sample")["verified"] and len(saves) == 1 and not touched
            answers[:] = [["Sales[A]"], ["Sales[A]"], []]
            r = desktop.save("Sample")
            assert r["verified"] and "notSaved" not in r and len(saves) in (2, 3) and len(touched) <= 1, (r, saves)
            answers[:] = [["Sales[A]"]]
            r = desktop.save("Sample")
            assert r["verified"] is False and r["notSaved"] == ["Sales[A]"] and "Save again" in r["note"], r
        finally:
            desktop._not_in_files.__defaults__ = wait
    finally:
        (desktop._save_once, desktop.app_state, desktop.NOT_IN_FILES, desktop.TOUCH_MODEL, tom.measure_info, s._conn_for) = keep


@test("safe mode: looking works, every change is refused, a damaged settings file keeps it on")
def t_safe(tmp: Path, copy: Path):
    from pbi_bridge import settings, tom, tools

    keep = settings.FILE, settings.OVERRIDE
    page = "1"
    try:
        settings.FILE, settings.OVERRIDE = tmp / "settings.json", None
        assert settings.safe_mode() is False
        assert settings.set_safe_mode(True) is True and settings.safe_mode()
        was = {f: f.read_bytes() for f in copy.parent.rglob("*") if f.is_file()}
        assert call_json("page", {"action": "list"}) and call_json("visual", {"action": "list", "page": page})
        assert "safeMode" in call_json("status", {})
        for tool, args in (("page", {"action": "add", "display_name": "X"}), ("desktop", {"action": "save"}),
                           ("desktop", {"action": "refresh"}), ("backup", {"action": "undo", "point": "x"}),
                           ("measure", {"action": "create", "table": "T", "name": "M", "expression": "1"}),
                           ("model", {"action": "tmsl", "tmsl": "{}"}), ("edit_report", {"steps": []}),
                           ("desktop", {"action": "close", "force": True}),
                           ("performance_audit", {"page": "1", "animation_visuals": ["x"]})):
            err = fails(tool, args)
            assert "[SAFE_MODE]" in err and "Safe mode" in err, (tool, args, err)
        assert {f: f.read_bytes() for f in copy.parent.rglob("*") if f.is_file()} == was
        # every tool is either listed as read-only or refused
        for name, fn in tools.ORIGINALS.items():
            if name not in tools.READ_ONLY:
                try:
                    fn()
                    raise AssertionError(f"{name} ran in safe mode")
                except ValueError as e:
                    assert "SAFE_MODE" in str(e), (name, e)
        for q in ("EVALUATE Sales", " -- note\n/* x */ define measure Sales[a]=1 EVALUATE Sales", "select * from $SYSTEM.X"):
            assert tom._READS.match(q), q
        for q in ('{"delete": {}}', "<Batch/>", "-- EVALUATE\n{}", "/* SELECT */ <Alter/>", "ALTER CUBE", "EVALUATEX"):
            assert not tom._READS.match(q), q
        # a command sent as a query never reaches the engine, in safe mode or not (it would change the model)
        c, alive = object.__new__(tom.Connection), tom.port_alive
        c.port = 1
        tom.port_alive = lambda port: True
        try:
            for on, code in ((True, "SAFE_MODE"), (False, "BAD_QUERY"), (True, "SAFE_MODE")):
                settings.set_safe_mode(on)
                try:
                    c._query_once("", '{"delete": {}}', 1)
                    raise AssertionError("a command ran as a query")
                except tom.ModelError as e:
                    assert code in str(e), e
        finally:
            tom.port_alive = alive
        settings.FILE.write_text("{broken", encoding="utf-8")
        assert settings.safe_mode() is True
        assert settings.set_safe_mode(False) is False
        call("project", {"action": "set", "pbip_path": str(copy)})
    finally:
        settings.FILE, settings.OVERRIDE = keep


@test("text that looks like JSON reaches the tool as text (TMSL)")
def t_json_text(tmp: Path):
    from pbi_bridge import server as s, tools
    got = []
    keep = tools.ORIGINALS["execute_tmsl"]
    try:
        tools.ORIGINALS["execute_tmsl"] = lambda tmsl: got.append(tmsl) or {"ok": True}
        call("model", {"action": "tmsl", "tmsl": '{"refresh": {"type": "full"}}'})
    finally:
        tools.ORIGINALS["execute_tmsl"] = keep
    assert got == ['{"refresh": {"type": "full"}}'], got
    assert s.mcp


@test("refresh: reopens after an in-place reload, loads new tables, never waits on an ignored button")
def t_refresh(tmp: Path):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from pbi_bridge import desktop, server as s, tom

    log: list = []
    inst = {"pid": 71, "port": 7100, "report": "Fake", "hwnd": 1}
    stamp = {"v": 1}
    new_tables: list = []

    class Conn:
        port, label = 7100, "Fake"

        @contextmanager
        def model(self):
            yield None, None

    def engine(c, tables=None, kind="full"):
        log.append("engine")
        new_tables.clear()
        return {"ok": not engine.error, "messages": [engine.error] if engine.error else []}

    def reopen(path=None):
        log.append("open")
        desktop.RELOADED.discard(71)
        s.S.conn = Conn()
        return {"opened": "Fake"}

    def click(*a, **k):
        log.append("click")
        stamp["v"] += click.works

    fakes = [(desktop, "list_instances", lambda: [inst]), (desktop, "bridge_available", lambda pid: True),
             (desktop, "app_state", lambda pid: {"currentFilePath": "x.pbip", "hasUnsavedChanges": False}),
             (desktop, "close_report", lambda *a, **k: log.append(("close", k.get("save_first")))),
             (desktop, "list_windows", lambda r=None: [{"title": "Fake", "main": True}]),
             (desktop, "click_ribbon", click), (s, "open_report", reopen), (s, "REFRESH_START_S", 1), (s, "_conn", lambda: s.S.conn),
             (tom, "refresh_model", engine), (tom, "unloaded_tables", lambda c: list(new_tables)),
             (tom, "max_refreshed", lambda c: stamp["v"]), (tom, "mark_unsaved", lambda *a: log.append("unsaved"))]
    keep = [(o, n, getattr(o, n)) for o, n, _ in fakes]
    conn, project = s.S.conn, s.S.project
    try:
        for o, n, v in fakes:
            setattr(o, n, v)
        s.S.conn = Conn()
        click.works, engine.error = 1, ""
        r = s.refresh_data(timeout_seconds=10)
        assert r["refreshed"] and log == ["engine", "unsaved"] and "reopened" not in r, (r, log)
        log.clear()
        desktop.RELOADED.add(71)                      # reloaded in place: saved, reopened, then refreshed
        r = s.refresh_data(timeout_seconds=10)
        assert r["refreshed"] and r["reopened"] and log == [("close", True), "open", "engine", "unsaved"], (r, log)
        assert s.S.project is project
        log.clear()
        new_tables.append("New")                      # a new table is named in the answer
        r = s.refresh_data(timeout_seconds=10)
        assert r["refreshed"] and r["loadedNewTables"] == ["New"] and log == ["engine", "unsaved"], (r, log)
        log.clear()
        engine.error = "Could not find file 'x.csv'"   # nothing Desktop's window could fix: reported at once
        r = s.refresh_data(timeout_seconds=10)
        assert not r["refreshed"] and log == ["engine"] and "x.csv" in r["messages"][0], (r, log)
        log.clear()
        engine.error = "The credentials provided are invalid"   # Desktop can ask the user: its button is pressed
        r = s.refresh_data(timeout_seconds=10)
        assert r["refreshed"] and log == ["engine", "click"], (r, log)
        log.clear()
        click.works = 0                               # the button is ignored: no long wait, says what to do
        t0 = time.time()
        r = s.refresh_data(timeout_seconds=60)
        assert not r["refreshed"] and "sign-in" in r["note"] and log == ["engine", "click"] and time.time() - t0 < 10, (r, log)
    finally:
        for o, n, v in keep:
            setattr(o, n, v)
        s.S.conn, s.S.project = conn, project
        desktop.RELOADED.discard(71)
        s.S.unsaved_model.pop(71, None)

    import os
    try:   # remembered for a restarted bridge
        desktop.mark_reloaded(os.getpid())
        desktop.RELOADED.discard(os.getpid())
        assert desktop.was_reloaded(os.getpid()) and not desktop.was_reloaded(71)
    finally:
        desktop.RELOADED.discard(os.getpid())
        desktop._reload_mark(os.getpid()).unlink(missing_ok=True)

    # how an open report picks up an edit: measures alone reload in place, any other object reopens
    base = frozenset({("table", "Sales"), ("measure", "Sales", "A")})
    now = {"v": base}
    log.clear()
    fakes = [(desktop, "bridge_available", lambda pid: True), (tom, "structure", lambda c: now["v"]),
             (desktop, "app_state", lambda pid: {"hasUnsavedChanges": True}),
             (desktop, "save", lambda *a, **k: log.append("save") or {}),
             (desktop, "close_report", lambda *a, **k: log.append("close"))]
    keep = [(o, n, getattr(o, n)) for o, n, _ in fakes]
    p = SimpleNamespace(pbip=tmp / "x.pbip", name="Fake")
    try:
        for o, n, v in fakes:
            setattr(o, n, v)
        s.S.conn, s.S.baseline[71] = Conn(), base
        now["v"] = frozenset({("table", "Sales"), ("measure", "Sales", "B")})
        assert s._live_prepare(p, inst)["mode"] == "reload" and log == ["save"], log
        for extra in (("column", "Sales", "C"), ("table", "T"), ("relationship", "r"), ("role", "x")):
            now["v"] = base | {extra}
            s.S.conn = Conn()
            assert s._live_prepare(p, inst)["mode"] == "reopen", extra
    finally:
        for o, n, v in keep:
            setattr(o, n, v)
        s.S.conn = conn
        s.S.baseline.pop(71, None)
        s.S.synced.pop(71, None)


@test("check for updates: version compare, newer / latest / offline (no network used)")
def t_update(tmp: Path):
    from pbi_bridge import update as u
    keep = (u._fetch, u.__version__)
    try:
        assert u.version_tuple("v1.10.0") > u.version_tuple("1.9.9") and u.version_tuple("2.0-beta") == (2, 0, 0)
        u._fetch = lambda timeout: {"tag_name": "v1.2.0", "html_url": u.RELEASES + "/tag/v1.2.0"}
        u.__version__ = "1.1.0"
        r = u.check()
        assert r["newer"] and r["latest"] == "1.2.0" and u.own_page(r["url"]), r
        u.__version__ = "1.2.0"
        assert not u.check()["newer"]
        u._fetch = lambda timeout: {"tag_name": "v9.0.0", "html_url": "https://example.com/elsewhere"}
        assert u.check()["url"] == u.RELEASES, "only the project's own page is ever opened"

        def offline(timeout):
            raise OSError("no network")
        u._fetch = offline
        r = u.check()
        assert r["error"].startswith("Could not reach GitHub") and not r["newer"], r
    finally:
        u._fetch, u.__version__ = keep


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    src = Path(args[0]).resolve() if args else ROOT / "tests" / "sample" / "Sample.pbip"
    if not src.is_file():
        sys.exit(__doc__)
    # --part=2/3: every third test, from the second one. Three such runs side by side are the whole suite.
    part, parts = map(int, next((a[7:] for a in sys.argv if a.startswith("--part=")), "1/1").split("/"))
    copy = make_copy(src)
    tmp = copy.parent
    print(f"testing on a copy: {copy}")
    try:
        import pbi_bridge.server  # noqa: F401  (first: the other modules register their tools with it)
        tests = [lambda: t_tools(), lambda: t_errors(), lambda: t_doctor(), lambda: t_lint(tmp), lambda: t_design(copy),
                 lambda: t_edit_batch(copy), lambda: t_io(tmp, copy), lambda: t_new(tmp, copy), lambda: t_fixes(tmp, copy),
                 lambda: t_lane(tmp, copy), lambda: t_snapshot(tmp), lambda: t_refresh(tmp), lambda: t_json_text(tmp),
                 lambda: t_schema_undo(tmp, copy), lambda: t_backup_ways(tmp), lambda: t_quality(tmp, copy),
                 lambda: t_pages(tmp, copy), lambda: t_hover_box(), lambda: t_ai_findings(tmp), lambda: t_slow(), lambda: t_copilot(tmp), lambda: t_star(tmp), lambda: t_check(tmp),
                 lambda: t_same_name(tmp),
                 lambda: t_save_complete(tmp), lambda: t_safe(tmp, copy), lambda: t_update(tmp)]
        for t in tests[part - 1::parts]:
            t()
        if "--live" in sys.argv:
            try:
                t_live(copy)
            finally:
                _close_copy(copy)   # never leave the test copy open in Desktop
    finally:
        if "--keep" not in sys.argv:
            shutil.rmtree(tmp, ignore_errors=True)
            if "--live" in sys.argv:   # the deleted copy (and older runs' copies) off Desktop's Recent list
                try:
                    from pbi_bridge import desktop
                    desktop.forget_recent([copy], gone_like=["pbi-bridge-test-"])
                except Exception:
                    pass
    print()
    for name, ok, note in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {note}")
    failed = sum(1 for _, ok, _ in RESULTS if not ok)
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
