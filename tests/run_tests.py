"""PowerBI-Bridge test suite. Always works on a throwaway copy of a project, never on the original.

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
    assert out["undo"].startswith("backup(action='rollback', backup_id="), out["undo"]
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
    lock = copy.parent / s.LOCK_NAME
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
    d = dc.filter_dax(flt)[0]
    assert "NOT ('Region'[Region] IN {\"West\"})" in d, d
    cmpf = {"From": [{"Name": "s", "Entity": "Sales"}], "Where": [{"Condition": {"Comparison": {
        "ComparisonKind": 2, "Left": {"Column": {"Expression": {"SourceRef": {"Source": "s"}}, "Property": "Qty"}},
        "Right": {"Literal": {"Value": "5L"}}}}}]}
    assert ">= 5" in dc.filter_dax(cmpf)[0]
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


@test("update check: version compare, cache, offline, turned off (no network used)")
def t_update(tmp: Path):
    import pbi_bridge.server  # noqa: F401
    from pbi_bridge import update as u
    keep = (u.CACHE, u._fetch, u.__version__, os.environ.get("PBI_BRIDGE_NO_UPDATE_CHECK"))
    os.environ.pop("PBI_BRIDGE_NO_UPDATE_CHECK", None)
    u.CACHE = tmp / "update_check.json"
    try:
        assert u.version_tuple("v1.10.0") > u.version_tuple("1.9.9") and u.version_tuple("2.0-beta") == (2, 0, 0)
        calls = []
        u._fetch = lambda timeout: calls.append(1) or u._result("1.2.0", u.RELEASES + "/tag/v1.2.0")
        u.__version__ = "1.0.0"
        r = u.check()
        assert r["newer"] and r["latest"] == "1.2.0" and len(calls) == 1, r
        assert u.check()["newer"] and len(calls) == 1, "second call must use the cache"
        assert "1.2.0 is available" in (u.notice() or "")
        u.__version__ = "1.2.0"
        assert not u.check()["newer"] and len(calls) == 2, "a new version re-checks"
        def offline(timeout):
            raise OSError("no network")
        u._fetch = offline
        r = u.check(force=True)
        assert r["error"] and r["latest"] == "1.2.0" and not r["newer"], r   # last known answer kept, no exception
        os.environ["PBI_BRIDGE_NO_UPDATE_CHECK"] = "1"
        assert u.check().get("disabled") and u.notice() is None
    finally:
        u.CACHE, u._fetch, u.__version__, old = keep
        os.environ.pop("PBI_BRIDGE_NO_UPDATE_CHECK", None)
        if old is not None:
            os.environ["PBI_BRIDGE_NO_UPDATE_CHECK"] = old


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    src = Path(args[0]).resolve() if args else ROOT / "tests" / "sample" / "Sample.pbip"
    if not src.is_file():
        sys.exit(__doc__)
    copy = make_copy(src)
    tmp = copy.parent
    print(f"testing on a copy: {copy}")
    try:
        t_tools()
        t_errors()
        t_doctor()
        t_lint(tmp)
        t_design(copy)
        t_edit_batch(copy)
        t_io(tmp, copy)
        t_new(tmp, copy)
        t_update(tmp)
        if "--live" in sys.argv:
            try:
                t_live(copy)
            finally:
                _close_copy(copy)   # never leave the test copy open in Desktop
    finally:
        if "--keep" not in sys.argv:
            shutil.rmtree(tmp, ignore_errors=True)
    print()
    for name, ok, note in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {note}")
    failed = sum(1 for _, ok, _ in RESULTS if not ok)
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
