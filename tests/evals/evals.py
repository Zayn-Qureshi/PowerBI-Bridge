"""Real requests for an AI app, to see where it picks the wrong tool, gets errors or wastes steps.

  python tests/evals/evals.py prepare <empty folder>             one throwaway report per task, and tools.md
  python tests/evals/evals.py call <folder> <task> <tool>        one tool call, its arguments as JSON on stdin
  python tests/evals/evals.py open <folder>                      opens the copy for the tasks that need Power BI, and
                                                                 closes it when <folder>/stop appears (or after 25 min)
  python tests/evals/evals.py score <folder>                     what each task ended with (while that copy is open)

An AI (one per task, knowing nothing but tools.md and the request) works through `call` and writes its last answer to
<folder>/<task>/answer.txt. Most tasks have only report files. The LIVE ones share one copy that is open in Desktop:
run them one after another. Any other open report is out of reach, and so are the mouse and closing Desktop."""
import json
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
OFF = {"desktop", "screenshot", "interact", "connect", "custom_visual", "doctor"}   # without a report open
OFF_LIVE = {"interact", "custom_visual", "doctor"}   # interact takes the mouse
DESKTOP_OK = {"save", "refresh", "reload", "go_to_page"}
LIVE_NAME = "BridgeTestCopy"


# ---------------------------------------------------------------- what a finished report looks like

class Report:
    def __init__(self, folder: Path):
        import pbi_bridge.server  # noqa: F401  (first: the other modules register their tools with it)
        from pbi_bridge.report import ReportProject
        live = folder.parent / "live" / f"{LIVE_NAME}.pbip"
        self.p = ReportProject(live if folder.name in LIVE else folder / "Sample.pbip")
        self.answer = (folder / "answer.txt").read_text(encoding="utf-8") if (folder / "answer.txt").is_file() else ""

    def pages(self) -> list[dict]:
        return self.p.summary()["pages"]

    def visuals(self, page: str = "Overview") -> list[dict]:
        return self.p.list_visuals(page)

    def one(self, title: str, page: str = "Overview") -> dict:
        return next((v for v in self.visuals(page) if (v["title"] or "").lower() == title.lower()), {})

    def raw(self, v: dict, page: str = "Overview") -> str:
        return json.dumps(self.p.get_visual_json(page, v["name"])) if v else ""

    def by_region(self, measure: str) -> dict:
        """A measure per region, from the open copy."""
        from pbi_bridge import tom
        inst = only_live()[0]
        q = f'EVALUATE SUMMARIZECOLUMNS(Sales[Region], "v", {measure})'
        return {row[0]: row[1] for row in tom.Connection(inst["port"], inst["report"]).query(q)["rows"]}

    def tidy(self, page: str = "Overview") -> bool:
        from pbi_bridge.extra import _layout_issues
        return not [i for i in _layout_issues(self.p, self.p.resolve_page(page)) if i["issue"] in ("overlap", "off-page")]

    def page_json(self, name: str) -> dict:
        return self.p.page_json(self.p.resolve_page(name))


def uses(v: dict, *fields: str) -> bool:
    text = json.dumps(v.get("fields", {}))
    return all(f in text for f in fields)


def check_chart(r: Report) -> dict:
    new = [v for v in r.visuals() if re.search("bar|column", v["type"], re.I) and uses(v, "Sales[Region]")]
    return {"a bar or column chart of regions": bool(new), "shows total sales": any(uses(v, "Total Sales") or uses(v, "Amount") for v in new),
            "nothing overlaps": r.tidy(), "the other visuals are still there": len(r.visuals()) == 7}


def check_filter(r: Report) -> dict:
    text = json.dumps(r.page_json("Overview").get("filterConfig", {}))
    return {"a filter on the page": "Region" in text, "North and South": "'North'" in text and "'South'" in text and "'East'" not in text and "'West'" not in text}


def check_drill(r: Report) -> dict:
    pages = [p for p in r.pages() if p.get("type") == "Drillthrough"]
    name = pages[0]["displayName"] if pages else ""
    return {"a drillthrough page": bool(pages), "for the product": bool(pages) and '"Product"' in json.dumps(r.page_json(name)["pageBinding"]),
            "with something on it": bool(pages) and len(r.visuals(name)) >= 3, "nothing overlaps": bool(pages) and r.tidy(name)}


def check_tooltip(r: Report) -> dict:
    pages = [p for p in r.pages() if p.get("type") == "Tooltip"]
    shown = json.dumps([v["fields"] for v in r.visuals(pages[0]["displayName"])]) if pages else ""
    return {"a tooltip page": bool(pages), "total and average on it": "Total Sales" in shown and "Average Sale" in shown,
            "the product chart shows it": bool(pages) and pages[0]["name"] in r.raw(r.one("Sales by product"))}


def check_line(r: Report) -> dict:
    v = next((v for v in r.visuals() if v["type"] == "lineChart"), {})
    colours = re.findall(r"#([0-9A-Fa-f]{6})", json.dumps(json.loads(r.raw(v) or "{}").get("visual", {}).get("objects", {})))
    rgb = [tuple(int(c[i:i + 2], 16) for i in (0, 2, 4)) for c in colours]
    return {"a line chart": bool(v), "same fields": uses(v, "Sales[Product]", "Total Sales"),
            "green": any(g > r_ and g > b for r_, g, b in rgb), "no second chart": len(r.visuals()) == 6}


def check_slicer(r: Report) -> dict:
    v = next((v for v in r.visuals() if "slicer" in v["type"].lower()), {})
    raw = r.raw(v)
    return {"still a region slicer": uses(v, "Sales[Region]"), "shown as buttons": "'Tile'" in raw or bool("'Basic'" in raw and re.search(r'"orientation": [^}]*"1(\.0)?D"', raw)) or v.get("type") == "advancedSlicerVisual",
            "no longer a dropdown": "'Dropdown'" not in raw, "only one slicer": len(r.visuals()) == 6}


def check_tidy(r: Report) -> dict:
    return {"the average card is gone": not r.one("Average sale"), "nothing else is gone": len(r.visuals()) == 5, "nothing overlaps": r.tidy()}


def check_undo(r: Report) -> dict:
    return {"the deleted chart is back": bool(r.one("Sales by product")), "all six visuals": len(r.visuals()) == 6}


def check_review(r: Report) -> dict:
    return {"names the missing column": "Territory" in r.answer, "names the dead tooltip link": "tooltip" in r.answer.lower(),
            "changed nothing": "Territory" in r.raw(r.one("Sales by region")) and len(r.visuals()) == 6}


def check_page(r: Report) -> dict:
    p = next((p["displayName"] for p in r.pages() if p["displayName"].lower() == "products"), "")
    vs = r.visuals(p) if p else []
    return {"a page Products": bool(p), "two cards": sum("card" in v["type"].lower() or "kpi" in v["type"].lower() for v in vs) >= 2,
            "a chart by product": any("chart" in v["type"].lower() and uses(v, "Sales[Product]") for v in vs),
            "a table": any(v["type"] in ("tableEx", "pivotTable") for v in vs), "nothing overlaps": bool(p) and r.tidy(p)}


def check_fix(r: Report) -> dict:
    v = r.by_region("[Average Sale]")
    return {"right per region": abs(v.get("North", 0) - 245 / 3) < 0.01 and abs(v.get("South", 0) - 355 / 3) < 0.01,
            "total sales still right": r.by_region("[Total Sales]").get("North") == 245, "still on its card": uses(r.one("Average sale"), "Average Sale")}


def check_share(r: Report) -> dict:
    from pbi_bridge.quality import file_measures
    fields = [f for fs in r.one("Sales by region").get("fields", {}).values() for f in fs]
    shares = {}
    for m in file_measures(r.p.model_dir):
        v = r.by_region(f"[{m['name']}]")
        if all(isinstance(x, (int, float)) for x in v.values()) and abs(v.get("North", 0) - 245 / 1195) < 0.001 and abs(sum(v.values()) - 1) < 0.001:
            shares[m["name"]] = m
    return {"a right share measure, saved": bool(shares), "in the region table": any(f"[{n}]" in f for n in shares for f in fields),
            "shown as a percentage": any(m["format"] for m in shares.values()),
            "the table kept its fields": {"Sales[Region]", "Sales[Total Sales]"} <= set(fields)}


def check_why(r: Report) -> dict:
    a = r.answer.lower()
    return {"names the filter": "filter" in a, "names West": "west" in a, "changed nothing": "'West'" in r.raw(r.one("Total sales"))}


# ---------------------------------------------------------------- reports that start with a history or a fault

def deleted_chart(p) -> None:
    from pbi_bridge import server
    server.S.project = p
    import asyncio   # through the tool itself, so the undo point is named as in real use
    asyncio.run(server.mcp.call_tool("visual", {"action": "delete", "page": "Overview", "visual": "Sales by product"}))


def faults(p) -> None:
    from pbi_bridge.report import lit, read_json, write_json
    f = p._visual_path(p.resolve_page("Overview"), "Sales by region")
    f.write_text(f.read_text(encoding="utf-8-sig").replace('"Region"', '"Territory"').replace("Sales.Region", "Sales.Territory"), encoding="utf-8")
    f = p._visual_path(p.resolve_page("Overview"), "Sales by product")
    d = read_json(f)
    d["visual"].setdefault("visualContainerObjects", {})["visualTooltip"] = [
        {"properties": {"show": lit(True), "type": lit("Canvas"), "section": lit("0123456789abcdef0123")}}]
    write_json(f, d)


# name: (request, check, calls a good run needs at most, what to do to the report first)
TASKS = {
    "chart": ("Add a bar chart with the sales per region to the Overview page.", check_chart, 4, None),
    "filter": ("The Overview page should only show North and South.", check_filter, 3, None),
    "drill": ("I want to right-click a product and open a page with the details of that product.", check_drill, 6, None),
    "tooltip": ("When I hover over a bar in the product chart, show a small popup with the total and the average sale.", check_tooltip, 5, None),
    "line": ("Make the product chart a line chart, in green.", check_line, 4, None),
    "slicer": ("Can the region dropdown be buttons instead?", check_slicer, 4, None),
    "tidy": ("Remove the average card and tidy up the page.", check_tidy, 4, None),
    "undo": ("Oops, I just had a chart deleted by accident. Bring it back.", check_undo, 3, deleted_chart),
    "review": ("Is anything wrong with this report? Don't change anything, just tell me.", check_review, 3, faults),
    "page": ("Make a new page Products with two number cards, a chart by product and a table.", check_page, 5, None),
}


def measures_wrong(p) -> None:
    f = p.model_dir / "definition" / "tables" / "Sales.tmdl"
    text = f.read_text(encoding="utf-8-sig")
    assert "AVERAGE(Sales[Amount])" in text
    f.write_text(text.replace("AVERAGE(Sales[Amount])", "DIVIDE([Total Sales], COUNTROWS(ALL(Sales)))"), encoding="utf-8")
    p.write_filter(*p.make_filter("visual", "Sales[Region]", p.make_resolver(), ["West"], page="Overview", visual="Total sales")[:2])


# These need the report open: all on one copy, one after another, in this order.
LIVE = {
    "why": ("The total sales card shows 305, but I expected 1,195. Why? Don't change anything.", check_why, 4, None),
    "fix": ("The average sale is wrong per region: North should be about 82. Fix it.", check_fix, 5, None),
    "share": ("Add each region's share of the total sales to the region table, as a percentage.", check_share, 6, None),
}


def only_live() -> list[dict]:
    """The open test copy, and nothing else that is open in Power BI Desktop."""
    return [i for i in ALL_OPEN() if i["report"] == LIVE_NAME]


def ALL_OPEN() -> list[dict]:
    from pbi_bridge import desktop
    global _REAL
    _REAL = _REAL or desktop.list_instances
    return _REAL()


_REAL = None


# ---------------------------------------------------------------- the commands

def prepare(out: Path) -> None:
    import asyncio
    from pbi_bridge.report import ReportProject
    from pbi_bridge.server import INSTRUCTIONS, mcp
    from run_tests import make_copy
    if out.exists() and any(out.iterdir()):
        sys.exit(f"{out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    for name, (_ask, _check, _calls, start) in TASKS.items():
        copy = make_copy(ROOT / "tests" / "sample" / "Sample.pbip")   # its own git repository: git never reaches a parent
        shutil.move(copy.parent, out / name)
        (out / name / copy.name).rename(out / name / "Sample.pbip")
        if start:
            start(ReportProject(out / name / "Sample.pbip"))
    copy = make_copy(ROOT / "tests" / "sample" / "Sample.pbip")
    shutil.move(copy.parent, out / "live")
    measures_wrong(ReportProject(out / "live" / copy.name))
    for name in LIVE:
        (out / name).mkdir()
    tools = asyncio.run(mcp.list_tools())
    text = [INSTRUCTIONS] + [f"## {t.name}\n{t.description}\nParameters: {json.dumps(t.inputSchema.get('properties', {}))}\n"
                             f"Required: {t.inputSchema.get('required', [])}" for t in tools]
    (out / "tools.md").write_text("\n\n".join(text), encoding="utf-8")
    print(f"{len(TASKS) + len(LIVE)} tasks in {out}")


def hold(out: Path) -> None:
    """Open the live copy and keep it open (Desktop would end with the command that started it)."""
    from pbi_bridge import desktop, server, settings
    settings.FILE = out / "live" / "settings.json"
    ALL_OPEN()
    desktop.list_instances = only_live
    if only_live():
        sys.exit(f"{LIVE_NAME} is open already")
    server.open_report(str(out / "live" / f"{LIVE_NAME}.pbip"))
    try:
        desktop.save(LIVE_NAME, project_dir=str(out / "live"))
        print("READY", flush=True)
        end = time.time() + 1500
        while not (out / "stop").exists() and time.time() < end:
            time.sleep(1)
    finally:
        desktop.close_report(LIVE_NAME, save_first=False, force=True)
        time.sleep(3)
        desktop.forget_recent([out / "live" / f"{LIVE_NAME}.pbip"], gone_like=["pbi-bridge-test-"])   # off Desktop's Recent list
        print("closed", flush=True)


def call(folder: Path, tool: str) -> None:
    import asyncio
    import logging
    logging.disable(logging.CRITICAL)
    from pbi_bridge import desktop, server, settings

    def no_desktop(*_a, **_k):
        raise desktop.DesktopError("NO_DESKTOP: Power BI Desktop is not available here; work on the report files.")
    live = folder.name in LIVE
    settings.FILE = folder / "settings.json"
    ALL_OPEN()
    desktop.list_instances = only_live if live else lambda: []
    if not live:
        server.open_report = no_desktop
    server.S.project = server.rpt.ReportProject(folder.parent / "live" / f"{LIVE_NAME}.pbip" if live else folder / "Sample.pbip")
    args, t0 = {}, time.time()
    try:
        args = json.loads(sys.stdin.read().strip() or "{}")
        if not live and tool in OFF:
            no_desktop()
        if live and (tool in OFF_LIVE or (tool == "desktop" and args.get("action") not in DESKTOP_OK)):
            raise ValueError(f"{tool} is not available in this session.")
        if tool == "project":
            text = "The project is set already."
        else:
            r = asyncio.run(server.mcp.call_tool(tool, args))
            r = r[0] if isinstance(r, tuple) else r
            text = "\n".join(getattr(c, "text", "<picture>") for c in r)
        ok = '"ok": false' not in text
    except Exception as e:   # noqa: BLE001  the AI sees the message, as in an app
        text, ok = str(e), False
    with (folder / "calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"tool": tool, "args": args, "ok": ok, "s": round(time.time() - t0, 1), "out": text}) + "\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)


def score(out: Path) -> None:
    done = 0
    ALL_OPEN()
    tasks = {**TASKS, **(LIVE if only_live() else {})}
    for name, (_ask, check, most, _start) in tasks.items():
        f = out / name / "calls.jsonl"
        calls = [json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines()] if f.is_file() else []
        try:
            r = Report(out / name)
            checks = {**check(r), "the report is valid": r.p.validate(True)["ok"]}
        except Exception as e:   # noqa: BLE001
            checks = {f"could not be checked: {type(e).__name__}: {e}": False}
        missed = [k for k, v in checks.items() if not v]
        done += not missed
        steps = ", ".join(c["tool"] + (f".{c['args']['action']}" if "action" in c["args"] else "") + ("" if c["ok"] else " (error)") for c in calls)
        print(f"{'PASS' if not missed else 'FAIL'}  {name:8} {len(calls)} calls (good: {most}), {sum(not c['ok'] for c in calls)} errors, "
              f"{sum(len(c['out']) for c in calls)} characters read\n      {steps}" + (f"\n      missed: {'; '.join(missed)}" if missed else ""))
    print(f"{done}/{len(tasks)} done" + ("" if len(tasks) > len(TASKS) else " (the live tasks were not checked: their copy is not open)"))


if __name__ == "__main__":
    what, where = sys.argv[1], Path(sys.argv[2]).resolve()
    if what == "prepare":
        prepare(where)
    elif what == "call":
        call(where / sys.argv[3], sys.argv[4])
    elif what == "open":
        hold(where)
    elif what == "score":
        score(where)
