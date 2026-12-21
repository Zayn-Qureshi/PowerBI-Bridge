"""Which Power BI Desktop versions this bridge is known to work with, and the compatibility check that proves it
on a PC.

Power BI Desktop changes every month. The parts of the bridge that read Desktop's screen (screenshots, clicks,
page switching) depend on details Microsoft can change without notice; the model engine and the report files are
far more stable. So:
- TESTED_DESKTOP is the Desktop version the release was tested on;
- a passing compatibility check on a PC (PowerBI-Bridge.exe --compat-check) is recorded for that PC's Desktop
  version;
- doctor and status warn when the installed Desktop is newer than both, so a change is caught by the check and
  not in the middle of real work.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from .paths import DATA

TESTED_DESKTOP = "2.161.851.0"     # the version the current release was tested on (update before each release)
RECORD = DATA / "compat_check.json"
# the newest PBIR file formats ($schema versions) seen in projects saved by TESTED_DESKTOP; the bridge reads and
# writes these. A project saved by a newer Desktop may use newer ones.
TESTED_SCHEMAS = {"report": "3.5.0", "page": "2.1.0", "pagesMetadata": "1.1.0", "versionMetadata": "1.0.0",
                  "visualContainer": "2.16.0"}
_SCHEMA_RE = re.compile(r'"\$schema"\s*:\s*"[^"]*/definition/([A-Za-z]+)/(\d+(?:\.\d+)*)/schema\.json"')

_version_cache: dict = {}


def clean_version(v: Optional[str]) -> Optional[str]:
    """'2.156.951.0 (26.07)+c9381f8e' -> '2.156.951.0'."""
    m = re.match(r"\s*(\d+(?:\.\d+)*)", str(v or ""))
    return m.group(1) if m else None


def version_tuple(v: Optional[str]) -> tuple[int, ...]:
    c = clean_version(v)
    return tuple(int(x) for x in c.split(".")) if c else ()


def _install_key() -> tuple:
    """Cheap fingerprint of the installs (no PowerShell): program file times and Store package folder names."""
    key = []
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
        exe = Path(base) / "Microsoft Power BI Desktop" / "bin" / "PBIDesktop.exe" if base else None
        if exe and exe.is_file():
            key.append((str(exe), _mtime(str(exe))))
    try:
        apps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        key.extend(sorted(d.name for d in apps.glob("Microsoft.MicrosoftPowerBIDesktop_*")))
    except OSError:
        pass
    return tuple(key)


def desktop_version() -> Optional[str]:
    """Version of the installed Power BI Desktop (the newest, if there are two installs). Cached per process,
    keyed by the program file's change time, so an update during the session is noticed."""
    key = _install_key()
    if "value" in _version_cache and _version_cache.get("key") == key:
        return _version_cache["value"]
    from . import doctor
    versions = [clean_version(i["version"]) for i in doctor.desktop_installs() if i.get("version")]
    versions = [v for v in versions if v]
    value = max(versions, key=version_tuple) if versions else None
    _version_cache.update({"key": key, "value": value})
    return value


def _mtime(path: Optional[str]) -> float:
    try:
        return os.path.getmtime(path) if path else 0.0
    except OSError:
        return 0.0


def project_schemas(definition: Path) -> dict[str, str]:
    """The newest $schema version of each PBIR file kind in a report's definition folder (reads only the start of
    each file)."""
    found: dict[str, str] = {}
    for f in Path(definition).rglob("*.json"):
        try:
            with open(f, encoding="utf-8-sig", errors="replace") as fh:
                head = fh.read(600)
        except OSError:
            continue
        m = _SCHEMA_RE.search(head)
        if m and version_tuple(m.group(2)) > version_tuple(found.get(m.group(1))):
            found[m.group(1)] = m.group(2)
    return found


def newer_schemas(definition: Path) -> list[str]:
    """'visualContainer 2.12.0 (tested 2.11.0)' for each file kind newer than the tested one; [] when none."""
    out = []
    for kind, v in sorted(project_schemas(definition).items()):
        tested = TESTED_SCHEMAS.get(kind)
        if tested is not None and version_tuple(v) > version_tuple(tested):   # kinds not listed: no opinion
            out.append(f"{kind} {v} (tested {tested})")
    return out


def load_record() -> dict:
    try:
        return json.loads(RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_record(rec: dict) -> None:
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    tmp = RECORD.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    os.replace(tmp, RECORD)


def assess(installed: Optional[str] = None, record: Optional[dict] = None) -> dict:
    """{'status': ok|warn|unknown, 'installed', 'tested', 'checkedHere', 'message'}."""
    installed = installed if installed is not None else desktop_version()
    record = record if record is not None else load_record()
    passed_here = (record.get("desktop") if record.get("passed") else None)
    out: dict[str, Any] = {"installed": installed, "tested": TESTED_DESKTOP, "checkedHere": passed_here}
    if not installed:
        out.update(status="unknown", message="Could not read the Power BI Desktop version.")
        return out
    known = [v for v in (TESTED_DESKTOP, passed_here) if v]
    if any(version_tuple(installed) == version_tuple(v) for v in known):
        out.update(status="ok", message=f"Power BI Desktop {installed} is a tested version.")
    elif all(version_tuple(installed) > version_tuple(v) for v in known):
        failed = record.get("desktop") == installed and record.get("passed") is False
        out.update(status="warn", message=(
            f"Power BI Desktop {installed} is newer than the version this bridge was tested with ({TESTED_DESKTOP}"
            + (f", checked on this PC: {passed_here}" if passed_here and passed_here != TESTED_DESKTOP else "")
            + "). " + ("The compatibility check FAILED on this version: screenshots, clicks and page switching may "
                       "not work; model and report-file tools are not affected. "
                       if failed else
                       "Model and report-file tools are not affected; screenshots, clicks and page switching may "
                       "need a bridge update. ")
            + "Run the compatibility check: PowerBI-Bridge.exe --compat-check (about 3 minutes, on a sample "
              "report, never on your own)."))
    else:
        out.update(status="ok", message=f"Power BI Desktop {installed} is older than the tested version "
                                        f"{TESTED_DESKTOP}; it is expected to work.")
    return out


# ---------------------------------------------------------------- the compatibility check

CHECK_NAME = "PBIBridgeCompatCheck"
RECENT_MARK = "pbi-bridge-compat-"   # the sample's temp folder name; also how its old Recent entries are found


def sample_dir() -> Path:
    from .paths import BUNDLE, FROZEN, SOURCE_ROOT
    return (BUNDLE / "compat_sample") if FROZEN else (SOURCE_ROOT / "tests" / "sample")


def _how_applied(text: str) -> str:
    """How a report edit reached the open Desktop: '' for the quick way (reload), else a note."""
    m = re.search(r'"reloadSeconds":\s*([\d.]+)', text)
    if m:
        return f"reload took {float(m.group(1)):.1f} s" if float(m.group(1)) > 10 else ""
    if "reloaded in the open Desktop" in text or '"reloaded": true' in text:
        return ""
    why = re.search(r'"why":\s*"([^"]{0,160})', text)
    return "applied by closing and reopening Desktop" + (f" ({why.group(1)})" if why else "")


def run_check(say=print) -> dict:
    """The check below, also when safe mode is on: it only ever edits its own sample report."""
    from . import settings
    keep, settings.OVERRIDE = settings.OVERRIDE, False
    try:
        return _run_check(say)
    finally:
        settings.OVERRIDE = keep


def _run_check(say) -> dict:
    """Open a bundled sample report (a copy in a temp folder; never one of the user's reports) and run each layer
    of the bridge the way an AI app does, through the MCP tools. Records the result for this PC's Desktop version.
    Returns {'passed', 'desktop', 'results': [{'step', 'layer', 'ok', 'seconds', 'error'}]}."""
    import asyncio
    import ctypes
    import shutil
    import tempfile

    from . import __version__, desktop
    from .server import mcp, S

    src = sample_dir()
    if not (src / "Sample.pbip").is_file():
        raise RuntimeError(f"The sample report is missing ({src}).")
    if desktop.is_open(CHECK_NAME):
        raise RuntimeError(f"A report named {CHECK_NAME} is already open in Power BI Desktop: close it first.")
    work = Path(tempfile.mkdtemp(prefix=RECENT_MARK))
    for part in ("Sample.Report", "Sample.SemanticModel"):
        shutil.copytree(src / part, work / part)
    shutil.copy2(src / "Sample.pbip", work / f"{CHECK_NAME}.pbip")
    pbip = work / f"{CHECK_NAME}.pbip"
    installed = desktop_version()
    results: list[dict] = []

    def call(tool: str, args: dict):
        r = asyncio.run(mcp.call_tool(tool, args))
        blocks = r[0] if isinstance(r, tuple) else r
        texts = [getattr(b, "text", "") for b in blocks if getattr(b, "type", "") == "text"]
        images = [b for b in blocks if getattr(b, "type", "") == "image"]
        return texts, images

    def check(name: str, layer: str, fn) -> Any:
        t0 = time.time()
        try:
            value = fn()
            note = value if isinstance(value, str) else ""
            results.append({"step": name, "layer": layer, "ok": True, "seconds": round(time.time() - t0, 1),
                            **({"note": note} if note else {})})
            say(f"  ok    {name} ({time.time() - t0:.1f} s{', ' + note if note else ''})")
            return value
        except Exception as e:   # noqa: BLE001
            msg = " ".join(str(e).split())[:300]
            results.append({"step": name, "layer": layer, "ok": False, "seconds": round(time.time() - t0, 1),
                            "error": msg})
            say(f"  FAIL  {name}: {msg}")
            return None

    def expect(cond: bool, what: str) -> None:
        if not cond:
            raise AssertionError(what)

    user32 = ctypes.windll.user32 if os.name == "nt" else None
    say(f"PowerBI-Bridge {__version__} compatibility check, Power BI Desktop {installed or '(version unknown)'}")
    say(f"  on a sample report in {work}")
    try:
        check("model engine libraries load", "engine", lambda: __import__("pbi_bridge.tom", fromlist=["x"]).load_clr())
        check("project files are read", "files", lambda: call("project", {"action": "set", "pbip_path": str(pbip)}))
        opened = check("Desktop opens the report", "screen", lambda: call("desktop", {"action": "open"}))
        if opened is None:
            raise RuntimeError("Desktop did not open the sample: the remaining steps need it.")
        page = S.project._page_display(S.project._pages_meta()["pageOrder"][0])

        def dax():
            texts, _ = call("run_dax_query", {"query": "EVALUATE ROW(\"t\", [Total Sales])"})
            expect('1195' in texts[0], f"unexpected total: {texts[0][:200]}")
        check("DAX query on the open model", "engine", dax)

        def measure_undo():
            call("measure", {"action": "create", "table": "Sales", "name": "Compat Check", "expression": "1"})
            pts = [json.loads(t) for t in call("backup", {"action": "timeline", "limit": 3})[0]]
            point = next(p["point"] for p in pts if "Compat Check" in p["before"])
            texts, _ = call("backup", {"action": "undo", "point": point})
            texts, _ = call("run_dax_query", {"query": "EVALUATE FILTER(INFO.MEASURES(), [Name] = \"Compat Check\")"})
            expect('"rowCount": 0' in texts[0], "the measure is still there after undo")
        check("measure create + undo (live model)", "engine", measure_undo)

        def edit():
            texts, images = call("edit_report", {"steps": [{"tool": "visual", "action": "add_textbox", "args": {
                "page": page, "text": "compat", "y": 690, "height": 24, "font_size": 9}}], "screenshot_page": page})
            expect('"ok": true' in texts[0], texts[0][:300])
            expect("reloaded in the open Desktop" in texts[0] or "reopened" in texts[0], texts[0][:300])
            # the undone measure must stay gone after Desktop saved and reloaded (Desktop must have known about it)
            texts2, _ = call("run_dax_query", {"query": "EVALUATE FILTER(INFO.MEASURES(), [Name] = \"Compat Check\")"})
            expect('"rowCount": 0' in texts2[0], "the undone measure came back after Desktop saved and reloaded")
            return _how_applied(texts[0])
        check("report edit while Desktop is open (reload), model undo kept", "files", edit)
        check("report files validate", "files",
              lambda: expect('"ok": true' in call("check_report", {"action": "validate"})[0][0], "validation problems"))

        def data():
            texts, _ = call("check_report", {"action": "data", "page": page})
            d = json.loads(texts[0])
            expect(not d["summary"].get("error") and not d["summary"].get("mismatch"), str(d["summary"]))
            expect(bool(d.get("screen")) and str(d["screen"]).startswith("compared with the screen"),
                   f"screen not compared: {d.get('screen')}")
        check("visual numbers match the model and the screen", "screen", data)

        def shot():
            for _ in range(2):
                t0 = time.time()
                _, images = call("screenshot", {"page": page})
                expect(len(images) == 1, "no image")
            expect(time.time() - t0 < 20, f"second screenshot took {time.time() - t0:.0f} s")
        check("page screenshots", "screen", shot)

        def add_page():
            texts, _ = call("page", {"action": "add", "display_name": "Compat 2"})
            expect("error" not in texts[0].lower()[:200], "page add failed")
            return _how_applied(texts[0])
        check("page added while Desktop is open (reload)", "files", add_page)

        def switch():
            inst = desktop.find_instance(CHECK_NAME)
            for pg in ("Compat 2", page):
                _, images = call("screenshot", {"page": pg})
                expect(len(images) == 1, f"no image of {pg}")
                # what matters is that Desktop is not in front (you may switch windows yourself meanwhile)
                if user32 and inst.get("hwnd"):
                    guard = desktop.keep_user_focus(inst["pid"], inst["hwnd"])
                    expect(not guard._mine(user32.GetForegroundWindow()),
                           f"Desktop came to the front while switching to {pg}")
        check("page switching stays behind your windows", "screen", switch)

        chart, slicer = "10cf431f821f447e3017", "24d7c5270c3e0373a82d"
        check("hover tooltip", "screen",
              lambda: expect(len(call("interact", {"action": "hover", "page": page, "visual": chart})[1]) == 1,
                             "no image"))
        check("click a visual", "screen",
              lambda: expect(len(call("interact", {"action": "click", "page": page, "visual": chart})[1]) == 1,
                             "no image"))
        check("click a slicer item", "screen",
              lambda: expect(len(call("interact", {"action": "click_slicer", "page": page, "visual": slicer,
                                                   "item": "North"})[1]) == 1, "no image"))
    finally:
        written = {}
        try:   # the formats this Desktop wrote when it saved the sample
            written = project_schemas(work / "Sample.Report" / "definition")
        except Exception:
            pass
        try:
            if desktop.is_open(CHECK_NAME):
                from . import lane
                lane.run(lambda: desktop.close_report(CHECK_NAME, save_first=False, force=True), "desktop",
                         {"action": "close"})
        except Exception as e:   # noqa: BLE001
            say(f"  (closing the sample report failed: {e})")
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(DATA / "model_snapshots" / CHECK_NAME, ignore_errors=True)   # its undo points
        try:   # keep the deleted sample (and earlier runs' samples) off Desktop's Recent list
            desktop.forget_recent([pbip], gone_like=[RECENT_MARK])
        except Exception:
            pass
    passed = bool(results) and all(r["ok"] for r in results)
    newer = sorted(f"{k} {v} (tested {TESTED_SCHEMAS[k]})" for k, v in written.items()
                   if k in TESTED_SCHEMAS and version_tuple(v) > version_tuple(TESTED_SCHEMAS[k]))
    rec = {"desktop": installed, "bridge": __version__, "date": time.strftime("%Y-%m-%d %H:%M"), "passed": passed,
           "results": results, "fileFormats": written, "newerFileFormats": newer}
    save_record(rec)
    failed_layers = sorted({r["layer"] for r in results if not r["ok"]})
    say("")
    if newer:
        say("Report file formats newer than tested, written by this Desktop: " + ", ".join(newer))
    if passed:
        say(f"PASSED: every layer works with Power BI Desktop {installed}.")
    else:
        say(f"FAILED in: {', '.join(failed_layers)}. "
            + ("Screenshots, clicks and page switching may not work on this Desktop version until the bridge is "
               "updated (Check for updates); model and report-file tools are separate. "
               if failed_layers == ["screen"] else "")
            + f"Details: {RECORD}")
    return rec
